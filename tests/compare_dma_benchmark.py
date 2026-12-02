#!/usr/bin/env python3
"""Compare identical sync, async-depth1 and async-depth4 board workloads."""
import argparse
import csv
import math
from pathlib import Path

VARIANTS = {'sync': ('sync', 1), 'async-depth1': ('async', 1), 'async-depth4': ('async', 4)}
CASES = {'h2c', 'c2h', 'h2c-contended', 'c2h-contended', 'duplex'}
EXPECTED = {(case, size) for case in CASES for size in (4096, 65536, 1048576, 8388608)}


def load(path, mode, depth):
    rows = {}
    with path.open() as stream:
        for row in csv.DictReader(stream):
            key = row['case'], int(row['bytes'])
            if key in rows or key not in EXPECTED:
                raise ValueError(f'Duplicate/unexpected workload: {path}: {key}')
            if row['mode'] != mode or int(row['queue_depth']) != depth:
                raise ValueError(f'Wrong mode/depth: {path}')
            if int(row['live_requests']) != 0:
                raise ValueError(f'Unreleased DMA requests: {path}')
            for field in ('mib_per_s', 'latency_p50_us', 'latency_p95_us'):
                value = float(row[field])
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(f'Invalid {field}: {path}')
            rows[key] = row
    if rows.keys() != EXPECTED:
        raise ValueError(f'Incomplete benchmark matrix: {path}')
    return rows


def compare(directory):
    data = {name: load(directory / f'dma-benchmark-{name}.csv', *variant)
            for name, variant in VARIANTS.items()}
    output = []
    for key in sorted(EXPECTED, key=lambda key: (key[1], key[0])):
        rows = [data[name][key] for name in VARIANTS]
        if len({(r['workers'], r['iterations'], r['operations']) for r in rows}) != 1:
            raise ValueError(f'Incomparable sample counts: {key}')
        sync, one, four = (float(row['mib_per_s']) for row in rows)
        output.append({'case': key[0], 'bytes': key[1], 'sync_mib_s': sync,
                       'async_depth1_mib_s': one, 'async_depth4_mib_s': four,
                       'depth1_change_pct': (one / sync - 1) * 100,
                       'depth4_change_pct': (four / sync - 1) * 100})
    with (directory / 'dma-benchmark-comparison.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=output[0].keys())
        writer.writeheader()
        writer.writerows(output)
    lines = ['## DMA benchmark comparison', '',
             '| Case | Bytes | Sync MiB/s | Async d1 | Async d4 | d4 vs sync |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    for row in output:
        lines.append(f'| {row["case"]} | {row["bytes"]} | {row["sync_mib_s"]:.2f} | '
                     f'{row["async_depth1_mib_s"]:.2f} | {row["async_depth4_mib_s"]:.2f} | '
                     f'{row["depth4_change_pct"]:+.1f}% |')
    lines += ['', 'Performance is observational, with no speed threshold. Duplex sums both directions.',
              'Async latency includes queueing through result collection; sync latency spans one ioctl.',
              'Process CPU time excludes async kernel-worker CPU; it is not a total CPU comparison.']
    (directory / 'dma-benchmark-comparison.md').write_text('\n'.join(lines) + '\n')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(f'PASS: compared {len(compare(parser.parse_args().directory))} workloads')
