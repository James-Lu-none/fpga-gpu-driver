"""Matched five-arm overview: exact lifecycle markers, untraced RAPL/time."""
import bisect
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import re
import statistics

from dma_dispatch_report import NAMES, COMMON, ASYNC, write_csv
from dma_affinity_policy import qos_target


def read_markers(path):
    requests={}
    observed=0
    declared=None
    with path.open() as f:
        for line in f:
            parts=line.split()
            if not parts:
                continue
            if parts[0]=='M':
                if len(parts)!=7:
                    raise ValueError('Malformed marker: '+line)
                ts,stage,engine,rid,tid,cpu=map(int,parts[1:])
                if not 1<=stage<=len(NAMES) or engine!=0 or rid<=0 or ts<=0:
                    raise ValueError('Unexpected marker: '+line)
                name=NAMES[stage-1]
                req=requests.setdefault(rid,{})
                if name in req:
                    raise ValueError(f'Duplicate marker: {rid}/{name}')
                req[name]=(ts,tid,cpu)
                observed+=1
            else:
                m=re.fullmatch(r'@marks:\s*(\d+)',line.strip())
                if m:
                    declared=int(m[1])
                elif re.search(r'\blost\b|\bdropped\b|\bERROR\b',line,re.I):
                    raise ValueError('Trace loss: '+line)
    if not observed or observed!=declared:
        raise ValueError(f'Event count mismatch: {observed}/{declared}')
    return requests,observed


def validate(req,arm,lo,hi,irq_cpu,caller_cpus):
    sync=arm in ('v1','v2')
    expected=set(COMMON+( () if sync else ASYNC))
    if set(req)!=expected:
        raise ValueError(f'{arm}: incomplete lifecycle {set(req)^expected}')
    if arm=='v1':
        path=('lock_begin','acquired','prepare_begin','prepared','start','irq',
              'resume','release_begin','release_end','unlock_begin')
    elif arm=='v2':
        path=('prepare_begin','prepared','lock_begin','acquired','start','irq',
              'resume','unlock_begin','release_begin','release_end')
    else:
        path=('prepare_begin','prepared','enqueue','dequeue','lock_begin','acquired',
              'start','irq','resume','unlock_begin','publish','release_begin','release_end')
    ts=[req[k][0] for k in path]
    if ts!=sorted(ts) or ts[0]<lo or ts[-1]>hi:
        raise ValueError(f'{arm}: invalid marker ordering or phase boundary')
    if req['irq'][2]!=irq_cpu:
        raise ValueError('IRQ CPU mismatch')
    caller=req['prepare_begin'][1]
    executor=req['start'][1]
    caller_keys=('prepare_begin','prepared','release_begin','release_end')+(() if sync else ('enqueue',))
    executor_keys=('lock_begin','acquired','start','resume','unlock_begin')+(() if sync else ('dequeue','publish'))
    if any(req[k][1]!=caller or req[k][2] not in caller_cpus for k in caller_keys):
        raise ValueError('Caller ownership/affinity mismatch')
    if any(req[k][1]!=executor for k in executor_keys) or (sync and caller!=executor):
        raise ValueError('Executor ownership mismatch')
    if arm.startswith('same') and any(req[k][2]!=irq_cpu for k in executor_keys):
        raise ValueError('Pinned worker executed outside IRQ CPU')
    return ts


def read_phases(root,mode):
    with (root/mode/'dma-reuse-runs.csv').open() as f:
        return list(csv.DictReader(f))


def rapl_delta(before,after):
    keys={k for k,v in before.items() if v['name'].startswith('package')}
    if not keys or keys!={k for k,v in after.items() if v['name'].startswith('package')}:
        raise ValueError('Missing or inconsistent RAPL package counters')
    energy=power=0.
    for k in keys:
        a,b=before[k],after[k]
        if a['range_uj']!=b['range_uj'] or a['range_uj']<=0:
            raise ValueError('RAPL range changed')
        interval=(b['timestamp_ns']-a['timestamp_ns'])/1e9
        if interval<=0:
            raise ValueError('Invalid RAPL interval')
        joules=(b['energy_uj']-a['energy_uj'])%a['range_uj']/1e6
        energy+=joules
        power+=joules/interval
    return energy,power


