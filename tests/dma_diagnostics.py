"""Optional non-bare observations; no hardware or CPU configuration writes."""
from pathlib import Path
import time

from dma_profile import cpu_snapshot

CPU = Path('/sys/devices/system/cpu')
THERMAL = Path('/sys/class/thermal')


def read(path, integer=False):
    try:
        value = path.read_text().strip()
        return int(value) if integer else value
    except (OSError, ValueError):
        return None


def policies():
    return sorted((CPU / 'cpufreq').glob('policy*'))


def policy_settings():
    return {p.name: {name: read(p / name) for name in
            ('scaling_governor', 'scaling_driver', 'scaling_min_freq',
             'scaling_max_freq', 'related_cpus')} for p in policies()}


def idle_snapshot():
    # Linux cpuidle time is accumulated microseconds. Missing interfaces stay absent.
    result = {}
    for state in sorted(CPU.glob('cpu[0-9]*/cpuidle/state*')):
        key = '/'.join((state.parent.parent.name, state.name))
        result[key] = dict(name=read(state / 'name'), time_us=read(state / 'time', True),
                           usage=read(state / 'usage', True))
    return result


class DiagnosticSeries:
    def __init__(self, stats):
        self.stats = stats
        self.samples = []
        self.last_thermal_ns = 0
        self.policies = policies()
        self.zones = sorted(THERMAL.glob('thermal_zone*'))

    def sample(self):
        now = time.monotonic_ns()
        cpu = cpu_snapshot()
        stats = self.stats()
        row = dict(timestamp_ns=now, cpu_ticks=cpu['cpu'],
                   context_switches=cpu['ctxt'],
                   h2c_done=stats['h2c_done'], c2h_done=stats['c2h_done'],
                   cpu_freq_khz={p.name: read(p / 'scaling_cur_freq', True) for p in self.policies})
        if now - self.last_thermal_ns >= 1_000_000_000:
            row['thermal_millicelsius'] = {z.name: dict(type=read(z / 'type'),
                temp=read(z / 'temp', True)) for z in self.zones}
            self.last_thermal_ns = now
        self.samples.append(row)
