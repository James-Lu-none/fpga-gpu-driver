"""One controlled native run: setup -> measured window -> validation."""
import json
import errno
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import time

from dma_profile import FEATURES, STAGES, SYSFS, cpu_delta, cpu_snapshot, parse_profile, parse_channels
from dma_diagnostics import DiagnosticSeries, idle_snapshot
from dma_sched_profile import SchedCapture, attribute


class NativeRun:
    def __init__(self, command, directory):
        self.error_file = (directory / 'stderr.log').open('wb')
        self.output_file = (directory / 'stdout.jsonl').open('wb')
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.error_file, bufsize=0, start_new_session=True)
        self.buffer = b''

    def receive(self, stage, timeout, sampler=None):
        deadline = time.monotonic() + timeout
        next_sample = time.monotonic() + 0.1
        while b'\n' not in self.buffer:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError(f'Native benchmark waiting for {stage}')
            delay = min(remaining, max(0, next_sample - now)) if sampler else remaining
            if not select.select([self.process.stdout], [], [], delay)[0]:
                if sampler and time.monotonic() >= next_sample:
                    sampler()
                    next_sample = time.monotonic() + 0.1
                continue
            data = os.read(self.process.stdout.fileno(), 65536)
            if not data:
                raise RuntimeError(f'Native benchmark exited before {stage}; inspect stderr.log')
            self.buffer += data
        line, self.buffer = self.buffer.split(b'\n', 1)
        self.output_file.write(line + b'\n')
        self.output_file.flush()
        result = json.loads(line)
        if result.get('stage') != stage:
            raise ValueError(f'Expected stage {stage}, got {result}')
        return result

    def send(self, command):
        self.process.stdin.write(command.encode())
        self.process.stdin.flush()

    def close(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()
        self.error_file.close()
        self.output_file.close()


def dma_stats():
    return {key: int(value) for key, value in
            (field.split('=', 1) for field in (SYSFS / 'dma_stats').read_text().split())}


def stop_when_idle(control):
    deadline = time.monotonic() + 12
    while True:
        try:
            control.write_text('0\n')
            return
        except OSError as error:
            if error.errno != errno.EBUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)  # Error cleanup waits for file-release DMA retirement.


def check_stats(before, after, expected, legacy=False, polling=False):
    if legacy and 'async_jobs' in before:
        raise ValueError('Historical sync-only KMD expected, found async accounting')
    for name in (('live_requests',) if legacy else ('live_requests', 'async_jobs', 'async_bytes')):
        if before[name] or after[name]:
            raise ValueError(f'DMA resources/reservations remain: {name}')
    for channel, operations in zip(('h2c', 'c2h'), expected):
        if after[f'{channel}_done'] - before[f'{channel}_done'] != operations:
            raise ValueError(f'Wrong completed transfer count: {channel}')
        irqs = after[f'{channel}_irqs'] - before[f'{channel}_irqs']
        if polling:
            if irqs != 0:
                raise ValueError(f'Unexpected DMA interrupts in polling mode: {channel}')
        elif irqs < operations:
            raise ValueError(f'Missing DMA interrupts: {channel}')
        for field in ('timeouts', 'errors', 'drain_failures', 'faulted'):
            if after[f'{channel}_{field}'] != before[f'{channel}_{field}']:
                raise ValueError(f'DMA failure during cell: {channel}_{field}')
        if after[f'{channel}_faulted']:
            raise ValueError(f'Faulted DMA channel: {channel}')


