#!/usr/bin/env python3
"""CPU-sampled flame graphs for DMA workloads (not off-CPU latency graphs)."""
import argparse
from collections import Counter
from html import escape
import json
from pathlib import Path
import re
import subprocess
import shlex
import zlib

from run_dma_native import VARIANTS, WORK, config, native_workload, command_run, version
from dma_diagnostics import policy_settings

# perf script -F comm,pid,tid,time,event,ip,sym,dso; frames are leaf first.
HEADER = re.compile(r'^\s*(.+?)\s+\d+(?:\s*/\s*\d+|\s+\d+)?\s+(?:\[\d+\]\s+)?\d+\.\d+:\s+.*:\s*$')
FRAME = re.compile(r'^\s+[0-9a-fA-F]+\s+(.+?)\s+\((.*)\)\s*$')
OFFSET = re.compile(r'\+0x[0-9a-fA-F]+(?:/0x[0-9a-fA-F]+)?$')


def fold(lines):
    system, dma = Counter(), Counter()
    comm, stack, module = None, [], False
    headers = empty = module_samples = 0

    def finish():
        nonlocal empty, module_samples
        if comm is None:
            return
        if not stack:
            empty += 1
            return
        key = (comm, *reversed(stack))
        system[key] += 1
        if module:
            module_samples += 1
        if module or comm.startswith('benchmark_dma'):
            dma[key] += 1

    for line in lines:
        header = HEADER.match(line)
        if header:
            finish()
            comm, stack, module = header.group(1).strip(), [], False
            headers += 1
            continue
        frame = FRAME.match(line)
        if frame and comm is not None:
            sym, dso = frame.groups()
            sym = OFFSET.sub('', sym)
            stack.append(sym if sym != '[unknown]' else '[unknown] ' + dso)
            module |= 'fpgagpu_driver' in dso or sym.startswith('fpgagpu_')
        elif not line.strip():
            finish()
            comm, stack, module = None, [], False
    finish()
    return system, dma, dict(headers=headers, empty_stacks=empty,
                             module_samples=module_samples,
                             system_samples=sum(system.values()), dma_samples=sum(dma.values()))


def write_folded(path, counts):
    with path.open('w') as f:
        for stack, count in sorted(counts.items()):
            f.write(';'.join(s.replace(';', ':') for s in stack) + f' {count}\n')


def render(path, counts, title, unit="samples"):
    """Aggregate identical root-to-leaf paths; widths are sample counts."""
    if not counts:
        raise ValueError('Cannot render empty flame graph')
    root = [0, {}]
    max_depth = max(map(len, counts))
    for stack, count in counts.items():
        node = root
        node[0] += count
        for frame in stack:
            node = node[1].setdefault(frame, [0, {}])
            node[0] += count
    width, bar = 1400, 17
    height = 85 + (max_depth + 1) * bar
    total = root[0]
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="#fff"/>',
             '<style>text{font-family:monospace;fill:#222}g.frame:hover rect{stroke:#000;stroke-width:1.5}</style>',
             f'<text x="20" y="26" font-size="18">{escape(title)}</text>',
             f'<text x="20" y="47" font-size="12">{total:,} {unit}; width = share of {unit}</text>']

    def visit(name, node, x, y, w):
        count, children = node
        if w < 0.3:
            return
        color = f'hsl({zlib.crc32(name.encode()) % 48 + 5},80%,72%)'
        label = f'{name} ({count:,} {unit}, {100*count/total:.2f}%)'
        parts.append(f'<g class="frame"><title>{escape(label)}</title><rect x="{x:.3f}" y="{y}" width="{max(0,w-0.2):.3f}" height="{bar-1}" fill="{color}" rx="1"/>')
        chars = int((w-5)/6.7)
        if chars >= 3:
            short = name if len(name) <= chars else name[:chars-2] + '..'
            parts.append(f'<text x="{x+3:.3f}" y="{y+12}" font-size="11">{escape(short)}</text>')
        parts.append('</g>')
        for child, sub in sorted(children.items()):
            cw = w * sub[0] / count
            visit(child, sub, x, y-bar, cw)
            x += cw

    visit('all', root, 10, height-25, width-20)
    parts.append('</svg>')
    path.write_text('\n'.join(parts) + '\n')



