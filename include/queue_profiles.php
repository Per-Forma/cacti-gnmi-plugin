<?php
/** Installation settings and immutable gNMI-only RRD profiles. */
const GNMI_GRAPH_STEPS = [10, 15, 30, 60];
const GNMI_GRAPH_HOURS = [6, 12, 24];

/** Cacti writes drop_array values without validating membership. Validate the whole tab first. */
function gnmi_check_settings(array $values) {
	foreach (['gnmi_graph_step' => GNMI_GRAPH_STEPS, 'gnmi_graph_hours' => GNMI_GRAPH_HOURS] as $key => $choices) {
		if (!in_array($values[$key] ?? null, array_map('strval', $choices), true)) {
			return 'Select a supported graph resolution and retention.';
		}
	}
	foreach (['gnmi_queue_hours' => [1, 72], 'gnmi_queue_budget_mib' => [128, 1048576]] as $key => [$min, $max]) {
		$value = $values[$key] ?? null;
		if (!is_string($value) || !ctype_digit($value) || (string)(int)$value !== $value || $value < $min || $value > $max) {
			return 'Queue coverage must be 1–72 hours and the site budget must be 128–1048576 MiB. Use whole numbers.';
		}
	}
	$devices = db_fetch_assoc('SELECT d.id, d.queue_bytes, d.collection_interval, COUNT(m.id) AS streams
		FROM plugin_gnmi_devices d
		LEFT JOIN plugin_gnmi_subscriptions s ON s.device_id = d.id AND s.enabled = 1
		LEFT JOIN plugin_gnmi_metrics m ON m.subscription_id = s.id AND m.enabled = 1
		GROUP BY d.id, d.queue_bytes, d.collection_interval');
	if (!is_array($devices)) {
		return 'Could not verify existing queue allocations.';
	}
	$needed = 0;
	foreach ($devices as $device) {
		$allocation = gnmi_queue_allocation((int)$device['streams'], (int)$values['gnmi_queue_hours'], (int)$device['collection_interval']);
		$needed += max($allocation, (int)$device['queue_bytes']);
	}
	$budget = (int)$values['gnmi_queue_budget_mib'] * 1048576;
	if ($needed > $budget) {
		return 'Existing allocations and the selected coverage require at least ' . ceil($needed / 1048576) . ' MiB.';
	}
	// Account for space already occupied by protected device queues.
	$storage = gnmi_get_storage_dir();
	$free = @disk_free_space($storage);
	$occupied = 0;
	foreach (glob($storage . '/*.sqlite*') ?: [] as $file) {
		if (!is_link($file) && is_file($file)) {
			$occupied += (int)@filesize($file);
		}
	}
	if ($free === false || $budget > $free + $occupied) {
		return 'The selected site budget exceeds available queue storage.';
	}
	return null;
}

/** Called from Cacti's config_settings hook. Settings access and CSRF are enforced by settings.php. */
function gnmi_config_settings() {
	global $tabs, $settings;
	if (!gnmi_queue_active()) return;
	$tabs['gnmi'] = 'gNMI';
	$settings['gnmi'] = [
		'gnmi_graph_step' => [
			'friendly_name' => 'Graph resolution',
			'description' => 'Default for new subscriptions only. A device override takes precedence. Existing RRDs keep their profile.',
			'method' => 'drop_array', 'default' => '10',
			'array' => [10 => '10 seconds', 15 => '15 seconds', 30 => '30 seconds', 60 => '60 seconds'],
		],
		'gnmi_graph_hours' => [
			'friendly_name' => 'High-resolution graph history',
			'description' => 'At 60 seconds the daily archive provides a 24-hour minimum. History shorter than twice the queue target may roll off during catch-up.',
			'method' => 'drop_array', 'default' => '24',
			'array' => [6 => '6 hours', 12 => '12 hours', 24 => '24 hours'],
		],
		'gnmi_queue_hours' => [
			'friendly_name' => 'Queue coverage in hours',
			'description' => 'Plan for 1–72 hours of incoming readings during an outage. Pending readings never expire by age.',
			'method' => 'textbox', 'default' => '6', 'max_length' => 2,
		],
		'gnmi_queue_budget_mib' => [
			'friendly_name' => 'Queue storage budget in MiB',
			'description' => 'Allow 128–1048576 MiB across all devices. Preserve extra disk space for the host.',
			'method' => 'textbox', 'default' => '16384', 'max_length' => 7,
		],
	];
	if (($_REQUEST['tab'] ?? '') === 'gnmi' && ($_REQUEST['action'] ?? '') === 'save') {
		require_once __DIR__ . '/functions.php';
		$error = ($_SERVER['REQUEST_METHOD'] ?? '') === 'POST'
			? gnmi_check_settings($_REQUEST) : 'Use the Cacti settings form.';
		if ($error !== null) {
			// Omit every field from Cacti's write loop on a rejected save.
			$settings['gnmi'] = [];
			raise_message('gnmi_invalid_settings', $error, MESSAGE_LEVEL_ERROR);
		}
	}
}

/** Use sample time, never graph step or the Cacti scheduler, to select the heartbeat. */
function gnmi_sample_heartbeat(int $sample) {
	return (int)ceil(1.5 * $sample);
}

function gnmi_graph_setting($key, $default) {
	$value = function_exists('db_fetch_cell_prepared')
		? db_fetch_cell_prepared('SELECT value FROM settings WHERE name = ?', [$key]) : null;
	return ($value === null || $value === false || $value === '') ? $default : (int)$value;
}

/** Descriptors are keyed by resolution in seconds so a minute archive cannot occur twice. */
function gnmi_graph_layout(int $step, int $hours) {
	if (!in_array($step, GNMI_GRAPH_STEPS, true) || !in_array($hours, GNMI_GRAPH_HOURS, true)) {
		return false;
	}
	if ($step === 60) {
		$hours = 24;
	}
	$archives = [];
	foreach ([$step => 3600 * $hours, 60 => 86400, 600 => 604800, 3600 => 2678400] as $seconds => $duration) {
		$archives[] = [
			'steps' => intdiv($seconds, $step), 'rows' => intdiv($duration, $seconds),
			'timespan' => $duration, 'name' => "$seconds seconds for " . intdiv($duration, 3600) . ' hours',
		];
	}
	return [
		'step' => $step, 'hours' => $hours, 'archives' => $archives,
		'key' => "gnmi_profile_{$step}_{$hours}",
		'name' => $step === 10 && $hours === 24 ? 'gNMI - 10 Second Collection' : "gNMI - $step Second Collection ($hours hours)",
	];
}

function gnmi_default_layout($override = 0) {
	return gnmi_graph_layout((int)$override ?: gnmi_graph_setting('gnmi_graph_step', 10), gnmi_graph_setting('gnmi_graph_hours', 24));
}

/** Match the saved plugin identity to the core record and its complete archive layout. */
function gnmi_verify_owned_profile($layout, $token) {
	if (!$layout || !is_string($token) || !preg_match('/^([1-9][0-9]*):([0-9a-f]{32})$/D', $token, $parts)) {
		return false;
	}
	$id = (int)$parts[1];
	$profile = db_fetch_row_prepared('SELECT hash, name, step, heartbeat, x_files_factor, `default` FROM data_source_profiles WHERE id = ?', [$id]);
	if (!$profile || $profile['hash'] !== $parts[2] || $profile['name'] !== $layout['name']
		|| (int)$profile['step'] !== $layout['step'] || (int)$profile['heartbeat'] !== 15
		|| (float)$profile['x_files_factor'] !== 0.5 || $profile['default'] !== '') {
		return false;
	}
	$cfs = db_fetch_assoc_prepared('SELECT consolidation_function_id FROM data_source_profiles_cf WHERE data_source_profile_id = ? ORDER BY consolidation_function_id', [$id]);
	$rras = db_fetch_assoc_prepared('SELECT steps, `rows`, timespan, name FROM data_source_profiles_rra WHERE data_source_profile_id = ? ORDER BY steps', [$id]);
	if (!$cfs || array_map('intval', array_column($cfs, 'consolidation_function_id')) !== [1, 3]
		|| !$rras || count($rras) !== count($layout['archives'])) {
		return false;
	}
	foreach ($rras as $index => $rra) {
		foreach ($layout['archives'][$index] as $key => $expected) {
			if ((string)$rra[$key] !== (string)$expected) {
				return false;
			}
		}
	}
	return $id;
}

/** Create once. Never repair, modify, or adopt a profile on the basis of a name. */
function gnmi_ensure_data_source_profile(?array $layout = null) {
	$layout ??= gnmi_default_layout();
	if (!$layout) {
		return false;
	}
	$key = $layout['key'];
	$token = db_fetch_cell_prepared('SELECT value FROM settings WHERE name = ?', [$key]);
	if ($token !== null && $token !== false) {
		return gnmi_verify_owned_profile($layout, $token);
	}
	if (db_fetch_cell_prepared('SELECT id FROM data_source_profiles WHERE name = ?', [$layout['name']])
		|| db_execute('START TRANSACTION') === false) {
		return false;
	}
	try {
		$hash = bin2hex(random_bytes(16));
		if (!db_execute_prepared('INSERT INTO data_source_profiles (hash, name, step, heartbeat) VALUES (?, ?, ?, 15)', [$hash, $layout['name'], $layout['step']])) {
			throw new RuntimeException();
		}
		$id = (int)db_fetch_insert_id();
		$token = "$id:$hash";
		if (!$id || !db_execute_prepared('INSERT INTO settings (name, value) VALUES (?, ?)', [$key, $token])
			|| !db_execute_prepared('INSERT INTO data_source_profiles_cf (data_source_profile_id, consolidation_function_id) VALUES (?, 1), (?, 3)', [$id, $id])) {
			throw new RuntimeException();
		}
		foreach ($layout['archives'] as $archive) {
			if (!db_execute_prepared('INSERT INTO data_source_profiles_rra (data_source_profile_id, steps, `rows`, timespan, name) VALUES (?, ?, ?, ?, ?)',
				[$id, $archive['steps'], $archive['rows'], $archive['timespan'], $archive['name']])) {
				throw new RuntimeException();
			}
		}
		if (!gnmi_verify_owned_profile($layout, $token) || !db_execute('COMMIT')) {
			throw new RuntimeException();
		}
		return $id;
	} catch (Throwable $e) {
		db_execute('ROLLBACK');
		return false;
	}
}

function gnmi_owned_layout(int $id) {
	$record = db_fetch_row_prepared("SELECT name, value FROM settings WHERE name REGEXP '^gnmi_profile_[0-9]+_[0-9]+$' AND value LIKE ?", [$id . ':%']);
	if (!$record) {
		return false;
	}
	[, , $step, $hours] = explode('_', $record['name']);
	$layout = gnmi_graph_layout((int)$step, (int)$hours);
	return $layout && $layout['key'] === $record['name'] && gnmi_verify_owned_profile($layout, $record['value']) === $id ? $layout : false;
}

/** Caller holds the uninstall transaction and has removed template and source references. */
function gnmi_remove_owned_profiles() {
	$profiles = db_fetch_assoc("SELECT value FROM settings WHERE name REGEXP '^gnmi_profile_[0-9]+_[0-9]+$'");
	if (!is_array($profiles)) {
		throw new RuntimeException('Could not check gNMI profile ownership');
	}
	foreach ($profiles as $row) {
		$id = (int)$row['value'];
		if (!$id || !gnmi_owned_layout($id)
			|| (string)db_fetch_cell_prepared('SELECT COUNT(*) FROM data_template_data WHERE data_source_profile_id = ?', [$id]) !== '0') {
			throw new RuntimeException('The gNMI profile is modified or still referenced');
		}
		foreach (['data_source_profiles_rra', 'data_source_profiles_cf', 'data_source_profiles'] as $table) {
			$field = $table === 'data_source_profiles' ? 'id' : 'data_source_profile_id';
			if (!db_execute_prepared("DELETE FROM $table WHERE $field = ?", [$id])) {
				throw new RuntimeException('Could not remove the gNMI profile');
			}
		}
	}
}
