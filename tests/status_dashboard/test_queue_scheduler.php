<?php
/** Exercise the real PHP dispatcher with a worker returning bounded prefixes. */
require_once __DIR__.'/../../include/queue_delivery.php';
function verify_cursor($ok, $message) {
	if (!$ok) throw new RuntimeException($message);
}
function gnmi_queue_local_device($id) { return $id === 7; }
function gnmi_queue_identity() { return str_repeat('a',32); }
function gnmi_get_storage_dir() { return '/fixture'; }
function gnmi_get_poller_interval() { return 300; }
function gnmi_get_python_binary() { return 'python3'; }
function gnmi_bridge_now() { return $GLOBALS['clock']; }
function gnmi_bridge_cursor_write($storage, $cursor) { $GLOBALS['cursors'][] = $cursor; }
function cacti_log($message) { $GLOBALS['alerts']++; }
function gnmi_run_bridge($command, $payload, $target, $limit) {
	global $clock, $scenario, $attempts;
	verify_cursor(strlen($payload) <= $limit && $limit <= 1048576, 'Worker request exceeded the pipe limit');
	$request = json_decode($payload, true, 512, JSON_THROW_ON_ERROR);
	$attempts[] = $request['sources'][0]['id'];
	$clock += 4.5;
	if ($scenario === 'error' && count($attempts)===1) return ['category'=>'timeout','stdout'=>''];
	$results = [];
	foreach (array_slice($request['sources'],0,8) as $source) {
		$results[] = [$source['id'], $source['generation'], 'written'];
	}
	if ($scenario === 'foreign') $results[0][1] = 'wrong';
	return ['category'=>null,'stdout'=>json_encode(['results'=>$results]+$request)];
}
$config = ['rra_path'=>'/fixture'];
$device = ['id'=>7, 'host_id'=>2];
$bindings = [];
for ($i=1; $i<=104; $i++) {
	$bindings[$i] = ['id'=>$i,'generation'=>str_pad((string)$i,64,'0',STR_PAD_LEFT),
		'instance'=>str_repeat('x',250),'path'=>str_repeat('y',400)];
}
$clock = $alerts = 0;
$cursors = $attempts = [];
$scenario = 'deadline';
verify_cursor(gnmi_queue_drain_device($device,$bindings,'/fixture',9,'success')==='deferred', 'Yield at hook deadline');
verify_cursor($attempts===[1,9] && $cursors===[[7,8],[7,16]], 'Short page resumes at its suffix');
$remaining = array_slice($bindings,16,null,true);
verify_cursor(gnmi_queue_drain_device($device,$remaining,'/fixture',90,'success')==='success', 'Resume next cycle');
verify_cursor($attempts===range(1,104,8) && end($cursors)===[7,104], 'All sources got their turn');
$attempts = $cursors = [];
$scenario = 'error';
verify_cursor(gnmi_queue_drain_device($device,$bindings,'/fixture',90,'success')==='error', 'Keep individual failure visible');
verify_cursor($alerts===1 && $attempts===[1,97], 'Failed page never starves later pages');
$scenario = 'foreign';
verify_cursor(!gnmi_queue_batch($device,$bindings,90), 'Reject generation mismatch');
echo "PASS: partial queue pages, scheduler deadlines, fault isolation and reply validation\n";
