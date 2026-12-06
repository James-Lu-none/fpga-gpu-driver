#!/usr/bin/env python3
"""Summarize bpftrace lhist output from the variant-specific dispatch scripts."""
import argparse
import csv
import json
import math
from pathlib import Path
import re
import statistics


STAGES = {
    'v1': (
        'irq_to_waking', 'waking_to_executor_wake', 'executor_wake_to_run',
        'executor_run_to_resume', 'resume_to_release', 'release',
        'release_to_unlock', 'unlock_to_next_wake', 'next_wake_to_run',
        'next_run_to_lock_acquired', 'lock_acquired_to_prepare', 'prepare',
        'dma_register_setup',
    ),
    'v2': (
        'irq_to_waking', 'waking_to_executor_wake', 'executor_wake_to_run',
        'executor_run_to_resume', 'retire', 'unlock_to_next_wake',
        'next_wake_to_run', 'next_run_to_lock_acquired', 'dma_register_setup',
    ),
    'v3': (
        'irq_to_waking', 'waking_to_worker_wake', 'worker_wake_to_run',
        'worker_run_to_resume', 'retire', 'unlock_to_publish',
        'publish_to_dequeue', 'dequeue_to_lock_attempt', 'lock_acquisition',
        'dma_register_setup',
    ),
}

HEADER = re.compile(r'^@(stage_ns\[(\d+)\]|gap_ns|prepare_ns):\s*$')
SCALAR = re.compile(r'^@(complete|incomplete|unresolved):\s*(\d+)\s*$')
NUMBER = r'-?\d+(?:\.\d+)?[KMG]?'
FINITE = re.compile(rf'^\s*\[\s*({NUMBER}),\s*({NUMBER})\)\s+({NUMBER})\b')
UNDER = re.compile(rf'^\s*\[\s*\.\.\.,\s*({NUMBER})\)\s+({NUMBER})\b')
OVER = re.compile(rf'^\s*\[\s*({NUMBER}),\s*\.\.\.\)\s+({NUMBER})\b')


def scaled_integer(value):
    """Parse bpftrace's binary K/M/G rendering (for example 125K == 128000)."""
    scale = {'K': 1024, 'M': 1024 ** 2, 'G': 1024 ** 3}
    multiplier = scale.get(value[-1], 1)
    number = value[:-1] if multiplier != 1 else value
    result = float(number) * multiplier
    if not result.is_integer():
        raise ValueError(f'Non-integral bpftrace histogram value: {value}')
    return int(result)


def parse(path):
    histograms = {}
    scalars = {}
    current = None
    for raw in path.read_text(errors='replace').splitlines():
        line = raw.strip()
        header = HEADER.match(line)
        if header:
            if header[1] == 'prepare_ns':
                current = ('stage', 12)
            else:
                current = ('stage', int(header[2])) if header[2] else ('gap', 0)
            histograms.setdefault(current, dict(bins=[], underflow=0, overflow=0))
            continue
        scalar = SCALAR.match(line)
        if scalar:
            scalars[scalar[1]] = int(scalar[2])
            current = None
            continue
        if current is None:
            continue
        finite = FINITE.match(raw)
        under = UNDER.match(raw)
        over = OVER.match(raw)
        if finite:
            lo, hi, count = map(scaled_integer, finite.groups())
            histograms[current]['bins'].append((lo, hi, count))
        elif under:
            _, count = map(scaled_integer, under.groups())
            histograms[current]['underflow'] += count
        elif over:
            _, count = map(scaled_integer, over.groups())
            histograms[current]['overflow'] += count
    return histograms, scalars


def percentile(bins, quantile, underflow=0, overflow=0):
    finite = sum(count for _, _, count in bins)
    total = finite + underflow + overflow
    if not total:
        return None
    target = quantile * total
    if target <= underflow:
        return None
    target -= underflow
    if target > finite:
        return None
    seen = 0
    for lo, hi, count in bins:
        if count and seen + count >= target:
            fraction = max(0.0, min(1.0, (target - seen) / count))
            return lo + (hi - lo) * fraction
        seen += count
    return float(bins[-1][1])


