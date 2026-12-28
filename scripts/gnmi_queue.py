"""Protected local gNMI intake and delivery. Only verified RRD writes retire readings."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import statistics
import threading
import time
from contextlib import contextmanager

NS = 1_000_000_000
MIB = 1024 * 1024
VERSION = 1
MAX_FIELDS = 1024
RATES = (1, 5, 10, 15, 30, 60)
READY = {'native', 'aggregate', 'approved'}
SCHEMA = """
CREATE TABLE owner(version INTEGER, installation_id TEXT, collector_id INTEGER, device_id INTEGER,
 created INTEGER, running INTEGER DEFAULT 0, unclean_restarts INTEGER DEFAULT 0,
 paused INTEGER DEFAULT 0, high_water INTEGER DEFAULT 0, notifications INTEGER DEFAULT 0,
 max_burst INTEGER DEFAULT 0, queue_hours INTEGER, queue_bytes INTEGER);
CREATE TABLE sources(
 generation TEXT PRIMARY KEY, subscription_id INTEGER, instance TEXT, metric_id INTEGER,
 local_data_id INTEGER, field TEXT, step INTEGER, rrd_type TEXT, timestamp_mode TEXT,
 heartbeat INTEGER, explicit_heartbeat INTEGER, observed_interval INTEGER DEFAULT 0,
 qualification TEXT DEFAULT 'observing', active INTEGER DEFAULT 1,
 received INTEGER DEFAULT 0, rejected INTEGER DEFAULT 0, committed INTEGER DEFAULT 0,
 pending INTEGER DEFAULT 0, confirmed INTEGER DEFAULT 0, quarantined INTEGER DEFAULT 0,
 duplicates INTEGER DEFAULT 0, last_epoch INTEGER DEFAULT 0, last_receipt_ns INTEGER DEFAULT 0,
 confirmed_epoch INTEGER DEFAULT 0, confirmed_ns INTEGER, confirmed_value TEXT,
 delivery_error TEXT DEFAULT '', last_error TEXT DEFAULT '', recent TEXT DEFAULT '[]',
 hold_from INTEGER, uncertain_since INTEGER, resumed INTEGER);
CREATE TABLE readings(
 id INTEGER PRIMARY KEY AUTOINCREMENT, generation TEXT NOT NULL REFERENCES sources,
 source_ns INTEGER, receipt_ns INTEGER, epoch INTEGER, value TEXT, disposition TEXT);
