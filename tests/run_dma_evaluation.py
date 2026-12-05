#!/usr/bin/env python3
"""Controlled fixed-work DMA evaluation; isolate interface from queue depth."""
import argparse
import csv
import json
import os
from pathlib import Path
import platform
import random
import signal
import statistics

from dma_matrix_case import run_cell
from dma_diagnostics import policy_settings
from run_dma_sched import summarize as cpu_summary

VARIANTS = {'v2': ('sync', 1), **{f'v3d{d}': ('async', d) for d in (1,2,4,8,16,32,64)}}
WORK = {256: 128*1024**2, 4096: 1024**3, 1048576: 4*1024**3}
TRACE_VARIANTS = ('v2','v3d1','v3d8','v3d64')
MODES = ('bare','hardware','trace')
REPEATS = {'bare': 3, 'hardware': 2, 'trace': 2}


def build_plan():
    rng = random.Random(20261205)
    for mode in MODES:
        for rnd in range(1, REPEATS[mode]+1):
            sizes = tuple(WORK) if mode != 'trace' else (4096,1048576)
            variants = tuple(VARIANTS) if mode != 'trace' else TRACE_VARIANTS
            cells = [(v,size) for v in variants for size in sizes]
            rng.shuffle(cells)
            for variant,size in cells:
                interface, depth = VARIANTS[variant]
                yield mode,rnd,variant,dict(
                    processes=16,bytes=size,mode='h2c',interface=interface,
                    depth=depth,total_bytes=WORK[size],
                    operations_per_process=WORK[size]//size//16,
                    repeat=rnd-1,profiled=mode=='hardware',
                    profile_mode='all' if mode=='hardware' else 'bare',
                    legacy_sync=False,polling=False,warmup=16,sample_series=False,
                    sched_trace=mode=='trace')


def summarize(result,mode,rnd,variant,hz):
    c = result['config']
    ops = c['total_bytes']//c['bytes']
    workers = result['workers']
    if sum(w['operations'] for w in workers) != ops:
        raise ValueError('Incorrect completed operation count')
    if any(not 1 <= w['peak'] <= w['slots'] <= c['depth'] for w in workers):
        raise ValueError('Invalid actual outstanding depth')
    cpu = cpu_summary(result,rnd,variant,hz)
    row = dict(mode=mode,round=rnd,variant=variant,bytes=c['bytes'],
               processes=c['processes'],depth=c['depth'],total_bytes=c['total_bytes'],
               operations=ops,operations_per_process=c['operations_per_process'],
               wall_ms=cpu['wall_ms'],mib_s=cpu['mib_s'],
               caller_cpu_us_op=cpu['caller_rusage_us_op'],
               caller_schedstat_us_op=cpu['caller_schedstat_us_op'],
               system_active_us_op=cpu['system_active_us_op'],
               caller_switches_op=cpu['caller_rusage_switches_op'],
               system_switches_op=result['cpu']['system_context_switches']/ops,
               p50_us=result['latency_p50_ns']/1000,p95_us=cpu['p95_us'],
               p99_us=result['latency_p99_ns']/1000,
               submission_ms=result['submission_ns']/1e6,
               drain_ms=result['drain_after_submit_ns']/1e6,
               slots_min=min(w['slots'] for w in workers),
               slots_max=max(w['slots'] for w in workers),
               peak_min=min(w['peak'] for w in workers),
               peak_max=max(w['peak'] for w in workers),
               peak_mean=statistics.mean(w['peak'] for w in workers),
               eagain_op=result['eagain']/ops,
               admission_us_op=result['admission_ns']/1000/ops,
               trace_caller_us_op=cpu['caller_trace_exclusive_us_op'],
               trace_worker_us_op=cpu['worker_trace_exclusive_us_op'] if c['interface']=='async' else None,
               trace_irq_us_op=cpu['device_irq_us_op'],
               trace_total_us_op=cpu['total_attributed_us_op'],
               trace_worker_switches_op=cpu['worker_switch_out_op'] if c['interface']=='async' else None,
               run_duty_pct=None,pinned_peak_bytes=None,kernel_accounted_peak_bytes=None,
               pending_peak=None,completed_results_peak=None,
               hardware_cycles_op=None,hardware_window_ms=None,
               sg_pages_op=None,sg_orig_nents_op=None,sg_mapped_nents_op=None,
               sg_mapped_nents_min=None,sg_mapped_nents_max=None)
    k=result['kernel']
    if bool(k) != (mode=='hardware'):
        raise ValueError('Wrong hardware profiling mode')
    if k:
        m=k['memory']['resources']
        eng=k['engines']['h2c']
        row.update(run_duty_pct=100*eng['run_active_ratio'],
                   pinned_peak_bytes=m['pinned_page_ref_bytes']['peak'],
                   kernel_accounted_peak_bytes=m['kernel_accounted_bytes']['peak'],
                   pending_peak=m['pending_requests']['peak'] if c['interface']=='async' else None,
                   completed_results_peak=m['completed_results']['peak'] if c['interface']=='async' else None,
                   hardware_cycles_op=eng['cycles']/ops,hardware_window_ms=k['window_ns']/1e6)
        if eng.get('mapped_nents') is not None:
            row.update(sg_pages_op=eng['pages']/ops,
                       sg_orig_nents_op=eng['orig_nents']/ops,
                       sg_mapped_nents_op=eng['mapped_nents']/ops,
                       sg_mapped_nents_min=eng['mapped_nents_min'],
                       sg_mapped_nents_max=eng['mapped_nents_max'])
    return row


