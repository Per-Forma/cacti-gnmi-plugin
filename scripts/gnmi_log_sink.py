"""Bounded collector log sink.

Native libraries and Python logging both end in one writer. The rotating
files are opened only by that writer, so renaming a segment cannot leave a
daemon appending to the old inode.

The budget is fixed: one active file plus five archives. There is no switch
to turn retention off and no second uncapped fallback file.
"""

import errno
import os
import sys
import threading
import time
from pathlib import Path

# The collector scripts import each other as top-level modules. Pytest loads
# this file as scripts.gnmi_log_sink, so the script directory has to be on the
# path before gnmi_runtime can be found either way.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gnmi_runtime import chmod_private_file, ensure_private_dir


SEGMENT_BYTES = 5_242_880
ARCHIVE_COUNT = 5
CHUNK_BYTES = 8192
RECORD_CAP = 16_384
QUEUE_BYTES = 1_048_576
NORMALIZE_DEADLINE_SECONDS = 2.0
_TRUNCATION_MARK = b"[truncated]\n"


class LockBusy(Exception):
    """Another collector already owns this device log."""


class StartupLogError(Exception):
    """The log could not be brought inside the budget before readiness."""


class _LazyJson:
    """Serialize only if a DEBUG handler actually formats the record."""

    def __init__(self, value):
        self._value = value

    def __str__(self):
        import json
        return json.dumps(self._value)


def log_debug_json(logger, template, value):
    """Emit a JSON payload at DEBUG without serializing it when DEBUG is off."""
    logger.debug(template, _LazyJson(value))


