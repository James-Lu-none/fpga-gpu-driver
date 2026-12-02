#!/usr/bin/env python3
"""Hardware smoke check for native contention probes and XDMA AUTO counters."""
import json
from pathlib import Path
import subprocess

from dma_profile import SYSFS, parse_profile


def main():
    control = SYSFS / 'dma_profile_control'
    schedstats = Path('/proc/sys/kernel/sched_schedstats')
    previous = schedstats.read_text().strip() if schedstats.exists() else None
    enabled = False
    try:
        if previous is not None:
            schedstats.write_text('1\n')
        control.write_text('1\n')
        enabled = True
        subprocess.run(['./test_dma'], check=True, timeout=60)
        control.write_text('0\n')
        enabled = False
        text = (SYSFS / 'dma_profile').read_text()
        profile = parse_profile(text, previous is not None)
        if not all(profile['engines'][name]['n'] for name in ('h2c', 'c2h')):
            raise ValueError('No hardware transfers were measured')
        if not sum(profile['locks'][f'engine_{name}']['n'] for name in ('h2c', 'c2h')):
            raise ValueError('Concurrent DMA did not exercise engine-mutex tracing')
        print(json.dumps(profile, indent=2))
        print('PASS: PMON, kernel stages and native mutex contention verified')
    finally:
        if enabled:
            control.write_text('0\n')
        if previous is not None:
            schedstats.write_text(previous + '\n')


if __name__ == '__main__':
    main()