def run_cell(config, directory, executable, timeout=180):
    legacy = config.get('legacy_sync', False)
    if legacy and (config['interface'] != 'sync' or config['profiled']):
        raise ValueError('Historical KMD allows bare synchronous workloads only')
    directory.mkdir(parents=True)
    command = [str(executable), '--controlled', '--processes', str(config['processes']),
               '--bytes', str(config['bytes']), '--total-bytes', str(config['total_bytes']),
               '--mode', config['mode'], '--depth', str(config['depth']),
               '--warmup', str(config.get('warmup', 4))]
    if config['interface'] == 'async':
        command += ['--async']
    (directory / 'config.json').write_text(json.dumps(config, indent=2) + '\n')
    native = NativeRun(command, directory)
    control = None if legacy else SYSFS / 'dma_profile_control'
    schedstats = Path('/proc/sys/kernel/sched_schedstats')
    previous = schedstats.read_text().strip() if schedstats.exists() else None
    profiling = False
    trace = None
    feature_control = SYSFS / 'dma_profile_features'
    previous_features = feature_control.read_text() if not legacy and feature_control.exists() else None
    features = FEATURES[config.get('profile_mode', 'all')] if config['profiled'] else 0
    try:
        native.receive('ready', 90)
        if config['profiled']:
            if previous is not None and features & 2:
                schedstats.write_text('1\n')
            if previous_features is not None:
                feature_control.write_text(str(features) + '\n')
            control.write_text('1\n')
            profiling = True
        channel_path = SYSFS / 'dma_channels'
        before_channels = parse_channels(channel_path.read_text()) if not legacy and channel_path.exists() else None
        series = DiagnosticSeries(dma_stats) if config.get('sample_series') and config['profiled'] else None
        idle_before = idle_snapshot() if series else None
        if series:
            series.sample()
        if config.get('sched_trace'):
            if config['profiled'] or legacy:
                raise ValueError('Scheduler trace must be independent of KMD profiling')
            trace = SchedCapture(directory)
            trace.start()
        before_dma, before_cpu = dma_stats(), cpu_snapshot()
        start = time.monotonic_ns()
        native.send('G')
        native.receive('done', timeout, sampler=series.sample if series else None)
        end = time.monotonic_ns()
        after_cpu = cpu_snapshot()
        if trace:
            trace.stop()
        if series:
            series.sample()
        idle_after = idle_snapshot() if series else None
        if profiling:
            stop_when_idle(control)
            profiling = False
        after_dma = dma_stats()
        after_channels = parse_channels(channel_path.read_text()) if before_channels else None
        profile = None
        if config['profiled']:
            raw = (SYSFS / 'dma_profile').read_text()
            (directory / 'kernel-profile.txt').write_text(raw)
            stages_path = SYSFS / 'dma_profile_stages'
            stages = stages_path.read_text() if stages_path.exists() else None
            memory = (SYSFS / 'dma_memory').read_text()
            if stages is not None:
                (directory / 'kernel-stages.txt').write_text(stages)
            (directory / 'kernel-memory.txt').write_text(memory)
            profile = parse_profile(raw, previous is not None and schedstats.read_text().strip() == '1', stages, memory)
        native.send('V')
        result = native.receive('result', 90)
        if native.process.wait(timeout=15) or result['completed_bytes'] != config['total_bytes']:
            raise ValueError('Native benchmark/verification failed or fixed byte budget changed')
        if (not math.isfinite(result['aggregate_mib_s']) or result['aggregate_mib_s'] <= 0 or
                len(result['workers']) != config['processes'] or
                len({worker['pid'] for worker in result['workers']}) != config['processes'] or
                any(worker['error'] for worker in result['workers'])):
            raise ValueError('Invalid throughput or independent-process results')
        if (not 0 < result['submission_ns'] <= result['wall_ns'] or
                result['submission_ns'] + result['drain_after_submit_ns'] != result['wall_ns']):
            raise ValueError('Invalid batch submission/completion timeline')
        operations = config['total_bytes'] // config['bytes']
        expected = (operations, 0) if config['mode'] == 'h2c' else (
            (0, operations) if config['mode'] == 'c2h' else (operations // 2, operations // 2))
        check_stats(before_dma, after_dma, expected, legacy, config.get('polling', False))
        if profile:
            for name, count in zip(('h2c', 'c2h'), expected):
                if features & 4 and profile['engines'][name]['n'] != count:
                    raise ValueError(f'Measured hardware count differs: {name}')
                queue_count = count if features & 1 and config['interface'] == 'async' else 0
                if profile['metrics'] and profile['metrics']['queue_' + name]['n'] != queue_count:
                    raise ValueError(f'Wrong queue measurement count: {name}')
                if features & 1:
                    for stage in ('ioctl_wait', 'completion_wait', *STAGES):
                        # No IRQ notification/resume event exists in polling mode.
                        stage_count = 0 if config.get('polling', False) and stage in ('start_irq', 'irq_resume') else count
                        if profile['metrics'][stage + '_' + name]['n'] != stage_count:
                            raise ValueError(f'Wrong stage count: {stage}/{name}')
        if after_channels:
            for name, count in zip(('h2c', 'c2h'), expected):
                physical = [key for key in after_channels['channels'] if key.startswith(name)]
                done = sum(after_channels['channels'][key]['done'] - before_channels['channels'][key]['done'] for key in physical)
                if done != count:
                    raise ValueError('Physical channel completions do not match the workload')
                if profile and features & 4 and sum(after_channels['channels'][key]['n'] for key in physical) != count:
                    raise ValueError('Physical PMON counts do not match direction totals')
        result.update(channels_before=before_channels, channels_after=after_channels, config=config, cpu=cpu_delta(before_cpu, after_cpu), kernel=profile,
                      cpu_window_ns=end - start, stats_before=before_dma, stats_after=after_dma)
        if series:
            result['diagnostic_series'] = dict(samples=series.samples, start_ns=start, end_ns=end,
                                               idle_before=idle_before, idle_after=idle_after)
        if trace:
            trace.save()
            result['sched_attribution'] = attribute(trace.raw_path, result['workers'],
                                                    start, end, trace.irq)
            if config['interface'] == 'async' and not result['sched_attribution']['worker_callbacks']:
                raise ValueError('No DMA worker callbacks in async trace')
            if config['interface'] == 'sync' and result['sched_attribution']['worker_callbacks']:
                raise ValueError('Unexpected DMA worker callbacks in synchronous trace')
            if config.get('trace_cmd_export'):
                result['trace_cmd_export'] = trace.export_native()
        (directory / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        return result
    finally:
        try:
            native.close()  # Terminate the group before waiting for outstanding file release.
            if control is not None:
                stop_when_idle(control)
        finally:
            if trace:
                trace.close()
            if previous is not None and config['profiled']:
                schedstats.write_text(previous + '\n')
            if previous_features is not None and config['profiled']:
                feature_control.write_text(previous_features)
