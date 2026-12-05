#!/usr/bin/env python3
"""Hardware smoke check for isolated feature modes and error-path memory cleanup."""
import errno
import json
from pathlib import Path
import subprocess

from dma_profile import FEATURES, SYSFS, parse_profile
from dma_matrix_case import stop_when_idle


def main():
    control = SYSFS / 'dma_profile_control'
    feature_control = SYSFS / 'dma_profile_features'
    original_features = feature_control.read_text()
    schedstats = Path('/proc/sys/kernel/sched_schedstats')
    previous = schedstats.read_text().strip() if schedstats.exists() else None
    enabled = False
    try:
        for mode in ('all', 'pmon', 'memory'):
            if previous is not None:
                schedstats.write_text('1\n' if FEATURES[mode] & 2 else previous + '\n')
            feature_control.write_text(str(FEATURES[mode]) + '\n')
            control.write_text('1\n')
            enabled = True
            try:
                feature_control.write_text('4\n')
            except OSError as error:
                if error.errno != errno.EBUSY:
                    raise
            else:
                raise ValueError('Feature mask changed during an active epoch')
            if mode == 'all':
                command = ['./test_dma']
            elif mode == 'memory':
                # Includes failed pinning, WAIT retries, timeout and close/cancel.
                command = ['./test_dma_async']
            else:
                command = ['./benchmark_dma_process', '--processes', '2', '--bytes', '4096',
                           '--total-bytes', '1048576', '--mode', 'duplex', '--async', '--depth', '8']
            subprocess.run(command, check=True, timeout=90)
            if mode == 'all':
                # Async workers serialize their own engine and need not contend.
                # Oversubscribe physical engines with synchronous callers instead.
                subprocess.run(['./benchmark_dma_process', '--processes', '8', '--bytes', '8388608',
                                '--total-bytes', '67108864', '--mode', 'h2c'],
                               check=True, timeout=90)
            stop_when_idle(control)
            enabled = False
            profile = parse_profile((SYSFS / 'dma_profile').read_text(), previous is not None,
                                    None,
                                    (SYSFS / 'dma_memory').read_text())
            if FEATURES[mode] & 4:
                if profile.get('schema') != 3:
                    raise ValueError('PMON profile does not expose SG shape schema 3')
                measured = [engine for engine in profile['engines'].values() if engine['n']]
                if not measured or not all(engine['mapped_nents'] for engine in measured):
                    raise ValueError('No mapped SG segments were measured')
            if mode == 'all':
                if not all(profile['engines'][name]['n'] for name in ('h2c', 'c2h')):
                    raise ValueError('No hardware transfers were measured')
            if FEATURES[mode] & 8:
                if not profile['memory']['resources']['descriptor_bytes']['peak']:
                    raise ValueError('No descriptor memory was measured')
            print(json.dumps(dict(mode=mode, profile=profile), indent=2))
            print(f'PASS: {mode} feature isolation and resource cleanup')
    finally:
        if enabled:
            stop_when_idle(control)
        feature_control.write_text(original_features)
        if previous is not None:
            schedstats.write_text(previous + '\n')


if __name__ == '__main__':
    main()
