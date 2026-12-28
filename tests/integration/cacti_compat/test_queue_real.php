<?php
/** Run only inside the clean packaged test installation. No device network access. */
if (PHP_SAPI !== 'cli' || getenv('GNMI_QUEUE_FIXTURE') !== 'disposable') exit(1);
chdir(__DIR__.'/../../../../..');
require './include/cli_check.php';
require_once './plugins/gnmi/setup.php';
require_once './plugins/gnmi/include/functions.php';
require_once './plugins/gnmi/include/subscription_functions.php';
function check_queue($condition, $message) {
	if (!$condition) throw new RuntimeException($message);
}
check_queue(gnmi_queue_active() && (string)db_fetch_cell('SELECT COUNT(*) FROM plugin_gnmi_devices') === '0', 'Requires fresh installation');
$interval = gnmi_get_poller_interval();
$devices = $hosts = [];
putenv('GNMI_RUNTIME_DIR=' . sys_get_temp_dir() . '/queue-test-' . bin2hex(random_bytes(8)));
check_queue(gnmi_ensure_runtime_directories(), 'Fixture storage');
$storage = gnmi_get_storage_dir();
try {
	foreach ([0,30] as $override) {
		$host = db_fetch_row('SELECT * FROM host ORDER BY id LIMIT 1');
		$host['id'] = 0;
		$host['hostname'] = '192.0.2.'.($override+1);
		$host['description'] = 'Local queue fixture '.$override;
		$host['disabled'] = 'on';
		$host_id = sql_save($host, 'host');
		check_queue($host_id>0, 'Synthetic host');
		$hosts[] = $host_id;
		db_execute_prepared("INSERT INTO plugin_gnmi_devices(host_id,enabled,hostname,port,username,password,use_tls,graph_step)
			VALUES(?,1,?,9,'fixture','fixture',0,?)", [$host_id,$host['hostname'],$override]);
		$id = (int)db_fetch_insert_id();
		$devices[] = $id;
		$sub = gnmi_create_subscription($id, '/interface[name=ettp-4]', 'ettp-4',
			['auto_create_datasources'=>0, 'auto_create_graphs'=>0]);
		$metric = gnmi_add_metric_to_subscription($sub, 'in-octets', 'COUNTER');
		$ds = gnmi_create_data_source_for_metric($metric);
		check_queue($ds>0, 'Provision a local data source');
		$source = gnmi_queue_bindings($id)[$ds] ?? [];
		check_queue(($source['step'] ?? null)===($override ?: 10) && $source['hours']===24, 'Pinned profile and exclusive binding');
		$daemon = gnmi_build_daemon_config($id);
		check_queue($daemon && $daemon['sample_interval']===10 && $daemon['queue_hours']===6, 'Default timing');
		$input = json_encode([$daemon,$storage],JSON_THROW_ON_ERROR);
		$script = <<<'PY'
import sys,json,time
sys.path.insert(0, 'plugins/gnmi/scripts')
from gnmi_queue import DeviceQueue, NS
from gnmi_daemon import GNMIDaemon
config,storage=json.load(sys.stdin)
d=GNMIDaemon(config['device_id'],config,storage)
sub=config['subscriptions'][0]
d._instance_lookup={'ettp-4':'ettp-4'}
d._subscription_by_instance={'ettp-4':sub}
epoch=int(time.time()//60)*60-720
for start,stop in ((0,31),(31,61)):
    d.queue=DeviceQueue(storage,config)
    for i in range(start,stop):
        assert d.queue_notification('/interface[name=ettp-4]',[dict(path='in-octets',val=1000+2000*(i//2))],(epoch+10*i)*NS)
    d.queue.close()
print(epoch)
PY;
		$child = gnmi_run_bridge([gnmi_get_python_binary(),'-c',$script],$input,gnmi_bridge_now()+5);
		check_queue($child['category']===null, 'Commit notifications across restart');
		$epoch = (int)$child['stdout'];
		// Wait for the receipt-time reorder window without changing timestamps.
		$fixtures[] = [$id,$source,$epoch];
	}
	$config['poller_id'] = 2;
	check_queue(!gnmi_collect_telemetry(), 'Remote poller blocked');
	$config['poller_id'] = 1;
	sleep(11);
	check_queue(gnmi_collect_telemetry(), 'Poller delivery');
	foreach ($fixtures as [$id,$source,$epoch]) {
		$path = escapeshellarg($source['path']);
		check_queue(trim(shell_exec("rrdtool last $path"))===(string)($epoch+600), 'All readings replayed');
		$info = shell_exec("rrdtool info $path");
		check_queue(strpos($info, 'rra[0].rows = '.intdiv(86400,$source['step']))!==false, 'Archive size');
		check_queue((int)db_fetch_cell_prepared('SELECT COUNT(*) FROM poller_item WHERE local_data_id=?',[$source['id']])===0,'Exclusive writer');
	}
	// Change defaults with provisioned sources. A new partner must reuse
	// the pinned profile, while a new subscription uses the current default.
	gnmi_set_setting_value('gnmi_graph_step', 15);
	gnmi_set_setting_value('gnmi_graph_hours', 6);
	foreach ($fixtures as [$id,$source,$epoch]) {
		$partner = gnmi_add_metric_to_subscription($source['subscription_id'],'out-octets','COUNTER');
		$ds = gnmi_create_data_source_for_metric($partner);
		$bindings = gnmi_queue_bindings($id);
		check_queue($bindings[$ds]['step']===$source['step'] && $bindings[$ds]['hours']===24, 'Pinned partner');
		check_queue($bindings[$source['id']]['generation']===$source['generation'], 'Stable generation');
		$sub = gnmi_create_subscription($id, '/interface[name=ettp-40]', 'ettp-40',
			['auto_create_datasources'=>1, 'auto_create_graphs'=>0]);
		$metric = gnmi_add_metric_to_subscription($sub, 'in-octets', 'COUNTER');
		gnmi_auto_create_missing_data_sources();
		$expected = $source['step']===10 ? 15 : 30;
		$ds = (int)db_fetch_cell_prepared('SELECT local_data_id FROM plugin_gnmi_metrics WHERE id=?',[$metric]);
		$b = gnmi_queue_bindings($id)[$ds] ?? [];
		check_queue(($b['step'] ?? 0)===$expected && $b['hours']===6, 'New subscription uses effective settings');
	}
	check_queue(gnmi_get_poller_interval(true)===$interval && gnmi_queue_remove_empty(), 'Full confirmation and unchanged global poller');
	echo json_encode(['cacti'=>CACTI_VERSION, 'poller'=>$interval,'steps'=>[10,30],'confirmed'=>122,'result'=>'passed'])."\n";
} finally {
	db_execute("DELETE FROM settings WHERE name IN ('gnmi_graph_step','gnmi_graph_hours')");
	check_queue(gnmi_uninstall_remove_cacti_objects(gnmi_uninstall_collect_resources()), 'Remove synthetic metadata');
	foreach ($devices as $id) db_execute_prepared('DELETE FROM plugin_gnmi_devices WHERE id=?',[$id]);
	foreach ($hosts as $id) db_execute_prepared('DELETE FROM host WHERE id=?',[$id]);
}
