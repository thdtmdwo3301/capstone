"""Synthetic receiver timings; no camera, user logs, network, or background app."""
import argparse
import csv
import importlib.util
import io
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from reviewer_data import FIELDS


def load_receiver(path):
    spec = importlib.util.spec_from_file_location('bench_receiver', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def record(index, sid):
    row = dict.fromkeys(FIELDS, '')
    row.update(WallTime='2026-12-01T12:00:00+09:00', ElapsedSec=str(index),
               Source='system' if index == 0 else 'vision',
               Event='SESSION_START' if index == 0 else 'HEAD_AWAY',
               Value=sid if index == 0 else 'LEFT', DurationSec='2',
               Confidence='1', ScoreContribution='0' if index == 0 else '1',
               RiskScore='1', RiskState='NORMAL', Context='synthetic benchmark',
               SessionId=sid, EventId=f'{index:032x}', EventSequence=str(index),
               Weight='1', CumulativeScore=str(index), ReviewedScore='0',
               ReviewedThrough='0', ReviewPending='0', ReviewThreshold='100')
    return row


def encode_rows(rows, header=False):
    stream = io.StringIO(newline='')
    writer = csv.DictWriter(stream, fieldnames=FIELDS)
    if header:
        writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode('utf-8-sig' if header else 'utf-8')


def run(module, root, count, seats=1):
    registry = module.SeatRegistry(root)
    states = []
    for seat in range(1, seats + 1):
        sid, client = f'{seat:032x}', f'{seat+100:032x}'
        raw = encode_rows((record(i, sid) for i in range(count)), header=True)
        packet = dict(seat=seat, client_id=client, session_id=sid, offset=0,
                      log='', frame='', results=[])
        offset = 0
        while offset < len(raw):
            chunk = module.complete_records(raw[offset:offset+module.MAX_CHUNK])
            assert chunk
            registry.receive(packet | {'offset': offset, 'log': module._pack(chunk)})
            offset += len(chunk)
        states.append((packet, offset, sid))
    heartbeats, appends = [], []
    for _ in range(6):
        start = time.perf_counter()
        for packet, offset, _ in states:
            registry.receive(packet | {'offset': offset})
        heartbeats.append((time.perf_counter() - start) * 1000)
    for batch in range(6):
        start = time.perf_counter()
        for slot, (packet, offset, sid) in enumerate(states):
            chunk = encode_rows([record(count + batch, sid)])
            registry.receive(packet | {'offset': offset, 'log': module._pack(chunk)})
            states[slot] = packet, offset + len(chunk), sid
        appends.append((time.perf_counter() - start) * 1000)
    return dict(history_rows=count, seats=seats,
                heartbeat_batch_ms=round(statistics.median(heartbeats), 3),
                append_batch_ms=round(statistics.median(appends), 3))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--module', type=Path, default=PROJECT/'proctor_link.py')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    module = load_receiver(args.module)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        results = [run(module, root/str(count), count) for count in (200, 5000, 20000)]
        results.append(run(module, root/'seven-seats', 5000, seats=7))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, indent=2), encoding='utf-8')
    print(json.dumps(results, indent=2), flush=True)
