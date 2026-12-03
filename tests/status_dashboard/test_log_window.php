<?php
/**
 * Cacti-free tests for the bounded daemon log reader.
 *
 * Run: php tests/status_dashboard/test_log_window.php
 */

require __DIR__ . '/../../include/log_retention.php';

function check($ok, $why) {
	if (!$ok) {
		fwrite(STDERR, "FAIL: $why\n");
		exit(1);
	}
}

$root = sys_get_temp_dir() . '/gnmi-log-window-' . getmypid();
$logs = $root . '/logs';
mkdir($logs, 0750, true);

$old = '';
for ($i = 0; $i < 12; $i++) {
	$old .= "ERROR old $i\n";
}
file_put_contents($logs . '/device_4.log.2', $old);
file_put_contents($logs . '/device_4.log', "INFO fine\nERROR new\n");

$result = gnmi_read_log_window($logs, 4, 262144, 10);
check(count($result['errors']) === 10, 'newest ten errors are returned');
check(strpos($result['errors'][0], 'ERROR new') !== false, 'active file is searched before archives');
check($result['bytes_scanned'] <= 262144, 'scan stays inside the byte budget');
check($result['window_limited'] === true, 'older matching lines set the window limit');

$huge = $logs . '/device_5.log';
file_put_contents($huge, str_repeat('ERROR ' . str_repeat('x', 3000) . "\n", 20));
$capped = gnmi_read_log_window($logs, 5, 262144, 10);
check(count($capped['errors']) === 10, 'ten errors from one large file');
foreach ($capped['errors'] as $line) {
	check(strlen($line) <= 2048, 'displayed diagnostic is capped at 2048 bytes');
	check(strpos($line, "\0") === false, 'NUL bytes are not returned');
}

$binary = $logs . '/device_6.log';
file_put_contents($binary, "ERROR bad\x00\xff\n");
$safe = gnmi_read_log_window($logs, 6, 262144, 10);
check(count($safe['errors']) === 1, 'binary line is still an error');
check(strpos($safe['errors'][0], "\0") === false, 'control bytes are stripped');
check(strpos($safe['errors'][0], "\xff") === false, 'invalid bytes are not copied through');

$outside = $root . '/outside.log';
file_put_contents($outside, "ERROR secret\n");
symlink($outside, $logs . '/device_8.log');
$linked = gnmi_read_log_window($logs, 8, 262144, 10);
check($linked['errors'] === array(), 'symlink segments are not followed');
check(file_get_contents($outside) === "ERROR secret\n", 'symlink target is unchanged');

$before = scandir($logs);
$empty = gnmi_read_log_window($logs, 9, 262144, 10);
check($empty['errors'] === array(), 'empty window has no errors');
check($empty['window_limited'] === false, 'empty window is not a false truncation');
check(scandir($logs) === $before, 'the reader does not create or rename files');
check(gnmi_read_log_window($logs, 0, 262144, 10)['errors'] === array(), 'non-positive device ids are ignored');

echo "PASS: bounded log window\n";
