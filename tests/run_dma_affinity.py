#!/usr/bin/env python3
"""V4 controlled IRQ/workqueue placement experiment; no bitstream changes."""
import argparse
from collections import defaultdict
import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import signal

from dma_affinity_policy import cpulist
from dma_matrix_case import dma_stats,check_stats
from dma_dispatch_report import read_events, Scheduler, validate_request, gap, t, write_csv, describe
from dma_wakeup_report import events,split


def cpu_topology(cpu):
    path=Path(f'/sys/devices/system/cpu/cpu{cpu}/topology')
    return tuple((path/k).read_text().strip() for k in ('physical_package_id','core_id'))


def execute(argv,root,mode,expected,env=None):
    before=dma_stats()
    with (root/f'{mode}.log').open('w') as log:
        proc=subprocess.Popen(argv,stdout=log,stderr=subprocess.STDOUT,env=env,start_new_session=True)
        try:
            rc=proc.wait(timeout=1500)
        except BaseException:
            os.killpg(proc.pid,signal.SIGTERM)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid,signal.SIGKILL)
                proc.wait()
            raise
    if rc:
        raise RuntimeError(f'{mode} failed: '+(root/f'{mode}.log').read_text()[-5000:])
    check_stats(before,dma_stats(),(expected,0))
    if re.search(r'\b(?:lost|dropped)\s+\d+\s+events|\bERROR:',(root/f'{mode}.log').read_text(),re.I):
        raise RuntimeError(f'{mode}: BPF loss/error')


def phases(path):
    with path.open() as f:
        return list(csv.DictReader(f))


MAX_MISSING_IRQ_FRACTION=0.005
MIN_RESOLVED_FRACTION=0.99


def validate_affinity_request(rid,req,irq,phase_end,irq_cpu):
    """Only a missing IRQ marker AND missing CPU companion is tolerated.

    All other request markers, ordering, execution ownership and phase gates
    remain mandatory. Neither the missing timestamp nor CPU is reconstructed.
    Hardware completion counts are checked independently by execute().
    """
    missing='irq' not in req
    validate_request(req,'v3d1',allow_missing_irq=missing)
    if max(ts for ts,_ in req.values())>phase_end:
        raise ValueError(f'Request {rid}: marker outside phase')
    if missing:
        if rid in irq:
            raise ValueError(f'Request {rid}: orphan IRQ CPU companion')
    elif irq.get(rid)!=(t(req,'irq'),irq_cpu):
        raise ValueError(f'Request {rid}: IRQ marker/CPU companion mismatch')
    return not missing


