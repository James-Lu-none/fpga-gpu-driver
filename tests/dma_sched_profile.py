"""Isolated ftrace capture and exclusive, scheduled-context runtime reconstruction.

Elapsed time between sched_switch events includes interrupts. Subtract observed
hard/soft IRQ handler intervals before assigning task/worker time; count the
device handler separately. This is not exact instruction/CPU-cycle accounting:
entry/exit overhead, NMIs, timestamp precision and tracing costs remain.
"""
import gzip
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

EVENTS = ('sched/sched_switch', 'workqueue/workqueue_execute_start',
          'workqueue/workqueue_execute_end', 'irq/irq_handler_entry',
          'irq/irq_handler_exit', 'irq/softirq_entry', 'irq/softirq_exit')
LINE = re.compile(r'^\s*.+?-(\d+)\s+\[(\d+)\]\s+(?:\S+\s+)?(\d+)\.(\d+):\s+(\w+):\s*(.*)$')
SWITCH = re.compile(r'\bprev_pid=(\d+).*?\bprev_state=(.*?)\s+==>.*?\bnext_pid=(\d+)')
WORK = re.compile(r'\bwork struct(?:=|\s+)(\S+?):?\s+function(?:=|\s+)(\S+)')
IRQ = re.compile(r'\birq=(\d+)')
SOFT = re.compile(r'\bvec=(\d+)')


def trace_root():
    for path in (Path('/sys/kernel/tracing'), Path('/sys/kernel/debug/tracing')):
        if (path / 'instances').is_dir():
            return path
    raise RuntimeError('tracefs instances unavailable; mount tracefs on the DUT')


def device_irq():
    matches = []
    for line in Path('/proc/interrupts').read_text().splitlines():
        if re.search(r'(?:^|\s)fpgagpu(?:\s|$)', line):
            m = re.match(r'\s*(\d+):', line)
            if m:
                matches.append(int(m.group(1)))
    if len(matches) != 1:
        raise RuntimeError(f'Expected exactly one fpgagpu MSI IRQ, got {matches}')
    return matches[0]


