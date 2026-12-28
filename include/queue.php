<?php
/** Local installation and collector authority. Do not infer ownership from filenames. */
function gnmi_queue_local_owner() {
	global $config;
	return (int)($config['poller_id'] ?? 0) === 1;
}

function gnmi_queue_identity() {
	$id = (string)db_fetch_cell("SELECT value FROM settings WHERE name='gnmi_queue_installation'");
	return preg_match('/^[a-f0-9]{32}$/D', $id) ? $id : '';
}

function gnmi_queue_schema_ready() {
	return (int)db_fetch_cell("SELECT COUNT(*) FROM information_schema.columns
		WHERE table_schema=DATABASE() AND (
			(table_name='plugin_gnmi_devices' AND column_name IN ('queue_bytes','timestamp_mode','graph_step'))
			OR (table_name='plugin_gnmi_metrics' AND column_name IN ('approved_generation','approved_interval','approved_at','approved_by','approved_step','heartbeat_explicit'))
			OR (table_name='plugin_gnmi_subscriptions' AND column_name='graph_profile_id')
			OR (table_name='plugin_gnmi_events' AND column_name='device_id'))") === 11;
}

function gnmi_queue_active() {
	return gnmi_queue_local_owner() && gnmi_queue_identity() !== '' && gnmi_queue_schema_ready()
		&& (int)db_fetch_cell("SELECT status FROM plugin_config WHERE directory='gnmi'") === 1;
}

function gnmi_queue_local_device(int $device_id) {
	return gnmi_queue_active() && (int)db_fetch_cell_prepared(
		'SELECT h.poller_id FROM plugin_gnmi_devices d JOIN host h ON h.id=d.host_id WHERE d.id=?',
		[$device_id]) === 1;
}

function gnmi_queue_conflicts($during_install = false) {
	$checks = [
		'plugin tables' => "information_schema.tables WHERE table_schema=DATABASE() AND LEFT(table_name,12)='plugin_gnmi_'",
		'plugin hooks' => "plugin_hooks WHERE name='gnmi'",
		'plugin realms' => "plugin_realms WHERE plugin='gnmi'",
		'plugin settings' => "settings WHERE LEFT(name,5)='gnmi_'",
		'data input' => "data_input WHERE name='gNMI - Passthrough'",
		'data template' => "data_template WHERE name='gNMI - Passthrough'",
		'data source profiles' => "data_source_profiles WHERE name LIKE 'gNMI - %'",
	];
	if (!$during_install) {
		$checks['plugin registration'] = "plugin_config WHERE directory='gnmi'";
	}
	$issues = gnmi_queue_local_owner() ? [] : ['remote poller'];
	foreach ($checks as $name => $from) {
		if ((string)db_fetch_cell("SELECT COUNT(*) FROM $from") !== '0') {
			$issues[] = $name;
		}
	}
	$storage = gnmi_get_storage_dir();
	if (is_link($storage) || (is_dir($storage) && !is_readable($storage))) {
		$issues[] = 'unsafe runtime directory';
	}
	foreach (glob($storage . '/device_*') ?: [] as $entry) {
		if (preg_match('/\.(?:pid|sqlite3.*|json|lock)$/D', $entry)) {
			$issues[] = 'collector or runtime state';
			break;
		}
	}
	return $issues;
}

function gnmi_queue_remove_empty() {
	global $config;
	$python = gnmi_get_python_binary();
	if (!$python || !function_exists('proc_open')) {
		return false;
	}
	$result = gnmi_run_bridge([$python, $config['base_path'].'/plugins/gnmi/scripts/gnmi_queue.py',
		'--remove-empty', gnmi_get_storage_dir(), '--installation-id', gnmi_queue_identity()],
		'', gnmi_bridge_now() + 5);
	return $result['category'] === null && trim($result['stdout']) === 'empty';
}

function gnmi_queue_generation($installation_id, $device_id, $subscription_id, $metric_id, $local_data_id, $field) {
	return hash('sha256', json_encode([$installation_id, 1, (int)$device_id, (int)$subscription_id,
		(int)$metric_id, (int)$local_data_id, $field], JSON_THROW_ON_ERROR));
}

function gnmi_queue_approved_interval($generation, $step) {
	static $approvals;
	if (!isset($approvals)) {
		$approvals = [];
		foreach (db_fetch_assoc("SELECT approved_generation,approved_step,approved_interval FROM plugin_gnmi_metrics WHERE approved_interval>0") ?: [] as $row) {
			$approvals[$row['approved_generation'] . '/' . $row['approved_step']] = (int)$row['approved_interval'];
		}
	}
	return $approvals[$generation . '/' . $step] ?? 0;
}

function gnmi_queue_allocation($streams, $hours, $sample) {
	// Include a ten-minute scheduling reserve and space for WAL and control records.
	return 8388608 + (int)ceil(($hours * 3600 + 600) / max(1, $sample)) * $streams * 320;
}

/** Reserve before startup, serializing independent requests on the local Cacti DB. */
function gnmi_queue_reserve($device, $streams, $hours) {
	$sample = (int)$device['collection_interval'];
	if (!in_array($sample, [5,10], true) || $hours < 1 || $hours > 72) {
		return false;
	}
	$bytes = gnmi_queue_allocation($streams, $hours, $sample);
	$budget = gnmi_graph_setting('gnmi_queue_budget_mib', 16384) * 1048576;
	if ((int)db_fetch_cell("SELECT GET_LOCK('gnmi_queue_budget',1)") !== 1) {
		return false;
	}
	try {
		// A reduced target must not reclaim another collector's reserved space.
		$current = db_fetch_cell_prepared('SELECT queue_bytes FROM plugin_gnmi_devices WHERE id=?', [$device['id']]);
		$used = db_fetch_cell('SELECT COALESCE(SUM(queue_bytes),0) FROM plugin_gnmi_devices');
		$bytes = max((int)$current, $bytes);
		if (!is_numeric($used) || !is_numeric($current) || $used - $current + $bytes > $budget
			|| ($bytes > $current && @disk_free_space(gnmi_get_storage_dir()) < $bytes - $current + 16777216)) {
			cacti_log('gNMI queue reservation failed for device ' . (int)$device['id'], false, 'PLUGIN');
			return false;
		}
		if ($bytes !== (int)$current && !db_execute_prepared(
			'UPDATE plugin_gnmi_devices SET queue_bytes=? WHERE id=?', [$bytes, $device['id']])) {
			return false;
		}
		return $bytes;
	} finally {
		db_fetch_cell("SELECT RELEASE_LOCK('gnmi_queue_budget')");
	}
}

function gnmi_queue_device_empty($id) {
	if (!gnmi_queue_local_device($id) || !gnmi_get_python_binary()) return false;
	$reply = gnmi_run_bridge([gnmi_get_python_binary(), __DIR__.'/../scripts/gnmi_queue.py',
		'--check-empty', gnmi_get_storage_dir(), '--installation-id', gnmi_queue_identity(), '--device-id', (string)$id],
		'', gnmi_bridge_now()+5);
	return $reply['category'] === null && trim($reply['stdout']) === 'empty';
}
