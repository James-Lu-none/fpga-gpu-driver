#!/usr/bin/env python3
"""Fixed-byte strong-scaling matrix; each workload has bare and profiled passes."""
import argparse
import gzip
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import platform
import random
import signal
import time

from dma_matrix_case import run_cell
from dma_diagnostics import policy_settings
from dma_matrix_report import report
from dma_profile import FEATURES, SYSFS


def integers(text):
    values = [int(value, 0) for value in text.split(',')]
    if not values or len(values) != len(set(values)) or min(values) < 1:
        raise argparse.ArgumentTypeError('Expected unique positive comma-separated integers')
    return values


def build_cells(args):
    cells = []
    legacy = getattr(args, 'legacy_sync', False)
    variants = [] if getattr(args, 'async_only', False) else [('sync', 1)]
    if not legacy and not getattr(args, 'sync_only', False):
        variants += [('async', depth) for depth in args.depths]
    modes = [] if legacy or getattr(args, 'bare_only', False) else getattr(args, 'profile_modes', ['all'])
    for size in args.sizes:
        processes = args.processes + (args.extra_processes if size <= args.extra_max_bytes else [])
        for count, mode, (interface, depth), repeat in itertools.product(
                processes, args.modes, variants, range(args.repeats)):
            unit = count * size
            operations = getattr(args, 'operations_per_process', None)
            total = unit * operations if operations is not None else args.total_bytes
            if total % unit or total < unit or (mode == 'duplex' and (total // unit) % 2):
                raise ValueError(f'Fixed byte budget cannot give equal work: P={count}, bytes={size}, mode={mode}')
            if total > 16 * 1024 ** 3 or total // size > 16 * 1024 ** 2:
                raise ValueError('Matrix cell exceeds native byte/sample bounds')
            for profile_mode in ['bare', *modes]:
                cells.append(dict(processes=count, bytes=size, mode=mode, interface=interface,
                                  depth=depth, repeat=repeat, profiled=profile_mode != 'bare', profile_mode=profile_mode, total_bytes=total,
                                  operations_per_process=total // unit, legacy_sync=legacy,
                                  warmup=getattr(args, 'warmup', 4),
                                  sample_series=bool(getattr(args, 'diagnostic_series', False) and profile_mode != 'bare')))
    # Randomize matched pairs while keeping both passes of a workload together.
    paired = not (legacy or getattr(args, 'bare_only', False))
    stride = 1 + len(modes) if paired else 1
    pairs = [cells[i:i + stride] for i in range(0, len(cells), stride)]
    rng = random.Random(args.seed)
    rng.shuffle(pairs)
    for pair in pairs:
        rng.shuffle(pair)
    return [cell for pair in pairs for cell in pair]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--processes', type=integers, default=integers('1,2,4,8,16'))
    parser.add_argument('--extra-processes', type=integers, default=[])
    parser.add_argument('--extra-max-bytes', type=int, default=4096)
    parser.add_argument('--sizes', type=integers, default=integers('256,4096,1048576'))
    parser.add_argument('--depths', type=integers, default=integers('1,8,64'))
    parser.add_argument('--modes', nargs='+', choices=['h2c', 'c2h', 'duplex'], default=['h2c', 'c2h', 'duplex'])
    work = parser.add_mutually_exclusive_group()
    work.add_argument('--total-bytes', type=int, default=32 * 1024 * 1024)
    work.add_argument('--operations-per-process', type=int)
    parser.add_argument('--profile-modes', nargs='+', choices=list(FEATURES), default=['all'])
    parser.add_argument('--bare-only', action='store_true')
    interfaces = parser.add_mutually_exclusive_group()
    interfaces.add_argument('--sync-only', action='store_true', help='Run only sync calls with current profiling-capable KMD')
    interfaces.add_argument('--async-only', action='store_true', help='Run only async calls at the selected depths')
    parser.add_argument('--warmup', type=int, default=4, help='Unmeasured warmup operations per process')
    parser.add_argument('--diagnostic-series', action='store_true',
                        help='Sample CPU/DMA state only during profiled cells')
    parser.add_argument('--legacy-sync', action='store_true', help='Historical sync-only KMD without profiling/async stats')
    parser.add_argument('--repeats', type=int, default=1)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--case-timeout', type=float, default=180)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if args.async_only and args.legacy_sync:
        parser.error('Historical KMD does not support async')
    if not 0 <= args.warmup <= 1000:
        parser.error('Invalid warmup count')
    if args.diagnostic_series and (args.bare_only or args.legacy_sync):
        parser.error('Diagnostic sampling requires a profiled pass')
    if (max(args.processes + args.extra_processes) > 64 or max(args.depths) > 64 or
            set(args.processes) & set(args.extra_processes) or args.repeats < 1 or
            args.repeats > 10 or args.case_timeout <= 0 or args.total_bytes < 1 or
            args.total_bytes > 16 * 1024 * 1024 * 1024 or len(args.modes) != len(set(args.modes)) or len(args.profile_modes) != len(set(args.profile_modes)) or
            args.operations_per_process is not None and args.operations_per_process < 1 or
            any(size < 64 or size % 64 or size > 8 * 1024 * 1024 for size in args.sizes) or
            any(args.total_bytes // size > 16 * 1024 * 1024 for size in args.sizes)):
        parser.error('Invalid process/depth/size/repetition/sample bounds')
    cells = build_cells(args)
    if args.operations_per_process is not None:
        args.total_bytes = None  # Per-cell bytes vary with N, M and request size.
    if args.dry_run:
        print(json.dumps({'planned_cells': len(cells), 'cells': cells}, indent=2))
        return
    if not args.legacy_sync and not (SYSFS / 'dma_profile_control').exists():
        parser.error('Load the profiling-capable KMD before running the matrix')
    polling_param = Path('/sys/module/fpgagpu_driver/parameters/dma_polling')
    polling = polling_param.exists() and polling_param.read_text().strip() == 'Y'
    if polling and (not args.sync_only or args.legacy_sync):
        parser.error('Polling ablation requires --sync-only on the current KMD')
    for cell in cells:
        cell['polling'] = polling
    if args.output.exists() and any(args.output.iterdir()):
        parser.error('Output directory must be empty; preserve earlier measurements')
    args.output.mkdir(parents=True, exist_ok=True)
    metadata = dict(started_utc=datetime.now(timezone.utc).isoformat(), kernel=platform.release(),
                    architecture=platform.machine(), logical_cpus=os.cpu_count(),
                    affinity=sorted(os.sched_getaffinity(0)), clock_ticks_per_second=os.sysconf('SC_CLK_TCK'),
                    config={key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()},
                    planned_cells=len(cells), cpu0_governor=None, completed_cells=0)
    cpuinfo = Path('/proc/cpuinfo').read_text()
    for name in ('dma_coarse_locking', 'dma_channel_limit', 'dma_polling'):
        parameter = Path('/sys/module/fpgagpu_driver/parameters') / name
        metadata[name] = parameter.read_text().strip() if parameter.exists() else None
    metadata['cpu_policy_settings'] = policy_settings()
    metadata['hypervisor_cpu_flag'] = 'hypervisor' in cpuinfo
    metadata['kernel_accounting_config'] = None
    for config_path in (Path('/proc/config.gz'), Path('/boot/config-' + platform.release())):
        try:
            config_text = (gzip.open(config_path, 'rt').read() if config_path.suffix == '.gz'
                           else config_path.read_text())
        except OSError:
            continue
        metadata['kernel_accounting_config'] = {key: key + '=y' in config_text for key in
            ('CONFIG_SCHEDSTATS', 'CONFIG_IRQ_TIME_ACCOUNTING', 'CONFIG_VIRT_CPU_ACCOUNTING_GEN')}
        break
    for name in ('sys_vendor', 'product_name'):
        path = Path('/sys/class/dmi/id') / name
        metadata['dmi_' + name] = path.read_text().strip() if path.exists() else None
    governor = Path('/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor')
    if governor.exists():
        metadata['cpu0_governor'] = governor.read_text().strip()
    meta_path = args.output / 'metadata.json'
    meta_path.write_text(json.dumps(metadata, indent=2) + '\n')
    executable = Path(__file__).resolve().parent / 'benchmark_dma_process'
    results = []
    with (args.output / 'results.jsonl').open('w') as stream:
        for index, cell in enumerate(cells):
            label = f'{index:04d}-p{cell["processes"]}-b{cell["bytes"]}-{cell["mode"]}-{cell["interface"]}-d{cell["depth"]}-{cell["profile_mode"]}'
            start = time.monotonic()
            result = run_cell(cell, args.output / label, executable, args.case_timeout)
            results.append(result)
            stream.write(json.dumps(result) + '\n')
            stream.flush()
            metadata['completed_cells'] = index + 1
            meta_path.write_text(json.dumps(metadata, indent=2) + '\n')
            print(f'PASS [{index + 1}/{len(cells)}] {label}: {result["aggregate_mib_s"]:.2f} MiB/s '
                  f'p95={result["latency_p95_ns"] / 1000:.2f} us ({time.monotonic() - start:.1f}s)', flush=True)
    report(args.output, results)
    print(f'PASS: {len(cells)} fixed-byte matrix cells; reports: {args.output}', flush=True)


if __name__ == '__main__':
    def terminate(signum, frame):
        raise KeyboardInterrupt('Matrix interrupted; retire child DMA before exiting')
    signal.signal(signal.SIGTERM, terminate)
    main()