def summarize(key, histogram, name):
    bins = sorted(histogram['bins'])
    finite = sum(count for _, _, count in bins)
    under, over = histogram['underflow'], histogram['overflow']
    total = finite + under + over
    midpoints = [((lo + hi) / 2, count) for lo, hi, count in bins if count]
    mean = sum(value * count for value, count in midpoints) / finite if finite else None
    variance = (sum((value - mean) ** 2 * count for value, count in midpoints) / finite
                if finite else None)
    to_us = lambda value: value / 1000 if value is not None else None
    return dict(kind=key[0], stage=key[1] or '', name=name, samples=total,
                finite_samples=finite, underflow=under, overflow=over,
                approximate=bool(under or over),
                mean_us=mean / 1000 if mean is not None else None,
                median_us=to_us(percentile(bins, .5, under, over)),
                stddev_us=(math.sqrt(variance) / 1000 if variance is not None else None),
                p95_us=to_us(percentile(bins, .95, under, over)),
                p99_us=to_us(percentile(bins, .99, under, over)),
                min_bucket_us=(min((lo for lo, _, count in bins if count), default=None) / 1000
                               if finite else None),
                max_bucket_us=(max((hi for _, hi, count in bins if count), default=None) / 1000
                               if finite else None))


def report(variant, raw, output):
    histograms, scalars = parse(raw)
    names = STAGES[variant]
    missing = [number for number in range(1, len(names) + 1)
               if ('stage', number) not in histograms]
    if missing:
        raise ValueError(f'Missing stage histograms: {missing}')
    rows = [summarize(('stage', number), histograms['stage', number], name)
            for number, name in enumerate(names, 1)]
    if ('gap', 0) in histograms:
        rows.append(summarize(('gap', 0), histograms['gap', 0], 'dispatch_gap'))
    samples = {row['samples'] for row in rows}
    if len(samples) != 1:
        raise ValueError(f'Histogram sample counts differ: {samples}')
    if scalars.get('complete') not in (None, next(iter(samples))):
        raise ValueError(f'Complete count disagrees with histograms: {scalars}')

    output.mkdir(parents=True, exist_ok=True)
    with (output / 'dispatch-stage-summary.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    bucket = dict(stage_min_ns=0, stage_max_ns=128000, stage_step_ns=500,
                  gap_min_ns=0, gap_max_ns=512000, gap_step_ns=1000)
    if variant == 'v1':
        bucket['prepare'] = dict(min_ns=0, max_ns=1024000, step_ns=2000)
    payload = dict(variant=variant, bucket=bucket, counters=scalars, stages=rows)
    (output / 'dispatch-stage-summary.json').write_text(json.dumps(payload, indent=2) + '\n')
    lines = [f'# {variant.upper()} dispatch-stage latency distribution', '',
             'Statistics are estimated from linear-histogram buckets. Mean and standard deviation use bucket midpoints.',
             'Rows with underflow/overflow are marked approximate because values outside the configured range are censored.',
             '', '| N | Stage | Samples | Mean us | Median us | Stddev us | P95 us | P99 us | Under | Over |',
             '|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    fmt = lambda value: 'N/A' if value is None else f'{value:.3f}'
    for row in rows:
        number = row['stage'] if row['kind'] == 'stage' else 'gap'
        lines.append(f'| {number} | {row["name"]} | {row["samples"]} | '
                     f'{fmt(row["mean_us"])} | {fmt(row["median_us"])} | '
                     f'{fmt(row["stddev_us"])} | {fmt(row["p95_us"])} | '
                     f'{fmt(row["p99_us"])} | {row["underflow"]} | {row["overflow"]} |')
    (output / 'dispatch-stage-summary.md').write_text('\n'.join(lines) + '\n')
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=STAGES, required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = report(args.variant, args.input, args.output)
    print(f'PASS {args.variant}: {result["stages"][0]["samples"]} complete gaps')


if __name__ == '__main__':
    main()
