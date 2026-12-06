#!/usr/bin/env python3
"""Strict reconstruction of single-engine dispatch gaps from explicit KMD markers."""
import bisect
from collections import defaultdict, Counter
import csv
from html import escape
import json
import math
from pathlib import Path
import re
import statistics

NAMES = ('prepare_begin','prepared','enqueue','dequeue','lock_begin','acquired',
         'irq','start','resume','unlock_begin','release_begin','release_end','publish')
COMMON = ('prepare_begin','prepared','lock_begin','acquired','start','irq','resume',
          'unlock_begin','release_begin','release_end')
ASYNC = ('enqueue','dequeue','publish')
V2_STAGES = ('irq_to_wake','executor_runqueue','executor_resume','retire',
             'unlock_to_next_wake','next_runqueue','next_lock_acquire','program')
V2_MUTEX_SPLIT_STAGES = ('next_scheduler_resume','next_mutex_retry_to_acquired')
V3_STAGES = ('irq_to_wake','executor_runqueue','executor_resume','retire',
             'unlock_to_publish','publish_to_dequeue',
             'dequeue_to_lock','lock_acquire','program')


def read_events(path):
    requests = {}
    switches, wakes = defaultdict(list), defaultdict(list)
    counts, declared = Counter(), {}
    lock_schedules = defaultdict(list)
    for line in path.open():
        fields=line.split()
        if not fields:
            continue
        kind=fields[0]
        if kind in ('M','S','W'):
            if len(fields) != {'M':6,'S':5,'W':3}[kind]:
                raise ValueError(f'Malformed event: {line}')
            values=list(map(int,fields[1:]))
            counts[kind]+=1
            if kind=='M':
                ts,stage,engine,rid,tid=values
                if not 1<=stage<=len(NAMES) or engine!=0 or rid<=0 or ts<=0:
                    raise ValueError(f'Unexpected marker: {line}')
                req=requests.setdefault(rid,{})
                name=NAMES[stage-1]
                if name in req:
                    raise ValueError(f'Duplicate {name} on request {rid}')
                req[name]=(ts,tid)
            elif kind=='S':
                ts,prev,nxt,state=values
                if prev:
                    switches[prev].append((ts,False,state))
                if nxt:
                    switches[nxt].append((ts,True,0))
            else:
                ts,tid=values
                wakes[tid].append(ts)
        elif kind=='L':
            if len(fields)!=5:
                raise ValueError(f'Malformed mutex scheduling event: {line}')
            ts,pid,rid,entered=map(int,fields[1:])
            if not (0<entered<=ts and pid>0 and rid>0):
                raise ValueError(f'Invalid mutex scheduling event: {line}')
            counts[kind]+=1
            lock_schedules[pid,rid].append((entered,ts))
        else:
            m=re.fullmatch(r'@(marks|switches|wakes|lock_schedule_returns):\s*(\d+)',line.strip())
            if m:
                declared[{'marks':'M','switches':'S','wakes':'W','lock_schedule_returns':'L'}[m[1]]]=int(m[2])
            elif re.search(r'\blost\b|\bdropped\b|\bERROR\b',line,re.I):
                raise ValueError(f'BPF trace error/loss: {line}')
    if not all(counts[k] and counts[k]==declared.get(k) for k in ('M','S','W')):
        raise ValueError(f'Event count mismatch: observed={counts}, kernel={declared}')
    if counts['L']!=declared.get('L',0):
        raise ValueError(f'Mutex schedule return event count mismatch: observed={counts}, kernel={declared}')
    for events in switches.values():
        events.sort()
    for events in wakes.values():
        events.sort()
    return requests,switches,wakes,dict(counts),dict(lock_schedules)


def t(req,name):
    return req[name][0]


def tid(req,name):
    return req[name][1]


def ordered(values):
    return all(a<=b for a,b in zip(values,values[1:]))


