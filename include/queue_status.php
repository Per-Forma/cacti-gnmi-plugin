<?php
/** Called after the dashboard's host filter. A stale snapshot never authorizes approval. */
function gnmi_queue_snapshot($device_id) {
	$path = gnmi_get_storage_dir().'/device_'.(int)$device_id.'.json';
	if (!is_file($path) || is_link($path)) return [];
	$raw = @file_get_contents($path, false, null, 0, 4194305);
	if (!$raw || strlen($raw) > 4194304) return [];
	$data = json_decode($raw, true);
	if ((int)($data['device_id'] ?? 0)!==(int)$device_id || !is_array($data['queue']['sources'] ?? null)) return [];
	return $data['queue'] + ['connection'=>$data['daemon_status'] ?? 'unknown',
		'sample_interval'=>$data['sample_interval'] ?? 0,'age'=>max(0,time()-(int)filemtime($path))];
}

function gnmi_queue_review_groups($snapshot, $bindings) {
	$groups = [];
	if (($snapshot['age'] ?? 999)>15 || ($snapshot['connection'] ?? '')!=='connected') return [];
	foreach ($snapshot['sources'] as $s) {
		$b = $bindings[$s['local_data_id']] ?? [];
		$rate = (int)$s['observed_interval'];
		if (!$b || $s['qualification']!=='acknowledge' || $s['generation']!==$b['generation']
			|| $s['step']!==$b['step'] || !in_array($rate,[15,30,60],true) || $rate<=$b['step']
			|| empty($s['active']) || !empty($s['stale'])) continue;
		$groups[$rate.'/'.$b['step']][] = [$b['generation'],$b['metric_id'],$b['step'],$rate,
			$b['instance'],$b['field'],$b['timestamp_mode'],$b['subscription_path']];
	}
	$result = [];
	foreach ($groups as $group) {
		$result[hash('sha256', json_encode($group, JSON_THROW_ON_ERROR))] = $group;
	}
	return $result;
}