def write_csv(path,rows):
    with path.open('w') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def aggregate(rows):
    identity=('mode','variant','bytes')
    grouped={}
    for row in rows:
        key=tuple(row[k] for k in identity)
        grouped.setdefault(key,[]).append(row)
    expected={(mode,v,s) for mode,_,v,c in build_plan() for s in (c['bytes'],)}
    if set(grouped)!=expected:
        raise ValueError('Missing or extra experiment groups')
    summary=[]
    for (mode,variant,size),group in grouped.items():
        if sorted(r['round'] for r in group)!=list(range(1,REPEATS[mode]+1)):
            raise ValueError('Missing or duplicate repetition')
        first=group[0]
        out={k:first[k] for k in ('mode','variant','bytes','processes','depth',
                                  'total_bytes','operations','operations_per_process')}
        out['n']=len(group)
        for key in first:
            if key in out or key=='round':
                continue
            vals=[r[key] for r in group if r[key] is not None]
            if vals and len(vals)!=len(group):
                raise ValueError(f'Partial metric {key}: {mode}/{variant}/{size}')
            out[key]=statistics.median(vals) if vals else None
            out[key+'_min']=min(vals) if vals else None
            out[key+'_max']=max(vals) if vals else None
        summary.append(out)
    return sorted(summary,key=lambda r:(MODES.index(r['mode']),r['bytes'],list(VARIANTS).index(r['variant'])))


