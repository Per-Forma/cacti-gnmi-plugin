"""Single-server delivery worker. Cacti supplies authorized mappings via a private pipe.

Only the active poller owns delivery. Each SQLite intent covers one ordered
prefix of one file. Never hold an SQLite transaction while updating an RRD.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

import rrdtool

if __package__:
    from .gnmi_queue import DeviceQueue
else:
    from gnmi_queue import DeviceQueue

PAGE_SIZE = 512
MAX_SOURCES = 160
MAX_REQUEST = 1024 * 1024


class Hold(Exception):
    """An allowlisted source diagnostic. Never propagate file or database errors."""


def require(condition, code):
    if not condition:
        raise Hold(code)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_file(
        generation TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, dev INTEGER NOT NULL,
        inode INTEGER NOT NULL, stamp INTEGER NOT NULL, verified_epoch INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_intent(
        generation TEXT PRIMARY KEY, end_epoch INTEGER NOT NULL, digest TEXT NOT NULL,
        row_count INTEGER NOT NULL, prior_epoch INTEGER NOT NULL)""")


def file_stat(path):
    attrs = os.lstat(path)
    require(stat.S_ISREG(attrs.st_mode) and attrs.st_nlink == 1, 'identity')
    return attrs


def sync_file(path, identity):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        attrs = os.fstat(fd)
        require(identity == (attrs.st_dev, attrs.st_ino), 'identity')
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_schema(info, source, archives):
    field = 'ds[' + source['field'] + '].'
    require([k for k in info if k.endswith('].index')] == [field + 'index']
            and info[field + 'type'] == source['type']
            and info['step'] == source['step'], 'schema')
    require(info[field + 'minimal_heartbeat'] == source['heartbeat'], 'heartbeat')
    for bound in ('min', 'max'):
        value = source[bound]
        require(info[field + bound] == (None if value == 'U' else float(value)), 'schema')
    expected = sorted((cf, width, rows, .5) for cf in ('AVERAGE', 'MAX')
                      for width, rows in archives)
    actual = sorted((info[k], info[k[:-2] + 'pdp_per_row'], info[k[:-2] + 'rows'],
                     info[k[:-2] + 'xff']) for k in info if k.endswith('].cf'))
    require(actual == expected, 'schema')


def read_verified(path, binding, archives, saved):
    attrs = file_stat(path)
    require(str(path) == saved['path'] and
            (attrs.st_dev, attrs.st_ino) == (saved['dev'], saved['inode']), 'identity')
    info = rrdtool.info(str(path))
    validate_schema(info, binding, archives)
    after = file_stat(path)
    require((attrs.st_dev, attrs.st_ino, attrs.st_ctime_ns) ==
            (after.st_dev, after.st_ino, after.st_ctime_ns), 'identity')
    return info['last_update'], info['ds[' + binding['field'] + '].last_ds'], attrs.st_ctime_ns


def record_digest(rows):
    return hashlib.sha256(json.dumps([(row['id'], row['epoch'], row['value'])
                                      for row in rows], separators=(',', ':')).encode()).hexdigest()