# Scope to DMA ioctl and channel_work callback lifetimes, not idle kworkers.
# At switch-out capture the blocked task's stack; charge its elapsed interval
# only when that same TID returns to a CPU (including wake-to-run delay).
OFFCPU = r"""
kprobe:fpgagpu_dma_transfer,kprobe:fpgagpu_dma_submit,kprobe:fpgagpu_dma_wait
{
    @role[tid] = 1;
}
kretprobe:fpgagpu_dma_transfer,kretprobe:fpgagpu_dma_submit,kretprobe:fpgagpu_dma_wait
{
    delete(@role[tid]);
}
WORKER_PROBES
tracepoint:sched:sched_switch
{
    $next = args->next_pid;
    if (@start[$next]) {
        $delta = nsecs - @start[$next];
        if (@role[$next] == 1) {
            @caller_ns[@stack[$next]] = sum($delta);
            @caller_intervals = count();
        } else if (@role[$next] == 2) {
            @worker_ns[@stack[$next]] = sum($delta);
            @worker_intervals = count();
        }
        delete(@start[$next]);
        delete(@stack[$next]);
    }
    $prev = args->prev_pid;
    // TASK_INTERRUPTIBLE or TASK_UNINTERRUPTIBLE. Exclude runnable/preemption.
    if (@role[$prev] && (args->prev_state & 3)) {
        @start[$prev] = nsecs;
        @stack[$prev] = kstack(48);
    }
}
END {
    clear(@role);
    clear(@start);
    clear(@stack);
}
"""
WORKER_PROBES = r"""
kprobe:channel_work { @role[tid] = 2; }
kretprobe:channel_work { delete(@role[tid]); }
"""


def fold_offcpu(lines):
    """bpftrace text maps: @[multiline leaf-first kstack]: summed nanoseconds."""
    counts = Counter()
    role, stack = None, []
    for line in lines:
        line = line.strip()
        start = re.match(r'^@(caller|worker)_ns\[(.*)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=('v1','v2','v3d8','v3d64'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    _, _, polling, coarse = VARIANTS[args.variant]
    params = Path('/sys/module/fpgagpu_driver/parameters')
    expected = dict(dma_polling='Y' if polling else 'N', dma_coarse_locking='Y' if coarse else 'N',
                    dma_channel_limit='2')
    actual = {k:(params/k).read_text().strip() for k in expected}
    if actual != expected:
        raise ValueError(f'Wrong driver settings: {actual}')
    perf = version('perf')
    if not perf.get('path'):
        raise RuntimeError('perf is required for flame graphs')
    bpf = version('bpftrace')
    if not bpf.get('path'):
        raise RuntimeError('bpftrace is required for off-CPU flame graphs')
    policies = policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(variant=args.variant, perf=perf, bpftrace=bpf, settings=actual,
        policies=policies, event='cpu-clock', frequency_hz=199, call_graph='fp',
        scope='system-wide whole command including setup/warmup/verification',
        dma_filter='benchmark_dma* comm OR fpgagpu_driver module/fpgagpu_* symbol in stack',
        caveat='FP user stacks may be incomplete; IRQs can appear in interrupted task; excludes off-CPU waits'), indent=2)+'\n')
    exe = Path(__file__).resolve().parent/'benchmark_dma_process'
    for size in WORK:
        if policy_settings() != policies:
            raise ValueError('CPU policy changed during experiment')
        c = config(args.variant, size)
        directory = root/f'b{size}'
        data = directory/'perf.data'
        argv = [perf['path'], 'record', '-a', '-e', 'cpu-clock', '-F', '199',
                '--call-graph', 'fp', '-o', str(data), '--', *native_workload(exe,c)]
        status = command_run(directory, 'perf-record', argv, c)
        (directory/'status.json').write_text(json.dumps(status,indent=2)+'\n')
        if status['status'] != 'ok':
            raise RuntimeError(f'perf record failed: {status}')
        script = directory/'perf.script'
        with script.open('w') as out, (directory/'perf-script.stderr').open('w') as err:
            subprocess.run([perf['path'], 'script', '-i', str(data),
                            '-F', 'comm,pid,tid,time,event,ip,sym,dso'],
                           stdout=out, stderr=err, check=True, timeout=120)
        with script.open() as f:
            system, dma, stats = fold(f)
        (directory/'samples.json').write_text(json.dumps(stats,indent=2)+'\n')
        if not dma or not stats['module_samples'] or stats['empty_stacks'] > stats['headers'] * .1:
            raise ValueError(f'Missing DMA symbols or unusable stacks: {stats}')
        for name, counts in [('system',system),('dma',dma)]:
            write_folded(directory/f'{name}.folded', counts)
            render(directory/f'{name}.svg', counts, f'{args.variant} / {size} B / {name} CPU flame graph')
        print(f'PASS flame {args.variant} {size} B: {stats}', flush=True)
        run_offcpu(directory/'offcpu', args.variant, c, exe, bpf)


