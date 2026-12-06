#!/usr/bin/env python3
"""ABBA sync/async comparison on persistent processes, fds and page layouts."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import statistics
import struct
from contextlib import nullcontext
import subprocess
import time
from itertools import permutations

from dma_matrix_case import stop_when_idle
from dma_profile import SYSFS, parse_profile
from dma_affinity_policy import Placement, counters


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
    parser.add_argument('--dispatch-trace', action='store_true', help='Enable marker IDs only inside measured phases')
    parser.add_argument('--processes', type=int, default=1)
    parser.add_argument('--release-ablation', action='store_true',
                        help='Compare v2, v2 release-under-lock, and v3')
    parser.add_argument('--worker-yield-ablation', action='store_true',
                        help='Compare v2, v3, and v3 forced to schedule after every job')
    parser.add_argument('--affinity-plan', type=Path, help='V4: balanced V3/V4 affinity arms on identical persistent buffers')
    args = parser.parse_args()
    plan = json.loads(args.affinity_plan.read_text()) if args.affinity_plan else None
    if plan and (args.release_ablation or args.worker_yield_ablation or args.rounds != len(plan['arms'])):
        raise ValueError('Affinity plan requires one rotation per arm and no other ablation')
    if args.rounds < 2 or not 1 <= args.processes <= 64:
        raise ValueError('Require at least two balanced rounds and 1..64 processes')
    if args.release_ablation and args.worker_yield_ablation:
        raise ValueError('Select at most one ablation')
    args.output.mkdir(parents=True)
    if any(args.output.iterdir()):
        raise ValueError('Output directory must be empty')

    control = SYSFS / 'dma_profile_control'
    features = SYSFS / 'dma_profile_features'
    release_locked = Path('/sys/module/fpgagpu_driver/parameters/dma_sync_release_locked')
    worker_yield = Path('/sys/module/fpgagpu_driver/parameters/dma_worker_yield_each')
    trace_param = Path('/sys/module/fpgagpu_driver/parameters/dma_dispatch_trace')
    original_trace = trace_param.read_text() if trace_param.exists() else None
    if args.dispatch_trace and original_trace is None:
        raise ValueError('Missing diagnostic dispatch marker parameter')
    original_features = features.read_text()
    original_release_locked = release_locked.read_text()
    original_worker_yield = worker_yield.read_text()
    helpers = []
    for index in range(args.processes):
        stderr = (args.output / f'stderr-{index}.log').open('w')
        process = subprocess.Popen([str(Path(__file__).with_name('benchmark_dma_reuse'))],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=stderr, text=True, bufsize=1)
        helpers.append((process, stderr))
        if plan:
            os.sched_setaffinity(process.pid, set(plan['caller_cpus']))
    active = False
    rows = []
    try:
        ready = [json.loads(process.stdout.readline()) for process, _ in helpers]
        if any(item.get('stage') != 'ready' for item in ready):
            raise ValueError(f'Invalid helper handshake: {ready}')
        if len({(item['bytes'], item['operations']) for item in ready}) != 1:
            raise ValueError('Helpers disagree on workload')
        features.write_text('4\n')
        initial_shape = [pagemap_shape(item['pid'], item['buffer_addr'], item['bytes'])
                         for item in ready]
        metadata = dict(ready=ready, initial_pagemap=initial_shape, processes=args.processes,
                        rounds=args.rounds, dispatch_trace=args.dispatch_trace, release_ablation=args.release_ablation,
                        worker_yield_ablation=args.worker_yield_ablation,
                        affinity_plan=plan,
                        order=('rotated affinity arms' if plan else 'all six permutations of v2/v2locked/v3d1'
                               if args.release_ablation else
                               'all six permutations of v2/v3d1/v3yield'
                               if args.worker_yield_ablation else
                               'odd S-A-A-S; even A-S-S-A'))
        (args.output / 'metadata.json').write_text(json.dumps(metadata, indent=2) + '\n')

        for rnd in range(1, args.rounds + 1):
            if plan:
                arms=plan['arms']
                order=arms[(rnd-1):]+arms[:(rnd-1)]
            elif args.release_ablation:
                order = tuple(permutations(('v2', 'v2locked', 'v3d1')))[(rnd - 1) % 6]
            elif args.worker_yield_ablation:
                order = tuple(permutations(('v2', 'v3d1', 'v3yield')))[(rnd - 1) % 6]
            else:
                order = ('v2', 'v3d1', 'v3d1', 'v2') if rnd % 2 else ('v3d1', 'v2', 'v2', 'v3d1')
            for position, variant in enumerate(order, 1):
                placement=variant if plan else None
                if plan:
                    variant='v2' if placement in ('v1','v2') else 'v3d1'
                shapes = [pagemap_shape(item['pid'], item['buffer_addr'], item['bytes'])
                          for item in ready]
                combined_hash = hashlib.sha256(''.join(
                    shape['pagemap_sha256'] for shape in shapes).encode()).hexdigest()
                release_locked.write_text('1\n' if variant == 'v2locked' else '0\n')
                worker_yield.write_text('1\n' if variant == 'v3yield' else '0\n')
                with Placement(plan,placement) if plan else nullcontext():
                    before=counters([p.pid for p,_ in helpers]) if plan else None
                    if args.dispatch_trace:
                        trace_param.write_text('1\n')
                    control.write_text('1\n')
                    active = True
                    start = time.monotonic_ns()
                    for process, _ in helpers:
                        process.stdin.write({'v2': 'S', 'v2locked': 'L', 'v3d1': 'A',
                                             'v3yield': 'Y'}[variant] + '\n')
                        process.stdin.flush()
                    results = [json.loads(process.stdout.readline()) for process, _ in helpers]
                    end = time.monotonic_ns()
                    if args.dispatch_trace:
                        trace_param.write_text('0\n')
                    after=counters([p.pid for p,_ in helpers]) if plan else None
                    if plan:
                        stop_when_idle(control)
                        active=False
                if any(result.get('stage') != 'done' or result.get('variant') != variant or
                       result.get('error') for result in results):
                    raise ValueError(f'Invalid helper result: {results}')
                if not plan:
                    stop_when_idle(control)
                    active = False
                raw = (SYSFS / 'dma_profile').read_text()
                label = f'r{rnd}-p{position}-{placement or variant}'
                if plan:
                    (args.output / f'{label}.counters.json').write_text(json.dumps(dict(before=before,after=after),indent=2)+'\n')
                (args.output / f'{label}.profile').write_text(raw)
                profile = parse_profile(raw, False)
                engine = profile['engines']['h2c']
                operations = sum(result['operations'] for result in results)
                if profile.get('schema') != 3 or engine['n'] != operations:
                    raise ValueError('Wrong PMON/SG transfer count')
                rows.append(dict(round=rnd, position=position, variant=variant,
                                 placement=placement or '',
                                 caller_cpu_s=(after['caller_ticks']-before['caller_ticks'])/os.sysconf('SC_CLK_TCK') if plan else '',
                                 start_ns=start, end_ns=end,
                                 operations=operations, wall_ms=(end - start) / 1e6,
                                 helper_wall_min_ms=min(result['wall_ns'] for result in results) / 1e6,
                                 helper_wall_max_ms=max(result['wall_ns'] for result in results) / 1e6,
                                 cycles_op=engine['cycles'] / engine['n'],
                                 run_duty_pct=100 * engine['run_active_ratio'],
                                 beats_op=engine['beats'] / engine['n'],
                                 pages_op=engine['pages'] / engine['n'],
                                 orig_nents_op=engine['orig_nents'] / engine['n'],
                                 mapped_nents_op=engine['mapped_nents'] / engine['n'],
                                 mapped_nents_min=engine['mapped_nents_min'],
                                 mapped_nents_max=engine['mapped_nents_max'],
                                 pfn_visible=all(shape['pfn_visible'] for shape in shapes),
                                 physical_runs=sum(shape['physical_runs'] for shape in shapes)
                                 if all(shape['physical_runs'] is not None for shape in shapes) else None,
                                 pagemap_sha256=combined_hash))
                write_csv(args.output / 'dma-reuse-runs.csv', rows)

        for process, _ in helpers:
            process.stdin.write('Q\n')
            process.stdin.flush()
        if any(process.wait(timeout=15) for process, _ in helpers):
            raise ValueError('Reuse helper failed')
        if plan:
            return  # Dedicated affinity report consumes phase CSV and raw counters.
        variants = (('v2', 'v2locked', 'v3d1') if args.release_ablation else
                    ('v2', 'v3d1', 'v3yield') if args.worker_yield_ablation else
                    ('v2', 'v3d1'))
        by = {variant: [row for row in rows if row['variant'] == variant]
              for variant in variants}
        summary = []
        for variant, group in by.items():
            summary.append(dict(variant=variant, n=len(group),
                                wall_ms=statistics.median(row['wall_ms'] for row in group),
                                cycles_op=statistics.median(row['cycles_op'] for row in group),
                                run_duty_pct=statistics.median(row['run_duty_pct'] for row in group),
                                mapped_nents_op=statistics.median(row['mapped_nents_op'] for row in group),
                                physical_runs=statistics.median(row['physical_runs'] for row in group)
                                if all(row['physical_runs'] is not None for row in group) else None))
        write_csv(args.output / 'dma-reuse-summary.csv', summary)
        by_summary = {row['variant']: row for row in summary}
        base, async_row = by_summary['v2'], by_summary['v3d1']
        lines = ['# Same-buffer DMA sync/async ABBA experiment', '',
                 f'{args.processes} persistent processes, one fd and one mlocked '
                 f'{ready[0]["bytes"]}-byte buffer each; {ready[0]["operations"]} H2C operations '
                 f'per process/phase; {len(rows)} phases.', '',
                 '| Variant | N | Median wall ms | Median RUN cycles/op | RUN duty % | Median mapped SG/op |',
                 '|---|---:|---:|---:|---:|---:|']
        for row in summary:
            lines.append(f'| {row["variant"]} | {row["n"]} | {row["wall_ms"]:.3f} | '
                         f'{row["cycles_op"]:.3f} | {row["run_duty_pct"]:.3f} | '
                         f'{row["mapped_nents_op"]:.3f} |')
        lines += ['', f'v3/v2 wall ratio: {async_row["wall_ms"] / base["wall_ms"]:.6f}',
                  f'v3/v2 RUN-cycle ratio: {async_row["cycles_op"] / base["cycles_op"]:.6f}',
                  'Raw phase profiles and pagemap hashes are retained in the artifact.']
        if args.release_ablation:
            locked = by_summary['v2locked']
            lines += [f'v2locked/v2 wall ratio: {locked["wall_ms"] / base["wall_ms"]:.6f}',
                      f'v2locked/v2 RUN-cycle ratio: {locked["cycles_op"] / base["cycles_op"]:.6f}']
        if args.worker_yield_ablation:
            yielded = by_summary['v3yield']
            lines += [f'v3yield/v2 wall ratio: {yielded["wall_ms"] / base["wall_ms"]:.6f}',
                      f'v3yield/v2 RUN-cycle ratio: {yielded["cycles_op"] / base["cycles_op"]:.6f}']
        (args.output / 'dma-reuse-summary.md').write_text('\n'.join(lines) + '\n')
    finally:
        if active:
            stop_when_idle(control)
        if original_trace is not None:
            trace_param.write_text(original_trace)
        features.write_text(original_features)
        release_locked.write_text(original_release_locked)
        worker_yield.write_text(original_worker_yield)
        for process, stderr in helpers:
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
