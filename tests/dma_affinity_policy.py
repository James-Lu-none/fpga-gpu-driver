"""Workqueue placement controls for a quiescent single-device experiment."""
import json
import os
from pathlib import Path
import struct
import time
from dma_diagnostics import idle_snapshot, policy_settings


def cpulist(value):
    result=set()
    for item in value.strip().split(','):
        if not item:
            continue
        limits=item.split('-')
        result.update(range(int(limits[0]),int(limits[-1])+1))
    return result


def mask(cpu):
    # Linux cpumask sysfs uses comma-separated 32-bit hexadecimal words.
    words=[0]*(cpu//32+1)
    words[cpu//32]=1<<(cpu%32)
    return ','.join(f'{x:08x}' for x in reversed(words))


def read_effective_qos():
    # A fresh fd has a default request and returns the aggregate constraint,
    # not just this process's requested value.
    with open('/dev/cpu_dma_latency','rb',buffering=0) as stream:
        value=stream.read(4)
    if len(value)!=4:
        raise RuntimeError('Short CPU latency QoS read')
    return struct.unpack('i',value)[0]


def qos_target(plan,arm):
    if 'qos_targets_us' in plan:
        return plan['qos_targets_us'][arm]
    return 0 if arm.endswith('_qos') else None


def counters(pids):
    ticks=0
    for pid in pids:
        fields=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
        ticks+=int(fields[11])+int(fields[12])  # utime/stime, fields 14/15
    cpu={line.split()[0]:[int(x) for x in line.split()[1:]]
         for line in Path('/proc/stat').read_text().splitlines()
         if line.startswith('cpu')}
    rapl={}
    for path in Path('/sys/class/powercap').glob('intel-rapl:*'):
        try:
            begin=time.monotonic_ns()
            rapl[path.name]=dict(name=(path/'name').read_text().strip(),
                energy_uj=int((path/'energy_uj').read_text()),
                range_uj=int((path/'max_energy_range_uj').read_text()),
                timestamp_ns=(begin+time.monotonic_ns())//2)
        except OSError:
            continue
    # Host-wide per-CPU IPI counters; do not treat these as DMA attribution.
    ipi={}
    lines=Path('/proc/interrupts').read_text().splitlines()
    ncpu=len(lines[0].split()) if lines else 0
    for line in lines[1:]:
        key,sep,rest=line.partition(':')
        if sep and key.strip() in ('RES','CAL','TLB'):
            fields=rest.split()
            if len(fields)>=ncpu and all(x.isdigit() for x in fields[:ncpu]):
                ipi[key.strip()]=[int(x) for x in fields[:ncpu]]
    return dict(caller_ticks=ticks,cpu_ticks=cpu,idle=idle_snapshot(),rapl=rapl,
                ipi_counts=ipi,policy=policy_settings(),
                effective_qos_us=read_effective_qos() if os.access('/dev/cpu_dma_latency',os.R_OK) else None)


class Placement:
    def __init__(self,plan,arm):
        self.plan=plan
        self.arm=arm
        self.wq=Path(plan['wq'])
        self.qos=None

    def __enter__(self):
        p=self.plan
        if self.arm not in p['arms']:
            raise ValueError('Unknown placement arm')
        if p.get('overview'):
            # Helpers have returned from all ioctls before the next phase.
            # Never switch the locking experiment with outstanding requests.
            from dma_matrix_case import dma_stats
            stats=dma_stats()
            if any(stats[k] for k in ('live_requests','async_jobs','async_bytes')):
                raise RuntimeError('Cannot switch coarse locking with live DMA')
            coarse=Path('/sys/module/fpgagpu_driver/parameters/dma_coarse_locking')
            coarse.write_text('1\n' if self.arm=='v1' else '0\n')
            if coarse.read_text().strip()!=('Y' if self.arm=='v1' else 'N'):
                raise RuntimeError('Coarse-lock setting readback mismatch')
        if self.arm in ('default','v1','v2'):
            (self.wq/'cpumask').write_text(p['original_mask']+'\n')
            (self.wq/'affinity_strict').write_text(p['original_strict']+'\n')
        else:
            cpu=p['irq_cpu'] if self.arm.startswith('same') else p['remote_cpu']
            (self.wq/'cpumask').write_text(mask(cpu)+'\n')
            (self.wq/'affinity_strict').write_text('1\n')
            observed=int((self.wq/'cpumask').read_text().replace(',',''),16)
            if observed!=1<<cpu or (self.wq/'affinity_strict').read_text().strip()!='1':
                raise RuntimeError('Workqueue mask/strict readback mismatch')
        try:
            target=qos_target(p,self.arm)
            if target is not None:
                self.qos=open('/dev/cpu_dma_latency','wb',buffering=0)
                self.qos.write(struct.pack('i',target))
            if 'qos_targets_us' in p:
                expected=p['default_effective_qos_us'] if target is None else target
                if read_effective_qos()!=expected:
                    raise RuntimeError(f'{self.arm}: effective QoS differs from requested control')
            time.sleep(0.1)  # previous phase has no outstanding DMA requests
            if cpulist(Path(p['effective_irq']).read_text())!={p['irq_cpu']}:
                raise RuntimeError('IRQ effective affinity changed')
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def __exit__(self,*exc):
        if self.qos is not None:
            self.qos.close()
            self.qos=None
