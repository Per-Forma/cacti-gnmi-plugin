<?php
/** Run from the unpacked archive with the Cacti root as the sole argument. */
if (PHP_SAPI !== 'cli') {
	http_response_code(403);
	exit(1);
}
$root = $argv[1] ?? dirname(__DIR__, 3);
$destination = $root . '/plugins/gnmi';
if (!is_dir($root) || !is_file($root.'/include/cli_check.php') || !chdir($root)) {
	fwrite(STDERR, "Supply the Cacti root directory.\n");
	exit(1);
}
if (realpath($destination) !== realpath(dirname(__DIR__)) && file_exists($destination)
	&& (!is_dir($destination) || is_link($destination) || count(scandir($destination)) > 2)) {
	fwrite(STDERR, "Refusing a populated plugin destination.\n");
	exit(1);
}
$argv = [__FILE__];
$argc = 1;
require './include/cli_check.php';
require_once __DIR__.'/../include/functions.php';
$issues = gnmi_queue_conflicts();
if ($issues) {
	fwrite(STDERR, 'Fresh installation blocked by '.implode(', ', $issues).".\n");
	exit(1);
}
echo "Fresh database and runtime checks passed. Each future RRD path will be checked during provisioning.\n";
