<?php
/** Standalone layout, sizing and slow-rate consent contract. */
require_once __DIR__.'/../../include/queue_profiles.php';
require_once __DIR__.'/../../include/queue.php';
require_once __DIR__.'/../../include/queue_status.php';
function verify_queue_control($ok, $message) {
	if (!$ok) throw new RuntimeException($message);
}
foreach ([10,15,30,60] as $step) {
	foreach ([6,12,24] as $hours) {
		$layout = gnmi_graph_layout($step, $hours);
		$widths = array_column($layout['archives'],'steps');
		verify_queue_control(count(array_unique($widths))===count($widths),'Unique consolidation resolutions');
		verify_queue_control($layout['archives'][0]['rows']===intdiv(3600*($step===60 ? 24 : $hours),$step),'History window');
		verify_queue_control(array_map(fn($n)=>$n*$step, $widths)===array_values(array_unique([$step,60,600,3600])),'Aligned widths');
	}
}
verify_queue_control(gnmi_default_layout()['step']===10 && gnmi_default_layout(30)['step']===30,'Override and inheritance');
verify_queue_control(!gnmi_graph_layout(5,24) && !gnmi_graph_layout(10,0),'Reject unsupported layout');
verify_queue_control(array_map('gnmi_sample_heartbeat',[5,10,15,30,60])===[8,15,23,45,90],'Sample based heartbeat');
verify_queue_control(gnmi_queue_allocation(384,6,5)*30 <= 16384*1048576,'Default scenario fits configured budget');
foreach (['gnmi_queue_hours'=>'0','gnmi_queue_budget_mib'=>'5','gnmi_graph_step'=>'20','gnmi_graph_hours'=>'3'] as $key=>$bad) {
	$values=['gnmi_graph_step'=>'10','gnmi_graph_hours'=>'24','gnmi_queue_hours'=>'6','gnmi_queue_budget_mib'=>'16384'];
	$values[$key]=$bad;
	verify_queue_control(gnmi_check_settings($values)!==null,'Reject invalid settings');
}
$binding = ['metric_id'=>4,'generation'=>'original','step'=>10,'timestamp_mode'=>'device','instance'=>'ethernet1',
	'field'=>'in_octets','subscription_path'=>'/interfaces'];
$sample = ['local_data_id'=>2,'generation'=>'original','step'=>10,'observed_interval'=>30,'qualification'=>'acknowledge',
	'active'=>1,'stale'=>false];
$report = ['sources'=>[$sample],'connection'=>'connected','age'=>0];
$groups=gnmi_queue_review_groups($report,[2=>$binding]);
verify_queue_control(count($groups)===1,'One device rate group');
$token=array_key_first($groups);
foreach (['generation'=>'foreign','step'=>15,'timestamp_mode'=>'receipt','instance'=>'replaced'] as $key=>$value) {
	$changed=$binding;
	$changed[$key]=$value;
	verify_queue_control(!isset(gnmi_queue_review_groups($report,[2=>$changed])[$token]),'Reject changed binding or timing');
}
$report['age']=20;
verify_queue_control(!gnmi_queue_review_groups($report,[2=>$binding]),'Reject stale report');
echo "PASS: queue profile layouts, sizing and scoped approval conditions\n";
$per_device = gnmi_queue_allocation(384,6,5);
$allocations = [['id'=>1,'queue_bytes'=>$per_device],['id'=>2,'queue_bytes'=>$per_device]];
$storage = sys_get_temp_dir().'/gnmi-no-files-'.bin2hex(random_bytes(12));
verify_queue_control(!gnmi_queue_space_available($storage,false,$allocations),'Fail closed on unavailable disk');
verify_queue_control(!gnmi_queue_space_available($storage,$per_device*2,$allocations),'Preserve recovery space');
verify_queue_control(!gnmi_queue_space_available($storage,$per_device+16777216,$allocations),'Do not double-book free disk');
verify_queue_control(gnmi_queue_space_available($storage,$per_device*2+16777216,$allocations),'Both devices fit with reserve');
