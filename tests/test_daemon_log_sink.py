"""Failing-then-passing tests for the bounded daemon log sink.

Caps are injected so the suite proves rotation, overflow, and normalization
without writing the production 30 MiB budget.
"""

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.gnmi_log_sink import LockBusy, LogSink, StartupLogError


def _segments(directory, device_id=7):
    names = [directory / f"device_{device_id}.log"]
    names.extend(directory / f"device_{device_id}.log.{index}" for index in range(1, 6))
    return names


def _read_segments(directory, device_id=7):
    blob = b""
    # Archives are oldest at .5. Concatenate oldest to newest so assertions
    # can search retained history in write order.
    paths = list(reversed(_segments(directory, device_id)[1:]))
    paths.append(_segments(directory, device_id)[0])
    for path in paths:
        if path.is_file() and not path.is_symlink():
            blob += path.read_bytes()
    return blob


def test_rotations_keep_every_segment_and_the_total_inside_the_cap(tmp_path):
    sink = LogSink(tmp_path, 7, segment_bytes=100, queue_bytes=5000)
    sink.reserve_lock()
    sink.start()
    try:
        # More than six segments of capacity, so the oldest bytes must expire.
        sink.write(b"A" * 700)
        sink.write_native_fd(b"B" * 80)
        sink.sync()
        sizes = [path.stat().st_size for path in _segments(tmp_path) if path.exists()]
        assert sizes
        assert all(size <= 100 for size in sizes)
        assert sum(sizes) <= 600
        retained = _read_segments(tmp_path)
        assert b"A" * 700 not in retained
        assert b"B" in retained
    finally:
        sink.close()


def test_oversized_record_is_marked_truncated_and_cannot_overshoot(tmp_path):
    sink = LogSink(tmp_path, 7, segment_bytes=80, queue_bytes=5000, record_cap=50)
    sink.reserve_lock()
    sink.start()
    try:
        sink.write_record("E" * 400)
        sink.sync()
        retained = _read_segments(tmp_path)
        assert b"[truncated]" in retained
        assert all(path.stat().st_size <= 80 for path in _segments(tmp_path) if path.exists())
    finally:
        sink.close()


def test_native_flood_drops_oldest_chunks_and_stays_within_the_queue(tmp_path):
    sink = LogSink(tmp_path, 7, segment_bytes=200, queue_bytes=300, chunk_bytes=100)
    sink.reserve_lock()
    sink.start()
    try:
        # Hold the file writer so the flood fills the queue instead of racing the disk.
        sink.block_file_writes()
        for _ in range(40):
            sink.write_native_fd(b"Z" * 100)
        assert sink.queued_bytes <= 300
        sink.unblock_file_writes()
        sink.sync()
        assert sink.dropped_bytes > 0
        retained = _read_segments(tmp_path)
        assert b"Log sink dropped" in retained
        assert all(path.stat().st_size <= 200 for path in _segments(tmp_path) if path.exists())
    finally:
        sink.close()


def test_disk_full_suspends_appends_without_an_uncapped_fallback(tmp_path):
    sink = LogSink(tmp_path, 7, segment_bytes=500, queue_bytes=5000)
    sink.reserve_lock()
    sink.start()
    try:
        sink.write(b"before\n")
        sink.sync()
        sink.simulate_write_error(errno.ENOSPC)
        sink.write(b"still-collecting\n")
        sink.sync()
        assert sink.status == "unavailable"
        names = {path.name for path in tmp_path.iterdir()}
        assert names <= {path.name for path in _segments(tmp_path)} | {".device_7.pid.lock"}
        assert not (tmp_path / "device_7.log.overflow").exists()
    finally:
        sink.close()


def test_legacy_file_keeps_only_the_newest_bounded_bytes(tmp_path):
    active = tmp_path / "device_7.log"
    active.write_bytes(b"OLD" * 500 + b"NEWTAIL")
    sink = LogSink(tmp_path, 7, segment_bytes=40, queue_bytes=500)
    sink.reserve_lock()
    sink.start()
    try:
        sink.sync()
        retained = _read_segments(tmp_path)
        assert b"NEWTAIL" in retained
        assert b"OLD" * 500 not in retained
        assert b"[truncated]" in retained
        assert sum(path.stat().st_size for path in _segments(tmp_path) if path.exists()) <= 240
    finally:
        sink.close()


def test_normalization_deadline_leaves_the_legacy_file_untouched(tmp_path):
    active = tmp_path / "device_7.log"
    payload = b"X" * 500
    active.write_bytes(payload)

    class Clock:
        def __init__(self):
            self.reads = 0

        def __call__(self):
            self.reads += 1
            # The first observation starts the deadline. A later observation
            # jumps past the 2 second budget before any replacement is written.
            return 0 if self.reads < 3 else 10

    sink = LogSink(tmp_path, 7, segment_bytes=40, queue_bytes=200, now=Clock(), normalize_deadline=2)
    sink.reserve_lock()
    with pytest.raises(StartupLogError):
        sink.start()
    assert active.read_bytes() == payload
    assert not (tmp_path / "device_7.log.1").exists()


def test_symlink_segment_is_not_followed_or_replaced(tmp_path):
    outside = tmp_path / "outside.log"
    outside.write_bytes(b"secret-target")
    active = tmp_path / "device_7.log"
    active.symlink_to(outside)
    sink = LogSink(tmp_path, 7, segment_bytes=40, queue_bytes=200)
    sink.reserve_lock()
    with pytest.raises(StartupLogError):
        sink.start()
    assert outside.read_bytes() == b"secret-target"
    assert active.is_symlink()


def test_created_files_are_private_even_with_a_permissive_umask(tmp_path):
    previous = os.umask(0)
    try:
        sink = LogSink(tmp_path, 7, segment_bytes=100, queue_bytes=200)
        sink.reserve_lock()
        sink.start()
        try:
            sink.write(b"mode-check\n")
            sink.sync()
        finally:
            sink.close()
    finally:
        os.umask(previous)
    active = tmp_path / "device_7.log"
    assert stat.S_IMODE(active.stat().st_mode) == 0o640
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o750


def test_second_process_cannot_rotate_the_owner_log(tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_LOCK, str(scripts), str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        ready = holder.stdout.readline()
        assert ready.strip() == "ready"
        intruder = LogSink(tmp_path, 7, segment_bytes=100, queue_bytes=200)
        with pytest.raises(LockBusy):
            intruder.reserve_lock()
        assert (tmp_path / "device_7.log").read_bytes().startswith(b"owner-keeps-this")
        assert not (tmp_path / "device_7.log.1").exists()
    finally:
        holder.stdin.write("stop\n")
        holder.stdin.flush()
        holder.wait(timeout=5)


HOLD_LOCK = r"""
import sys
sys.path.insert(0, sys.argv[1])
from gnmi_log_sink import LogSink
sink = LogSink(sys.argv[2], 7, segment_bytes=100, queue_bytes=200)
sink.reserve_lock()
sink.start()
sink.write(b"owner-keeps-this\n")
sink.sync()
print("ready", flush=True)
sys.stdin.readline()
sink.close()
"""
