#!/usr/bin/env bash
# Destructive lifecycle acceptance, restricted to a labeled disposable Cacti stack.
set -Eeuo pipefail
if [[ $# != 4 ]]; then
  echo 'Usage: accept.sh ARCHIVE CHECKSUM CONTAINER CACTI_URL' >&2
  exit 2
fi
archive=$1
checksum=$2
container=$3
url=$4
script_dir=$(cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(cd -- "$script_dir/../../.." && pwd)
plugin=/var/www/html/cacti/plugins/gnmi
evidence=${PACKAGE_EVIDENCE_DIR:-"$repo_root/dist/package-acceptance"}
mkdir -p "$evidence"
exec > >(tee "$evidence/runner.txt") 2>&1
work=$(mktemp -d)
chmod 700 "$work"
stage=verify
finish() {
  result=$?
  python3 - "$evidence/result.json" "$result" "$stage" <<'PY'
import json, sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({'status': 'passed' if sys.argv[2] == '0' else 'failed',
    'exit_code': int(sys.argv[2]), 'stage': sys.argv[3]}, indent=2) + '\n')
PY
  rm -rf -- "$work"
  exit "$result"
}
trap finish EXIT
package=$(python3 "$script_dir/verify_archive.py" "$archive" "$checksum" "$work/extracted")
cp "$checksum" "$evidence/archive.sha256"
cp "$package/MANIFEST.md" "$evidence/MANIFEST.md"
stage=disposable_preflight
[[ $(docker inspect --format '{{index .Config.Labels "com.cacti.gnmi.test"}}' "$container") == compatibility ]] || {
  echo 'Refusing lifecycle acceptance on a container without the compatibility-test label' >&2
  exit 1
}
# Never replace a populated plugin tree. Use a fresh stack/state directory.
[[ -z $(docker exec "$container" find "$plugin" -mindepth 1 -maxdepth 1 -print -quit) ]] || {
  echo 'Package acceptance requires an empty plugin directory' >&2
  exit 1
}
stage=archive_guide
python3 "$script_dir/install_from_guide.py" "$package" "$container" --mode "${PACKAGE_INSTALL_MODE:-docker}" >"$evidence/install-guide.txt" 2>&1
# Test fixtures are separate from the archive and add no runtime implementation.
docker cp "$repo_root/tests" "$container:$plugin/tests"
docker cp "$script_dir/fixture.php" "$container:/tmp/package-fixture.php"
docker cp "$script_dir/access_fixture.php" "$container:/tmp/access-fixture.php"
# Keep fixture timing independent of the disposable cron scheduler.
docker exec -u root "$container" service cron stop >/dev/null
stage=legacy_preflight
docker exec -u www-data "$container" php "$plugin/scripts/gnmi_queue_preflight.php"
docker exec -u www-data "$container" php "$plugin/tests/integration/cacti_compat/test_legacy_schema_guard_real.php"
manage() {
  docker exec -u www-data "$container" php /var/www/html/cacti/cli/plugin_manage.php --plugin=gnmi "$@"
}
fixture() {
  docker exec -u www-data -e PACKAGE_FIXTURE_MODE="$1" -e CACTI_ADMIN_PASSWORD "$container" php /tmp/package-fixture.php
}
stage=install
manage --install --enable
fixture enable
fixture installed
stage=protected_installation
python3 "$script_dir/protected_installation.py" "$container" >"$evidence/ownership.json"
docker exec "$container" php -v >"$evidence/php-version.txt"
docker exec "$container" "$plugin/venv/bin/python3" --version >"$evidence/python-version.txt"
docker exec "$container" "$plugin/venv/bin/python3" -m pip list --format=json >"$evidence/python-packages.json"
docker exec -u www-data "$container" "$plugin/venv/bin/python3" -c 'import grpc, pygnmi, pymysql, rrdtool, yaml, sqlite3'
docker exec -u www-data "$container" "$plugin/venv/bin/python3" -m pip check
stage=php_harnesses
docker exec -u www-data "$container" sh -c '
  set -e
  for suite in daemon_lifecycle status_dashboard ajax_actions; do
    for test in /var/www/html/cacti/plugins/gnmi/tests/$suite/*.php; do php "$test"; done
  done
' >"$evidence/php-harnesses.txt" 2>&1
stage=persistent_queue
docker exec -u www-data -e GNMI_QUEUE_FIXTURE=disposable "$container" php "$plugin/tests/integration/cacti_compat/test_queue_real.php" >"$evidence/queue.json" 2>&1
stage=bridge_database
for test in "$repo_root"/tests/poller_bridge/*.php; do
  docker exec -u www-data "$container" php "$plugin/tests/poller_bridge/$(basename "$test")"
done >"$evidence/bridge-php.txt" 2>&1
docker exec -u www-data "$container" php "$plugin/tests/integration/cacti_compat/test_bridge_database_real.php" >"$evidence/bridge-cacti.json" 2>&1
status=$(curl -sS -o "$work/helper-http" -w '%{http_code}' "${url%/}/plugins/gnmi/scripts/gnmi_database_config.php")
[[ "$status" == 403 && ! -s "$work/helper-http" ]] || { echo 'Internal resolver must refuse HTTP without a payload' >&2; exit 1; }
stage=http
export CACTI_ADMIN_PASSWORD
CACTI_ADMIN_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
fixture prepare >"$work/fixture.json"
fixture probes
python3 "$script_dir/http_acceptance.py" "$url" "$work/fixture.json" >"$evidence/http.txt" 2>&1
fixture remove-probes
stage=dashboard_http
python3 "$script_dir/dashboard_acceptance.py" "$container" "$url" --protected-installation >"$evidence/dashboard-http.txt" 2>&1
fixture snapshot >"$work/resources.json"
docker cp "$work/resources.json" "$container:/tmp/package-resources.json"
stage=disable
manage --disable
assert_stopped() {
  if docker exec "$container" pgrep -f '[/]scripts/gnmi_daemon.py --device-id'; then
    echo 'Plugin daemon remains running' >&2
    exit 1
  else
    status=$?
    [[ $status == 1 ]] || { echo 'Unable to verify daemon shutdown' >&2; exit "$status"; }
  fi
}
assert_stopped
fixture enable
fixture installed
stage=uninstall
manage --disable
manage --uninstall
assert_stopped
fixture uninstalled >"$evidence/lifecycle.txt"
stage=reinstall
manage --install --enable
fixture enable
fixture installed >>"$evidence/lifecycle.txt"
python3 "$script_dir/protected_installation.py" "$container" >"$evidence/ownership-reinstall.json"
stage=complete
echo 'PASS: packaged install, HTTP management, disable, uninstall and reinstall'