def analyze(root,plan):
    base=phases(root/'baseline/dma-reuse-runs.csv')
    trace=phases(root/'traced/dma-reuse-runs.csv')
    for group in (base,trace):
        if len(group)!=len(plan['arms'])**2 or len({r['pagemap_sha256'] for r in group})!=1 or any(r['pfn_visible']!='True' for r in group):
            raise ValueError('Inconsistent phase count or physical page layout')
    requests,switches,wakes,counts,_=read_events(root/'events.txt')
    irq,waking,activated,switched=events(root/'events.txt')
    sched=Scheduler(switches,wakes)
    all_rows=[]
    coverage=[]
    for phase in trace:
        lo,hi=int(phase['start_ns']),int(phase['end_ns'])
        items=sorted(((rid,r) for rid,r in requests.items() if lo<=t(r,'prepare_begin')<=hi),
                     key=lambda x:t(x[1],'start'))
        if len(items)!=int(phase['operations']):
            raise ValueError('Unexpected request count')
        missing=[rid for rid,r in items if not validate_affinity_request(rid,r,irq,hi,plan['irq_cpu'])]
        missing_set=set(missing)
        phase_name=f"r{phase['round']}-p{phase['position']}"
        phase_coverage=dict(phase=phase_name,placement=phase['placement'],
                            requests=len(items),missing_irq=len(missing),missing_ids=missing,
                            adjacent_pairs=max(0,len(items)-1),excluded_pairs=0,resolved_pairs=0)
        coverage.append(phase_coverage)
        # Never join non-adjacent requests across a missing IRQ. Retain explicit
        # excluded rows so that the denominator is the full adjacency set.
        for (aid,a),(bid,b) in zip(items,items[1:]):
            identity=dict(variant='v3d1',phase=phase_name,placement=phase['placement'],
                          prev_id=aid,next_id=bid)
            if aid in missing_set or bid in missing_set:
                phase_coverage['excluded_pairs']+=1
                all_rows.append(dict(**identity,detailed=False,resolved=False,trace_status='missing_irq'))
                continue
            row,detail=gap(a,b,'v3d1',sched,next_id=bid)
            row.update(identity,trace_status='unresolved_scheduler')
            if detail:
                wake=split(irq,waking,activated,switched,row)
                row.update(wake)
                if phase['placement']!='default':
                    cpu=plan['irq_cpu'] if phase['placement'].startswith('same') else plan['remote_cpu']
                    if wake['run_cpu']!=cpu or wake['wakeup_target_cpu']!=cpu:
                        raise ValueError(f'Worker affinity mismatch {phase["placement"]}: {wake}')
                if wake['resolved']:
                    row['trace_status']='resolved'
                    phase_coverage['resolved_pairs']+=1
            all_rows.append(row)
    (root/'trace-coverage.json').write_text(json.dumps(coverage,indent=2)+'\n')
    if any(c['missing_irq']/c['requests']>MAX_MISSING_IRQ_FRACTION for c in coverage):
        raise ValueError('Missing IRQ marker fraction exceeds 0.5% in a phase; inspect trace-coverage.json')
    if set(irq)!={rid for rid,r in requests.items() if 'irq' in r}:
        raise ValueError('Unexpected IRQ companion records')
    if len(requests)!=sum(int(p['operations']) for p in trace):
        raise ValueError('Requests outside phase gates')
    write_csv(root/'affinity-gaps.csv',all_rows)
    summary=[]
    for arm in plan['arms']:
        rows=[r for r in all_rows if r['placement']==arm]
        resolved=[r for r in rows if r['detailed'] and r.get('resolved')]
        if not resolved or len(resolved)/len(rows)<MIN_RESOLVED_FRACTION:
            raise ValueError(f'{arm}: resolved pair coverage below 99% ({len(resolved)}/{len(rows)})')
        for key in ('gap_ns','irq_to_resume_ns','irq_to_waking_ns','waking_to_wakeup_ns','wakeup_to_run_ns','executor_resume_ns','retire_ns','unlock_to_acquire_ns','program_ns'):
            summary.append(dict(placement=arm,stage=key[:-3],resolved=len(resolved),all_gaps=len(rows),
                                remote_pct=100*sum(r['remote_target'] for r in resolved)/len(resolved),
                                **describe([r[key] for r in resolved]),
                                p99_us=sorted(r[key] for r in resolved)[(99*len(resolved)+99)//100-1]/1000))
    write_csv(root/'affinity-stage-summary.csv',summary)
    wall=[]
    for mode,group in [('baseline',base),('traced',trace)]:
        for arm in plan['arms']:
            rows=[r for r in group if r['placement']==arm]
            if len(rows)!=len(plan['arms']):
                raise ValueError('Unbalanced placement arms')
            energies=[]
            host=[]
            for r in rows:
                label=f"r{r['round']}-p{r['position']}-{arm}"
                c=json.loads((root/mode/f'{label}.counters.json').read_text())
                b,a=c['before'],c['after']
                if b['policy']!=a['policy']:
                    raise ValueError('Frequency policy changed during phase')
                # Host-wide non-idle CPU ticks; not DMA-attributed CPU time.
                x,y=b['cpu_ticks']['cpu'],a['cpu_ticks']['cpu']
                host.append(sum(y[i]-x[i] for i in (0,1,2,5,6,7))/os.sysconf('SC_CLK_TCK'))
                packages=[k for k,v in b['rapl'].items() if v['name'].startswith('package') and k in a['rapl']]
                if packages:
                    energies.append(sum((a['rapl'][k]['energy_uj']-b['rapl'][k]['energy_uj'])%b['rapl'][k]['range_uj'] for k in packages)/1e6)
            wall.append(dict(mode=mode,placement=arm,n=len(rows),
                wall_ms=statistics.median(float(r['wall_ms']) for r in rows),
                caller_cpu_s=statistics.median(float(r['caller_cpu_s']) for r in rows),
                host_nonidle_cpu_s=statistics.median(host),
                package_energy_j=statistics.median(energies) if len(energies)==len(rows) else '',
                cycles_op=statistics.median(float(r['cycles_op']) for r in rows)))
    write_csv(root/'affinity-wall-summary.csv',wall)
    lines=['# V4 IRQ-aware DMA placement','',
           'Same 16 persistent callers, 1 MiB H2C, 256 requests/caller, D1, single H2C engine. All arms use async V3 execution; default retains original unbound workqueue mask. IRQ fixed for all arms; callers excluded from the two tested CPUs. Rotated order, same buffers within each mode.',
           'PM QoS arms request 0 us CPU DMA latency through a phase-scoped fd; this is system-wide, not a per-CPU setting.',
           'CPU time: caller sum and host-wide non-idle CPU, not DMA-attributed total. RAPL package energy if readable, not board energy.',
           '', '| Mode | Placement | Wall ms | Caller CPU s | Host CPU s | Package J | RUN cycles/op |',
           '|---|---|---:|---:|---:|---:|---:|']
    for r in wall:
        energy=f"{r['package_energy_j']:.3f}" if r['package_energy_j']!='' else 'N/A'
        lines.append(f"| {r['mode']} | {r['placement']} | {r['wall_ms']:.3f} | {r['caller_cpu_s']:.3f} | {r['host_nonidle_cpu_s']:.3f} | {energy} | {r['cycles_op']:.3f} |")
    lines+=['','## Trace coverage','','| Placement | IRQ missing / requests | Excluded adjacent pairs | Resolved / all adjacent pairs |','|---|---:|---:|---:|']
    for arm in plan['arms']:
        c=[x for x in coverage if x['placement']==arm]
        lines.append(f"| {arm} | {sum(x['missing_irq'] for x in c)}/{sum(x['requests'] for x in c)} | {sum(x['excluded_pairs'] for x in c)} | {sum(x['resolved_pairs'] for x in c)}/{sum(x['adjacent_pairs'] for x in c)} |")
    lines+=['','Missing IRQ markers are never synthesized. Only IRQ-only omissions with no companion event are allowed (max 0.5% per phase); adjacent affected pairs are excluded without bridging. Each arm must resolve at least 99% of its original adjacent pairs. Other lifecycle errors, CPU mismatch, or detected buffer loss remain fatal.']
    lines+=['','| Placement | Stage | N / gaps | Mean us | P95 us | P99 us | Remote % |','|---|---|---:|---:|---:|---:|---:|']
    for r in summary:
        lines.append(f"| {r['placement']} | {r['stage']} | {r['resolved']}/{r['all_gaps']} | {r['mean_us']:.3f} | {r['p95_us']:.3f} | {r['p99_us']:.3f} | {r['remote_pct']:.2f} |")
    lines+=['','Raw per-phase CPU idle residency, policy settings and RAPL counters are retained in baseline/traced phase JSON. IPI interrupt counters are exploratory observations, not causal attribution. High-frequency power/IPI event streams are disabled in the primary latency trace to limit observer effects.']
    (root/'affinity-summary.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines),flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--pci',required=True)
    args=p.parse_args()
    root=args.output.resolve()
    root.mkdir(parents=True)
    here=Path(__file__).resolve().parent
    pci=Path('/sys/bus/pci/devices')/args.pci
    irqs=list((pci/'msi_irqs').iterdir())
    if len(irqs)!=1:
        raise ValueError('Experiment requires one MSI vector')
    irq=Path('/proc/irq')/irqs[0].name
    affinity=irq/'smp_affinity_list'
    effective=irq/'effective_affinity_list'
    original_irq=affinity.read_text().strip()
    wq=Path('/sys/bus/workqueue/devices')/('fpgagpu-'+args.pci)
    original_mask=(wq/'cpumask').read_text().strip()
    original_strict=(wq/'affinity_strict').read_text().strip()
    available=os.sched_getaffinity(0)
    wq_cpus={cpu for cpu in available if int(original_mask.replace(',',''),16)&(1<<cpu)}
    effective_cpus=cpulist(effective.read_text())
    if not effective_cpus & wq_cpus:
        raise ValueError('IRQ CPU outside eligible workqueue mask')
    local=min(effective_cpus&wq_cpus)
    topo=cpu_topology(local)
    remote_candidates=[cpu for cpu in sorted(wq_cpus) if cpu_topology(cpu)[0]==topo[0] and cpu_topology(cpu)[1]!=topo[1]]
    if not remote_candidates:
        raise ValueError('No distinct same-package core available')
    remote=remote_candidates[0]
    excluded={cpu for cpu in available if cpu_topology(cpu) in (topo,cpu_topology(remote))}
    callers=sorted(available-excluded)
    if not callers:
        raise ValueError('No remaining caller CPUs')
    arms=['default','same','remote']
    if os.access('/dev/cpu_dma_latency',os.W_OK):
        arms+=['remote_qos','same_qos']
    plan=dict(arms=arms,irq_cpu=local,remote_cpu=remote,caller_cpus=callers,wq=str(wq),
              original_mask=original_mask,original_strict=original_strict,effective_irq=str(effective),
              original_irq=original_irq,pci=args.pci,irq=irq.name)
    (root/'plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    bpf=shutil.which('bpftrace')
    if not bpf:
        raise RuntimeError('bpftrace required')
    active=subprocess.run(['systemctl','is-active','--quiet','irqbalance']).returncode==0
    try:
        if active:
            subprocess.run(['systemctl','stop','irqbalance'],check=True)
        affinity.write_text(str(local)+'\n')
        if cpulist(effective.read_text())!={local}:
            raise ValueError('Cannot fix MSI IRQ CPU')
        cmd=[sys.executable,'-u',str(here/'run_dma_reuse.py'),'--rounds',str(len(arms)),
             '--processes','16','--affinity-plan',str(root/'plan.json'),'--output']
        expected=len(arms)**2*16*256+16*32
        execute(cmd+[str(root/'baseline')],root,'baseline',expected)
        script=root/'affinity.bt'
        source=(here/'dma_dispatch.bt').read_text()
        # No V2 in this experiment; omit mutex scheduler probes to reduce observer effect.
        start=source.index('// Linux 6.8 mutex slow path')
        source=source[:start]+source[source.index('END\n',start):]
        start=source.index('    // Only track a task')
        stop=source.index('    @marks = count();',start)
        source=source[:start]+source[stop:]
        source=source.replace('    clear(@lock_request);\n','').replace('    clear(@lock_schedule_enter);\n','')
        # Avoid per-idle-transition printf: the prior run emitted 26.9M
        # idle events, potentially perturbing the path being measured.
        # Phase snapshots still record idle residency, RAPL and IPI counts.
        script.write_text(source)
        (root/'optional-probes.json').write_text(json.dumps([],indent=2)+'\n')
        execute([bpf,'-q','-o',str(root/'events.txt'),str(script),'-c',
                 shlex.join(cmd+[str(root/'traced'),'--dispatch-trace'])],
                root,'traced',expected,dict(os.environ,BPFTRACE_PERF_RB_PAGES='512'))
        analyze(root,plan)
    finally:
        # Restore system settings even if the experiment fails.
        try:
            (wq/'cpumask').write_text(original_mask+'\n')
            (wq/'affinity_strict').write_text(original_strict+'\n')
        finally:
            try:
                affinity.write_text(original_irq+'\n')
            finally:
                if active:
                    subprocess.run(['systemctl','start','irqbalance'],check=True)


if __name__=='__main__':
    def terminate(signum,frame):
        raise KeyboardInterrupt('Affinity experiment terminated')
    signal.signal(signal.SIGTERM,terminate)
    main()
