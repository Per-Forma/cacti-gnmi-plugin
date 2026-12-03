"""Process-level startup tests for collector log ownership."""

import json
import subprocess
import sys
import time
from pathlib import Path


DAEMON = Path(__file__).resolve().parents[1] / "scripts" / "gnmi_daemon.py"


def _config(path):
    path.write_text(json.dumps({
        "device_id": 3,
        "hostname": "127.0.0.1",
        "port": 1,
        "username": "synthetic",
        "password": "synthetic",
        "use_tls": False,
        "insecure": True,
        "poller_interval": 60,
        "sample_interval": 5,
        "subscriptions": [{
            "path": "/interfaces/interface[name=eth0]/state/counters",
            "instance": "eth0",
            "metrics": ["in-octets"],
            "field_mapping": {"in-octets": "in_octets"},
        }],
    }))


def test_direct_collector_creates_a_bounded_log_before_grpc(tmp_path):
    storage = tmp_path / "storage"
    logs = tmp_path / "logs"
    storage.mkdir()
    logs.mkdir()
    config = storage / "device_3.json"
    _config(config)
    proc = subprocess.Popen(
        [sys.executable, str(DAEMON), "--device-id", "3", "--config-file", str(config),
         "--storage-dir", str(storage), "--log-dir", str(logs)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 5
        pid_file = storage / "device_3.pid"
        while time.monotonic() < deadline and not pid_file.exists():
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        assert pid_file.exists()
        log = logs / "device_3.log"
        assert log.is_file()
        assert not log.is_symlink()
        text = log.read_text(errors="replace")
        assert "Daemon initialized" in text
        assert log.stat().st_size <= 5_242_880
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
