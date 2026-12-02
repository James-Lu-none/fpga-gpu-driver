"""Decode bounded kernel snapshots; invalid instrumentation never becomes zero load."""
from pathlib import Path

SYSFS = Path('/sys/class/fpgagpu_class/fpgagpu0')


def parse_profile(text, schedstats_enabled):
    result = {'locks': {}, 'metrics': {}, 'engines': {}}
    for line in text.splitlines():
        fields = dict(token.split('=', 1) for token in line.split())
        group = next((key for key in ('lock', 'metric', 'engine') if key in fields), None)
        if group:
            name = fields.pop(group)
            destination = {'lock': 'locks', 'metric': 'metrics', 'engine': 'engines'}[group]
            if name in result[destination]:
                raise ValueError(f'Duplicate profile row: {name}')
            result[destination][name] = {key: int(value) for key, value in fields.items()}
        else:
            result.update({key: int(value) for key, value in fields.items()})
    if result.get('enabled') != 0 or result.get('lost') != 0:
        raise ValueError('Profile is active or contention samples were lost')
    if result.get('spin_all_slowpaths') != 1:
        raise ValueError('Incomplete spinlock timing coverage')
    if len(result['locks']) != 8 or len(result['metrics']) != 6 or len(result['engines']) != 2:
        raise ValueError('Incomplete kernel profile snapshot')
    for group in ('locks', 'metrics', 'engines'):
        if any(value < 0 for sample in result[group].values() for value in sample.values()):
            raise ValueError('Negative/reset kernel profile counter')
    for sample in result['metrics'].values():
        if (sample['max'] > sample['ns'] or sample['p50_hi'] > sample['p95_hi'] or
                not sample['n'] and any(sample[key] for key in ('ns', 'max', 'p50_hi', 'p95_hi'))):
            raise ValueError('Inconsistent kernel latency histogram')
    window = result['window_ns'] / 1e9
    clock = result['clock_hz']
    if window <= 0 or clock <= 0:
        raise ValueError('Invalid profile clock/window')
    result['schedstats_enabled'] = bool(schedstats_enabled and result['schedstats_config'])
    for lock in result['locks'].values():
        if not result['schedstats_enabled']:
            lock['sleep'] = lock['rq'] = None
    for name, engine in result['engines'].items():
        if engine['invalid'] or (engine['n'] and not engine['cycles']):
            raise ValueError(f'Invalid/unsupported hardware PMON: {name}')
        ratio = engine['cycles'] / (clock * window)
        if ratio > 1.01:
            raise ValueError(f'PMON exceeds window; verify AXI clock: {name}')
        engine['clock_tolerance_clamped'] = ratio > 1
        engine['run_active_ratio'] = min(ratio, 1)
        engine['run_idle_ratio'] = max(0, 1 - ratio)
        for prefix in ('ioctl_wait_', 'completion_wait_'):
            if result['metrics'][prefix + name]['n'] != engine['n']:
                raise ValueError(f'Kernel phase/PMON counts differ: {name}')
    return result


def cpu_snapshot():
    result = {}
    for line in Path('/proc/stat').read_text().splitlines():
        fields = line.split()
        if fields[0] == 'cpu' or fields[0][3:].isdigit() and fields[0].startswith('cpu'):
            result[fields[0]] = [int(value) for value in fields[1:9]]
        elif fields[0] == 'ctxt':
            result['ctxt'] = int(fields[1])
    return result


def cpu_delta(before, after):
    names = ('user', 'nice', 'system', 'idle', 'iowait', 'hardirq', 'softirq', 'steal')
    output = {'system_context_switches': after['ctxt'] - before['ctxt'], 'cpus': {}}
    for cpu, end in after.items():
        if cpu == 'ctxt' or cpu not in before:
            continue
        raw = [a - b for a, b in zip(end, before[cpu])]
        delta = [max(0, value) for value in raw]
        total = sum(delta)
        output['cpus'][cpu] = {
            'ticks': total, 'decreased_fields': [names[i] for i, value in enumerate(raw) if value < 0],
            'percent': {name: value * 100 / total if total else None
                        for name, value in zip(names, delta)},
        }
    return output
