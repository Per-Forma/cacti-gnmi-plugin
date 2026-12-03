<?php
/**
 * Cacti-free tests for daemon log segment cleanup.
 *
 * Run: php tests/status_dashboard/test_log_segments.php
 */

require __DIR__ . '/../../include/log_retention.php';

function check($ok, $why) {
	if (!$ok) {
		fwrite(STDERR, "FAIL: $why\n");
		exit(1);
	}
}

$root = sys_get_temp_dir() . '/gnmi-log-segments-' . getmypid();
$logs = $root . '/logs';
$storage = $root . '/storage';
mkdir($logs, 0750, true);
mkdir($storage, 0750, true);

foreach (array('device_9.log', 'device_9.log.1', 'device_9.log.2', 'device_9.log.3', 'device_9.log.4', 'device_9.log.5') as $name) {
	file_put_contents($logs . '/' . $name, $name);
}
file_put_contents($logs . '/notes.log', 'leave me');
$outside = $root . '/outside.log';
file_put_contents($outside, 'secret');
symlink($outside, $logs . '/device_11.log');

check(gnmi_remove_log_segments($logs, 9, false) === false, 'a busy lock removes nothing');
check(is_file($logs . '/device_9.log.5'), 'busy cleanup leaves archives in place');
check(gnmi_remove_log_segments($logs, 9, true) === true, 'exclusive cleanup removes the set');
foreach (array('', '.1', '.2', '.3', '.4', '.5') as $suffix) {
	check(!file_exists($logs . '/device_9.log' . $suffix), "segment device_9.log$suffix is gone");
}
check(is_file($logs . '/notes.log'), 'unrelated logs stay');
check(is_link($logs . '/device_11.log'), 'symlink segment is not unlinked');
check(file_get_contents($outside) === 'secret', 'symlink target is untouched');

check(gnmi_orphan_should_remove_logs('disabled', true) === false, 'disabled devices keep their logs');
check(gnmi_orphan_should_remove_logs('duplicate', true) === false, 'a duplicate does not take the owner log');
check(gnmi_orphan_should_remove_logs('not_in_db', false) === false, 'a failed lookup deletes nothing');
check(gnmi_orphan_should_remove_logs('not_in_db', true) === true, 'a confirmed missing device can be removed');

file_put_contents($logs . '/device_12.log', 'remnant');
file_put_contents($logs . '/device_13.log', 'kept');
check(gnmi_cleanup_unreferenced_log_segments($logs, null) === false, 'failed database lookup does not sweep');
check(is_file($logs . '/device_12.log'), 'remnant survives a failed lookup');
check(gnmi_cleanup_unreferenced_log_segments($logs, array(13), array()) === true, 'known devices are retained');
check(!is_file($logs . '/device_12.log'), 'unknown regular remnant is removed');
check(is_file($logs . '/device_13.log'), 'known device log is retained');
check(is_file($logs . '/notes.log'), 'sweep ignores unrelated names');

$marker = $storage . '/.device_4.starting';
$child = proc_open('sleep 30', array(), $pipes);
$child_status = proc_get_status($child);
file_put_contents($marker, json_encode(array('pid' => $child_status['pid'], 'deadline_epoch' => time() + 30)));
check(gnmi_daemon_start_is_pending($storage, 4, time()) === true, 'a live child inside the deadline is pending');
check(gnmi_daemon_start_is_pending($storage, 4, time() + 60) === false, 'an expired deadline is not pending');
proc_terminate($child);

echo "PASS: log segment cleanup\n";