class SchedCapture:
    def __init__(self, directory):
        self.directory = directory
        self.raw_path = directory / 'sched-trace.txt.gz'
        self.irq = device_irq()
        self.native_export = None
        self.instance = trace_root() / 'instances' / f'fpgagpu-cpu-{os.getpid()}'
        self.instance.mkdir()
        self.saved = False
        self.stopped = False
        self.valid = False
        try:
            self.write('tracing_on', '0')
            self.write('current_tracer', 'nop')
            self.write('trace_clock', 'mono')
            if '[mono]' not in (self.instance / 'trace_clock').read_text():
                raise RuntimeError('trace clock is not CLOCK_MONOTONIC')
            # 64 MiB per CPU handles the long 4 KiB run, even when IRQs concentrate
            # on one CPU. Fail rather than exhausting DUT memory or losing records.
            cpus = len(list((self.instance / 'per_cpu').glob('cpu[0-9]*')))
            available = int(re.search(r'^MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text(), re.M)[1])
            if not cpus or available < 2 * cpus * 65536:
                raise RuntimeError(f'Insufficient memory for loss-checked trace buffers: CPUs={cpus}, available KiB={available}')
            self.write('buffer_size_kb', '65536')
            self.write('options/overwrite', '0')
            # Ensure standard event text layout independent of global trace options.
            for opt, val in (('context-info','1'), ('latency-format','0'), ('sym-offset','0'),
                             ('print-parent','0'), ('verbose','0'), ('raw','0'), ('hex','0'), ('bin','0')):
                if (self.instance / 'options' / opt).exists():
                    self.write('options/' + opt, val)
            self.write('events/enable','0')
            for event in EVENTS:
                self.write('events/' + event + '/enable','1')
            self.write('trace','')
            self.valid = True
        except BaseException:
            self.close()
            raise

    def write(self, name, value):
        (self.instance / name).write_text(value + '\n')

    def start(self):
        self.write('tracing_on','1')
        # Capture a small prefix to reconstruct scheduling/IRQ state at the gate.
        time.sleep(0.020)

    def stop(self):
        if not self.stopped:
            # Final WAIT can return just before the channel callback exits.
            # Capture a tail, but clip all attribution to the measured gate.
            time.sleep(0.020)
            self.write('tracing_on','0')
            self.stopped = True

    def save(self):
        if self.saved:
            return
        self.stop()
        stats = []
        for path in sorted((self.instance / 'per_cpu').glob('cpu*/stats')):
            stats.append(path.parent.name + '\n' + path.read_text())
        text = '\n'.join(stats)
        (self.directory / 'sched-trace-stats.txt').write_text(text)
        with (self.instance / 'trace').open('rb') as src, gzip.open(self.raw_path,'wb',compresslevel=1) as dst:
            shutil.copyfileobj(src,dst,1024*1024)
        self.saved = True
        losses = re.findall(r'^\s*(?:overrun|commit overrun|dropped events):\s*(\d+)',text,re.M)
        if not losses or any(int(n) for n in losses):
            raise ValueError('Trace lost events or missing per-CPU loss counters; inspect sched-trace-stats.txt')

    def export_native(self):
        # trace-cmd handles the kernel's binary ring-buffer format and produces
        # trace.dat for KernelShark. Preserve the loss-checked ftrace text for
        # the existing exclusive CPU attribution calculation.
        self.save()
        cmd = shutil.which('trace-cmd')
        if not cmd:
            self.native_export = dict(status='unavailable', reason='trace-cmd not installed')
            return self.native_export
        with (self.directory / 'trace-cmd.log').open('w') as log:
            try:
                subprocess.run([cmd, 'extract', '-B', self.instance.name,
                                '-o', str(self.directory / 'trace.dat')],
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)
            except (subprocess.SubprocessError, OSError) as error:
                self.native_export = dict(status='failed', reason=str(error))
            else:
                self.native_export = dict(status='ok', file='trace.dat')
        return self.native_export

    def close(self):
        try:
            if self.valid and not self.saved:
                # Preserve a failed cell's trace, without masking the primary error.
                try:
                    self.save()
                except Exception as error:
                    (self.directory / 'sched-trace-error.txt').write_text(str(error))
            self.write('tracing_on','0')
            self.write('events/enable','0')
        finally:
            self.instance.rmdir()


def overlap(a,b,lo,hi):
    return max(0,min(b,hi)-max(a,lo))


def attribute(path, workers, start, end, device):
    """Reconstruct from globally ordered mono-clock events with CPU-local state.

    Caller windows are native CLOCK_MONOTONIC start/end. Workqueue callbacks
    are identified by actual function and PID, not kworker comm names. IRQ
    nesting is handled by charging only the innermost observed handler.
    """
    windows = {w['pid']:(w['start_ns'],w['end_ns']) for w in workers}
    if len(windows) != len(workers) or any(not start <= a < b <= end for a,b in windows.values()):
        raise ValueError('Invalid caller measurement boundaries')
    states, active_work = {}, {}
    caller = {p:dict(scheduled_ns=0,exclusive_ns=0,switch_out=0) for p in windows}
    worker_ns = worker_scheduled = worker_switches = callbacks = irq_ns = irq_count = 0
    previous = -1
    events = 0

    def charge(cpu, ts):
        nonlocal worker_ns,worker_scheduled,irq_ns
        last,pid,stack = states[cpu]
        if ts < last:
            raise ValueError('Nonmonotonic CPU trace')
        if pid in windows:
            a,b = windows[pid]
            delta = overlap(last,ts,a,b)
            caller[pid]['scheduled_ns'] += delta
            if not stack:
                caller[pid]['exclusive_ns'] += delta
        if pid in active_work:
            delta = overlap(last,ts,start,end)
            worker_scheduled += delta
            if not stack:
                worker_ns += delta
        if stack and stack[-1] == ('hard',device):
            irq_ns += overlap(last,ts,start,end)
        states[cpu][0] = ts

    with gzip.open(path,'rt',errors='strict') as stream:
        for line in stream:
            if line.startswith('#') or not line.strip():
                continue
            m = LINE.match(line)
            if not m:
                raise ValueError('Unparseable trace event: '+line[:200])
            pid,cpu = int(m[1]),int(m[2])
            ts = int(m[3])*10**9 + int(m[4].ljust(9,'0')[:9])
            event,body = m[5],m[6]
            # tracefs merges per-CPU buffers in timestamp order (mono clock).
            if ts < previous:
                raise ValueError('Nonmonotonic merged trace')
            previous = ts
            events += 1
            if cpu not in states:
                states[cpu] = [ts,pid,[]]
            charge(cpu,ts)
            st = states[cpu]
            in_window = start <= ts <= end
            if event == 'sched_switch':
                sw = SWITCH.search(body)
                if not sw:
                    raise ValueError('Malformed sched_switch: '+body)
                prev,nxt = int(sw[1]),int(sw[3])
                if st[1] != prev and in_window:
                    raise ValueError('Missing sched_switch or invalid CPU task state')
                if st[2] and in_window:
                    raise ValueError('Scheduling inside IRQ context unsupported')
                if prev in windows and windows[prev][0] <= ts <= windows[prev][1]:
                    caller[prev]['switch_out'] += 1
                if prev in active_work and in_window:
                    worker_switches += 1
                st[1] = nxt
            elif event in ('workqueue_execute_start','workqueue_execute_end'):
                wk = WORK.search(body)
                if not wk:
                    raise ValueError('Malformed workqueue event: '+body)
                addr,fn = wk[1].rstrip(':'),wk[2]
                is_dma = bool(re.fullmatch(r'channel_work(?:\.[A-Za-z0-9_.]+)?(?:\+0x[0-9a-f]+/0x[0-9a-f]+)?',fn))
                if is_dma:
                    if st[1] != pid and in_window:
                        raise ValueError('Workqueue event PID is not scheduled')
                    if event.endswith('_start'):
                        if pid in active_work:
                            raise ValueError('Nested DMA worker callback')
                        active_work[pid] = addr
                        if in_window:
                            callbacks += 1
                    elif active_work.pop(pid,None) != addr and in_window:
                        raise ValueError('Unmatched DMA callback end during workload')
            elif event in ('irq_handler_entry','irq_handler_exit','softirq_entry','softirq_exit'):
                hard = event.startswith('irq_handler')
                key = (IRQ if hard else SOFT).search(body)
                if not key:
                    raise ValueError('Malformed IRQ trace event: '+body)
                key = ('hard' if hard else 'soft',int(key[1]))
                if event.endswith('_entry'):
                    st[2].append(key)
                    if key == ('hard',device) and in_window:
                        irq_count += 1
                elif not st[2] or st[2][-1] != key:
                    if in_window:
                        raise ValueError('Unmatched IRQ exit during workload')
                    st[2].clear()
                else:
                    st[2].pop()
            else:
                raise ValueError('Unexpected trace event: '+event)
    if previous < end:
        raise ValueError('Trace does not cover complete workload')
    for cpu in states:
        charge(cpu,max(states[cpu][0],end))
    if active_work:
        raise ValueError('DMA callback still active at trace end')
    if not irq_count or not irq_ns or any(not x['scheduled_ns'] for x in caller.values()):
        raise ValueError('Incomplete task or device IRQ attribution')
    c_sched = sum(x['scheduled_ns'] for x in caller.values())
    c_excl = sum(x['exclusive_ns'] for x in caller.values())
    return dict(caller_scheduled_ns=c_sched,caller_exclusive_ns=c_excl,
                worker_scheduled_ns=worker_scheduled,worker_exclusive_ns=worker_ns,
                device_irq_handler_ns=irq_ns,total_attributed_ns=c_excl+worker_ns+irq_ns,
                caller_switch_out=sum(x['switch_out'] for x in caller.values()),
                worker_switch_out=worker_switches,worker_callbacks=callbacks,
                device_irq_entries=irq_count,trace_events=events,device_irq=device,
                caller_by_pid=caller)
