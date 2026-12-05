#!/usr/bin/env python3
"""Split terminal IRQ-to-wakeup into initiation and activation; preserve CPU placement."""
from bisect import bisect_left, bisect_right
from collections import defaultdict, Counter
import csv
import math
import re
import statistics
from pathlib import Path


def events(path):
    irq, waking, activated, switched = {}, defaultdict(list), {}, {}
    counts, declared = Counter(), {}
    for line in path.read_text().splitlines():
        f=line.split()
        if not f:
            continue
        if f[0] in ('I','K','U','R'):
            kind=f[0]
            if len(f)!=({'I':4,'K':5,'U':5,'R':4}[kind]):
                raise ValueError('Malformed supplemental event: '+line)
            ts,tid,*cpu=map(int,f[1:])
            counts[kind]+=1
            if kind=='K':
                waking[tid].append((ts,*cpu))
                continue
            key=tid if kind=='I' else (tid,ts)
            dest={'I':irq,'U':activated,'R':switched}[kind]
            if key in dest:
                raise ValueError('Duplicate supplemental event: '+line)
            dest[key]=(ts,*cpu) if kind=='I' else tuple(cpu)
        else:
            m=re.fullmatch(r'@(irqcpu|waking|wakecpu|runcpu):\s*(\d+)',line.strip())
            if m:
                declared[{'irqcpu':'I','waking':'K','wakecpu':'U','runcpu':'R'}[m[1]]]=int(m[2])
    if not all(counts[k] and counts[k]==declared.get(k) for k in ('I','K','U','R')):
        raise ValueError(f'Supplemental event loss: {counts}, {declared}')
    for values in waking.values():
        values.sort()
    return irq,waking,activated,switched


def split(irq, waking, activated, switched, gap):
    rid,pid=int(gap['prev_id']),int(gap['prev_tid'])
    start,irq_cpu=irq[rid]
    wake=start+int(gap['irq_to_wake_ns'])
    run=wake+int(gap['executor_runqueue_ns'])
    wake_cpu,target_cpu=activated[pid,wake]
    run_cpu,=switched[pid,run]
    k=waking.get(pid,[])
    lo=bisect_left(k,(start,-1,-1))
    hi=bisect_right(k,(wake,2**32,2**32))
    row=dict(variant=gap['variant'],phase=gap['phase'],request_id=rid,executor_tid=pid,
        irq_ns=start,wakeup_ns=wake,switch_in_ns=run,irq_cpu=irq_cpu,
        waking_cpu='',waking_target_hint='',wakeup_cpu=wake_cpu,wakeup_target_cpu=target_cpu,
        run_cpu=run_cpu,remote_target=irq_cpu!=target_cpu,
        different_activation_cpu=irq_cpu!=wake_cpu,
        migrated_after_activation=target_cpu!=run_cpu,
        irq_to_wakeup_ns=wake-start,wakeup_to_run_ns=run-wake,
        resolved=False,irq_to_waking_ns='',waking_to_wakeup_ns='',waking_ns='')
    if hi-lo!=1:
        return row
    ts,waker,hint=k[lo]
    row.update(resolved=True,waking_ns=ts,waking_cpu=waker,waking_target_hint=hint,
        irq_to_waking_ns=ts-start,waking_to_wakeup_ns=wake-ts)
    if row['irq_to_waking_ns']+row['waking_to_wakeup_ns']!=row['irq_to_wakeup_ns']:
        raise ValueError('Non-additive wakeup intervals')
    return row


def csvout(path,rows):
    with path.open('w') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def summarize(rows,group,kind):
    result=dict(group=group,kind=kind,n=len(rows),
        resolved=sum(r['resolved'] for r in rows),
        remote_target_fraction=sum(r['remote_target'] for r in rows)/len(rows),
        different_activation_cpu_fraction=sum(r['different_activation_cpu'] for r in rows)/len(rows))
    for key in ('irq_to_wakeup_ns','irq_to_waking_ns','waking_to_wakeup_ns','wakeup_to_run_ns'):
        # All three IRQ-to-wakeup stages must use the same resolved population.
        vals=sorted(r[key]/1000 for r in rows if r['resolved'])
        result.update({key[:-3]+'_mean_us':statistics.mean(vals) if vals else '',
                       key[:-3]+'_median_us':statistics.median(vals) if vals else '',
                       key[:-3]+'_p95_us':vals[math.ceil(len(vals)*.95)-1] if vals else ''})
    return result


def analyze_wakeup(root):
    irq,waking,activated,switched=events(root/'events.txt')
    with (root/'dispatch-gaps.csv').open() as f:
        all_gaps=list(csv.DictReader(f))
    rows=[split(irq,waking,activated,switched,r) for r in all_gaps if r['detailed']=='True']
    if not rows:
        raise ValueError('No detailed dispatch gaps')
    groups=defaultdict(list)
    for r in rows:
        v=r['variant']
        groups[v,'all'].append(r)
        groups[v,'phase:'+r['phase']].append(r)
        groups[v,'activation:'+('different_cpu' if r['different_activation_cpu'] else 'irq_cpu')].append(r)
        groups[v,'target:'+('remote' if r['remote_target'] else 'local')].append(r)
        groups[v,'executor:'+str(r['executor_tid'])].append(r)
    summaries=[summarize(group,v,kind) for (v,kind),group in sorted(groups.items())]
    for v in ('v2','v3d1'):
        overall=next(x for x in summaries if x['group']==v and x['kind']=='all')
        if not overall['resolved']:
            raise ValueError('No resolved waking chain for '+v)
    csvout(root/'wakeup-pairs.csv',rows)
    csvout(root/'wakeup-summary.csv',summaries)
    lines=['# IRQ wake initiation vs activation','',
           'Same-buffer D1, 16 processes, one H2C channel. The terminal IRQ marker precedes complete().',
           'sched_waking marks wake initiation; sched_wakeup marks activation. Different activation CPU is observed context, not proof of a particular IPI path.',
           'waking_target_hint is the target CPU reported at sched_waking; wakeup_target_cpu is the final target reported at sched_wakeup.',
           'Only unique waking events between IRQ and matched sched_wakeup are resolved; no guessed intervals. Means use that same resolved subset.',
           '', '| Variant | Group | Resolved / N | IRQ to waking us | Waking to wakeup us | Wakeup to run us | Different activation CPU % |',
           '|---|---|---:|---:|---:|---:|---:|']
    for r in summaries:
        if r['kind'].startswith('executor:'):
            continue
        fmt=lambda key: f'{r[key]:.3f}' if r[key]!='' else 'N/A'
        lines.append(f'| {r["group"]} | {r["kind"]} | {r["resolved"]}/{r["n"]} | {fmt("irq_to_waking_mean_us")} | {fmt("waking_to_wakeup_mean_us")} | {fmt("wakeup_to_run_mean_us")} | {100*r["different_activation_cpu_fraction"]:.1f} |')
    lines+=['','CPU placement is observational; no CPU-affinity intervention, IPI or C-state probes in this follow-up. Do not infer causality from CPU IDs alone.']
    (root/'wakeup-summary.md').write_text('\n'.join(lines)+'\n')
    print('PASS wakeup analysis:',len(rows),'gaps',flush=True)


if __name__=='__main__':
    import sys
    analyze_wakeup(Path(sys.argv[1]))
