<?php
/**
 * Bounded daemon-log reads and segment names.
 *
 * This file has no Cacti dependency so the retention rules can be tested
 * without bootstrapping the poller. It never creates, renames, or follows
 * a log segment.
 */

/**
 * Active log plus the five archives, newest archive first in the returned list.
 *
 * @param string $logs_dir Directory that holds device logs.
 * @param mixed $device_id Plugin device id. Non-positive values yield no paths.
 * @return array
 */
function gnmi_log_segment_paths($logs_dir, $device_id) {
	if (!is_numeric($device_id) || (int) $device_id <= 0) {
		return array();
	}

	$device_id = (int) $device_id;
	$base = rtrim((string) $logs_dir, '/') . '/device_' . $device_id . '.log';
	$paths = array($base);
	for ($index = 1; $index <= 5; $index++) {
		$paths[] = $base . '.' . $index;
	}
	return $paths;
}

/**
 * Drop bytes that must not be rendered as HTML or treated as a binary payload.
 *
 * @param string $line Raw log line.
 * @param int $cap Maximum returned length.
 * @return string
 */
function gnmi_sanitize_log_line($line, $cap = 2048) {
	$line = str_replace("\0", '', (string) $line);
	$clean = @iconv('UTF-8', 'UTF-8//IGNORE', $line);
	if ($clean === false) {
		$clean = '';
	}
	$clean = preg_replace('/[^\x09\x0A\x0D\x20-\x7E]/', '?', $clean);
	if (!is_string($clean)) {
		$clean = '';
	}
	if (strlen($clean) > $cap) {
		$clean = substr($clean, 0, $cap);
	}
	return $clean;
}

/**
 * Read the tail of one regular file. Symlinks and vanished files contribute nothing.
 *
 * @param string $path Candidate segment.
 * @param int $max_bytes Maximum bytes to read from the end.
 * @return string|null
 */
function gnmi_read_regular_tail($path, $max_bytes) {
	if ($max_bytes <= 0 || is_link($path) || !is_file($path)) {
		return null;
	}

	$handle = @fopen($path, 'rb');
	if ($handle === false) {
		return null;
	}

	$size = @filesize($path);
	if ($size === false) {
		fclose($handle);
		return null;
	}

	$take = (int) min($size, $max_bytes);
	if ($take > 0 && @fseek($handle, $size - $take) !== 0) {
		fclose($handle);
		return null;
	}
	$data = $take > 0 ? @fread($handle, $take) : '';
	fclose($handle);
	if ($data === false) {
		return null;
	}
	return $data;
}

/**
 * Newest error lines across the device's segment set, bounded by bytes and count.
 *
 * @param string $logs_dir Log directory.
 * @param mixed $device_id Device id.
 * @param int $max_bytes Total bytes to inspect.
 * @param int $max_errors Error lines to return.
 * @return array
 */
function gnmi_read_log_window($logs_dir, $device_id, $max_bytes = 262144, $max_errors = 10) {
	$result = array(
		'errors' => array(),
		'bytes_scanned' => 0,
		'lines_scanned' => 0,
		'window_limited' => false,
	);

	$remaining = (int) $max_bytes;
	foreach (gnmi_log_segment_paths($logs_dir, $device_id) as $path) {
		if ($remaining <= 0) {
			$result['window_limited'] = true;
			break;
		}
		$chunk = gnmi_read_regular_tail($path, $remaining);
		if ($chunk === null || $chunk === '') {
			continue;
		}
		$result['bytes_scanned'] += strlen($chunk);
		$remaining -= strlen($chunk);
		$lines = preg_split("/\r\n|\n|\r/", $chunk);
		if (!is_array($lines)) {
			continue;
		}
		for ($index = count($lines) - 1; $index >= 0; $index--) {
			$line = $lines[$index];
			if ($line === '') {
				continue;
			}
			$result['lines_scanned']++;
			if (stripos($line, 'ERROR') === false) {
				continue;
			}
			$result['errors'][] = gnmi_sanitize_log_line($line, 2048);
			if (count($result['errors']) >= $max_errors) {
				$result['window_limited'] = true;
				return $result;
			}
		}
	}

	return $result;
}

/**
 * Remove the six exact segment names. A busy lock and a symlink are left alone.
 *
 * @param string $logs_dir Log directory.
 * @param mixed $device_id Device id.
 * @param bool $lock_acquired False when another collector still owns the lock.
 * @return bool
 */
function gnmi_remove_log_segments($logs_dir, $device_id, $lock_acquired) {
	if (!$lock_acquired) {
		return false;
	}

	$ok = true;
	foreach (gnmi_log_segment_paths($logs_dir, $device_id) as $path) {
		if (is_link($path) || !file_exists($path) || !is_file($path)) {
			continue;
		}
		if (!@unlink($path)) {
			$ok = false;
		}
	}
	return $ok;
}

/**
 * Decide whether orphan maintenance may delete this device's logs.
 *
 * Disabled devices and duplicate processes keep the owner's diagnostics.
 * A failed database lookup must not look like a deleted device.
 *
 * @param string $reason Orphan reason.
 * @param bool $lookup_ok False when the device query failed.
 * @return bool
 */
function gnmi_orphan_should_remove_logs($reason, $lookup_ok) {
	return $lookup_ok && $reason === 'not_in_db';
}

/**
 * Delete regular segment files whose device id is not in the known set.
 *
 * @param string $logs_dir Log directory.
 * @param array|null $known_ids Device ids that still exist. Null means the lookup failed.
 * @param array $busy_ids Device ids whose collector still owns the log.
 * @return bool
 */
function gnmi_cleanup_unreferenced_log_segments($logs_dir, $known_ids, $busy_ids = array()) {
	if (!is_array($known_ids)) {
		return false;
	}

	$known = array();
	foreach ($known_ids as $id) {
		$known[(int) $id] = true;
	}
	$busy = array();
	foreach ((array) $busy_ids as $id) {
		$busy[(int) $id] = true;
	}

	$entries = @scandir($logs_dir);
	if (!is_array($entries)) {
		return false;
	}

	foreach ($entries as $name) {
		if (!preg_match('/^device_([1-9][0-9]*)\.log(?:\.[1-5])?$/', $name, $match)) {
			continue;
		}
		$device_id = (int) $match[1];
		if (isset($known[$device_id]) || isset($busy[$device_id])) {
			continue;
		}
		$path = rtrim((string) $logs_dir, '/') . '/' . $name;
		if (is_link($path) || !is_file($path)) {
			continue;
		}
		@unlink($path);
	}
	return true;
}

/**
 * True when a collector was launched and has not reached its startup deadline.
 *
 * @param string $storage_dir Storage directory.
 * @param mixed $device_id Device id.
 * @param float|null $now Unix timestamp. Tests inject this.
 * @return bool
 */
function gnmi_daemon_start_is_pending($storage_dir, $device_id, $now = null) {
	if (!is_numeric($device_id) || (int) $device_id <= 0) {
		return false;
	}

	$path = rtrim((string) $storage_dir, '/') . '/.device_' . (int) $device_id . '.starting';
	if (is_link($path) || !is_file($path)) {
		return false;
	}

	$data = json_decode((string) @file_get_contents($path), true);
	if (!is_array($data)) {
		return false;
	}

	$pid = (int) ($data['pid'] ?? 0);
	$deadline = (float) ($data['deadline_epoch'] ?? 0);
	$now = $now === null ? time() : (float) $now;
	if ($pid <= 1 || $deadline <= $now) {
		return false;
	}
	if (!function_exists('posix_kill') || !@posix_kill($pid, 0)) {
		return false;
	}
	return true;
}