def validate_request(req,variant,*,allow_missing_irq=False):
    expected=set(COMMON+(ASYNC if variant=='v3d1' else ()))
    if allow_missing_irq and 'irq' not in req:
        expected.remove('irq')
    if set(req)!=expected:
        raise ValueError(f'Incomplete or unexpected request markers: {set(req)^expected}')
    path=['prepare_begin','prepared']
    if variant=='v3d1':
        path+=['enqueue','dequeue']
    path+=['lock_begin','acquired','start','irq','resume','unlock_begin']
    if variant=='v3d1':
        path+=['publish']
    path+=['release_begin','release_end']
    if not ordered([t(req,k) for k in path if k in expected]):
        raise ValueError('Non-monotonic request lifecycle')
    if len({tid(req,k) for k in ('lock_begin','acquired','start','resume','unlock_begin')})!=1:
        raise ValueError('Executor changed within one request')
    if tid(req,'prepare_begin')!=tid(req,'prepared'):
        raise ValueError('Preparation changed caller')
    if len({tid(req,k) for k in ('prepared','release_begin','release_end')})!=1:
        raise ValueError('Benchmark caller must perform release')
    if variant=='v2' and tid(req,'prepared')!=tid(req,'start'):
        raise ValueError('V2 caller is not executor')
    if variant=='v3d1' and (tid(req,'enqueue')!=tid(req,'prepared') or
                            tid(req,'dequeue')!=tid(req,'start') or tid(req,'publish')!=tid(req,'start')):
        raise ValueError('V3 caller/worker mismatch')


class Scheduler:
    def __init__(self,switches,wakes,lock_schedules=None):
        self.events=switches
        self.times={k:[e[0] for e in v] for k,v in switches.items()}
        self.wakes=wakes
        self.lock_schedules=lock_schedules or {}

    def wake_chain(self,pid,begin,end):
        """Only accept a sleeping task at begin with an observed wake and switch-in.
        No zero-filling when wakeup preceded the boundary or trace is ambiguous.
        """
        events=self.events.get(pid,[])
        times=self.times.get(pid,[])
        before=bisect.bisect_right(times,begin)-1
        if before<0 or events[before][1] or not (events[before][2]&3):
            return None
        ws=self.wakes.get(pid,[])
        wi=bisect.bisect_left(ws,begin)
        if wi>=len(ws) or ws[wi]>end:
            return None
        wake=ws[wi]
        # A prior wake after switch-out means the target was already runnable.
        earlier=bisect.bisect_right(ws,events[before][0])
        if earlier<wi:
            return None
        i=bisect.bisect_left(times,wake)
        while i<len(events) and events[i][0]<=end:
            if events[i][1]:
                return dict(sleep_out=events[before][0],wake=wake,run=events[i][0])
            i+=1
        return None


    def mutex_resume_boundary(self,pid,rid,chain,lock_begin,acquired):
        """Match the same sleep call, not another scheduler invocation.

        Reject ambiguous/reblocked chains rather than inventing a split.
        The return is a scheduler-wrapper boundary, not the exact atomic
        ownership transfer. The remaining interval includes the mutex retry,
        slow-path cleanup, function returns and the driver acquired marker.
        """
        events=self.events.get(pid,[])
        times=self.times.get(pid,[])
        lo=bisect.bisect_right(times,chain['run'])
        hi=bisect.bisect_left(times,acquired)
        if any(not e[1] for e in events[lo:hi]):
            return None
        matches=[(entered,returned) for entered,returned in self.lock_schedules.get((pid,rid),[])
                 if lock_begin<=entered<=chain['sleep_out']<chain['wake']<=chain['run']<=returned<=acquired]
        if len(matches)!=1:
            return None
        return matches[0][1]