def read_page(queue, binding):
    """Allow ingestion to finalize the prefix. An existing intent is immutable."""
    generation = binding['generation']
    db = queue.db
    require(queue.db.in_transaction, 'intent')
    source = db.execute('SELECT * FROM sources WHERE generation=?', (generation,)).fetchone()
    require(source and source['local_data_id'] == binding['id']
            and source['metric_id'] == binding['metric_id']
            and source['field'] == binding['field']
            and source['step'] == binding['step'] and source['active']
            and source['rrd_type'] == binding['type']
            and source['subscription_id'] == binding['subscription_id']
            and source['instance'] == binding['instance']
            and source['timestamp_mode'] == binding['timestamp_mode']
            and source['explicit_heartbeat'] == binding['explicit'], 'binding')
    intent = db.execute('SELECT * FROM delivery_intent WHERE generation=?',
                        (generation,)).fetchone()
    rows = queue.ready(generation, intent['row_count'] if intent else PAGE_SIZE,
                       approved_interval=binding['approved'])
    source = db.execute('SELECT * FROM sources WHERE generation=?', (generation,)).fetchone()
    if intent:
        require(rows and record_digest(rows) == intent['digest']
                and rows[-1]['epoch'] == intent['end_epoch'], 'intent')
    if not rows:
        require(source['qualification'] in ('native', 'aggregate', 'approved'),
                'qualification')
        require(not source['pending'], 'waiting')
        return None
    require(source['observed_interval'] <= binding['step']
            or binding['approved'] == source['observed_interval'], 'approval')
    require(source['heartbeat'] >= source['observed_interval'] > 0, 'heartbeat')
    saved = db.execute('SELECT * FROM delivery_file WHERE generation=?',
                       (generation,)).fetchone()
    if saved:
        require(source['heartbeat'] == binding['heartbeat'], 'heartbeat')
        require(not source['confirmed_epoch'] or
                saved['verified_epoch'] == source['confirmed_epoch'], 'position')
    else:
        require(not source['confirmed_epoch'], 'identity')
        if binding['heartbeat'] != source['heartbeat']:
            require(not binding['explicit'] and not intent, 'heartbeat')
            return source['heartbeat']
    require(all(a['epoch'] < b['epoch'] for a, b in zip(rows, rows[1:]))
            and 1_000_000_000 <= rows[0]['epoch'] <= rows[-1]['epoch'] <= int(time.time()),
            'clock')
    if intent:
        require(intent['prior_epoch'] == (saved['verified_epoch'] if saved else
                                          rows[0]['epoch'] - 1), 'intent')
    else:
        db.execute('INSERT INTO delivery_intent VALUES (?,?,?,?,?)',
                   (generation, rows[-1]['epoch'], record_digest(rows), len(rows),
                    saved['verified_epoch'] if saved else rows[0]['epoch'] - 1))
    return rows, saved, intent


def confirm(queue, generation, rows, prefix, stamp):
    """Checkpoint only the exact proven prefix, after file sync."""
    require(queue.db.in_transaction, 'intent')
    written = queue.db.execute(
        'DELETE FROM delivery_intent WHERE generation=? AND digest=?',
        (generation, record_digest(rows)))
    require(written.rowcount == 1, 'intent')
    queue.confirm(generation, prefix)
    queue.db.execute('UPDATE delivery_file SET stamp=?,verified_epoch=? WHERE generation=?',
                     (stamp, prefix[-1]['epoch'], generation))
    queue.db.execute("UPDATE sources SET delivery_error='' WHERE generation=?", (generation,))


def provision(queue, path, binding, start):
    """Only unbound files may be created. Never replace an existing RRD."""
    require(not os.path.lexists(path), 'foreign')
    path.parent.mkdir(mode=0o750, exist_ok=True)
    require(path.parent.resolve() == path.parent, 'identity')
    with tempfile.TemporaryDirectory(dir=path.parent, prefix='.gnmi-create-') as temp:
        candidate = str(Path(temp) / 'new.rrd')
        ds = 'DS:{field}:{type}:{heartbeat}:{min}:{max}'.format(**binding)
        archives = [f'RRA:{cf}:0.5:{width}:{rows}' for cf in ('AVERAGE', 'MAX')
                    for width, rows in binding['archives']]
        rrdtool.create(candidate, '--start', str(start), '--step', str(binding['step']),
                       ds, *archives)
        validate_schema(rrdtool.info(candidate), binding, binding['archives'])
        os.chmod(candidate, 0o640)
        os.link(candidate, path)
    attrs = file_stat(path)
    sync_file(path, (attrs.st_dev, attrs.st_ino))
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    with queue.transaction():
        queue.db.execute('INSERT INTO delivery_file VALUES (?,?,?,?,?,?)',
                         (binding['generation'], str(path), attrs.st_dev, attrs.st_ino,
                          attrs.st_ctime_ns, start))
        return queue.db.execute('SELECT * FROM delivery_file WHERE generation=?',
                                (binding['generation'],)).fetchone()