def report(root,rows):
    summary=aggregate(rows)
    write_csv(root/'dma-evaluation-summary.csv',summary)
    by={(r['mode'],r['bytes'],r['variant']):r for r in summary}
    comparisons=[]
    for row in summary:
        if row['variant']=='v2':
            continue
        base=by[row['mode'],row['bytes'],'v2']
        for metric in ('wall_ms','mib_s','caller_cpu_us_op','system_active_us_op',
                       'trace_total_us_op','p95_us','pinned_peak_bytes','run_duty_pct',
                       'sg_mapped_nents_op'):
            a,b=base[metric],row[metric]
            if a is not None and b is not None:
                comparisons.append(dict(mode=row['mode'],bytes=row['bytes'],variant=row['variant'],
                    comparison='equal depth architecture' if row['depth']==1 else 'fixed work, different depth',
                    metric=metric,v2=a,v3=b,change_pct=100*(b/a-1) if a else None))
    write_csv(root/'dma-evaluation-comparisons.csv',comparisons)

    def fmt(v):
        return 'N/A' if v is None else f'{v:.3f}'

    def table(title, mode, variants, cols):
        lines=[title,'','| Request B | Variant | Depth | '+' | '.join(label for _,label in cols)+' |',
               '|---:|---|---:|'+'---:|'*len(cols)]
        for row in summary:
            if row['mode']!=mode or row['variant'] not in variants:
                continue
            lines.append('| '+' | '.join([str(row['bytes']),row['variant'],str(row['depth']),
                          *[fmt(row[key]) for key,_ in cols]])+' |')
        return lines+['']

    lines=['# DMA evaluation: architecture versus queue depth','',
           'Fixed 16 independent processes, H2C, IRQ completion, two channels, Gen2 x2.',
           '256 B / 128 MiB; 4 KiB / 1 GiB; 1 MiB / 4 GiB. Warmup and verification excluded from gated measurements.',
           'All values are medians within the named measurement mode. Raw repetitions, min/max and changes are in CSV.',
           'Bare, scheduler-traced and hardware-profiled runs are separate. No cross-mode CPU sums.',
           'The equal-depth comparison controls the outstanding upper bound, not the exact arrival process.',
           'Submit-to-reap latency includes retry and completion observation; different-depth P95 is a queueing trade-off, not isolated execution overhead.',
           'Throughput and makespan are reciprocal at fixed bytes. Neither implies an independent benefit.','']
    lines+=table('## A. Architecture overhead (depth 1)','bare',('v2','v3d1'),
        [('wall_ms','Makespan ms'),('caller_cpu_us_op','Caller CPU us/op'),
         ('system_active_us_op','System active us/op'),('p95_us','P95 us')])
    lines+=table('## B. Fixed-work efficiency','bare',('v2','v3d8','v3d64'),
        [('wall_ms','Makespan ms'),('mib_s','MiB/s'),('caller_cpu_us_op','Caller CPU us/op'),
         ('caller_switches_op','Caller switches/op'),('system_active_us_op','System active us/op')])
    lines+=table('## C. Queue depth scaling and latency trade-off','bare',tuple(VARIANTS),
        [('mib_s','MiB/s'),('p95_us','P95 us'),('p99_us','P99 us'),('slots_max','Actual max slots/process'),
         ('peak_mean','Mean of per-process peaks'),('eagain_op','EAGAIN/op')])
    lines+=table('## D. CPU attribution (separate scheduler trace)','trace',TRACE_VARIANTS,
        [('trace_caller_us_op','Caller us/op'),('trace_worker_us_op','DMA worker us/op'),
         ('trace_irq_us_op','Device IRQ us/op'),('trace_total_us_op','Attributed total us/op')])
    lines+=table('## E. Hardware and memory (separate PMON/memory profiling)','hardware',tuple(VARIANTS),
        [('run_duty_pct','Engine RUN duty %'),('hardware_cycles_op','RUN cycles/op'),
         ('sg_pages_op','Pages/op'),('sg_orig_nents_op','Original SG/op'),
         ('sg_mapped_nents_op','Mapped SG/op'),('sg_mapped_nents_min','Mapped min'),
         ('sg_mapped_nents_max','Mapped max'),
         ('pinned_peak_bytes','Pinned peak B'),('kernel_accounted_peak_bytes','Accounted kernel peak B'),
         ('pending_peak','Pending requests peak')])
    lines+=['Peak depths are per-process maxima, not time-average or simultaneous system occupancy.',
            'RUN duty is hardware RUN-counter duty, not useful PCIe bandwidth utilization.',
            'System active CPU includes background work; traced attribution excludes unrelated work and is an estimate.',
            'Current KMD has hardware/memory counters only; no legacy FIFO/stage timings are inferred.',
            'No energy or application compute-overlap measurements in this suite.']
    (root/'dma-evaluation-summary.md').write_text('\n'.join(lines)+'\n')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    plan=list(build_plan())
    if args.dry_run:
        print(json.dumps([dict(measurement=m,round=r,variant=v,config=c) for m,r,v,c in plan],indent=2))
        return
    root=args.output
    root.mkdir(parents=True,exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    params=Path('/sys/module/fpgagpu_driver/parameters')
    settings={k:(params/k).read_text().strip() for k in ('dma_polling','dma_coarse_locking','dma_channel_limit')}
    if settings!=dict(dma_polling='N',dma_coarse_locking='N',dma_channel_limit='2'):
        raise ValueError(f'Unexpected driver configuration: {settings}')
    hz=os.sysconf('SC_CLK_TCK')
    policies=policy_settings()
    metadata=dict(kernel=platform.release(),logical_cpus=os.cpu_count(),hz=hz,policies=policies,
                  settings=settings,planned_cells=len(plan),completed_cells=0,repeats=REPEATS)
    meta=root/'metadata.json'
    meta.write_text(json.dumps(metadata,indent=2)+'\n')
    exe=Path(__file__).resolve().parent/'benchmark_dma_process'
    rows=[]
    with (root/'results.jsonl').open('w') as stream:
        for i,(mode,rnd,v,c) in enumerate(plan,1):
            if policy_settings()!=policies:
                raise ValueError('CPU policy changed during evaluation')
            label=f'{mode}-r{rnd}-{v}-b{c["bytes"]}'
            result=run_cell(c,root/label,exe,180)
            row=summarize(result,mode,rnd,v,hz)
            rows.append(row)
            stream.write(json.dumps(dict(measurement=mode,round=rnd,variant=v,result=result))+'\n')
            stream.flush()
            write_csv(root/'dma-evaluation-runs.csv',rows)
            metadata['completed_cells']=i
            meta.write_text(json.dumps(metadata,indent=2)+'\n')
            print(f'PASS [{i}/{len(plan)}] {label}: {row["wall_ms"]:.1f} ms, {row["mib_s"]:.2f} MiB/s, p95 {row["p95_us"]:.1f} us',flush=True)
    report(root,rows)


if __name__=='__main__':
    def terminate(signum,frame):
        raise KeyboardInterrupt('Evaluation interrupted')
    signal.signal(signal.SIGTERM,terminate)
    main()
