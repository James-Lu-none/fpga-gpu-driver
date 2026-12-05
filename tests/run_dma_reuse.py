#!/usr/bin/env python3
"""ABBA sync/async comparison on one process, fd, buffer and page layout."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import statistics
import struct
import subprocess

from dma_matrix_case import stop_when_idle
from dma_profile import SYSFS, parse_profile


def pagemap_shape(pid, address, size):
    page = os.sysconf('SC_PAGE_SIZE')
    count = (size + page - 1) // page
    with open(f'/proc/{pid}/pagemap', 'rb', buffering=0) as stream:
        raw = os.pread(stream.fileno(), count * 8, address // page * 8)
    if len(raw) != count * 8:
        raise ValueError('Short pagemap read')
    entries = struct.unpack(f'{count}Q', raw)
    if any(not value >> 63 & 1 for value in entries):
        raise ValueError('Benchmark buffer has a non-present page')
    pfns = [value & ((1 << 55) - 1) for value in entries]
    visible = any(pfns)
    runs = None if not visible else 1 + sum(right != left + 1 for left, right in zip(pfns, pfns[1:]))
    digest = hashlib.sha256(raw).hexdigest()
    return dict(present_pages=count, pfn_visible=visible, physical_runs=runs, pagemap_sha256=digest)


def write_csv(path, rows):
    with path.open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=4)
    args = parser.parse_args()
    if args.rounds < 2:
        raise ValueError('At least two balanced rounds are required')
    args.output.mkdir(parents=True)
    if any(args.output.iterdir()):
        raise ValueError('Output directory must be empty')

    control = SYSFS / 'dma_profile_control'
    features = SYSFS / 'dma_profile_features'
    original_features = features.read_text()
    stderr = (args.output / 'stderr.log').open('w')
    process = subprocess.Popen([str(Path(__file__).with_name('benchmark_dma_reuse'))],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=stderr, text=True, bufsize=1)
    active = False
    rows = []
    try:
        ready = json.loads(process.stdout.readline())
        if ready.get('stage') != 'ready':
            raise ValueError(f'Invalid helper handshake: {ready}')
        features.write_text('4\n')
        initial_shape = pagemap_shape(ready['pid'], ready['buffer_addr'], ready['bytes'])
        metadata = dict(ready=ready, initial_pagemap=initial_shape, rounds=args.rounds,
                        order='odd S-A-A-S; even A-S-S-A')
        (args.output / 'metadata.json').write_text(json.dumps(metadata, indent=2) + '\n')

        for rnd in range(1, args.rounds + 1):
            order = ('v2', 'v3d1', 'v3d1', 'v2') if rnd % 2 else ('v3d1', 'v2', 'v2', 'v3d1')
            for position, variant in enumerate(order, 1):
                shape = pagemap_shape(ready['pid'], ready['buffer_addr'], ready['bytes'])
                control.write_text('1\n')
                active = True
                process.stdin.write(('A' if variant == 'v3d1' else 'S') + '\n')
                process.stdin.flush()
                result = json.loads(process.stdout.readline())
                if result.get('stage') != 'done' or result.get('variant') != variant or result.get('error'):
                    raise ValueError(f'Invalid helper result: {result}')
                stop_when_idle(control)
                active = False
                raw = (SYSFS / 'dma_profile').read_text()
                label = f'r{rnd}-p{position}-{variant}'
                (args.output / f'{label}.profile').write_text(raw)
                profile = parse_profile(raw, False)
                engine = profile['engines']['h2c']
                if profile.get('schema') != 3 or engine['n'] != result['operations']:
                    raise ValueError('Wrong PMON/SG transfer count')
                rows.append(dict(round=rnd, position=position, variant=variant,
                                 wall_ms=result['wall_ns'] / 1e6,
                                 cycles_op=engine['cycles'] / engine['n'],
                                 beats_op=engine['beats'] / engine['n'],
                                 pages_op=engine['pages'] / engine['n'],
                                 orig_nents_op=engine['orig_nents'] / engine['n'],
                                 mapped_nents_op=engine['mapped_nents'] / engine['n'],
                                 mapped_nents_min=engine['mapped_nents_min'],
                                 mapped_nents_max=engine['mapped_nents_max'],
                                 pfn_visible=shape['pfn_visible'],
                                 physical_runs=shape['physical_runs'],
                                 pagemap_sha256=shape['pagemap_sha256']))
                write_csv(args.output / 'dma-reuse-runs.csv', rows)

        process.stdin.write('Q\n')
        process.stdin.flush()
        if process.wait(timeout=15):
            raise ValueError('Reuse helper failed')
        by = {variant: [row for row in rows if row['variant'] == variant]
              for variant in ('v2', 'v3d1')}
        summary = []
        for variant, group in by.items():
            summary.append(dict(variant=variant, n=len(group),
                                wall_ms=statistics.median(row['wall_ms'] for row in group),
                                cycles_op=statistics.median(row['cycles_op'] for row in group),
                                mapped_nents_op=statistics.median(row['mapped_nents_op'] for row in group),
                                physical_runs=statistics.median(row['physical_runs'] for row in group)
                                if all(row['physical_runs'] is not None for row in group) else None))
        write_csv(args.output / 'dma-reuse-summary.csv', summary)
        base, async_row = summary
        lines = ['# Same-buffer DMA sync/async ABBA experiment', '',
                 f'One process, one fd, one mlocked {ready["bytes"]}-byte buffer; '
                 f'{ready["operations"]} H2C operations per phase; {len(rows)} phases.', '',
                 '| Variant | N | Median wall ms | Median RUN cycles/op | Median mapped SG/op |',
                 '|---|---:|---:|---:|---:|']
        for row in summary:
            lines.append(f'| {row["variant"]} | {row["n"]} | {row["wall_ms"]:.3f} | '
                         f'{row["cycles_op"]:.3f} | {row["mapped_nents_op"]:.3f} |')
        lines += ['', f'v3/v2 wall ratio: {async_row["wall_ms"] / base["wall_ms"]:.6f}',
                  f'v3/v2 RUN-cycle ratio: {async_row["cycles_op"] / base["cycles_op"]:.6f}',
                  'Raw phase profiles and pagemap hashes are retained in the artifact.']
        (args.output / 'dma-reuse-summary.md').write_text('\n'.join(lines) + '\n')
    finally:
        if active:
            stop_when_idle(control)
        features.write_text(original_features)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        stderr.close()


if __name__ == '__main__':
    main()