if __name__ == '__main__':
    main()
, line)
        if start:
            if role is not None:
                raise ValueError('Unterminated bpftrace stack')
            role, stack = start.group(1), []
            line = start.group(2).strip()
        if role is None:
            continue
        end = re.match(r'^(.*?)\]:\s*(\d+)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=('v1','v2','v3d8','v3d64'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    _, _, polling, coarse = VARIANTS[args.variant]
    params = Path('/sys/module/fpgagpu_driver/parameters')
    expected = dict(dma_polling='Y' if polling else 'N', dma_coarse_locking='Y' if coarse else 'N',
                    dma_channel_limit='2')
    actual = {k:(params/k).read_text().strip() for k in expected}
    if actual != expected:
        raise ValueError(f'Wrong driver settings: {actual}')
    perf = version('perf')
    if not perf.get('path'):
        raise RuntimeError('perf is required for flame graphs')
    policies = policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(variant=args.variant, perf=perf, settings=actual,
        policies=policies, event='cpu-clock', frequency_hz=199, call_graph='fp',
        scope='system-wide whole command including setup/warmup/verification',
        dma_filter='benchmark_dma* comm OR fpgagpu_driver module/fpgagpu_* symbol in stack',
        caveat='FP user stacks may be incomplete; IRQs can appear in interrupted task; excludes off-CPU waits'), indent=2)+'\n')
    exe = Path(__file__).resolve().parent/'benchmark_dma_process'
    for size in WORK:
        if policy_settings() != policies:
            raise ValueError('CPU policy changed during experiment')
        c = config(args.variant, size)
        directory = root/f'b{size}'
        data = directory/'perf.data'
        argv = [perf['path'], 'record', '-a', '-e', 'cpu-clock', '-F', '199',
                '--call-graph', 'fp', '-o', str(data), '--', *native_workload(exe,c)]
        status = command_run(directory, 'perf-record', argv, c)
        (directory/'status.json').write_text(json.dumps(status,indent=2)+'\n')
        if status['status'] != 'ok':
            raise RuntimeError(f'perf record failed: {status}')
        script = directory/'perf.script'
        with script.open('w') as out, (directory/'perf-script.stderr').open('w') as err:
            subprocess.run([perf['path'], 'script', '-i', str(data),
                            '-F', 'comm,pid,tid,time,event,ip,sym,dso'],
                           stdout=out, stderr=err, check=True, timeout=120)
        with script.open() as f:
            system, dma, stats = fold(f)
        (directory/'samples.json').write_text(json.dumps(stats,indent=2)+'\n')
        if not dma or not stats['module_samples'] or stats['empty_stacks'] > stats['headers'] * .1:
            raise ValueError(f'Missing DMA symbols or unusable stacks: {stats}')
        for name, counts in [('system',system),('dma',dma)]:
            write_folded(directory/f'{name}.folded', counts)
            render(directory/f'{name}.svg', counts, f'{args.variant} / {size} B / {name} CPU flame graph')
        print(f'PASS flame {args.variant} {size} B: {stats}', flush=True)


