#!/usr/bin/env python3
"""Run one V1/V2/V3 workload under kernel-side dispatch lhist aggregation."""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from dma_dispatch_hist_report import report


def child_mode(argv):
    repetitions = int(argv[0])
    command = argv[1:]
    if repetitions < 1 or not command:
        raise ValueError('Invalid child workload arguments')
    for _ in range(repetitions):
        subprocess.run(command, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=('v1', 'v2', 'v3'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repetitions', type=int, default=1)
    parser.add_argument('command', nargs=argparse.REMAINDER,
                        help='workload command, conventionally after --')
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if args.repetitions < 1 or not command:
        parser.error('provide --repetitions >= 1 and a workload command after --')

    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    here = Path(__file__).resolve().parent
    bpftrace = shutil.which('bpftrace')
    if not bpftrace:
        raise RuntimeError('bpftrace is required')
    params = Path('/sys/module/fpgagpu_driver/parameters')
    expected = dict(dma_dispatch_trace='N', dma_polling='N', dma_channel_limit='1',
                    dma_coarse_locking='Y' if args.variant == 'v1' else 'N')
    actual = {name: (params / name).read_text().strip() for name in expected}
    if actual != expected:
        raise ValueError(f'Unexpected module settings for {args.variant}: {actual}; expected {expected}')
    listing = subprocess.run([bpftrace, '-l', 'kprobe:fpgagpu_dispatch_mark'],
                             capture_output=True, text=True, check=True)
    if 'fpgagpu_dispatch_mark' not in listing.stdout:
        raise RuntimeError('fpgagpu_dispatch_mark is not attachable')

    script = here / f'dma_dispatch_hist_{args.variant}.bt'
    raw = root / 'histograms.txt'
    child = [sys.executable, str(Path(__file__).resolve()), '--child',
             str(args.repetitions), *command]
    stage_bucket = dict(min=0, max=128000, step=500)
    if args.variant == 'v1':
        stage_bucket['prepare'] = dict(min=0, max=1024000, step=2000)
    metadata = dict(variant=args.variant, repetitions=args.repetitions, command=command,
                    settings=actual, script=script.name,
                    stage_bucket_ns=stage_bucket,
                    gap_bucket_ns=dict(min=0, max=512000, step=1000),
                    bpftrace=subprocess.run([bpftrace, '--version'], capture_output=True,
                                            text=True, check=True).stdout.strip())
    (root / 'metadata.json').write_text(json.dumps(metadata, indent=2) + '\n')

    trace_param = params / 'dma_dispatch_trace'
    try:
        trace_param.write_text('1\n')
        env = dict(os.environ, BPFTRACE_MAX_MAP_KEYS='4096')
        subprocess.run([bpftrace, '-q', '-o', str(raw), str(script),
                        '-c', shlex.join(child)], check=True, env=env)
    finally:
        trace_param.write_text('0\n')
    report(args.variant, raw, root)
    print(f'PASS {args.variant}: {root / "dispatch-stage-summary.md"}')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--child':
        child_mode(sys.argv[2:])
    else:
        main()
