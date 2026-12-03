#!/usr/bin/env python3
"""72 matched H2C cells: six rounds, three APIs, two sizes, trace off/on."""
import argparse
import csv
import gzip
import itertools
import json
from pathlib import Path
import platform
import statistics
import sys
import time

from dma_matrix_case import run_cell
from dma_diagnostics import policy_settings

VARIANTS = {'v2':('sync',1),'v3d8':('async',8),'v3d64':('async',64)}
SIZES = {4096:1024**3,1048576:4*1024**3}
TRACE_METRICS = ('caller_trace_scheduled_us_op','caller_trace_exclusive_us_op',
                 'worker_trace_scheduled_us_op','worker_trace_exclusive_us_op',
                 'device_irq_us_op','total_attributed_us_op','caller_switch_out_op',
                 'worker_switch_out_op')
COMMON_METRICS = ('mib_s','wall_ms','p95_us','caller_rusage_us_op',
                  'caller_schedstat_us_op','system_active_us_op',
                  'caller_rusage_switches_op')


def build_plan():
    # All six permutations balance the placement and direction of each arm.
    for rnd,order in enumerate(itertools.permutations(VARIANTS),1):
        sizes = list(SIZES) if rnd % 2 else list(reversed(SIZES))
        for i,variant in enumerate(order):
            interface,depth = VARIANTS[variant]
            for j,size in enumerate(sizes):
                for traced in ((False,True) if (rnd+i+j)%2 else (True,False)):
                    yield rnd,variant,dict(processes=16,bytes=size,mode='h2c',
                        interface=interface,depth=depth,total_bytes=SIZES[size],
                        operations_per_process=SIZES[size]//size//16,
                        repeat=rnd-1,profiled=False,profile_mode='bare',
                        legacy_sync=False,polling=False,warmup=16,
                        sample_series=False,sched_trace=traced)


def summarize(result,rnd,variant,hz):
    c=result['config']
    ops=c['total_bytes']//c['bytes']
    workers=result['workers']
    cpu=result['cpu']['cpus']['cpu']
    if not all(w.get('sched_runtime_available') for w in workers):
        raise ValueError('Caller /proc/self/schedstat is unavailable')
    active=None
    if cpu['ticks'] and not cpu['decreased_fields']:
        active=cpu['ticks']/hz*1e6*sum(cpu['percent'][k] for k in
                     ('user','nice','system','hardirq','softirq'))/100/ops
    row=dict(round=rnd,variant=variant,bytes=c['bytes'],total_bytes=c['total_bytes'],
             operations=ops,traced=c['sched_trace'],mib_s=result['aggregate_mib_s'],
             wall_ms=result['wall_ns']/1e6,p95_us=result['latency_p95_ns']/1e3,
             caller_rusage_us_op=(result['user_us']+result['system_us'])/ops,
             caller_schedstat_us_op=sum(w['sched_runtime_ns'] for w in workers)/1000/ops,
             system_active_us_op=active,
             caller_rusage_switches_op=(result['voluntary']+result['involuntary'])/ops,
             worker_callbacks=None,irq_entries=None,trace_events=None)
    row.update({m:None for m in TRACE_METRICS})
    a=result.get('sched_attribution')
    if bool(a)!=c['sched_trace']:
        raise ValueError('Wrong trace attribution mode')
    if a:
        for metric,key in (('caller_trace_scheduled_us_op','caller_scheduled_ns'),
                           ('caller_trace_exclusive_us_op','caller_exclusive_ns'),
                           ('worker_trace_scheduled_us_op','worker_scheduled_ns'),
                           ('worker_trace_exclusive_us_op','worker_exclusive_ns'),
                           ('device_irq_us_op','device_irq_handler_ns'),
                           ('total_attributed_us_op','total_attributed_ns')):
            row[metric]=a[key]/1000/ops
        row.update(caller_switch_out_op=a['caller_switch_out']/ops,
                   worker_switch_out_op=a['worker_switch_out']/ops,
                   worker_callbacks=a['worker_callbacks'],
                   irq_entries=a['device_irq_entries'],trace_events=a['trace_events'])
    return row


def stats(values):
    vals=[v for v in values if v is not None]
    return dict(n=len(vals),median=statistics.median(vals) if vals else None,
                min=min(vals) if vals else None,max=max(vals) if vals else None)