if __name__ == '__main__':
    main()
, line)
        if end:
            if end.group(1).strip():
                stack.append(end.group(1).strip())
            if not stack:
                stack = ['[unknown stack]']
            counts[(role, *reversed(stack))] += int(end.group(2))
            role, stack = None, []
        elif line:
            stack.append(re.sub(r'\+(?:0x[0-9a-fA-F]+|\d+)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=('v1','v2','v3d8','v3d64'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    _, _, polling, coarse = VARIANTS[args.variant]
    params = Path('/sys/module/fpgagpu_driver/parameters')
    expected = dict(dma_polling='Y' if polling else 'N', dma_coarse_locking='Y' if coarse else 'N',
                    dma_channel_limit='2')
    actual = {k:(params/k).read_text().strip() for k in expected}
    if actual != expected:
        raise ValueError(f'Wrong driver settings: {actual}')
    perf = version('perf')
    if not perf.get('path'):
        raise RuntimeError('perf is required for flame graphs')
    policies = policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(variant=args.variant, perf=perf, settings=actual,
        policies=policies, event='cpu-clock', frequency_hz=199, call_graph='fp',
        scope='system-wide whole command including setup/warmup/verification',
        dma_filter='benchmark_dma* comm OR fpgagpu_driver module/fpgagpu_* symbol in stack',
        caveat='FP user stacks may be incomplete; IRQs can appear in interrupted task; excludes off-CPU waits'), indent=2)+'\n')
    exe = Path(__file__).resolve().parent/'benchmark_dma_process'
    for size in WORK:
        if policy_settings() != policies:
            raise ValueError('CPU policy changed during experiment')
        c = config(args.variant, size)
        directory = root/f'b{size}'
        data = directory/'perf.data'
        argv = [perf['path'], 'record', '-a', '-e', 'cpu-clock', '-F', '199',
                '--call-graph', 'fp', '-o', str(data), '--', *native_workload(exe,c)]
        status = command_run(directory, 'perf-record', argv, c)
        (directory/'status.json').write_text(json.dumps(status,indent=2)+'\n')
        if status['status'] != 'ok':
            raise RuntimeError(f'perf record failed: {status}')
        script = directory/'perf.script'
        with script.open('w') as out, (directory/'perf-script.stderr').open('w') as err:
            subprocess.run([perf['path'], 'script', '-i', str(data),
                            '-F', 'comm,pid,tid,time,event,ip,sym,dso'],
                           stdout=out, stderr=err, check=True, timeout=120)
        with script.open() as f:
            system, dma, stats = fold(f)
        (directory/'samples.json').write_text(json.dumps(stats,indent=2)+'\n')
        if not dma or not stats['module_samples'] or stats['empty_stacks'] > stats['headers'] * .1:
            raise ValueError(f'Missing DMA symbols or unusable stacks: {stats}')
        for name, counts in [('system',system),('dma',dma)]:
            write_folded(directory/f'{name}.folded', counts)
            render(directory/f'{name}.svg', counts, f'{args.variant} / {size} B / {name} CPU flame graph')
        print(f'PASS flame {args.variant} {size} B: {stats}', flush=True)


if __name__ == '__main__':
    main()
, '', line))
    if role is not None:
        raise ValueError('Incomplete bpftrace map output')
    return counts


