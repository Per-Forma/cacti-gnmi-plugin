<?php
/** Resolve authorized logical sources on the installation's owning Cacti host. */
function gnmi_queue_bindings(int $device_id) {
	global $config;
	$id = gnmi_queue_identity();
	if (!$id || !gnmi_queue_local_device($device_id)) return [];
	$template = (int)gnmi_get_setting_value('gnmi_data_template_id', 0);
	$input = (int)gnmi_get_setting_value('gnmi_data_input_id', 0);
	if (!$template || !$input) return [];
	$rows = db_fetch_assoc_prepared("SELECT m.*, s.subscription_path, s.instance_identifier,
		s.graph_profile_id, d.host_id, d.timestamp_mode, t.rrd_step, t.data_source_path, r.id AS rrd_id, r.hash AS rrd_hash, r.data_source_type_id
		FROM plugin_gnmi_devices d JOIN host h ON h.id=d.host_id AND h.poller_id=1
		JOIN plugin_gnmi_subscriptions s ON s.device_id=d.id AND s.enabled=1
		JOIN plugin_gnmi_metrics m ON m.subscription_id=s.id AND m.enabled=1
		JOIN data_local l ON l.id=m.local_data_id AND l.host_id=d.host_id AND l.data_template_id=?
		JOIN data_template_data t ON t.local_data_id=l.id AND t.data_template_id=l.data_template_id
			AND t.data_input_id=? AND t.active='' AND t.data_source_profile_id=s.graph_profile_id
		JOIN data_input i ON i.id=t.data_input_id AND i.type_id=0
		JOIN data_template_rrd r ON r.local_data_id=l.id AND r.data_source_name=m.cacti_field_name
			AND r.data_template_id=t.data_template_id AND r.rrd_heartbeat=m.rrd_heartbeat
			AND r.rrd_minimum=m.rrd_min AND r.rrd_maximum=m.rrd_max
		WHERE d.id=? AND d.enabled=1 AND m.datasource_created=1
			AND NOT EXISTS (SELECT 1 FROM data_template_rrd other WHERE other.local_data_id=l.id AND other.id<>r.id)
			AND NOT EXISTS (SELECT 1 FROM plugin_gnmi_metrics other WHERE other.local_data_id=l.id AND other.id<>m.id)
			AND NOT EXISTS (SELECT 1 FROM poller_item p WHERE p.local_data_id=l.id)
		ORDER BY m.local_data_id", [$template, $input, $device_id]);
	$root = !empty($config['rra_path']) ? $config['rra_path'] : $config['base_path'] . '/rra';
	$bindings = $layouts = [];
	foreach ($rows ?: [] as $r) {
		$profile = (int)$r['graph_profile_id'];
		$layout = $layouts[$profile] ??= gnmi_owned_layout($profile);
		$step = (int)$r['rrd_step'];
		$ds = (int)$r['local_data_id'];
		$field = $r['cacti_field_name'];
		$host = (int)$r['host_id'];
		if (!$layout || (int)$r['data_source_type_id'] !== gnmi_get_rrd_type_id($r['rrd_type']) || $layout['step'] !== $step || $r['data_source_path'] !== "<path_rra>/$host/$ds.rrd"
			|| !preg_match('/^[a-zA-Z0-9_]{1,19}$/D', $field)) continue;
		$generation = gnmi_queue_generation($id, $device_id, $r['subscription_id'], $r['id'], $ds, [$field, $r['rrd_hash'], $r['subscription_path'], $r['instance_identifier'], $r['metric_name']]);
		$bindings[$ds] = [
			'id'=>$ds, 'metric_id'=>(int)$r['id'], 'generation'=>$generation,
			'subscription_id'=>(int)$r['subscription_id'], 'instance'=>$r['instance_identifier'],
			'field'=>$field, 'type'=>$r['rrd_type'], 'step'=>$step, 'heartbeat'=>(int)$r['rrd_heartbeat'],
			'timestamp_mode'=>$r['timestamp_mode'], 'explicit'=>(int)$r['heartbeat_explicit'],
			'approved'=>gnmi_queue_approved_interval($generation, $step),
			'min'=>$r['rrd_min'], 'max'=>$r['rrd_max'], 'path'=>"$root/$host/$ds.rrd",
			'archives'=>array_map(fn($a)=>[$a['steps'], $a['rows']], $layout['archives']),
			'metric'=>$r['metric_name'], 'subscription_path'=>$r['subscription_path'],
			'rrd_id'=>(int)$r['rrd_id'], 'hours'=>$layout['hours']
		];
	}
	return $bindings;
}

/** The worker can request a measured heartbeat only before creating a file. */
function gnmi_queue_first_heartbeat($binding, $heartbeat) {
	if ($binding['explicit'] || !in_array($heartbeat,[8,15,23,45,90],true)
		|| file_exists($binding['path']) || is_link($binding['path'])) return false;
	return db_execute_prepared("UPDATE plugin_gnmi_metrics m JOIN data_template_rrd r
		ON r.local_data_id=m.local_data_id SET r.rrd_heartbeat=?,m.rrd_heartbeat=?
		WHERE r.id=? AND m.id=? AND m.local_data_id=? AND m.heartbeat_explicit=0
		AND r.rrd_heartbeat=? AND m.rrd_heartbeat=?", [$heartbeat, $heartbeat, $binding['rrd_id'],
		$binding['metric_id'], $binding['id'], $binding['heartbeat'], $binding['heartbeat']]);
}