def write_csv(path,rows):
    with path.open('w') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def report(root,rows):
    assert len(rows)==72
    by={}
    for row in rows:
        key=(row['bytes'],row['variant'],row['traced'],row['round'])
        assert key not in by
        by[key]=row
    summary=[]
    comparisons=[]
    for size in SIZES:
        for variant in VARIANTS:
            for traced in (False,True):
                runs=[by[size,variant,traced,r] for r in range(1,7)]
                for metric in COMMON_METRICS+(TRACE_METRICS if traced else ()):
                    summary.append(dict(bytes=size,variant=variant,traced=traced,metric=metric,
                                        **stats([r[metric] for r in runs])))
            for metric in COMMON_METRICS:
                a=[by[size,variant,False,r][metric] for r in range(1,7)]
                b=[by[size,variant,True,r][metric] for r in range(1,7)]
                ratios=[y/x if x and y is not None else None for x,y in zip(a,b)]
                comparisons.append(dict(bytes=size,old=variant+'-bare',new=variant+'-trace',
                                        metric=metric,**stats(ratios)))
        for variant in ('v3d8','v3d64'):
            for traced in (False,True):
                for metric in COMMON_METRICS+(TRACE_METRICS if traced else ()):
                    a=[by[size,'v2',traced,r][metric] for r in range(1,7)]
                    b=[by[size,variant,traced,r][metric] for r in range(1,7)]
                    ratios=[y/x if x and y is not None else None for x,y in zip(a,b)]
                    label='trace' if traced else 'bare'
                    comparisons.append(dict(bytes=size,old='v2-'+label,new=variant+'-'+label,
                                            metric=metric,**stats(ratios)))
    write_csv(root/'dma-cpu-summary.csv',summary)
    write_csv(root/'dma-cpu-paired-ratios.csv',comparisons)
    lines=['# DMA CPU attribution','',
           '16 processes, H2C, 1 GiB for 4 KiB; 4 GiB for 1 MiB. Six matched trace-off/on rounds.',
           'Same IRQ/reduced-locking module for V2 and V3. No KMD profiling during these cells.',
           'Trace task runtime is scheduler interval minus observed hard/soft IRQ handler intervals.',
           'DMA worker is restricted to channel_work callback intervals; device IRQ handler is charged once.',
           'These are traced estimates, not exact CPU cycle accounting; compare traced vs bare overhead separately.',
           'Caller schedstat/rusage are independent task accounting, not quantities to add to traced IRQ time.',
           '', '| Bytes | Variant | Bare rusage us/op | Bare schedstat us/op | Trace caller us/op | Trace worker us/op | Trace IRQ us/op | Trace total us/op | Trace/bare throughput |',
           '|---:|---|---:|---:|---:|---:|---:|---:|---:|']
    for size in SIZES:
        for variant in VARIANTS:
            a=[by[size,variant,False,r] for r in range(1,7)]
            b=[by[size,variant,True,r] for r in range(1,7)]
            median=lambda runs,m:statistics.median(x[m] for x in runs)
            vals=[median(a,'caller_rusage_us_op'),median(a,'caller_schedstat_us_op'),
                  *[median(b,m) for m in ('caller_trace_exclusive_us_op','worker_trace_exclusive_us_op',
                                         'device_irq_us_op','total_attributed_us_op')],
                  statistics.median(y['mib_s']/x['mib_s'] for x,y in zip(a,b))]
            lines.append('| '+ ' | '.join([str(size),variant,*[f'{v:.3f}' for v in vals]])+' |')
    lines += ['', 'All values above are medians; min/max and matched ratios in CSV.',
              'Raw compressed traces, loss counters, per-PID native measurements and trace attribution remain in each cell.']
    (root/'dma-cpu-summary.md').write_text('\n'.join(lines)+'\n')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    plan=list(build_plan())
    if args.dry_run:
        print(json.dumps([dict(round=r,variant=v,**c) for r,v,c in plan],indent=2))
        return
    root=args.output
    root.mkdir(parents=True,exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    params=Path('/sys/module/fpgagpu_driver/parameters')
    settings={k:(params/k).read_text().strip() for k in
              ('dma_polling','dma_coarse_locking','dma_channel_limit')}
    if settings!=dict(dma_polling='N',dma_coarse_locking='N',dma_channel_limit='2'):
        raise ValueError(f'Unexpected driver configuration: {settings}')
    import os
    hz=os.sysconf('SC_CLK_TCK')
    policies=policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(kernel=platform.release(),
        cpu_count=os.cpu_count(),affinity=sorted(os.sched_getaffinity(0)),
        hz=hz,policies=policies,settings=settings,planned_cells=len(plan)),indent=2)+'\n')
    executable=Path(__file__).resolve().parent/'benchmark_dma_process'
    rows=[]
    with (root/'results.jsonl').open('w') as f:
        for i,(rnd,variant,c) in enumerate(plan,1):
            if policy_settings()!=policies:
                raise ValueError('CPU policy changed during experiment')
            label=f'r{rnd}-{variant}-b{c["bytes"]}-{"trace" if c["sched_trace"] else "bare"}'
            begin=time.monotonic()
            result=run_cell(c,root/label,executable,180)
            row=summarize(result,rnd,variant,hz)
            rows.append(row)
            f.write(json.dumps(dict(round=rnd,variant=variant,result=result))+'\n')
            f.flush()
            write_csv(root/'dma-cpu-runs.csv',rows)
            print(f'PASS [{i}/{len(plan)}] {label}: {row["mib_s"]:.2f} MiB/s ({time.monotonic()-begin:.1f}s)',flush=True)
    report(root,rows)


if __name__=='__main__':
    main()