function gnmi_queue_approve($device_id, $token) {
	if (!is_string($token) || !gnmi_current_user_is_installation_admin() || !gnmi_queue_local_device($device_id)) return false;
	$ok = false;
	gnmi_with_poller_exclusive_lock(function () use ($device_id, $token, &$ok) {
		if (!db_execute('START TRANSACTION')) return;
		try {
			$device = db_fetch_row_prepared("SELECT d.* FROM plugin_gnmi_devices d JOIN host h ON h.id=d.host_id
				WHERE d.id=? AND d.enabled=1 AND h.poller_id=1 FOR UPDATE", [$device_id]);
			if (!$device || !gnmi_current_user_can_restart_device($device,false)) return;
			db_fetch_assoc_prepared("SELECT m.id FROM plugin_gnmi_metrics m JOIN plugin_gnmi_subscriptions s
				ON s.id=m.subscription_id WHERE s.device_id=? FOR UPDATE", [$device_id]);
			$groups = gnmi_queue_review_groups(gnmi_queue_snapshot($device_id), gnmi_queue_bindings($device_id));
			if (!isset($groups[$token])) return;
			foreach ($groups[$token] as [$generation,$metric,$step,$rate]) {
				if (!db_execute_prepared('UPDATE plugin_gnmi_metrics SET approved_generation=?, approved_interval=?,
					approved_step=?, approved_at=UTC_TIMESTAMP(), approved_by=? WHERE id=? AND enabled=1',
					[$generation,$rate,$step,(int)$_SESSION['sess_user_id'],$metric])) return;
			}
			$ok = db_execute('COMMIT');
		} finally {
			if (!$ok) db_execute('ROLLBACK');
		}
	});
	return $ok;
}

function gnmi_render_queue_status($device) {
	$id = (int)$device['device_id'];
	$q = gnmi_queue_snapshot($id);
	if (!$q) return '';
	$bindings = gnmi_queue_bindings($id);
	$html = '<h4>Persistent telemetry queue</h4>';
	$default = gnmi_graph_setting('gnmi_graph_step', 10);
	$override = (int)db_fetch_cell_prepared('SELECT graph_step FROM plugin_gnmi_devices WHERE id=?', [$id]);
	$html .= '<p>Cacti poller '.(int)gnmi_get_poller_interval().' s · plugin default '.$default.' s · device '.
		($override ? $override.' s override' : 'inherits default').'</p>';
	if (!$bindings) $html .= '<p>Delivery held. Check local ownership, profile and source bindings.</p>';
	if (!in_array(gnmi_get_poller_interval(), [10,30,60,300], true)) $html .= '<p>Unverified poller interval. Delivery held.</p>';
	$html .= '<p>Collector '.html_escape($q['connection']).' · health report '.(int)$q['age'].' s ago · requested '.
		(int)$q['sample_interval'].' s · clock '.html_escape($q['timestamp_mode'] ?? 'unknown').'</p>';
	if (!isset($q['limit_bytes'])) return $html.'<p>Queue unavailable. Check disk and permissions.</p>';
	$html .= '<p>Queue '.html_escape($q['status']).' · '.round($q['bytes']/1048576,1).' of '.round($q['limit_bytes']/1048576,1).
		' MiB · '.(int)$q['pending'].' pending · oldest '.($q['oldest_pending'] ? gmdate('c',$q['oldest_pending']) : 'none').
		' · target '.(int)$q['queue_hours'].' h · estimated coverage '.(isset($q['coverage_hours']) ? (float)$q['coverage_hours'] : 'unknown').' h · remaining '.
		(isset($q['remaining_seconds']) ? (int)$q['remaining_seconds'] : 'unknown').' s · '.(int)$q['unclean_restarts'].' unclean restarts</p>';
	if ($q['status']==='paused') $html .= '<p>Intake suspended. New readings may be missing. Free space or restore delivery to resume.</p>';
	$html .= '<table class="cactiTable"><tr><th>Instance / field</th><th>Observed / step / heartbeat</th><th>History</th>'.
		'<th>Qualification</th><th>Last sample / verified UTC</th><th>Received / rejected / committed</th>'.
		'<th>Pending / confirmed / quarantined</th><th>Last issue</th></tr>';
	foreach ($q['sources'] as $s) {
		$b = $bindings[$s['local_data_id']] ?? null;
		$history = $b ? $b['hours'].' h' : 'unverified';
		if ($b && $b['hours'] <= 2*$q['queue_hours']) $history .= ' · rotation risk';
		$issue = trim($s['last_error'].' '.$s['delivery_error'].(!empty($s['stale']) ? ' stale' : ''));
		if (!empty($s['uncertain_since'])) $issue .= ' gap since '.gmdate('c',$s['uncertain_since']).(!empty($s['resumed']) ? ' until '.gmdate('c',$s['resumed']) : '');
		$cells = [$s['instance'].' / '.$s['field'], ($s['observed_interval'] ?: '?').' / '.$s['step'].' / '.$s['heartbeat'].' s',
			$history,$s['qualification'],($s['last_epoch'] ? gmdate('c',$s['last_epoch']) : 'none').' / '.
			($s['confirmed_epoch'] ? gmdate('c',$s['confirmed_epoch']) : 'none'), $s['received'].' / '.$s['rejected'].' / '.$s['committed'],
			$s['pending'].' / '.$s['confirmed'].' / '.$s['quarantined'], $issue];
		$html .= '<tr><td>'.implode('</td><td>',array_map('html_escape',$cells)).'</td></tr>';
	}
	$html .= '</table>';
	if (gnmi_current_user_can_restart_device($device) && gnmi_current_user_is_installation_admin()) {
		foreach (gnmi_queue_review_groups($q, $bindings) as $token=>$group) {
			[,,$step,$rate] = $group[0];
			$labels = array_map(fn($r)=>html_escape($r[4].' / '.$r[5]),$group);
			$html .= "<p>These measurements arrive every $rate seconds on a $step-second graph. Peaks between readings may be invisible. ".
				implode(', ', $labels).'</p><form method="post" action=""><input type="hidden" name="action" value="approve_interval">'.
				'<input type="hidden" name="device_id" value="'.$id.'"><input type="hidden" name="review" value="'.$token.'">'.
				'<button type="submit">Acknowledge resolution for these measurements</button></form>';
		}
	}
	return $html;
}
