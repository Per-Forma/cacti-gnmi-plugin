<?php
/** CLI benchmark adapter. Real PHP pipes and worker processes, synthetic Cacti metadata. */
if (PHP_SAPI !== 'cli' || getenv('GNMI_BENCHMARK') !== 'disposable') exit(1);
require_once __DIR__.'/../../include/poller_bridge.php';
require_once __DIR__.'/../../include/queue_delivery.php';

function gnmi_get_python_binary() { return $GLOBALS['argv'][1]; }
function gnmi_get_storage_dir() { return $GLOBALS['root']; }
function gnmi_queue_identity() { return str_repeat('a', 32); }
function gnmi_queue_local_device($id) { return $id > 0; }
function gnmi_get_poller_interval() { return 300; }
function cacti_log($message) { throw new RuntimeException($message); }

$requests = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
$root = $requests[0]['storage'];
$config['rra_path'] = $root;
$GLOBALS['gnmi_poller_lock_held'] = true;
foreach ($requests as $request) {
	$device = ['id'=>$request['device_id'], 'host_id'=>$request['host_id']];
	$page = array_column($request['sources'], null, 'id');
	// Time a complete pass. The driver intentionally keeps going past a
	// single hook's limit to quantify any overrun. Each worker stays bounded.
	if (gnmi_queue_drain_device($device, $page, $root, gnmi_bridge_now()+60, 'success') !== 'success') {
		throw new RuntimeException('Incomplete page');
	}
}
echo "complete\n";