CREATE INDEX chronological ON readings(generation, epoch, id);
CREATE TABLE incidents(start INTEGER, reason TEXT, resumed INTEGER);
"""


def _check_path(path):
    """SQLite locking and mmap sidecars require a private filesystem on this host."""
    directory = path.parent
    if directory.is_symlink() or directory.stat().st_mode & 0o027:
        raise ValueError('queue requires a protected local directory')
    mounts = Path('/proc/self/mountinfo')
    if mounts.exists():
        options = []
        for line in mounts.read_text().splitlines():
            fields = line.split()
            root = Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4]))
            if directory.absolute().is_relative_to(root):
                options.append((len(root.parts), fields[fields.index('-') + 1]))
        if not options or max(options)[1].startswith(
                ('nfs', 'cifs', 'smb', 'fuse', 'ceph', 'afs', '9p', 'gluster', 'virtiofs')):
            raise ValueError('unsupported queue filesystem')
    for suffix in ('', '-wal', '-shm', '-journal'):
        part = Path(str(path) + suffix)
        try:
            meta = part.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.geteuid()
                or meta.st_mode & 0o027 or not os.access(part, os.R_OK | os.W_OK)):
            raise ValueError('unsafe queue file')


def _number(value, kind):
    # Never convert counter strings to double, even for validation.
    text = str(value).strip('"')
    if kind in ('COUNTER', 'ABSOLUTE'):
        if re.fullmatch(r'[0-9]{1,20}', text) and int(text) < 2**64:
            return str(int(text))
    elif kind == 'DERIVE':
        if re.fullmatch(r'-?[0-9]{1,20}', text) and -(2**63) <= int(text) < 2**63:
            return str(int(text))
    elif kind == 'GAUGE' and len(text) <= 48:
        if re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?(?:[Ee][-+]?[0-9]+)?', text) and math.isfinite(float(text)):
            return text
    raise ValueError('invalid numeric reading')


def _rate(times):
    gaps = sorted((b - a) / NS for a, b in zip(times, times[1:]))
    if len(gaps) < 30:
        return None
    median = statistics.median(gaps)
    if median < 1:
        return -1
    for rate in RATES:
        if abs(median - rate) <= rate * .1:
            return rate if gaps[math.ceil(.95 * len(gaps)) - 1] <= math.ceil(rate * 1.5) else 0
    return 0


def _classification(interval, step, approved_interval):
    if interval == -1:
        return 'blocked'
    if not interval:
        return 'unverified'
    if interval == 1:
        return 'restricted'
    if interval > step:
        return 'approved' if approved_interval == interval else 'acknowledge'
    return 'native' if interval == step else 'aggregate'


class DeviceQueue:
    """A collector owns one connection. Each delivery worker opens a separate connection."""

    def __init__(self, storage_dir, config, create=True):
        self.lock = threading.RLock()
        self.collector = False
        self.bindings = {}
        self.timestamp_mode = config.get('timestamp_mode', 'device')
        self.poller_interval = int(config.get('poller_interval', 300))
        self.capacity_error = None
        device_id = int(config['device_id'])
        identity = (VERSION, config['installation_id'], config['collector_id'], device_id)
        if (identity[2] != 1 or device_id <= 0 or not re.fullmatch(r'[0-9a-fA-F]+', identity[1])
                or self.timestamp_mode not in ('device', 'receipt')):
            raise ValueError('invalid local queue identity or clock')
        self.path = Path(storage_dir).resolve() / f'device_{device_id}.sqlite3'
        _check_path(self.path)
        new = not self.path.exists()
        if new:
            if not create or any(Path(str(self.path) + s).exists() for s in ('-wal', '-shm', '-journal')):
                raise ValueError('queue unavailable')
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        self.db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=.25,
                                  check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute('PRAGMA trusted_schema=OFF')
            self.db.execute('PRAGMA foreign_keys=ON')
            if not new:
                owner = self.db.execute('SELECT * FROM owner').fetchall()
                if len(owner) != 1 or tuple(owner[0][:4]) != identity:
                    raise ValueError('foreign queue or incompatible schema')
            if self.db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise ValueError('queue requires WAL support')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA wal_autocheckpoint=128')
            self.db.execute('PRAGMA journal_size_limit=524288')
            if create:
                self.hours = int(config.get('queue_hours', 6))
                self.limit = int(config['queue_bytes'])
            else:
                self.hours, self.limit = owner[0]['queue_hours'], owner[0]['queue_bytes']
            if self.hours < 1 or self.limit < 8 * MIB:
                raise ValueError('insufficient queue allocation')
            # Leave room for WAL checkpoints and for confirmation/metadata writes.
            self.page_size = self.db.execute('PRAGMA page_size').fetchone()[0]
            self.reserve = min(8 * MIB, self.limit // 4)
            pages = (self.limit - self.reserve) // self.page_size
            if self.db.execute(f'PRAGMA max_page_count={pages}').fetchone()[0] > pages:
                raise ValueError('existing queue exceeds new allocation')
            with self.transaction():
                if new:
                    for stmt in SCHEMA.split(';'):
                        if stmt.strip():
                            self.db.execute(stmt)
                    self.db.execute('INSERT INTO owner(version,installation_id,collector_id,device_id,created,'
                                    'queue_hours,queue_bytes) VALUES (?,?,?,?,?,?,?)',
                                    (*identity, int(time.time()), self.hours, self.limit))
                if create:
                    self._register(config)
            self.collector = create
        except Exception:
            self.db.close()
            raise

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def _register(self, config):
        now = int(time.time())
        if self.db.execute('SELECT running FROM owner').fetchone()[0]:
            self._incident('unclean_restart', now)
        self.db.execute('UPDATE owner SET unclean_restarts=unclean_restarts+running, running=1, '
                        'queue_hours=?,queue_bytes=?', (self.hours, self.limit))
        self.db.execute('UPDATE sources SET active=0')
        destinations = set()
        for sub in config['subscriptions']:
            for binding in sub.get('bindings', []):
                key = (sub['instance'], binding['field'])
                g = binding['generation']
                kind = binding.get('rrd_type', 'COUNTER').upper()
                destination = int(binding['local_data_id'])
                if (not g or key in self.bindings or destination in destinations or destination <= 0
                        or kind not in ('COUNTER', 'GAUGE', 'ABSOLUTE', 'DERIVE')
                        or binding['step'] not in (10, 15, 30, 60)):
                    raise ValueError('invalid or ambiguous queue binding')
                destinations.add(destination)
                explicit = int(bool(binding.get('explicit_heartbeat')))
                identity = (g, sub['subscription_id'], sub['instance'], binding['metric_id'],
                            destination, binding['field'], binding['step'], kind, self.timestamp_mode)
                src = self.db.execute('SELECT * FROM sources WHERE generation=?', (g,)).fetchone()
                if src is None:
                    self.db.execute('INSERT INTO sources(generation,subscription_id,instance,metric_id,'
                                    'local_data_id,field,step,rrd_type,timestamp_mode,heartbeat,explicit_heartbeat)'
                                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?)', (*identity, binding['heartbeat'], explicit))
                elif (tuple(src[:8]) != identity[:8] or explicit != src['explicit_heartbeat']
                      or (explicit and src['heartbeat'] != binding['heartbeat'])):
                    raise ValueError('queue binding mismatch')
                else:
                    self.db.execute('UPDATE sources SET active=1 WHERE generation=?', (g,))
                    if src['timestamp_mode'] != self.timestamp_mode:
                        if src['pending'] or src['quarantined']:
                            raise ValueError('drain the previous clock before changing timestamp mode')
                        self.db.execute("UPDATE sources SET timestamp_mode=?,observed_interval=0,"
                                        "recent='[]',qualification='observing',hold_from=NULL WHERE generation=?",
                                        (self.timestamp_mode, g))
                    elif src['qualification'] in ('approved', 'acknowledge'):
                        classification = _classification(src['observed_interval'], src['step'],
                                                         binding.get('approved_interval', 0))
                        self.db.execute('UPDATE sources SET qualification=? WHERE generation=?',
                                        (classification, g))
                self.bindings[key] = binding

    def _incident(self, reason, now):
        self.db.execute('INSERT INTO incidents(start, reason) VALUES (?,?)', (now, reason))
        self.db.execute('UPDATE sources SET uncertain_since=?, resumed=NULL WHERE active=1', (now,))

    def close(self):
        try:
            if self.collector:
                with self.transaction():
                    self.db.execute('UPDATE owner SET running=0')
        finally:
            self.db.close()


    def _usage(self):
        allocated = self.db.execute('PRAGMA page_count').fetchone()[0] * self.page_size
        reusable = self.db.execute('PRAGMA freelist_count').fetchone()[0] * self.page_size
        sidecars = 0
        for suffix in ('-shm', '-wal'):
            path = Path(str(self.path) + suffix)
            if path.exists():
                sidecars += path.stat().st_size
        return allocated + sidecars, allocated - reusable

    def _room(self, count, recovering=False):
        physical, used = self._usage()
        # Allow one dirty page per touched index plus b-tree splits and metadata.
        headroom = (16 + 6 * count) * self.page_size
        return (used + headroom < self.limit - self.reserve - 256 * 1024
                and (not recovering or used < .70 * self.limit)
                and physical + headroom < self.limit
                and shutil.disk_usage(self.path.parent).free > 16 * MIB + headroom)

    def _pause(self, reason):
        self.capacity_error = reason
        with self.transaction():
            if not self.db.execute('SELECT paused FROM owner').fetchone()[0]:
                self._incident(reason, int(time.time()))
                self.db.execute('UPDATE owner SET paused=1')

    def recover(self):
        """Called by the health timer, even while Subscribe is quiet or disconnected."""
        with self.lock:
            if self.capacity_error:
                self._pause(self.capacity_error)
            if not self.db.execute('SELECT paused FROM owner').fetchone()[0]:
                return True
            if self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                return False
            with self.transaction():
                burst = self.db.execute('SELECT max_burst FROM owner').fetchone()[0]
                if not self._room(max(1, burst), recovering=True):
                    return False
                self.db.execute('UPDATE owner SET paused=0')
            self.capacity_error = None
            return True

    def ingest(self, fields, source_ns, receipt_ns=None):
        """Commit a whole notification. Return False to suspend subscription on capacity errors."""
        receipt_ns = time.time_ns() if receipt_ns is None else receipt_ns
        if not self.collector or not fields:
            raise ValueError('no collector or empty notification')
        if self.capacity_error:
            return False
        try:
            with self.transaction():
                if self.db.execute('SELECT paused FROM owner').fetchone()[0]:
                    return False
                if len(fields) > MAX_FIELDS or not self._room(len(fields)):
                    raise OverflowError('notification over reservation')
                self.db.execute('UPDATE owner SET notifications=notifications+1,max_burst=max(max_burst,?)',
                                (len(fields),))
                for instance, field, value in fields:
                    self._record(self.bindings[(instance, field)], value, source_ns, receipt_ns)
            return True
        except (OSError, OverflowError, sqlite3.Error) as exc:
            reason = 'capacity' if isinstance(exc, OverflowError) else 'storage'
            try:
                self._pause(reason)
            except (OSError, sqlite3.Error):
                # A full disk or busy database can even prevent marking the hold.
                # The independent health channel reports it until durable recovery.
                pass
            return False

    def _record(self, binding, raw, source_ns, receipt_ns):
        g = binding['generation']
        src = self.db.execute('SELECT * FROM sources WHERE generation=? AND active=1', (g,)).fetchone()
        if src is None:
            raise ValueError('inactive source')
        self.db.execute('UPDATE sources SET received=received+1 WHERE generation=?', (g,))
        if isinstance(source_ns, str) and re.fullmatch('[0-9]{1,19}', source_ns):
            source_ns = int(source_ns)
        if type(source_ns) is not int or not 10**18 <= source_ns <= receipt_ns + 5 * NS:
            source_ns = None
        event = receipt_ns if self.timestamp_mode == 'receipt' else source_ns
        try:
            if event is None:
                raise ValueError('invalid source clock')
            value = _number(raw, src['rrd_type'])
        except ValueError as exc:
            self.db.execute('UPDATE sources SET rejected=rejected+1,last_error=? WHERE generation=?',
                            (str(exc), g))
            return
        epoch = event // NS
        same_second = self.db.execute(
            'SELECT source_ns,receipt_ns,value FROM readings WHERE generation=? AND epoch=?',
            (g, epoch)).fetchall()
        time_field = 'receipt_ns' if self.timestamp_mode == 'receipt' else 'source_ns'
        if (any(r[time_field] == event and r['value'] == value for r in same_second)
                or (event == src['confirmed_ns'] and value == src['confirmed_value'])):
            self.db.execute('UPDATE sources SET duplicates=duplicates+1 WHERE generation=?', (g,))
            return
        through = src['confirmed_epoch']
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_intent'").fetchone():
            intent = self.db.execute('SELECT end_epoch FROM delivery_intent WHERE generation=?', (g,)).fetchone()
            if intent:
                through = max(through, intent[0])
        reason = 'late' if epoch <= through else 'conflict' if same_second else ''
        self.db.execute('INSERT INTO readings(generation,source_ns,receipt_ns,epoch,value,disposition) '
                        'VALUES(?,?,?,?,?,?)', (g, source_ns, receipt_ns, epoch, value, reason or 'pending'))
        if reason:
            count = 1
            if reason == 'conflict':
                count += self.db.execute("UPDATE readings SET disposition='conflict' WHERE generation=? "
                                         "AND epoch=? AND disposition='pending'", (g, epoch)).rowcount
                self.db.execute("UPDATE sources SET qualification='conflict', hold_from=min(coalesce(hold_from,?),?) "
                                "WHERE generation=?", (epoch, epoch, g))
            self.db.execute('UPDATE sources SET committed=committed+1,quarantined=quarantined+?,'
                            'pending=pending-?,last_error=? WHERE generation=?', (count, count-1, reason, g))
            return
        times = sorted(json.loads(src['recent']) + [event])[-61:]
        self.db.execute('UPDATE sources SET committed=committed+1,pending=pending+1,'
                        'last_epoch=max(last_epoch,?),last_receipt_ns=?,recent=?,'
                        'resumed=CASE WHEN uncertain_since IS NOT NULL THEN coalesce(resumed,?) ELSE NULL END '
                        'WHERE generation=?', (epoch, receipt_ns, json.dumps(times), receipt_ns // NS, g))
        self.db.execute('UPDATE incidents SET resumed=? WHERE resumed IS NULL', (receipt_ns // NS,))
        if src['qualification'] == 'conflict' or len(times) < 31:
            return
        candidate = _rate(times[-31:])
        observed = src['observed_interval']
        if observed and candidate != observed:
            # A single outage cannot reclassify an established stream. Require two
            # adjacent nonoverlapping windows, sharing only the end timestamp.
            if len(times) < 61 or _rate(times[:31]) != candidate:
                self.db.execute("UPDATE sources SET qualification='drift',hold_from=coalesce(hold_from,?) "
                                "WHERE generation=?", (times[-31] // NS, g))
                return
        approved = binding.get('approved_interval', 0)
        quality = _classification(candidate, src['step'], approved)
        heartbeat = src['heartbeat']
        if candidate and candidate > 0:
            if not src['explicit_heartbeat']:
                heartbeat = math.ceil(candidate * 1.5)
            else:
                gaps = sorted((b-a)/NS for a, b in zip(times[-31:], times[-30:]))
                if heartbeat < gaps[28]:
                    quality = 'unverified'
        self.db.execute('UPDATE sources SET observed_interval=?,qualification=?,heartbeat=?,'
                        'hold_from=NULL WHERE generation=?', (max(0, candidate), quality, heartbeat, g))

    def ready(self, generation, limit, approved_interval=0):
        """Return a finite contiguous prefix. Never skip over a still reordering event."""
        src = self.db.execute('SELECT * FROM sources WHERE generation=? AND active=1', (generation,)).fetchone()
        if not src or not src['observed_interval']:
            return []
        if src['qualification'] == 'acknowledge' and approved_interval == src['observed_interval']:
            self.db.execute("UPDATE sources SET qualification='approved' WHERE generation=?", (generation,))
        elif src['qualification'] not in READY and src['qualification'] not in ('conflict', 'drift'):
            return []
        cutoff = time.time_ns() - src['observed_interval'] * NS
        rows = []
        for row in self.db.execute(
                "SELECT id,epoch,value,receipt_ns FROM readings WHERE generation=? AND disposition='pending' "
                "ORDER BY epoch,id LIMIT ?", (generation, min(2048, max(0, limit)))):
            if row['receipt_ns'] > cutoff or (src['hold_from'] and row['epoch'] >= src['hold_from']):
                break
            rows.append(row)
        return rows

    def confirm(self, generation, rows):
        """Caller verifies durability and intent in the same transaction as this prefix check."""
        if not self.db.in_transaction or not rows:
            raise ValueError('confirmation requires a nonempty transaction')
        ids = [r if isinstance(r, int) else r['id'] for r in rows]
        prefix = self.db.execute(
            "SELECT * FROM readings WHERE generation=? AND disposition='pending' ORDER BY epoch,id LIMIT ?",
            (generation, len(ids))).fetchall()
        if ids != [r['id'] for r in prefix]:
            raise ValueError('confirmation is not a contiguous pending prefix')
        last = prefix[-1]
        mode = self.db.execute('SELECT timestamp_mode FROM sources WHERE generation=?', (generation,)).fetchone()[0]
        timestamp = last['source_ns'] if mode == 'device' else last['receipt_ns']
        self.db.execute('UPDATE sources SET confirmed_epoch=?,confirmed_ns=?,confirmed_value=?,'
                        'confirmed=confirmed+?,pending=pending-? WHERE generation=?',
                        (last['epoch'], timestamp, last['value'], len(ids), len(ids), generation))
        placeholders = ','.join('?' for _ in ids)
        self.db.execute('DELETE FROM readings WHERE id IN (' + placeholders + ')', ids)


    def summary(self):
        """One short, consistent snapshot. Never include queued values or credentials."""
        now = int(time.time())
        with self.lock:
            physical, used = self._usage()
            owner = dict(self.db.execute('SELECT * FROM owner').fetchone())
            if physical > owner['high_water']:
                self.db.execute('UPDATE owner SET high_water=max(high_water,?)', (physical,))
            sources = [dict(row) for row in self.db.execute("""
                SELECT generation,instance,metric_id,local_data_id,field,step,heartbeat,active,
                observed_interval,qualification,received,rejected,committed,pending,confirmed,
                quarantined,duplicates,last_epoch,confirmed_epoch,delivery_error,last_error,
                uncertain_since,resumed,(SELECT min(epoch) FROM readings r WHERE
                  r.generation=s.generation AND disposition='pending') AS oldest_pending
                FROM sources s WHERE active=1 OR pending>0 OR quarantined>0 ORDER BY metric_id""")]
        pending = sum(s['pending'] for s in sources)
        oldest = min((s['oldest_pending'] for s in sources if s['oldest_pending']), default=None)
        rate = 0
        warning = False
        for s in sources:
            if not s['active']:
                s['qualification'] = 'frozen'
            if s['active'] and s['observed_interval'] > 0:
                rate += 1 / s['observed_interval']
            s['stale'] = now - s['last_epoch'] > s['heartbeat']
            warning |= bool(s['stale'] or s['delivery_error'] or s['qualification'] not in READY
                            or s['quarantined'] or s['last_error'])
        per_second = rate * max(200, used / max(pending, 1) if pending > 1000 else 200)
        budget = self.limit - self.reserve - 262144
        remaining = int(max(0, budget - used) / per_second) if rate else None
        coverage = round(budget / per_second / 3600, 2) if rate else None
        if self.capacity_error or owner['paused']:
            status = 'paused'
        elif used >= .9 * budget or (remaining is not None and remaining < 300):
            status = 'critical'
        elif (warning or used >= .70 * budget or (remaining is not None and remaining < 900)
              or (coverage and coverage < self.hours)):
            status = 'warning'
        else:
            status = 'ok'
        return dict(status=status, bytes=physical, limit_bytes=self.limit, queue_hours=self.hours,
                    high_water=max(physical, owner['high_water']), pending=pending, oldest_pending=oldest,
                    remaining_seconds=remaining, coverage_hours=coverage, timestamp_mode=self.timestamp_mode,
                    unclean_restarts=owner['unclean_restarts'], notifications=owner['notifications'],
                    max_burst=owner['max_burst'], sources=sources)


def check_empty(storage, installation_id, remove=False, device_id=None):
    """Only after the local lifecycle lock is held and every collector has stopped."""
    import fcntl
    from contextlib import ExitStack
    storage = Path(storage)
    paths = [storage / f'device_{device_id}.sqlite3'] if device_id else list(storage.glob('device_*.sqlite3'))
    if not storage.is_dir() or not os.access(storage, os.R_OK | os.X_OK):
        raise ValueError('missing storage')
    for item in storage.glob('device_*.sqlite3*'):
        if item.name.split('.sqlite3', 1)[1] not in ('', '-wal', '-shm', '.delivery.lock'):
            raise ValueError('unexpected sidecar')
        if not (storage / (item.name.split('.sqlite3', 1)[0] + '.sqlite3')).exists():
            raise ValueError('unowned sidecar')
    with ExitStack() as locks:
        for path in paths:
            _check_path(path)
            device = int(path.stem.split('_')[1])
            for name in (f'.device_{device}.pid.lock', path.name + '.delivery.lock'):
                handle = locks.enter_context(open(storage / name, 'a+b', opener=lambda p, f:
                                                  os.open(p, f | os.O_NOFOLLOW, 0o600)))
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            q = DeviceQueue(storage, dict(installation_id=installation_id, device_id=device,
                                          collector_id=1), create=False)
            try:
                if q.db.execute('SELECT running FROM owner').fetchone()[0] or q.db.execute(
                        'SELECT 1 FROM readings LIMIT 1').fetchone() or q.db.execute(
                        'SELECT 1 FROM sources WHERE pending OR quarantined LIMIT 1').fetchone():
                    raise ValueError('unresolved queue')
                if q.db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_intent'").fetchone():
                    if q.db.execute('SELECT 1 FROM delivery_intent LIMIT 1').fetchone():
                        raise ValueError('unresolved intent')
                if q.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                    raise ValueError('busy queue')
            finally:
                q.close()
        if remove:
            for path in paths:
                if any(Path(str(path) + ext).exists() for ext in ('-shm', '-wal')):
                    raise ValueError('open queue')
            for path in paths:
                path.unlink()
                Path(str(path) + '.delivery.lock').unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-empty')
    mode.add_argument('--remove-empty')
    parser.add_argument('--installation-id', required=True)
    parser.add_argument('--device-id', type=int)
    args = parser.parse_args()
    if args.device_id is not None and (args.remove_empty or args.device_id <= 0):
        raise SystemExit('invalid device selection')
    try:
        check_empty(args.check_empty or args.remove_empty, args.installation_id, bool(args.remove_empty), args.device_id)
    except (ValueError, OSError, sqlite3.Error):
        raise SystemExit('Queue ownership or empty state could not be verified')
    print('empty')