def gap(a,b,variant,sched,next_id=None):
    start,end=t(a,'irq'),t(b,'start')
    if end<start:
        raise ValueError('Overlapping single-channel starts/IRQ')
    ap,bp=tid(a,'start'),tid(b,'start')
    # Compare backlogged cross-caller handoffs versus same-worker draining.
    eligible=(ap!=bp and t(b,'lock_begin')<=start) if variant=='v2' else (
        ap==bp and t(b,'enqueue')<=start)
    row=dict(gap_ns=end-start,eligible=eligible,detailed=False,prev_tid=ap,next_tid=bp,
             release_ns=t(a,'release_end')-t(a,'release_begin'),
             release_overlap_next_dma_ns=max(0,min(t(a,'release_end'),t(b,'irq'))-max(t(a,'release_begin'),t(b,'start'))),
             irq_to_resume_ns=t(a,'resume')-start,
             retire_ns=t(a,'unlock_begin')-t(a,'resume'),
             unlock_to_acquire_ns=t(b,'acquired')-t(a,'unlock_begin'),
             program_ns=end-t(b,'acquired'),mutex_split_resolved=False)
    if min(row[k] for k in ('irq_to_resume_ns','retire_ns','unlock_to_acquire_ns','program_ns'))<0:
        raise ValueError('Invalid coarse gap order')
    if not eligible:
        return row,None
    first=sched.wake_chain(ap,start,t(a,'resume'))
    if first is None:
        return row,None
    bounds=[start,first['wake'],first['run'],t(a,'resume'),t(a,'unlock_begin')]
    detail=dict(executor=first)
    if variant=='v2':
        second=sched.wake_chain(bp,t(a,'unlock_begin'),t(b,'acquired'))
        if second is None:
            return row,None
        bounds += [second['wake'],second['run'],t(b,'acquired'),end]
        names=V2_STAGES
        detail['next_caller']=second
    else:
        bounds += [t(a,'publish'),t(b,'dequeue'),t(b,'lock_begin'),t(b,'acquired'),end]
        names=V3_STAGES
    if len(bounds)!=len(names)+1 or not ordered(bounds):
        return row,None
    segments={k:y-x for k,x,y in zip(names,bounds,bounds[1:])}
    if sum(segments.values())!=row['gap_ns']:
        raise ValueError('Non-additive decomposition')
    row.update(detailed=True,**{k+'_ns':v for k,v in segments.items()})
    detail.update(bounds_ns=bounds,segments_ns=segments)
    if variant=='v2' and next_id is not None:
        boundary=sched.mutex_resume_boundary(bp,next_id,second,t(b,'lock_begin'),t(b,'acquired'))
        if boundary is not None:
            resume=boundary-second['run']
            retry=t(b,'acquired')-boundary
            if resume+retry!=row['next_lock_acquire_ns']:
                raise ValueError('Non-additive mutex resume split')
            row.update(mutex_split_resolved=True,
                       next_scheduler_return_ns=boundary,
                       next_scheduler_resume_ns=resume,
                       next_mutex_retry_to_acquired_ns=retry)
            detail['mutex_split']=dict(scheduler_return_ns=boundary,
                                       scheduler_resume_ns=resume,
                                       mutex_retry_to_acquired_ns=retry)
    return row,detail


