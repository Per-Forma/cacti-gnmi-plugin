"""Issue 56. Independent RRDtool oracle, missed-poll matrix and crash boundaries."""
from itertools import product
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from gnmi_queue import DeviceQueue, NS, _classification, _rate, check_empty
rrdtool = pytest.importorskip('rrdtool')
import gnmi_queue_delivery as worker

BASE = 1700000400
STEPS = (10, 15, 30, 60)
POLLS = (10, 30, 60, 300)


def fixture(tmp_path, step=10, rate=10, count=1):
    tmp_path = tmp_path.resolve()
    tmp_path.chmod(0o700)
    archives = [[1, 86400 // step], [600 // step, 1008]]
    sources, bindings = [], []
    for number in range(1, count+1):
        field = f'leaf{number}'
        binding = dict(metric_id=number, local_data_id=number, field=field, step=step,
                       generation=f'{number:064x}', heartbeat=(rate * 3 + 1)//2,
                       rrd_type='COUNTER')
        bindings.append(binding)
        sources.append(dict(id=number, metric_id=number, field=field, step=step,
                            generation=binding['generation'], heartbeat=binding['heartbeat'],
                            type='COUNTER', min='0', max='U', path=str(tmp_path/'7'/f'{number}.rrd'),
                            timestamp_mode='device', explicit=0, subscription_id=4, instance='ettp-4',
                            archives=archives, approved=0))
    config = dict(device_id=1, installation_id='a'*32, collector_id=1, poller_interval=300,
                  queue_hours=6, queue_bytes=16*1024**2, sample_interval=rate,
                  subscriptions=[dict(instance='ettp-4', subscription_id=4, bindings=bindings)])
    request = dict(version=1, storage=str(tmp_path), host_id=7, rradir=str(tmp_path),
                   deadline=time.monotonic()+60, sources=sources, **config)
    return DeviceQueue(tmp_path, config), request


def feed(q, n, rate=10, split=False, count=1):
    stamp = (BASE+rate*n)*NS
    fields = [('ettp-4', f'leaf{i}', str(2**54 + n//2 * rate*200 + i)) for i in range(1, count+1)]
    for batch in ([[f] for f in fields] if split else [fields]):
        assert q.ingest(batch, stamp, stamp)


def reference(tmp_path, source, rate, indices):
    path = str(tmp_path/'control.rrd')
    rrdtool.create(path, '--start', str(BASE-1), '--step', str(source['step']),
                   f"DS:leaf1:COUNTER:{source['heartbeat']}:0:U",
                   *(f'RRA:{cf}:0.5:{width}:{rows}' for cf in ('AVERAGE','MAX')
                     for width, rows in source['archives']))
    rrdtool.update(path, *(f'{BASE+n*rate}:{2**54 + n//2*rate*200 + 1}' for n in indices))
    for cf in ('AVERAGE', 'MAX'):
        for resolution in (source['step'], 600):
            args = (cf, '--start', str(BASE), '--end', str(BASE+indices[-1]*rate),
                    '--resolution', str(resolution))
            assert rrdtool.fetch(source['path'], *args) == rrdtool.fetch(path, *args)


@pytest.mark.parametrize('poll,step,rate,split,missed',
                         product(POLLS, STEPS, (5,10), (False,True), (0,1,2)))
def test_replay_matrix(tmp_path, poll, step, rate, split, missed):
    q, request = fixture(tmp_path, step, rate, 2)
    request['poller_interval'] = poll
    n = max(31, poll*(missed+1)//rate)
    for i in range(n+1):
        feed(q, i, rate, split, 2)
        if missed and i == n//2:
            q.close()
            q = DeviceQueue(tmp_path, request)
    assert q.summary()['pending'] == (n+1)*2
    outcomes = worker.run(request)['results']
    assert [r[2] for r in outcomes] == ['written','written']
    assert all(s['confirmed'] == n+1 and not s['pending'] for s in q.summary()['sources'])
    assert all(r[2]=='idle' for r in worker.run(request)['results'])
    reference(tmp_path, request['sources'][0], rate, list(range(n+1)))
    q.close()


@pytest.mark.parametrize('poll,step,rate', [(p,s,r) for p,s,r in product(POLLS,STEPS,(15,30,60)) if r>s])
def test_acknowledge_per_binding(tmp_path, poll, step, rate):
    q, req = fixture(tmp_path, step, rate)
    req['poller_interval'] = poll
    for n in range(32):
        feed(q,n,rate)
    assert worker.run(req)['results'][0][2]=='qualification'
    assert q.summary()['pending']==32
    req['sources'][0]['approved']=rate
    assert worker.run(req)['results'][0][2]=='written'
    reference(tmp_path, req['sources'][0], rate, list(range(32)))
    q.close()


@pytest.mark.parametrize('prefix',[0,12,61])
def test_kill_after_reservation(tmp_path, monkeypatch, prefix):
    q, req = fixture(tmp_path)
    for n in range(61):
        feed(q,n)
    update = rrdtool.update

    def crash(path, *args):
        if prefix:
            update(path,*args[:prefix])
        raise InterruptedError

    with monkeypatch.context() as ctx:
        ctx.setattr(rrdtool,'update',crash)
        assert worker.run(req)['results'][0][2]=='rrd'
    assert q.summary()['pending']==61
    with pytest.raises(ValueError):
        check_empty(tmp_path, req['installation_id'], True)
    for _ in range(2):
        worker.run(req)
    assert q.summary()['pending']==0
    reference(tmp_path, req['sources'][0], 10, list(range(61)))
    path = Path(req['sources'][0]['path'])
    path.rename(path.with_suffix('.old'))
    path.write_bytes(path.with_suffix('.old').read_bytes())
    feed(q,61)
    assert worker.run(req)['results'][0][2]=='identity'
    assert q.summary()['pending']==1
    q.close()


def test_gap_and_capacity(tmp_path, monkeypatch):
    q, req = fixture(tmp_path)
    for i in range(61):
        if not 34 <= i < 40:
            feed(q,i)
    with monkeypatch.context() as ctx:
        ctx.setattr(q, '_room', lambda *args:False)
        assert not q.ingest([('ettp-4','leaf1',123)], time.time_ns())
    assert q.summary()['status']=='paused'
    q.close()
    q = DeviceQueue(tmp_path,req)
    assert q.summary()['pending']==55 and q.summary()['status']=='paused'
    assert worker.run(req)['results'][0][2]=='written'
    assert q.recover()
    path = req['sources'][0]['path']
    rows = rrdtool.fetch(path,'AVERAGE','--start',str(BASE),'--end',str(BASE+600))[2][:60]
    assert [n+1 for n,row in enumerate(rows) if row[0] is None]==list(range(34,41))
    q.close()
    check_empty(tmp_path,req['installation_id'],True)
    assert not q.path.exists()


def test_conflicts_and_clocks(tmp_path):
    q, req = fixture(tmp_path)
    for n in [0,2,1,*range(3,31)]:
        feed(q,n)
    feed(q,30)
    q.ingest([('ettp-4','leaf1',3)], (BASE+300)*NS)
    for invalid in [None,100, time.time_ns()+60*NS]:
        q.ingest([('ettp-4','leaf1',3)], invalid)
    s = q.summary()['sources'][0]
    assert s['duplicates']==1 and s['quarantined']==2 and s['rejected']==3
    assert worker.run(req)['results'][0][2]=='written'
    assert q.summary()['sources'][0]['confirmed']==30
    q.close()
    with pytest.raises(ValueError):
        DeviceQueue(tmp_path,dict(req,installation_id='b'*32))


def test_unverified_rates():
    for rate, status in [(.5,'blocked'),(1,'restricted'),(3,'unverified'),(5,'aggregate'),(10,'native')]:
        observed = _rate([int(i*rate*NS) for i in range(31)])
        assert _classification(observed,10,0)==status


def test_mixed_interfaces_and_private_health(tmp_path):
    from gnmi_daemon import GNMIDaemon
    import json
    q,req = fixture(tmp_path, count=2)
    q.close()
    first = req['subscriptions'][0]
    other = dict(instance='ettp-40', subscription_id=5, bindings=[first['bindings'].pop()])
    req['subscriptions'].append(other)
    for sub in req['subscriptions']:
        sub.update(metrics=['in-octets'],path='/interfaces',field_mapping={
            'in-octets':sub['bindings'][0]['field']})
    # A changed binding may not claim the previous series.
    with pytest.raises(ValueError,match='mismatch'):
        DeviceQueue(tmp_path,req)
    other['bindings'][0]['generation']='f'*64
    other['bindings'][0]['local_data_id']=3
    d=GNMIDaemon(1,req,str(tmp_path))
    d.queue=DeviceQueue(tmp_path,req)
    d._instance_lookup={s['instance']:s['instance'] for s in req['subscriptions']}
    d._subscription_by_instance={s['instance']:s for s in req['subscriptions']}
    assert d.queue_notification('',[
        dict(path='/interface[name=ettp-40]/in-octets',val=42),
        dict(path='/interface[name=ettp-4]/in-octets',val=2**64-1),
        dict(path='/interface[name=ettp-44]/in-octets',val=99),
        dict(path='/interface[name=ettp-40]/speed',val=12345),
    ], BASE*NS)
    assert d.unmatched_instance_count==1
    assert [tuple(r) for r in d.queue.db.execute(
        'SELECT instance,value FROM sources JOIN readings USING(generation) ORDER BY instance'
    )]==[('ettp-4',str(2**64-1)),('ettp-40','42')]
    d.write_storage()
    data=json.loads(d.storage_file.read_text())
    assert data['queue']['pending']==2
    assert 'samples_history' not in data and 'metric_groups' not in data
    assert str(2**64-1) not in d.storage_file.read_text()
    d.queue.close()


def test_receipt_mode_requires_drained_queue(tmp_path):
    q,req=fixture(tmp_path)
    for n in range(31):
        feed(q,n)
    q.close()
    with pytest.raises(ValueError,match='drain'):
        DeviceQueue(tmp_path,dict(req,timestamp_mode='receipt'))
    assert worker.run(req)['results'][0][2]=='written'
    q=DeviceQueue(tmp_path,dict(req,timestamp_mode='receipt'))
    for n in range(31,62):
        assert q.ingest([('ettp-4','leaf1',n)],None,(BASE+10*n)*NS)
    assert q.summary()['sources'][0]['qualification']=='native'
    assert worker.run(req)['results'][0][2]=='binding'
    req['sources'][0]['timestamp_mode']='receipt'
    assert worker.run(req)['results'][0][2]=='written'
    q.close()


def test_busy_unavailable_and_unclean_restart(tmp_path):
    q,req=fixture(tmp_path)
    feed(q,0)
    q.db.close()  # abrupt exit
    q=DeviceQueue(tmp_path,req)
    assert q.summary()['unclean_restarts']==1
    assert q.summary()['pending']==1
    other=DeviceQueue(tmp_path,req,create=False)
    with other.transaction():
        assert not q.ingest([('ettp-4','leaf1',11)],BASE*NS+10*NS)
    other.close()
    assert q.summary()['status']=='paused'
    assert q.recover()
    assert q.summary()['pending']==1
    with pytest.raises(ValueError):
        q.confirm(req['sources'][0]['generation'],[1])
    with pytest.raises(ValueError):
        with q.transaction():
            q.confirm(req['sources'][0]['generation'],[2])
    q.close()


def test_drift_and_foreign_path(tmp_path):
    q,req=fixture(tmp_path)
    for i in range(31):
        feed(q,i)
    path=Path(req['sources'][0]['path'])
    path.parent.mkdir()
    path.write_text('operator history')
    assert worker.run(req)['results'][0][2]=='foreign'
    assert path.read_text()=='operator history'
    assert q.summary()['pending']==31
    for i in range(1,62):
        stamp=(BASE+300+i*30)*NS
        q.ingest([('ettp-4','leaf1',i)],stamp,stamp)
    assert q.summary()['sources'][0]['qualification']=='acknowledge'
    assert q.summary()['sources'][0]['heartbeat']==45
    assert q.summary()['pending']==92
    q.close()


@pytest.mark.parametrize('kind,accepted,rejected', [
    ('COUNTER','18446744073709551615','18446744073709551616'),
    ('GAUGE','-1.123e2','NaN'),
    ('ABSOLUTE','0','-1'),
    ('DERIVE','-9223372036854775808','-9223372036854775809')])
def test_numeric_limits(kind,accepted,rejected):
    from gnmi_queue import _number
    assert _number(accepted,kind)==accepted
    with pytest.raises(ValueError):
        _number(rejected,kind)


def test_heartbeat_before_file_and_tail_timer(tmp_path,monkeypatch):
    q,req=fixture(tmp_path)
    for i in range(31):
        feed(q,i,5)
    assert worker.run(req)['results'][0][2]==8
    assert q.summary()['pending']==31
    req['sources'][0]['heartbeat']=8
    with monkeypatch.context() as ctx:
        ctx.setattr(time,'time_ns',lambda:(BASE+151)*NS)
        assert worker.run(req)['results'][0][2]=='written'
        assert q.summary()['pending']==1
        assert worker.run(req)['results'][0][2]=='waiting'
    assert worker.run(req)['results'][0][2]=='written'
    assert q.summary()['pending']==0
    q.close()


def test_six_hour_backlog_over_target(tmp_path):
    q,req=fixture(tmp_path)
    for i in range(2221):
        feed(q,i)
    assert q.summary()['pending']==2221
    q.close()
    q=DeviceQueue(tmp_path,req)
    assert q.summary()['oldest_pending']==BASE
    for i in range(5):
        assert worker.run(req)['results'][0][2] in ('written','more')
    assert q.summary()['pending']==0
    reference(tmp_path,req['sources'][0],10,list(range(2221)))
    q.close()


def test_bounds_and_unsupported_owner(tmp_path):
    q,req=fixture(tmp_path)
    for n in range(61):
        feed(q,n)
    for bad in [dict(poller_interval=15),dict(collector_id=2),dict(host_id=0)]:
        with pytest.raises(worker.Hold):
            worker.run(dict(req,**bad))
    assert worker.run(dict(req,deadline=time.monotonic()-1))['results']==[]
    assert q.summary()['pending']==61
    q.close()


def test_live_queue_prevents_teardown(tmp_path):
    q,req=fixture(tmp_path)
    with pytest.raises(ValueError):
        check_empty(tmp_path,req['installation_id'],True)
    q.close()
    with pytest.raises(ValueError):
        check_empty(tmp_path,'f'*32,True)
    path=q.path
    path.chmod(0o644)
    with pytest.raises(ValueError):
        DeviceQueue(tmp_path,req)
    path.chmod(0o600)
    check_empty(tmp_path,req['installation_id'],device_id=1)
    assert path.exists()


def test_group_commit_failure_reconciles_each_intent(tmp_path,monkeypatch):
    import sqlite3
    q,req=fixture(tmp_path,count=3)
    for n in range(61):
        feed(q,n,count=3)
    original=worker.confirm

    def fail_first_confirmation(*args):
        original(*args)
        raise sqlite3.OperationalError('simulated commit failure')

    with monkeypatch.context() as patch:
        patch.setattr(worker,'confirm',fail_first_confirmation)
        with pytest.raises(sqlite3.OperationalError):
            worker.run(req)
    assert q.summary()['pending']==183
    assert q.db.execute('SELECT COUNT(*) FROM delivery_intent').fetchone()[0]==3
    assert [r[2] for r in worker.run(req)['results']]==['written']*3
    assert q.summary()['pending']==0
    reference(tmp_path,req['sources'][0],10,list(range(61)))
    q.close()


def test_damaged_source_does_not_block_healthy_partner(tmp_path):
    q,req=fixture(tmp_path,count=2)
    for n in range(61):
        feed(q,n,count=2)
    first=Path(req['sources'][0]['path'])
    first.parent.mkdir()
    first.write_text('retain this file')
    assert [r[2] for r in worker.run(req)['results']]==['foreign','written']
    assert q.summary()['pending']==61
    assert first.read_text()=='retain this file'
    q.close()


@pytest.mark.parametrize('step,hours', product(STEPS, (6,12,24)))
def test_archive_rotation(tmp_path, step, hours):
    """Compare high-resolution rotation and every coarser archive after 24 hours."""
    q, req = fixture(tmp_path, step=step, rate=step)
    source = req['sources'][0]
    windows = {step: hours*3600, 60: 86400, 600: 604800, 3600: 2678400}
    source['archives'] = [[width//step, length//width] for width, length in windows.items()]
    indices = list(range(86400//step + 32))
    for i in indices:
        feed(q, i, step)
    while q.summary()['pending']:
        assert worker.run(req)['results'][0][2] in ('written', 'more')
    assert q.summary()['sources'][0]['confirmed'] == len(indices)
    reference(tmp_path, source, step, indices)
    info = rrdtool.info(source['path'])
    assert len([key for key in info if key.endswith('].cf')]) == 2*len(windows)
    for index, (width, length) in enumerate(windows.items()):
        for position in (index, index + len(windows)):
            assert info[f'rra[{position}].pdp_per_row'] == width//step
            assert info[f'rra[{position}].rows'] == length//width
        end = BASE + indices[-1]*step
        for cf in ('AVERAGE', 'MAX'):
            args = (cf, '--start', str(end-length-width), '--end', str(end), '--resolution', str(width))
            assert rrdtool.fetch(source['path'], *args) == rrdtool.fetch(str(tmp_path/'control.rrd'), *args)
    q.close()