function gnmi_queue_batch($device, $page, $target) {
	global $config;
	$device_id = (int)$device['id'];
	if (!gnmi_queue_local_device($device_id)) return [];
	$request = [
		'version'=>1, 'device_id'=>$device_id, 'collector_id'=>1, 'installation_id'=>gnmi_queue_identity(),
		'host_id'=>(int)$device['host_id'], 'storage'=>gnmi_get_storage_dir(),
		'rradir'=>!empty($config['rra_path']) ? $config['rra_path'] : $config['base_path'].'/rra',
		'poller_interval'=>gnmi_get_poller_interval(), 'deadline'=>min(gnmi_bridge_now()+4.5, $target-.25),
		'sources'=>array_values(array_map(function ($source) {
			unset($source['subscription_path'], $source['metric'], $source['rrd_id'], $source['hours']);
			return $source;
		}, $page))
	];
	$payload = json_encode($request, JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR);
	$child = gnmi_run_bridge([gnmi_get_python_binary(), __DIR__.'/../scripts/gnmi_queue_delivery.py'], $payload, $target, 1048576);
	$reply = json_decode($child['stdout'], true);
	foreach (['version','installation_id','collector_id','device_id'] as $key) {
		if ($child['category'] !== null || ($reply[$key] ?? null) !== $request[$key]) return [];
	}
	$results = [];
	foreach ($reply['results'] ?? [] as $row) {
		$source = $request['sources'][count($results)] ?? null;
		if (!$source || !is_array($row) || count($row)!==3 || $row[0]!==$source['id']
			|| $row[1]!==$source['generation']) return [];
		if (!in_array($row[2], [8,15,23,45,90,'written','more','idle','waiting','qualification','approval',
			'position','identity','schema','heartbeat','foreign','rrd','queue','unverified_write','intent','clock','binding'],true)) return [];
		$results[$row[0]] = $row[2];
	}
	return $results;
}

/**
 * Finish a worker's unprocessed suffix before moving on. Its five-second
 * deadline can expire well before the shared hook deadline. A failed call
 * rotates past that page for this pass only. Queue confirmation is separate.
 */
function gnmi_queue_drain_device($device, $remaining, $storage, $target, $status) {
	$id = (int)$device['id'];
	for ($offset = 0; $offset < count($remaining);) {
		if (gnmi_bridge_now() >= $target-.3) return 'deferred';
		$page = array_slice($remaining, $offset, 96, true);
		$results = gnmi_queue_batch($device, $page, $target);
		if (!$results) {
			$status = 'error';
			gnmi_bridge_cursor_write($storage, [$id, array_key_last($page)]);
			cacti_log("gNMI delivery deferred for device $id. Check queue ownership and service health.", false, 'POLLER');
			$offset += count($page);
			continue;
		}
		foreach ($results as $ds => $outcome) {
			if (is_int($outcome)) gnmi_queue_first_heartbeat($page[$ds], $outcome);
			if ($status === 'success' && !in_array($outcome, ['written','idle','waiting'], true)) {
				$status = 'partial';
			}
		}
		gnmi_bridge_cursor_write($storage, [$id, array_key_last($results)]);
		$offset += count($results);
	}
	return $status;
}

/** A bounded page per source, oldest first. Resume across devices at the durable cursor. */
function gnmi_collect_queue(float $target) {
	if (empty($GLOBALS['gnmi_poller_lock_held']) || !gnmi_queue_active() || !gnmi_get_python_binary()
		|| !in_array(gnmi_get_poller_interval(), [10,30,60,300], true)) return false;
	$storage = gnmi_get_storage_dir();
	try {
		$cursor = gnmi_bridge_cursor_read($storage);
		$devices = db_fetch_assoc_prepared('SELECT d.id, d.host_id FROM plugin_gnmi_devices d
			JOIN host h ON h.id=d.host_id AND h.poller_id=1 WHERE d.enabled=1
			ORDER BY d.id < ?, d.id', [$cursor[0]]);
		if (!is_array($devices)) return false;
		$success = true;
		foreach ($devices as $device) {
			$id = (int)$device['id'];
			if (gnmi_bridge_now() >= $target-.3) return false;
			if (!is_file("$storage/device_$id.sqlite3")) continue;
			$bindings = gnmi_queue_bindings($id);
			$status = $bindings ? 'success' : 'error';
			$expected = (int)db_fetch_cell_prepared('SELECT COUNT(*) FROM plugin_gnmi_metrics m
				JOIN plugin_gnmi_subscriptions s ON s.id=m.subscription_id
				WHERE s.device_id=? AND s.enabled=1 AND m.enabled=1', [$id]);
			if ($expected > count($bindings)) $status = 'partial';
			$remaining = array_filter($bindings, fn($b)=>$id !== $cursor[0] || $b['id'] > $cursor[1]);
			$status = gnmi_queue_drain_device($device, $remaining, $storage, $target, $status);
			if ($status === 'deferred') {
				db_execute_prepared("UPDATE plugin_gnmi_devices SET last_poll_status='partial' WHERE id=?", [$id]);
				return false;
			}
			if ($status === 'error') $success = false;
			if ($remaining || !$bindings) {
				db_execute_prepared('UPDATE plugin_gnmi_devices SET last_poll_status=?,last_poll_time=IF(?=1,NOW(),last_poll_time) WHERE id=?', [$status,(int)($status==='success'),$id]);
			}
		}
		gnmi_bridge_cursor_write($storage, [0,0]);
		return $success;
	} catch (Throwable $e) {
		cacti_log('gNMI delivery deferred. Check protected storage and source bindings.', false, 'POLLER');
		return false;
	}
}