def deliver(queue, binding, root, host_id, page, confirmations):
    """Deliver one bounded page. Reconcile any abandoned intent before new work."""
    generation = binding['generation']
    path = Path(root) / str(host_id) / (str(binding['id']) + '.rrd')
    require(path.is_absolute() and path.resolve() == path and str(path) == binding['path'],
            'identity')
    if page is None:
        return 'idle'
    if isinstance(page, int):
        require(not os.path.lexists(path), 'foreign')
        return page  # Request a first-time metadata update before starting this file.
    rows, saved, intent = page
    if not saved:
        saved = provision(queue, path, binding, rows[0]['epoch'] - 1)
    old = saved['verified_epoch']
    require(rows[0]['epoch'] > old, 'position')
    current, last_value, stamp = read_verified(path, binding, binding['archives'], saved)
    if current == old:
        require(stamp == saved['stamp'], 'identity')
        rrdtool.update(str(path), *(f"{r['epoch']}:{r['value']}" for r in rows))
        # Flush mmap writes before capturing the final ctime. Some mounted
        # RRA filesystems publish the timestamp on fsync.
        sync_file(path, (saved['dev'], saved['inode']))
        current, last_value, stamp = read_verified(path, binding, binding['archives'], saved)
        require(current == rows[-1]['epoch'], 'position')
    else:
        # A worker may have crashed after applying a prefix but before confirmation.
        require(intent is not None and old < current <= rows[-1]['epoch'], 'position')
        sync_file(path, (saved['dev'], saved['inode']))
    prefix = [r for r in rows if r['epoch'] <= current]
    require(prefix and prefix[-1]['epoch'] == current and
            str(last_value) == prefix[-1]['value'], 'unverified_write')
    require(stamp == file_stat(path).st_ctime_ns, 'identity')
    confirmations.append((generation, rows, prefix, stamp))
    return 'more' if len(rows) == PAGE_SIZE or len(prefix) < len(rows) else 'written'


def run(request):
    require(request['version'] == 1 and request['collector_id'] == 1 and
            isinstance(request['host_id'], int) and request['host_id'] > 0 and
            request['poller_interval'] in (10, 30, 60, 300) and
            not os.environ.get('RRDCACHED_ADDRESS'), 'owner')
    sources = request['sources']
    require(0 < len(sources) <= MAX_SOURCES and len({s['id'] for s in sources}) == len(sources)
            and len({s['generation'] for s in sources}) == len(sources), 'binding')
    result = {key: request[key] for key in ('version', 'installation_id', 'collector_id', 'device_id')}
    result['results'] = []
    queue = DeviceQueue(request['storage'], request, create=False)
    try:
        # A killed PHP parent can leave its child running briefly. The file lock
        # prevents a second delivery process from reusing the same intent.
        with open(str(queue.path) + '.delivery.lock', 'a+b', opener=lambda p, flags:
                  os.open(p, flags | os.O_NOFOLLOW, 0o600)) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            initialize(queue.db)
            # Bound lock time for a busy collector. Commit intents together,
            # release SQLite during disk I/O, then retire verified prefixes in
            # a second short transaction. A failed commit leaves all intents.
            for offset in range(0, len(sources), 8):
                if time.monotonic() >= request['deadline']:
                    break
                batch = sources[offset:offset+8]
                pages = []
                with queue.transaction():
                    for source in batch:
                        try:
                            require(source['step'] in (10, 15, 30, 60)
                                    and re.fullmatch('[a-zA-Z0-9_]{1,19}', source['field'])
                                    and source['archives']
                                    and all(w > 0 and n > 0 for w, n in source['archives']),
                                    'schema')
                            pages.append(read_page(queue, source))
                        except Hold as error:
                            pages.append(str(error))
                confirmations, errors = [], []
                for source, page in zip(batch, pages):
                    if time.monotonic() >= request['deadline']:
                        break
                    try:
                        outcome = page if isinstance(page, str) else deliver(
                            queue, source, request['rradir'], request['host_id'], page, confirmations)
                    except Hold as error:
                        outcome = str(error)
                    except (OSError, rrdtool.OperationalError, rrdtool.ProgrammingError):
                        outcome = 'rrd'
                    except sqlite3.Error:
                        outcome = 'queue'
                    if isinstance(outcome, str) and outcome not in ('written', 'more', 'idle', 'waiting'):
                        errors.append((outcome, source['generation']))
                    result['results'].append([source['id'], source['generation'], outcome])
                if confirmations or errors:
                    with queue.transaction():
                        for confirmation in confirmations:
                            confirm(queue, *confirmation)
                        queue.db.executemany('UPDATE sources SET delivery_error=? WHERE generation=? '
                                             'AND delivery_error<>?', [(e, g, e) for e, g in errors])
    finally:
        queue.close()
    return result


def main():
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST + 1)
        require(len(data) <= MAX_REQUEST, 'request')
        print(json.dumps(run(json.loads(data)), separators=(',', ':')))
    except Exception:
        print('GNMI_BRIDGE_ERROR execution execution', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