def run_offcpu(directory, variant, c, exe, bpf):
    directory.mkdir()
    script = directory/'dma-offcpu.bt'
    script.write_text(OFFCPU.replace('WORKER_PROBES', WORKER_PROBES if c['interface']=='async' else ''))
    # command_run creates its own directory and independently validates DMA counts.
    out = directory/'capture'
    raw = out/'blocked-stacks.txt'
    argv = [bpf['path'], '-q', '-o', str(raw), str(script), '-c', shlex.join(native_workload(exe,c))]
    status = command_run(out, 'bpftrace-offcpu', argv, c)
    (directory/'status.json').write_text(json.dumps(status,indent=2)+'\n')
    if status['status'] != 'ok':
        raise RuntimeError(f'bpftrace offcpu failed: {status}; inspect stderr.log')
    with raw.open() as f:
        counts = fold_offcpu(f)
    if not counts or not any(k[0]=='caller' for k in counts):
        raise ValueError('Missing caller blocked stack samples')
    if c['interface']=='async' and not any(k[0]=='worker' for k in counts):
        raise ValueError('Missing DMA worker blocked stack samples')
    if not any(any('fpgagpu_' in f or 'channel_work' in f for f in k) for k in counts):
        raise ValueError('No DMA call-chain symbols in blocked stack samples')
    write_folded(directory/'offcpu.folded', counts)
    render(directory/'offcpu.svg', counts, f'{variant} / {c["bytes"]} B / blocked off-CPU', 'ns')
    totals = {role:sum(n for k,n in counts.items() if k[0]==role) for role in ('caller','worker')}
    (directory/'offcpu-summary.json').write_text(json.dumps(dict(
        role_ns=totals, stack_count=len(counts),
        scope='DMA ioctl / channel_work; whole command incl warmup and verification',
        metric='blocked switch-out to next switch-in, includes wake-to-run delay; excludes runnable preemption and pending FIFO residency',
        unit='ns'), indent=2)+'\n')
    print(f'PASS offcpu {variant} {c["bytes"]} B: {totals}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant', choices=('v1','v2','v3d8','v3d64'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    _, _, polling, coarse = VARIANTS[args.variant]
    params = Path('/sys/module/fpgagpu_driver/parameters')
    expected = dict(dma_polling='Y' if polling else 'N', dma_coarse_locking='Y' if coarse else 'N',
                    dma_channel_limit='2')
    actual = {k:(params/k).read_text().strip() for k in expected}
    if actual != expected:
        raise ValueError(f'Wrong driver settings: {actual}')
    perf = version('perf')
    if not perf.get('path'):
        raise RuntimeError('perf is required for flame graphs')
    policies = policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(variant=args.variant, perf=perf, settings=actual,
        policies=policies, event='cpu-clock', frequency_hz=199, call_graph='fp',
        scope='system-wide whole command including setup/warmup/verification',
        dma_filter='benchmark_dma* comm OR fpgagpu_driver module/fpgagpu_* symbol in stack',
        caveat='FP user stacks may be incomplete; IRQs can appear in interrupted task; excludes off-CPU waits'), indent=2)+'\n')
    exe = Path(__file__).resolve().parent/'benchmark_dma_process'
    for size in WORK:
        if policy_settings() != policies:
            raise ValueError('CPU policy changed during experiment')
        c = config(args.variant, size)
        directory = root/f'b{size}'
        data = directory/'perf.data'
        argv = [perf['path'], 'record', '-a', '-e', 'cpu-clock', '-F', '199',
                '--call-graph', 'fp', '-o', str(data), '--', *native_workload(exe,c)]
        status = command_run(directory, 'perf-record', argv, c)
        (directory/'status.json').write_text(json.dumps(status,indent=2)+'\n')
        if status['status'] != 'ok':
            raise RuntimeError(f'perf record failed: {status}')
        script = directory/'perf.script'
        with script.open('w') as out, (directory/'perf-script.stderr').open('w') as err:
            subprocess.run([perf['path'], 'script', '-i', str(data),
                            '-F', 'comm,pid,tid,time,event,ip,sym,dso'],
                           stdout=out, stderr=err, check=True, timeout=120)
        with script.open() as f:
            system, dma, stats = fold(f)
        (directory/'samples.json').write_text(json.dumps(stats,indent=2)+'\n')
        if not dma or not stats['module_samples'] or stats['empty_stacks'] > stats['headers'] * .1:
            raise ValueError(f'Missing DMA symbols or unusable stacks: {stats}')
        for name, counts in [('system',system),('dma',dma)]:
            write_folded(directory/f'{name}.folded', counts)
            render(directory/f'{name}.svg', counts, f'{args.variant} / {size} B / {name} CPU flame graph')
        print(f'PASS flame {args.variant} {size} B: {stats}', flush=True)


if __name__ == '__main__':
    main()