def write_csv(path,rows):
    keys=list(dict.fromkeys(k for r in rows for k in r))
    with path.open('w') as f:
        writer=csv.DictWriter(f,fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def describe(values):
    s=sorted(values)
    return dict(n=len(s),mean_us=statistics.mean(s)/1000,median_us=statistics.median(s)/1000,
                p95_us=s[math.ceil(len(s)*.95)-1]/1000,min_us=s[0]/1000,max_us=s[-1]/1000)


def representative_svg(path,variant,item):
    """Measured pair, not a synthetic sum of marginal medians.
    Overview lane timestamps share an axis; gap zoom is an independent axis.
    """
    a,b=item['a'],item['b']
    detail=item['detail']
    origin=min(t(a,'prepare_begin'),t(b,'prepare_begin'))
    finish=max(t(b,'irq'),t(a,'release_end'),t(b,'release_end'))
    colors={'cpu':'#2563eb','wait':'#94a3b8','engine':'#0d9488','gap':'#d97706'}
    width=1200
    left,right=155,1150
    def pos(ts):
        return left+(ts-origin)/(finish-origin)*(right-left)
    parts=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="790" viewBox="0 0 {width} 790">',
           '<rect width="1200" height="790" fill="white"/>',
           '<style>text{font-family:Arial,sans-serif;fill:#172033} .small{font-size:13px}</style>',
           f'<text x="30" y="34" font-size="23" font-weight="bold">{variant.upper()} measured request pair</text>',
           f'<text x="30" y="57" font-size="14">Phase {escape(item["phase"])}; requests {item["prev_id"]} and {item["next_id"]}; observed gap {item["gap_ns"]/1000:.3f} us</text>']
    def text(x,y,s,size=13):
        parts.append(f'<text x="{x:.2f}" y="{y:.2f}" font-size="{size}">{escape(str(s))}</text>')
    def bar(y,x1,x2,label,color,scale=pos):
        w=max(0,scale(x2)-scale(x1))
        parts.append(f'<rect x="{scale(x1):.3f}" y="{y}" width="{w:.3f}" height="24" rx="2" fill="{colors[color]}"><title>{escape(label)}: {(x2-x1)/1000:.3f} us</title></rect>')
        if w>len(label)*7+8:
            parts.append(f'<text x="{scale(x1)+4:.2f}" y="{y+17}" font-size="12" style="fill:white">{escape(label)}</text>')
    text(30,105,'Caller A')
    text(30,148,'Caller B')
    for req,y in ((a,88),(b,131)):
        bar(y,t(req,'prepare_begin'),t(req,'prepared'),'Prepare','cpu')
        if variant=='v2':
            bar(y,t(req,'lock_begin'),t(req,'acquired'),'Mutex wait','wait')
            bar(y,t(req,'acquired'),t(req,'start'),'Program','cpu')
            bar(y,t(req,'start'),t(req,'irq'),'Start to IRQ','wait')
            bar(y,t(req,'irq'),t(req,'resume'),'Resume','gap')
            bar(y,t(req,'resume'),t(req,'unlock_begin'),'Retire','cpu')
            bar(y,t(req,'release_begin'),t(req,'release_end'),'Release','cpu')
        else:
            bar(y,t(req,'prepared'),t(req,'enqueue'),'Publish queue','cpu')
            bar(y,t(req,'publish'),t(req,'release_begin'),'Caller wake / reap','wait')
            bar(y,t(req,'release_begin'),t(req,'release_end'),'Release','cpu')
    if variant=='v3d1':
        text(30,191,'FIFO / worker')
        for req in (a,b):
            bar(174,t(req,'enqueue'),t(req,'dequeue'),'FIFO','wait')
        text(30,234,'Executor')
        for req in (a,b):
            bar(217,t(req,'dequeue'),t(req,'start'),'Dispatch','cpu')
            bar(217,t(req,'start'),t(req,'irq'),'Start to IRQ','wait')
            bar(217,t(req,'irq'),t(req,'resume'),'Resume','gap')
            bar(217,t(req,'resume'),t(req,'publish'),'Retire / signal done','cpu')
    text(30,277,'Engine proxy')
    bar(260,t(a,'start'),t(a,'irq'),'A: MMIO to IRQ','engine')
    bar(260,t(a,'irq'),t(b,'start'),'Dispatch gap','gap')
    bar(260,t(b,'start'),t(b,'irq'),'B: MMIO to IRQ','engine')
    for i in range(6):
        x=left+(right-left)*i/5
        parts.append(f'<line x1="{x}" x2="{x}" y1="285" y2="292" stroke="#64748b"/>')
        text(x-15,307,f'{(finish-origin)*i/5000:.0f}',12)
    text(30,329,'Overview: us from first prepare. MMIO to IRQ is an elapsed software-observed span, not hardware RUN.')
    text(30,352,'A prepare %.3f us   B prepare %.3f us   A MMIO to IRQ %.3f us   B MMIO to IRQ %.3f us' %
         ((t(a,'prepared')-t(a,'prepare_begin'))/1000,(t(b,'prepared')-t(b,'prepare_begin'))/1000,
          (t(a,'irq')-t(a,'start'))/1000,(t(b,'irq')-t(b,'start'))/1000))
    if variant=='v2':
        text(30,374,'A mutex acquisition %.3f us   B mutex acquisition %.3f us   A release %.3f us' %
             ((t(a,'acquired')-t(a,'lock_begin'))/1000,(t(b,'acquired')-t(b,'lock_begin'))/1000,
              (t(a,'release_end')-t(a,'release_begin'))/1000))
    else:
        text(30,374,'A FIFO %.3f us   B FIFO %.3f us   A release %.3f us' %
             ((t(a,'dequeue')-t(a,'enqueue'))/1000,(t(b,'dequeue')-t(b,'enqueue'))/1000,
              (t(a,'release_end')-t(a,'release_begin'))/1000))
    text(30,396,'A observed sleep-out to wake: %.3f us' %
         ((detail['executor']['wake']-detail['executor']['sleep_out'])/1000))
    text(30,432,'Dispatch gap zoom (independent scale)',20)
    lo,hi=detail['bounds_ns'][0],detail['bounds_ns'][-1]
    def zoom(ts):
        return left+(ts-lo)/max(hi-lo,1)*(right-left)
    palette=['#d97706','#94a3b8','#2563eb','#0d9488']
    for i,(name,ns) in enumerate(detail['segments_ns'].items()):
        x1,x2=map(zoom,detail['bounds_ns'][i:i+2])
        parts.append(f'<rect x="{x1:.3f}" y="445" width="{x2-x1:.3f}" height="35" fill="{palette[i%4]}"><title>{escape(name)}: {ns/1000:.3f} us</title></rect>')
        col=i//6; row=i%6
        x=35+col*570; y=515+row*34
        parts.append(f'<rect x="{x}" y="{y-12}" width="15" height="15" fill="{palette[i%4]}"/>')
        text(x+22,y,f'{i+1}. {name.replace("_"," ")}: {ns/1000:.3f} us',16)
        if x2-x1>18:
            parts.append(f'<text x="{(x1+x2)/2:.2f}" y="468" font-size="13" text-anchor="middle" style="fill:white">{i+1}</text>')
    text(30,748,'Selected fully resolved backlogged pair nearest median gap; different pairs for V2 and V3.')
    text(30,770,'Unlock marker precedes mutex_unlock; wake-to-run is observed scheduling delay, not exact lock ownership transfer.')
    parts.append('</svg>')
    path.write_text('\n'.join(parts)+'\n')


