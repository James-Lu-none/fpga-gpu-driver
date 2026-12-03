#!/usr/bin/env python3
"""Board correctness tests for manual DFS, shared MSI, and removal during WAIT."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import errno
import json
import os
import select
from pathlib import Path
import subprocess
import sys
import threading
import time

DEVICE = Path('/sys/class/fpgagpu_class/fpgagpu0')
DROP = Path('/sys/module/fpgagpu_driver/parameters/frequency_drop_wakeup')
DRIVER = Path('/sys/bus/pci/drivers/fpgagpu')


def status():
    fields = (DEVICE / 'gpc_frequency_status').read_text().split()
    result = dict(field.split('=', 1) for field in fields)
    if len(result) != len(fields):
        raise ValueError('Duplicate frequency fields')
    return {key: int(value, 0) for key, value in result.items()}


def write_rate(hz):
    data = (str(hz) + '\n').encode()
    # A buffered stream may retry a failed flush during close(), masking the
    # first errno with the driver's intentional rejection of a second request.
    fd = os.open(DEVICE / 'gpc_frequency_hz', os.O_WRONLY | os.O_CLOEXEC)
    try:
        if os.write(fd, data) != len(data):
            raise OSError(errno.EIO, 'Short frequency command write')
    finally:
        os.close(fd)


def rejected(value, expected):
    try:
        write_rate(value)
    except OSError as error:
        if error.errno != expected:
            raise
    else:
        raise AssertionError(f'Unexpectedly accepted {value}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--allow-unsupported', action='store_true')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    first = status()
    if not first['supported']:
        if args.allow_unsupported:
            print('SKIP: bitstream has no manual frequency capability')
            return
        raise RuntimeError('Require the frequency-scaling bitstream, not a fixed-clock image')
    original = first['current_hz']
    if original not in (62500000, 125000000):
        raise RuntimeError('Device has no confirmed operating frequency')
    records = []
    pci = (DEVICE / 'device').resolve().name

    def change(hz):
        before = status()
        start = time.monotonic_ns()
        write_rate(hz)
        elapsed = time.monotonic_ns() - start
        after = status()
        changed = before['current_hz'] != hz
        if (after['current_hz'] != hz or after['target_hz'] != hz or after['status'] & 15 != 2 or
                after['driver_failed'] or after['seq'] != (before['seq'] + 1) % 2**32 or
                after['irq_completions'] != before['irq_completions'] + 1 or
                after['failures'] != before['failures'] or
                after['transitions'] != (before['transitions'] + changed) % 2**32):
            raise AssertionError(f'Invalid frequency completion: {before} -> {after}')
        if changed:
            expected = 128 if hz == 62500000 else 256
            if abs(after['measured_edges'] - expected) > 4:
                raise AssertionError('Selected rate was not measured on the GPC clock')
        records.append({'requested_hz': hz, 'store_start_ns': start, 'store_wall_ns': elapsed, 'before': before, 'after': after})

    def run_kernel(name, label):
        with (args.output / (label + '.log')).open('w') as log:
            subprocess.run(['./' + name], stdout=log, stderr=subprocess.STDOUT, timeout=60, check=True)

    try:
        change(125000000)
        snapshot = status()
        for value in ('0', '100000000', 'invalid', '62500000x', '4294967296'):
            rejected(value, errno.EINVAL)
        if status()['seq'] != snapshot['seq']:
            raise AssertionError('Invalid userspace input reached the hardware')
        for hz in (62500000, 125000000):
            change(hz)
            change(hz)  # Accepted completion, but no physical clock change.
            for name in ('test_opencl_vector_add', 'test_opencl_matmul',
                         'test_opencl_matmul_occupancy', 'test_opencl_branch_divergence'):
                run_kernel(name, f'{hz}-{name}')
        # Only one GPU producer: LOAD_KERNEL staging is a shared legacy resource.
        with ThreadPoolExecutor(max_workers=1) as executor:
            active = threading.Event()
            def gpu_work():
                active.set()
                for iteration in range(4):
                    run_kernel('test_opencl_matmul_occupancy', f'concurrent-gpu-{iteration}')
            future = executor.submit(gpu_work)
            active.wait()
            for iteration in range(24):
                change(62500000 if iteration % 2 == 0 else 125000000)
            future.result()
        # Raw DMA uses independent VRAM addresses; do not overlap this phase
        # with the GPU allocator's buffers. IRQs still share the same MSI.
        def dma_done():
            counters = dict(field.split('=', 1) for field in (DEVICE / 'dma_stats').read_text().split())
            return int(counters['h2c_done']) + int(counters['c2h_done'])

        with (args.output / 'concurrent-dma.log').open('w') as log:
            process = subprocess.Popen(['./benchmark_dma_process', '--processes', '4', '--bytes', '4096',
                '--total-bytes', str(128 * 1024 * 1024), '--mode', 'duplex', '--async', '--depth', '8',
                '--controlled'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
            try:
                if not select.select([process.stdout], [], [], 10)[0]:
                    raise RuntimeError('DMA workers did not reach their ready barrier')
                ready = process.stdout.readline()
                log.write(ready)
                if json.loads(ready) != {'stage': 'ready'}:
                    raise RuntimeError('DMA preparation failed')
                prepared = dma_done()
                process.stdin.write('G')
                process.stdin.flush()
                deadline = time.monotonic() + 2
                while dma_done() == prepared and time.monotonic() < deadline:
                    time.sleep(0.001)
                before_switches = dma_done()
                if before_switches == prepared:
                    raise RuntimeError('DMA did not start after the ready barrier')
                for iteration in range(24):
                    change(62500000 if iteration % 2 == 0 else 125000000)
                after_switches = dma_done()
                if after_switches <= before_switches:
                    raise AssertionError('No DMA progress during the frequency request interval')
                remaining, _ = process.communicate(input='V', timeout=60)
                log.write(remaining)
                if process.returncode:
                    raise RuntimeError('DMA payload/guard validation failed during clock switching')
                (args.output / 'concurrent-dma.json').write_text(json.dumps({
                    'prepared_done': prepared, 'before_switches_done': before_switches,
                    'after_switches_done': after_switches}, indent=2) + '\n')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        DROP.write_text('1\n')
        rejected(62500000, errno.ETIMEDOUT)
        if not status()['driver_failed']:
            raise AssertionError('Missing IRQ did not poison further frequency writes')
        rejected(125000000, errno.EIO)
        (DRIVER / 'unbind').write_text(pci)
        (DRIVER / 'bind').write_text(pci)
        change(125000000)
        # Drop a terminal wakeup, then unbind while the sysfs writer is still
        # waiting. Removal must keep BARs/IRQ alive until the bounded wait exits.
        DROP.write_text('1\n')
        errors = []
        def lost_irq_writer():
            try:
                write_rate(62500000)
            except OSError as error:
                errors.append(error.errno)
        writer = threading.Thread(target=lost_irq_writer)
        writer.start()
        deadline = time.monotonic() + 0.3
        while DROP.read_text().strip() not in ('N', '0') and time.monotonic() < deadline:
            time.sleep(0.001)
        if DROP.read_text().strip() not in ('N', '0'):
            writer.join(timeout=2)
            raise AssertionError('Frequency terminal IRQ never reached the handler')
        (DRIVER / 'unbind').write_text(pci)
        writer.join(timeout=2)
        if writer.is_alive() or errors != [errno.ETIMEDOUT]:
            raise AssertionError(f'Unsafe removal or missing IRQ timeout: {errors}')
        (DRIVER / 'bind').write_text(pci)
        change(125000000)
        print('PASS: both rates, GPU correctness, concurrent traffic, IRQ timeout and unbind/rebind')
    finally:
        (args.output / 'transitions.json').write_text(json.dumps(records, indent=2) + '\n')
        failure_active = sys.exc_info()[0] is not None
        try:
            if not (Path('/sys/bus/pci/devices') / pci / 'driver').exists():
                (DRIVER / 'bind').write_text(pci)
            DROP.write_text('0\n')
            if status()['current_hz'] != original:
                write_rate(original)
        except Exception as error:
            if not failure_active:
                raise
            print(f'Cleanup failed while preserving original error: {error}', file=sys.stderr)


if __name__ == '__main__':
    main()
