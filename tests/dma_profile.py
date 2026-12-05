"""Decode bounded kernel snapshots; invalid instrumentation never becomes zero load."""
from pathlib import Path

SYSFS = Path('/sys/class/fpgagpu_class/fpgagpu0')


FEATURES = {'pmon': 4, 'memory': 8, 'all': 12}
STAGES = ('prepare', 'pin', 'map', 'descriptor', 'engine_acquire', 'engine_hold',
          'start_irq', 'irq_resume', 'retire', 'release')
MEMORY = ('request_bytes', 'job_bytes', 'page_vector_bytes', 'sg_entry_bytes',
          'descriptor_bytes', 'kernel_accounted_bytes', 'pinned_page_ref_bytes',
          'dma_mapped_bytes', 'async_reserved_bytes', 'pending_requests', 'completed_results')


def parse_memory(text):
    result = {'resources': {}}
    for line in text.splitlines():
        fields = dict(token.split('=', 1) for token in line.split())
        if 'memory' in fields:
            name = fields.pop('memory')
            if name in result['resources']:
                raise ValueError('Duplicate memory resource')
            result['resources'][name] = {key: int(value) for key, value in fields.items()}
        else:
            result.update({key: int(value) for key, value in fields.items()})
    if result.get('invalid') != 0 or set(result['resources']) != set(MEMORY):
        raise ValueError('Incomplete/invalid memory accounting')
    if any(result.get(key, 0) <= 0 for key in ('device_bytes', 'context_bytes', 'profiler_bytes', 'page_size')):
        raise ValueError('Missing fixed allocation sizes')
    for sample in result['resources'].values():
        if sample['current'] != 0 or sample['peak'] < sample['current']:
            raise ValueError('DMA memory remains allocated or a peak is invalid')
    return result


def parse_profile(text, schedstats_enabled, stages_text=None, memory_text=None):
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
    features = result.get('features', 7)  # Historical snapshots predate memory instrumentation.
    schema = result.get('schema')
    native = schema in (2, 3)
    if not 0 < features <= 15 or native and features & ~12:
        raise ValueError('Invalid feature mask')
    if native and (result['locks'] or result['metrics'] or stages_text is not None):
        raise ValueError('Unexpected legacy timing fields in hardware-only profile')
    if stages_text is not None:
        for line in stages_text.splitlines():
            fields = dict(token.split('=', 1) for token in line.split())
            name = fields.pop('metric')
            if name in result['metrics']:
                raise ValueError('Duplicate stage metric')
            result['metrics'][name] = {key: int(value) for key, value in fields.items()}
        expected = {f'{stage}_{direction}' for stage in STAGES for direction in ('h2c', 'c2h')}
        if not expected <= result['metrics'].keys():
            raise ValueError('Incomplete stage snapshot')
    if features & 8:
        if memory_text is None:
            raise ValueError('Missing memory snapshot')
        result['memory'] = parse_memory(memory_text)
        if result['memory']['features'] != features:
            raise ValueError('Memory snapshot uses a different feature mask')
    if result.get('enabled') != 0 or not native and result.get('lost') != 0:
        raise ValueError('Profile is active or contention samples were lost')
    if not native and result.get('spin_all_slowpaths') != 1:
        raise ValueError('Incomplete spinlock timing coverage')
    if len(result['engines']) != 2 or (not native and
            (len(result['locks']) != 8 or len(result['metrics']) != (26 if stages_text is not None else 6))):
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
    result['schedstats_enabled'] = bool(features & 2 and schedstats_enabled and result['schedstats_config'])
    for lock in result['locks'].values():
        if not result['schedstats_enabled']:
            lock['sleep'] = lock['rq'] = None
    for name, engine in result['engines'].items():
        if engine['invalid'] or (engine['n'] and not engine['cycles']):
            raise ValueError(f'Invalid/unsupported hardware PMON: {name}')
        if engine.get('channels', 1) not in (1, 2):
            raise ValueError('Invalid PMON channel capacity')
        if schema == 3:
            sg_keys = ('pages', 'orig_nents', 'mapped_nents',
                       'mapped_nents_min', 'mapped_nents_max')
            if any(key not in engine for key in sg_keys):
                raise ValueError('Missing SG shape counters')
            pages, orig, mapped, minimum, maximum = (engine[key] for key in sg_keys)
            if engine['n']:
                if not (pages >= orig >= mapped >= engine['n'] and
                        1 <= minimum <= maximum and
                        minimum * engine['n'] <= mapped <= maximum * engine['n']):
                    raise ValueError('Inconsistent SG shape counters')
            elif any((pages, orig, mapped, minimum, maximum)):
                raise ValueError('SG shape counters exist without transfers')
        ratio = engine['cycles'] / (clock * window * engine.get('channels', 1)) if features & 4 else None
        if ratio is None:
            if any(engine[key] for key in ('cycles', 'beats', 'n', 'invalid')):
                raise ValueError('PMON counters present while disabled')
            engine.update(clock_tolerance_clamped=None, run_active_ratio=None, run_idle_ratio=None)
            continue
        if ratio > 1.01:
            raise ValueError(f'PMON exceeds window; verify AXI clock: {name}')
        engine['clock_tolerance_clamped'] = ratio > 1
        engine['run_active_ratio'] = min(ratio, 1)
        engine['run_idle_ratio'] = max(0, 1 - ratio)
        for prefix in ('ioctl_wait_', 'completion_wait_'):
            if features & 1 and result['metrics'][prefix + name]['n'] != engine['n']:
                raise ValueError(f'Kernel phase/PMON counts differ: {name}')
    if not features & 1 and any(s['n'] for s in result['metrics'].values()):
        raise ValueError('Stage counters present while disabled')
    if not features & 2 and any(s['n'] for s in result['locks'].values()):
        raise ValueError('Lock counters present while disabled')
    return result


def parse_channels(text):
    result = {'channels': {}}
    for line in text.splitlines():
        fields = dict(token.split('=', 1) for token in line.split())
        if 'channel' in fields:
            name = fields.pop('channel')
            if name in result['channels']:
                raise ValueError('Duplicate physical channel')
            result['channels'][name] = {key: int(value) for key, value in fields.items()}
        else:
            result.update({key: int(value) for key, value in fields.items()})
    expected = set()
    for direction, name in enumerate(('h2c', 'c2h')):
        count = result[name + '_channels']
        if count not in (1, 2) or not 1 <= result[name + '_usable'] <= count:
            raise ValueError('Unsupported hardware channel count/limit')
        for channel in range(count):
            key = name + str(channel)
            expected.add(key)
            row = result['channels'].get(key, {})
            if (row.get('direction') != direction or row.get('index') != 2 * channel + direction or
                    row.get('irq_bit') != channel + (result['h2c_channels'] if direction else 0)):
                raise ValueError('Invalid physical channel/IRQ mapping')
            if any(value < 0 for value in row.values()) or row.get('faulted') or row.get('active'):
                raise ValueError('Channel remains active/faulted or counters reset')
    if set(result['channels']) != expected:
        raise ValueError('Incomplete physical channel snapshot')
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