def analyze(root):
    requests,switches,wakes,counts,lock_schedules=read_events(root/'events.txt')
    if not counts.get('L'):
        raise ValueError('No mutex schedule return events: check probe attachment')
    sched=Scheduler(switches,wakes,lock_schedules)
    with (root/'traced'/'dma-reuse-runs.csv').open() as f:
        phases=list(csv.DictReader(f))
    if not phases:
        raise ValueError('Missing traced phases')
    gates=sorted((int(p['start_ns']),int(p['end_ns']),i) for i,p in enumerate(phases))
    if any(x[1]>y[0] for x,y in zip(gates,gates[1:])):
        raise ValueError('Overlapping phase gates')
    starts=[x[0] for x in gates]
    groups=defaultdict(list)
    for rid,req in requests.items():
        if 'prepare_begin' not in req:
            raise ValueError('Missing prepare marker')
        ix=bisect.bisect_right(starts,t(req,'prepare_begin'))-1
        if ix<0 or max(ts for ts,_ in req.values())>gates[ix][1]:
            raise ValueError('Marker outside measured phase gate')
        groups[gates[ix][2]].append((rid,req))
    all_rows,request_rows,phase_rows=[],[],[]
    candidates=defaultdict(list)
    for i,p in enumerate(phases):
        v=p['variant']
        phase=f'r{p["round"]}-p{p["position"]}-{v}'
        items=groups[i]
        if len(items)!=int(p['operations']):
            raise ValueError(f'{phase}: expected {p["operations"]} requests, got {len(items)}')
        for rid,req in items:
            validate_request(req,v)
            request_rows.append(dict(phase=phase,variant=v,request_id=rid,
                **{name+'_ns':ts for name,(ts,_) in req.items()},
                caller_tid=tid(req,'prepared'),executor_tid=tid(req,'start')))
        items.sort(key=lambda x:t(x[1],'start'))
        rows=[]
        for (aid,a),(bid,b) in zip(items,items[1:]):
            row,detail=gap(a,b,v,sched,next_id=bid)
            row.update(phase=phase,variant=v,prev_id=aid,next_id=bid)
            rows.append(row)
            if detail:
                candidates[v].append(dict(phase=phase,prev_id=aid,next_id=bid,gap_ns=row['gap_ns'],
                                          a=a,b=b,detail=detail))
        all_rows.extend(rows)
        eligible=sum(r['eligible'] for r in rows)
        detailed=sum(r['detailed'] for r in rows)
        phase_rows.append(dict(phase=phase,variant=v,requests=len(items),gaps=len(rows),
            eligible=eligible,detailed=detailed,mutex_split_resolved=sum(r['mutex_split_resolved'] for r in rows),wall_ms=float(p['wall_ms']),
            total_gap_ms=sum(r['gap_ns'] for r in rows)/1e6,
            mean_gap_us=statistics.mean(r['gap_ns'] for r in rows)/1000))
    summaries=[]
    reps={}
    for v in ('v2','v3d1'):
        subset=[r for r in all_rows if r['variant']==v]
        elig=[r for r in subset if r['eligible']]
        resolved=[r for r in subset if r['detailed']]
        if not resolved:
            raise ValueError(f'{v}: no fully resolved backlogged gaps; inspect raw events')
        for name,group in (('all',subset),('backlogged',elig),('resolved',resolved)):
            for key in ('gap_ns','irq_to_resume_ns','retire_ns','unlock_to_acquire_ns','program_ns','release_ns','release_overlap_next_dma_ns'):
                summaries.append(dict(variant=v,subset=name,stage=key[:-3],**describe([r[key] for r in group])))
        for key in (V2_STAGES if v=='v2' else V3_STAGES):
            summaries.append(dict(variant=v,subset='resolved_additive',stage=key,
                                  **describe([r[key+'_ns'] for r in resolved])))
        pool=candidates[v]
        if v=='v2':
            split_rows=[r for r in resolved if r['mutex_split_resolved']]
            if not split_rows:
                raise ValueError('No unambiguous V2 mutex resume splits; inspect raw events')
            for key in ('gap','next_lock_acquire',*V2_MUTEX_SPLIT_STAGES):
                summaries.append(dict(variant=v,subset='resolved_mutex_split',stage=key,
                                      **describe([r[key+'_ns'] for r in split_rows])))
            pool=[x for x in pool if 'mutex_split' in x['detail']]
        median=statistics.median(x['gap_ns'] for x in pool)
        reps[v]=min(pool,key=lambda x:abs(x['gap_ns']-median))
        if v=='v2':
            detail=reps[v]['detail']
            split=detail['mutex_split']
            idx=list(detail['segments_ns']).index('next_lock_acquire')
            detail['bounds_ns'].insert(idx+1,split['scheduler_return_ns'])
            pairs=list(detail['segments_ns'].items())
            pairs[idx:idx+1]=[(V2_MUTEX_SPLIT_STAGES[0],split['scheduler_resume_ns']),
                             (V2_MUTEX_SPLIT_STAGES[1],split['mutex_retry_to_acquired_ns'])]
            detail['segments_ns']=dict(pairs)
            if sum(detail['segments_ns'].values())!=reps[v]['gap_ns']:
                raise ValueError('Non-additive representative mutex split')
        representative_svg(root/f'{v}-timeline.svg',v,reps[v])
    write_csv(root/'dispatch-requests.csv',request_rows)
    write_csv(root/'dispatch-gaps.csv',all_rows)
    write_csv(root/'dispatch-phase-summary.csv',phase_rows)
    write_csv(root/'dispatch-stage-summary.csv',summaries)
    (root/'representative-pairs.json').write_text(json.dumps(reps,indent=2)+'\n')
    (root/'event-counts.json').write_text(json.dumps(counts,indent=2)+'\n')
    lines=['# Focused DMA dispatch tracing','',
           '16 persistent processes, 1 MiB H2C, 256 operations/process, D1, one usable engine, IRQ.',
           'Timestamp bounds: immediately before MMIO start to terminal IRQ signal; gap = IRQ signal A to MMIO start B.',
           'These are software-observed boundaries; unlock-begin is before mutex_unlock, not the exact ownership transfer.',
           'All gaps include first/last phase boundary exclusions. Backlogged: V2 different callers with B lock attempt before A IRQ; V3 same worker with B enqueued before A IRQ.',
           'Resolved subset additionally requires observed sleeping-task wake and switch-in chains. No inferred or zero-filled missing stages.',
           'Only means of additive stages on the same resolved subset sum to mean gap; marginal percentiles do not add.',
           'Final V3: WAIT caller releases DMA resources after worker signals done. Release is NOT an additive worker-gap stage; release overlap is intersection with next MMIO-start-to-IRQ span.',
           '', '| Variant | All gaps | Backlogged | Resolved | Mean all gap us | Mean resolved gap us | Representative gap us |',
           '|---|---:|---:|---:|---:|---:|---:|']
    for v in ('v2','v3d1'):
        rows=[r for r in all_rows if r['variant']==v]
        resolved=[r for r in rows if r['detailed']]
        lines.append(f'| {v} | {len(rows)} | {sum(r["eligible"] for r in rows)} | {len(resolved)} | {statistics.mean(r["gap_ns"] for r in rows)/1000:.3f} | {statistics.mean(r["gap_ns"] for r in resolved)/1000:.3f} | {reps[v]["gap_ns"]/1000:.3f} |')
    for v in ('v2','v3d1'):
        lines+=['',f'## {v}: resolved additive stages','',
                '| Stage | Mean us | Median us | P95 us |','|---|---:|---:|---:|']
        for r in summaries:
            if r['variant']==v and r['subset']=='resolved_additive':
                lines.append(f'| {r["stage"]} | {r["mean_us"]:.3f} | {r["median_us"]:.3f} | {r["p95_us"]:.3f} |')
    v2_resolved=[r for r in all_rows if r['variant']=='v2' and r['detailed']]
    split_rows=[r for r in v2_resolved if r['mutex_split_resolved']]
    lines+=['','## V2: scheduler resume versus mutex retry','',
            f'Unambiguous scheduler-return split: {len(split_rows)}/{len(v2_resolved)} detailed V2 gaps.',
            'Resume = matched sched_switch-in to schedule_preempt_disabled() return.',
            'Mutex retry = scheduler-wrapper return to driver lock-acquired marker (includes mutex slow-path retry/cleanup and return; not exact ownership-transfer timestamp).',
            'Rows without a unique matching sleep/return or with another switch-out before acquisition are excluded only from this split.',
            '', '| Stage | N | Mean us | Median us | P95 us |','|---|---:|---:|---:|---:|']
    for row in summaries:
        if row['subset']=='resolved_mutex_split':
            lines.append(f'| {row["stage"]} | {row["n"]} | {row["mean_us"]:.3f} | {row["median_us"]:.3f} | {row["p95_us"]:.3f} |')
    lines+=['','## Release outside the dispatch path','', '| Variant | Mean release us | Mean release overlap next DMA us | Pairs with overlap |', '|---|---:|---:|---:|']
    for v in ('v2','v3d1'):
        group=[x for x in all_rows if x['variant']==v]
        lines.append(f'| {v} | {statistics.mean(x["release_ns"] for x in group)/1000:.3f} | {statistics.mean(x["release_overlap_next_dma_ns"] for x in group)/1000:.3f} | {sum(x["release_overlap_next_dma_ns"]>0 for x in group)}/{len(group)} |')
    lines+=['','SVGs show real individual pairs nearest the resolved median gap, not marginal medians or exact FPGA timestamps.',
            'Compare traced versus marker-disabled PMON runs separately; probes perturb scheduling, and selected subsets need not represent all gaps.']
    (root/'dma-dispatch-summary.md').write_text('\n'.join(lines)+'\n')
    print(f'PASS dispatch: {len(request_rows)} requests, {len(all_rows)} gaps, {counts}',flush=True)


if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root',type=Path)
    analyze(p.parse_args().root)