def analyze_overview(root,plan):
    arms=plan['arms']
    groups={mode:read_phases(root,mode) for mode in ('baseline','traced')}
    phase_rows=[]
    for mode,rows in groups.items():
        if len(rows)!=len(arms)**2 or len({r['pagemap_sha256'] for r in rows})!=1 or any(r['pfn_visible']!='True' for r in rows):
            raise ValueError('Unbalanced experiment or changed physical buffer layout')
        for arm in arms:
            if sum(r['placement']==arm for r in rows)!=len(arms):
                raise ValueError('Wrong repetitions')
        for r in rows:
            arm=r['placement']
            label=f"r{r['round']}-p{r['position']}-{arm}"
            c=json.loads((root/mode/f'{label}.counters.json').read_text())
            b,a=c['before'],c['after']
            target=qos_target(plan,arm)
            expected=plan['default_effective_qos_us'] if target is None else target
            if b['effective_qos_us']!=expected or a['effective_qos_us']!=expected or b['policy']!=a['policy']:
                raise ValueError('QoS or frequency policy changed')
            energy,power=rapl_delta(b['rapl'],a['rapl'])
            phase_rows.append(dict(mode=mode,arm=arm,round=r['round'],position=r['position'],
                    operations=int(r['operations']),wall_s=float(r['wall_ms'])/1000,
                    caller_cpu_s=float(r['caller_cpu_s']),package_energy_j=energy,
                    package_mean_power_w=power,cycles_op=float(r['cycles_op'])))
    write_csv(root/'overview-phase-metrics.csv',phase_rows)

    requests,marks=read_markers(root/'events.txt')
    trace=sorted(groups['traced'],key=lambda r:int(r['start_ns']))
    starts=[int(r['start_ns']) for r in trace]
    phase_reqs=defaultdict(list)
    for rid,req in requests.items():
        ts=min(v[0] for v in req.values())
        i=bisect.bisect_right(starts,ts)-1
        if i<0:
            raise ValueError('Marker before first phase')
        phase=trace[i]
        validate(req,phase['placement'],starts[i],int(phase['end_ns']),
                 plan['irq_cpu'],set(plan['caller_cpus']))
        phase_reqs[i].append((rid,req))
    gaps=[]
    coverage=[]
    for i,phase in enumerate(trace):
        items=sorted(phase_reqs[i],key=lambda item:item[1]['start'][0])
        if len(items)!=int(phase['operations']):
            raise ValueError('Incomplete phase request coverage')
        arm=phase['placement']
        for (aid,a),(bid,b) in zip(items,items[1:]):
            gap=b['start'][0]-a['irq'][0]
            if gap<0:
                raise ValueError('Overlapping single-engine requests')
            gaps.append(dict(arm=arm,round=phase['round'],position=phase['position'],
                             prev_id=aid,next_id=bid,gap_ns=gap))
        coverage.append(dict(arm=arm,round=phase['round'],position=phase['position'],
                             requests=len(items),adjacent_pairs=len(items)-1))
    write_csv(root/'overview-gaps.csv',gaps)
    (root/'trace-coverage.json').write_text(json.dumps(dict(markers=marks,phases=coverage),indent=2)+'\n')

    summary=[]
    lines=['# Five-arm DMA overview','','16 persistent callers, 1 MiB H2C, 256 requests/caller, single engine; 5 rotated phases per arm and mode. Fixed MSI IRQ CPU, same caller mask and page layout within each mode. V1 coarse locking emulates the original lock scope; V2 reduced sync lock; V3 default unbound worker; V4 local worker; V4+QoS local worker with 252 us system-wide constraint.',
           'Wall, caller CPU, package energy and mean power are medians of untraced phases. Gaps are exact software marker intervals from a separate marker-only traced run, all adjacent requests within each phase, not conditioned on backlog or scheduler state. No pinned-page remeasurement.',
           '', '| Arm | Wall s | Caller CPU s | Mean gap us | P99 gap us | Package J | Mean W | Pairs |',
           '|---|---:|---:|---:|---:|---:|---:|---:|']
    for arm in arms:
        rows=[r for r in phase_rows if r['arm']==arm and r['mode']=='baseline']
        traced=[r for r in phase_rows if r['arm']==arm and r['mode']=='traced']
        vals=sorted(r['gap_ns']/1000 for r in gaps if r['arm']==arm)
        if not vals:
            raise ValueError('No gaps')
        row=dict(arm=arm,n=len(rows),adjacent_pairs=len(vals),
                 **{k:statistics.median(r[k] for r in rows) for k in ('wall_s','caller_cpu_s','package_energy_j','package_mean_power_w','cycles_op')},
                 mean_gap_us=statistics.mean(vals),p99_gap_us=vals[math.ceil(.99*len(vals))-1],
                 traced_wall_s=statistics.median(r['wall_s'] for r in traced))
        summary.append(row)
        lines.append(f"| {arm} | {row['wall_s']:.3f} | {row['caller_cpu_s']:.3f} | {row['mean_gap_us']:.3f} | {row['p99_gap_us']:.3f} | {row['package_energy_j']:.3f} | {row['package_mean_power_w']:.3f} | {len(vals)} |")
    write_csv(root/'overview-summary.csv',summary)
    (root/'overview-summary.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines),flush=True)