class LogSink:
    """Single-writer rotating log for one device collector."""

    def __init__(self, directory, device_id, segment_bytes=SEGMENT_BYTES,
                 queue_bytes=QUEUE_BYTES, chunk_bytes=CHUNK_BYTES,
                 record_cap=RECORD_CAP, now=None, normalize_deadline=NORMALIZE_DEADLINE_SECONDS,
                 lock_path=None):
        self.directory = Path(directory)
        self.device_id = int(device_id)
        self.segment_bytes = int(segment_bytes)
        self.queue_bytes = int(queue_bytes)
        self.chunk_bytes = int(chunk_bytes)
        self.record_cap = int(record_cap)
        self._now = now or time.monotonic
        self.normalize_deadline = float(normalize_deadline)
        self.lock_path = Path(lock_path) if lock_path else self.directory / f".device_{self.device_id}.pid.lock"
        self.active_path = self.directory / f"device_{self.device_id}.log"
        self._lock_handle = None
        self._fd = None
        self._current_size = 0
        self._queue = []
        self._queued = 0
        self._dropped = 0
        self._loss_pending = False
        self._status = "ok"
        self._last_error = None
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._writes_blocked = threading.Event()
        self._writes_blocked.set()
        self._writer = None
        self._drainer = None
        self._pipe_read = None
        self._pipe_write = None
        self._native_written = 0
        self._native_drained = 0
        self._idle = True
        self._inject_error = None
        self._closed = False

    @property
    def status(self):
        return self._status

    @property
    def dropped_bytes(self):
        return self._dropped

    @property
    def last_error(self):
        return self._last_error

    @property
    def queued_bytes(self):
        with self._condition:
            return self._queued

    def reserve_lock(self):
        """Take the lifetime lock before any rename or create."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+")
        try:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise LockBusy(f"device {self.device_id} log is owned by another collector")
        except OSError as exc:
            handle.close()
            raise LockBusy(str(exc))
        chmod_private_file(self.lock_path)
        self._lock_handle = handle

    def start(self):
        """Normalize any legacy file, then start the pipe drainer and writer."""
        if self._lock_handle is None:
            raise StartupLogError("log lock was not reserved")
        ensure_private_dir(self.directory)
        self._normalize()
        read_fd, write_fd = os.pipe()
        self._pipe_read = read_fd
        self._pipe_write = write_fd
        self._open_active()
        self._stop.clear()
        self._writer = threading.Thread(target=self._writer_loop, name=f"gnmi-log-{self.device_id}", daemon=True)
        self._drainer = threading.Thread(target=self._drain_loop, name=f"gnmi-log-drain-{self.device_id}", daemon=True)
        self._writer.start()
        self._drainer.start()

    def block_file_writes(self):
        """Test aid: keep accepting chunks while the file writer pauses."""
        self._writes_blocked.clear()

    def unblock_file_writes(self):
        self._writes_blocked.set()
        with self._condition:
            self._condition.notify_all()

    def simulate_write_error(self, error_number):
        """Test aid: the next file write raises this errno."""
        self._inject_error = error_number

    def write(self, data):
        """Enqueue bytes without waiting for the disk."""
        if not data:
            return
        view = bytes(data)
        for offset in range(0, len(view), self.chunk_bytes):
            self._enqueue(view[offset:offset + self.chunk_bytes])

    def write_record(self, text):
        """Bound one Python diagnostic so a traceback cannot overshoot a segment."""
        raw = str(text).encode("utf-8", "replace")
        suffix = b" [truncated]"
        if len(raw) > self.record_cap:
            keep = max(0, self.record_cap - len(suffix))
            raw = raw[:keep] + suffix
        if not raw.endswith(b"\n"):
            raw += b"\n"
        self.write(raw)

    def write_native_fd(self, data):
        """Write as a native library would, onto the capture pipe."""
        if self._pipe_write is None:
            raise StartupLogError("log sink is not capturing output")
        view = bytes(data)
        offset = 0
        while offset < len(view):
            chunk = view[offset:offset + self.chunk_bytes]
            written = os.write(self._pipe_write, chunk)
            self._native_written += written
            offset += written

    def sync(self, timeout=2):
        """Wait until accepted bytes have been written or discarded."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._condition:
                loss_clear = not self._loss_pending or self._status == "unavailable"
                caught_up = (
                    self._native_drained >= self._native_written
                    and self._queued == 0
                    and self._idle
                    and loss_clear
                )
            if caught_up:
                return
            time.sleep(0.01)
        raise TimeoutError("log sink did not become idle")

    def close(self, deadline=2):
        """Stop capturing. Discard anything still pending after the deadline."""
        if self._closed:
            return
        self._closed = True
        self._writes_blocked.set()
        if self._pipe_write is not None:
            os.close(self._pipe_write)
            self._pipe_write = None
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            with self._condition:
                if self._queued == 0 and self._native_drained >= self._native_written:
                    break
            time.sleep(0.01)
        self._stop.set()
        with self._condition:
            self._queued = 0
            self._queue.clear()
            self._loss_pending = False
            self._condition.notify_all()
        if self._writer is not None:
            self._writer.join(timeout=0.5)
        if self._drainer is not None:
            self._drainer.join(timeout=0.5)
        if self._pipe_read is not None:
            os.close(self._pipe_read)
            self._pipe_read = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def release_lock(self):
        """Release ownership only after the writer has stopped."""
        handle = self._lock_handle
        self._lock_handle = None
        if handle is None:
            return
        import fcntl
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()

    def attach_standard_streams(self):
        """Point fd 1 and fd 2 at the capture pipe. Returns the previous stdout fd."""
        saved = os.dup(1)
        os.dup2(self._pipe_write, 1)
        os.dup2(self._pipe_write, 2)
        return saved

    def _archive(self, index):
        return self.directory / f"device_{self.device_id}.log.{index}"

    def _segment_paths(self):
        return [self.active_path] + [self._archive(index) for index in range(1, ARCHIVE_COUNT + 1)]

    def _raise_if_deadline(self, started):
        if self._now() - started > self.normalize_deadline:
            raise StartupLogError(
                f"log normalization exceeded {self.normalize_deadline:.0f}s; archive or prune the existing log and retry"
            )

    def _normalize(self):
        """Keep the newest bytes that fit, or fail without rewriting."""
        started = self._now()
        self._raise_if_deadline(started)
        paths = self._segment_paths()
        for path in paths:
            if path.is_symlink():
                raise StartupLogError(f"refusing to follow symlink log segment {path.name}")
            if path.exists() and not path.is_file():
                raise StartupLogError(f"refusing non-regular log segment {path.name}")
        existing = [path for path in paths if path.exists()]
        total = 0
        oversized = False
        for path in existing:
            size = path.stat().st_size
            total += size
            if size > self.segment_bytes:
                oversized = True
        budget = self.segment_bytes * (ARCHIVE_COUNT + 1)
        if not existing or (total <= budget and not oversized):
            return
        # Read only the newest suffix. A multi-gigabyte legacy file is never scanned.
        remaining = budget
        newest_first = []
        for path in paths:
            self._raise_if_deadline(started)
            if not path.exists():
                continue
            size = path.stat().st_size
            take = min(size, remaining)
            if take <= 0:
                continue
            try:
                with open(path, "rb") as handle:
                    handle.seek(max(0, size - take))
                    newest_first.append(handle.read(take))
            except OSError as exc:
                raise StartupLogError(f"cannot read {path.name}: {exc.strerror}") from exc
            remaining -= take
            if remaining <= 0:
                break
        self._raise_if_deadline(started)
        payload = b"".join(reversed(newest_first))
        if not payload.startswith(_TRUNCATION_MARK):
            room = max(0, budget - len(_TRUNCATION_MARK))
            payload = _TRUNCATION_MARK + payload[-room:]
        # Replacement happens only after the bounded read finished in time.
        for path in existing:
            if path.is_symlink():
                raise StartupLogError(f"refusing to follow symlink log segment {path.name}")
            path.unlink()
        self._write_normalized_payload(payload)

    def _write_normalized_payload(self, payload):
        """Split retained history so the active file is the newest slice."""
        slices = []
        view = payload
        while view:
            slices.append(view[:self.segment_bytes])
            view = view[self.segment_bytes:]
        slices = slices[-(ARCHIVE_COUNT + 1):]
        active = slices[-1]
        archives = list(reversed(slices[:-1]))
        self.active_path.write_bytes(active)
        chmod_private_file(self.active_path)
        for index, chunk in enumerate(archives, start=1):
            path = self._archive(index)
            path.write_bytes(chunk)
            chmod_private_file(path)

    def _open_active(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            self._fd = os.open(self.active_path, flags, 0o640)
        except OSError as exc:
            raise StartupLogError(f"cannot open {self.active_path.name}: {exc.strerror}") from exc
        chmod_private_file(self.active_path)
        self._current_size = os.lseek(self._fd, 0, os.SEEK_END)

    def _enqueue(self, chunk):
        with self._condition:
            while self._queued + len(chunk) > self.queue_bytes and self._queue:
                discarded = self._queue.pop(0)
                self._queued -= len(discarded)
                self._dropped += len(discarded)
                self._loss_pending = True
                self._status = "degraded"
            if len(chunk) > self.queue_bytes:
                self._dropped += len(chunk)
                self._loss_pending = True
                self._status = "degraded"
                return
            if self._queued + len(chunk) > self.queue_bytes:
                self._dropped += len(chunk)
                self._loss_pending = True
                self._status = "degraded"
                return
            self._queue.append(chunk)
            self._queued += len(chunk)
            self._idle = False
            self._condition.notify()

    def _drain_loop(self):
        while not self._stop.is_set():
            try:
                chunk = os.read(self._pipe_read, self.chunk_bytes)
            except OSError:
                break
            if not chunk:
                break
            self._enqueue(chunk)
            with self._condition:
                self._native_drained += len(chunk)
                self._condition.notify_all()

    def _writer_loop(self):
        while not self._stop.is_set():
            self._writes_blocked.wait(timeout=0.05)
            if not self._writes_blocked.is_set():
                continue
            with self._condition:
                if not self._queue:
                    if self._loss_pending and self._status != "unavailable":
                        chunk = None
                    else:
                        self._idle = True
                        self._condition.wait(timeout=0.05)
                        continue
                else:
                    chunk = self._queue.pop(0)
                    self._queued -= len(chunk)
                    self._idle = False
            if chunk is None:
                self._emit_loss_summary()
                continue
            self._append(chunk)
        with self._condition:
            self._idle = True

    def _emit_loss_summary(self):
        if not self._loss_pending or self._status == "unavailable":
            return
        line = f"Log sink dropped {self._dropped} bytes\n".encode("ascii", "replace")
        if self._append(line, count_as_loss=False):
            self._loss_pending = False
            if self._status == "degraded":
                self._status = "ok"

    def _append(self, chunk, count_as_loss=True):
        view = memoryview(chunk)
        offset = 0
        while offset < len(view):
            if self._inject_error is not None:
                error_number = self._inject_error
                self._inject_error = None
                self._suspend(OSError(error_number, os.strerror(error_number)))
                if count_as_loss:
                    self._dropped += len(view) - offset
                    self._loss_pending = True
                return False
            room = self.segment_bytes - self._current_size
            if room <= 0:
                if not self._rotate():
                    if count_as_loss:
                        self._dropped += len(view) - offset
                        self._loss_pending = True
                    return False
                room = self.segment_bytes
            take = min(room, self.chunk_bytes, len(view) - offset)
            try:
                written = os.write(self._fd, view[offset:offset + take])
            except OSError as exc:
                self._suspend(exc)
                if count_as_loss:
                    self._dropped += len(view) - offset
                    self._loss_pending = True
                return False
            if written <= 0:
                self._suspend(OSError(errno.EIO, "short log write"))
                return False
            offset += written
            self._current_size += written
        if self._loss_pending and count_as_loss and self._status != "unavailable":
            self._emit_loss_summary()
        return True

    def _suspend(self, exc):
        """Stop appending. Collection continues; nothing is written elsewhere."""
        self._status = "unavailable"
        self._last_error = exc.strerror or str(exc)
        # A bounded in-memory error only. Writing it back to the pipe would recurse.

    def _rotate(self):
        """Rename active through .log.5. Failure leaves the current file unextended."""
        try:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            oldest = self._archive(ARCHIVE_COUNT)
            if oldest.is_symlink():
                raise OSError(errno.ELOOP, "refusing to rotate through a symlink")
            if oldest.exists():
                oldest.unlink()
            for index in range(ARCHIVE_COUNT - 1, 0, -1):
                source = self._archive(index)
                target = self._archive(index + 1)
                if source.is_symlink() or target.is_symlink():
                    raise OSError(errno.ELOOP, "refusing to rotate through a symlink")
                if source.exists():
                    source.rename(target)
            if self.active_path.is_symlink():
                raise OSError(errno.ELOOP, "refusing to rotate a symlink")
            if self.active_path.exists():
                self.active_path.rename(self._archive(1))
            self._open_active()
            self._current_size = 0
            return True
        except OSError as exc:
            self._suspend(exc)
            return False
