"""Disposable local queue and RRDtool speed test, without Cacti or network activity.

Run from the checkout with the plugin venv. Uses temporary storage and real
RRDs. Avoid extrapolating desktop timings to the scheduled PHP hook.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from gnmi_queue import DeviceQueue, NS
import gnmi_queue_delivery as worker


def drain(requests, bridge):
    if bridge:
        php = Path(__file__).with_name('queue_benchmark_bridge.php')
        reply = subprocess.run(['php', str(php), sys.executable], input=json.dumps(requests),
                               text=True, stdout=subprocess.PIPE, check=True,
                               env=dict(os.environ, GNMI_BENCHMARK='disposable'))
        if reply.stdout.strip() != 'complete':
            raise RuntimeError('Incomplete PHP run')
        return
    for req in requests:
        req['deadline'] = time.monotonic()+60
        result = worker.run(req)['results']
        if len(result)!=len(req['sources']) or not all(r[2]=='written' for r in result):
            raise RuntimeError(f'Delivery failed at device {req["device_id"]}')


def benchmark(root, devices, interfaces, sample, split, periods, bridge):
    streams = devices * interfaces * 8
    if min(devices,interfaces) <= 0:
        raise ValueError("Use positive workload sizes")
    if shutil.disk_usage(root).free < streams * (250000 + periods * 300) + 2**30:
        raise SystemExit("Insufficient temporary disk headroom")
    epoch = int(time.time() // 60) * 60 - (periods+2) * sample - 300
    requests, collectors = [], []
    start = time.monotonic()
    queue_bytes = 0
    for device in range(1, devices+1):
        subscriptions, bindings, fields = [], [], []
        for interface in range(interfaces):
            instance = f'ettp-{interface}'
            sources = []
            for family in ('octets', 'packets', 'errors', 'discards'):
                for direction in ('in','out'):
                    field = direction+'_'+family
                    ds = len(bindings)+1
                    generation = f'{device:032x}{ds:032x}'
                    heartbeat = (3*sample+1)//2
                    sources.append(dict(metric_id=ds, local_data_id=ds, field=field, step=10,
                                        heartbeat=heartbeat, generation=generation))
                    fields.append((instance,field))
                    bindings.append(dict(id=ds, metric_id=ds, field=field, step=10, generation=generation,
                        heartbeat=heartbeat, type='COUNTER', min='0', max='U',
                        path=str(root/str(device)/f'{ds}.rrd'), timestamp_mode='device', explicit=0,
                        subscription_id=interface+1, instance=instance, approved=0,
                        archives=[[1,8640],[6,1440],[60,1008],[360,744]]))
            subscriptions.append(dict(subscription_id=interface+1, instance=instance, bindings=sources))
        common = dict(device_id=device, installation_id='a'*32, collector_id=1, poller_interval=300)
        config = dict(**common, subscriptions=subscriptions, queue_bytes=8388608+len(fields)*22200//sample*320)
        for offset in range(0,len(bindings),96):
            requests.append(dict(**common, version=1, host_id=device, storage=str(root),
                                 rradir=str(root), sources=bindings[offset:offset+96]))
        collectors.append((config, fields))
        q = DeviceQueue(root, config)
        try:
            for i in range(periods):
                width = 1 if split else 8
                for offset in range(0,len(fields),width):
                    batch = [(inst,field, i*sample if field.endswith(('octets','packets')) else 0)
                             for inst,field in fields[offset:offset+width]]
                    if not q.ingest(batch,(epoch+i*sample)*NS,(epoch+i*sample)*NS):
                        raise RuntimeError('Intake paused')
            queue_bytes += q.summary()['bytes']
        finally:
            q.close()
    ingest = time.monotonic()-start
    start = time.monotonic()
    drain(requests, bridge)
    elapsed = time.monotonic()-start
    for config, fields in collectors:
        q = DeviceQueue(root, config)
        try:
            for i in range(periods, periods + 300//sample):
                width = 1 if split else 8
                for offset in range(0,len(fields),width):
                    batch = [(inst,field, i*sample if field.endswith(('octets','packets')) else 0)
                             for inst,field in fields[offset:offset+width]]
                    if not q.ingest(batch,(epoch+i*sample)*NS,(epoch+i*sample)*NS):
                        raise RuntimeError('Steady intake paused')
        finally:
            q.close()
    steady_start = time.monotonic()
    drain(requests, bridge)
    steady = time.monotonic() - steady_start
    for config, _ in collectors:
        q = DeviceQueue(root, config)
        try:
            if any(s['confirmed'] != periods + 300//sample for s in q.summary()['sources']):
                raise RuntimeError('Incomplete confirmation')
        finally:
            q.close()
    print(json.dumps(dict(platform=platform.system(), cpu=platform.machine(), devices=devices,
                          interfaces=interfaces, split=split, streams=streams, sample=sample,
                          committed=(periods+300//sample)*streams, confirmed=(periods+300//sample)*streams,
                          steady_seconds=round(steady,3), queue_bytes=queue_bytes,
                          rrd_bytes=sum(f.stat().st_size for f in root.glob('*/*.rrd')),
                          intake_seconds=round(ingest,3), create_and_replay_seconds=round(elapsed,3),
                          workers=len(requests), includes_php_or_process_launch=bridge)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--devices',type=int,default=1)
    parser.add_argument('--interfaces',type=int,default=24)
    parser.add_argument('--sample',type=int,choices=[5,10],default=10)
    parser.add_argument('--split',action='store_true')
    parser.add_argument('--periods',type=int,choices=range(31,513),default=31)
    parser.add_argument('--bridge',action='store_true',
                        help='Include the PHP dispatcher, durable cursor and worker launches')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        benchmark(Path(temp).resolve(), **vars(args))
