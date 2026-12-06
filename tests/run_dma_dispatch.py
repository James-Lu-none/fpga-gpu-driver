#!/usr/bin/env python3
"""One-channel focused experiment using existing same-buffer benchmark."""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys

from dma_matrix_case import dma_stats, check_stats
from dma_diagnostics import policy_settings
from dma_dispatch_report import analyze
from dma_wakeup_report import analyze_wakeup


def run(argv,root,name,env=None):
    before=dma_stats()
    with (root/f'{name}.stdout.log').open('w') as out, (root/f'{name}.stderr.log').open('w') as err:
        proc=subprocess.Popen(argv,stdout=out,stderr=err,env=env,start_new_session=True)
        try:
            rc=proc.wait(timeout=900)
        except BaseException:
            os.killpg(proc.pid,signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid,signal.SIGKILL)
                proc.wait()
            raise
    if rc:
        raise RuntimeError(f'{name} failed ({rc}): '+(root/f'{name}.stderr.log').read_text(errors='replace')[-10000:])
    after=dma_stats()
    # 2 ABBA rounds x 4 phases x 16 x 256, plus 16 sync and 16 async warmups per process.
    check_stats(before,after,(2*4*16*256+16*32,0))
    (root/f'{name}-dma-stats.json').write_text(json.dumps(dict(before=before,after=after),indent=2)+'\n')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    root=args.output.resolve()
    root.mkdir(parents=True)
    here=Path(__file__).resolve().parent
    bpf=shutil.which('bpftrace')
    if not bpf:
        raise RuntimeError('bpftrace is required on DUT')
    params=Path('/sys/module/fpgagpu_driver/parameters')
    expected=dict(dma_channel_limit='1',dma_coarse_locking='N',dma_polling='N',
                  dma_sync_release_locked='N',dma_worker_yield_each='N',dma_dispatch_trace='N')
    actual={key:(params/key).read_text().strip() for key in expected}
    if actual!=expected:
        raise ValueError(f'Unexpected module settings: {actual}')
    listing=subprocess.run([bpf,'-l','kprobe:fpgagpu_dispatch_mark'],capture_output=True,text=True,check=True)
    if 'fpgagpu_dispatch_mark' not in listing.stdout:
        raise RuntimeError('Stable marker is not attachable: '+listing.stdout)
    for probe in ('kprobe:schedule_preempt_disabled','kretprobe:schedule_preempt_disabled'):
        listing=subprocess.run([bpf,'-l',probe],capture_output=True,text=True,check=True)
        if 'schedule_preempt_disabled' not in listing.stdout:
            raise RuntimeError(f'Mutex scheduler probe is not attachable: {probe}: {listing.stdout}')
    version=subprocess.run([bpf,'--version'],capture_output=True,text=True,check=True).stdout.strip()
    policies=policy_settings()
    (root/'metadata.json').write_text(json.dumps(dict(settings=actual,bpftrace=version,policies=policies,
        scope='one usable H2C engine, two ABBA rounds per mode, 16 persistent helpers',
        mutex_resume_boundary='matched schedule_preempt_disabled kretprobe; only during KMD engine lock acquisition',
        clock='bpftrace nsecs / CLOCK_MONOTONIC',baseline='PMON active; markers disabled; separate buffer allocation from traced run'),
        indent=2)+'\n')
    common=[sys.executable,'-u',str(here/'run_dma_reuse.py'),'--rounds','2','--processes','16','--output']
    run(common+[str(root/'baseline')],root,'baseline')
    if policy_settings()!=policies:
        raise ValueError('CPU policy changed after baseline')
    script=root/'dma-dispatch.bt'
    shutil.copyfile(here/'dma_dispatch.bt',script)
    child=common+[str(root/'traced'),'--dispatch-trace']
    env=dict(os.environ,BPFTRACE_PERF_RB_PAGES='512')
    run([bpf,'-q','-o',str(root/'events.txt'),str(script),'-c',shlex.join(child)],root,'traced',env)
    if policy_settings()!=policies:
        raise ValueError('CPU policy changed during trace')
    for name in ('traced.stdout.log','traced.stderr.log'):
        raw=(root/name).read_text(errors='replace')
        if re.search(r'\b(?:lost|dropped)\s+\d+\s+events|\bERROR:',raw,re.I):
            raise ValueError(f'BPF loss/error in {name}: {raw[-4000:]}')
    comparisons=[]
    for mode in ('baseline','traced'):
        with (root/mode/'dma-reuse-runs.csv').open() as f:
            rows=list(csv.DictReader(f))
        if len(rows)!=8 or len({r['pagemap_sha256'] for r in rows})!=1:
            raise ValueError(f'{mode}: inconsistent persistent buffer layouts or phase count')
        if any(r['pfn_visible']!='True' for r in rows):
            raise ValueError(f'{mode}: PFNs unavailable, cannot verify same-buffer layout')
        for v in ('v2','v3d1'):
            group=[r for r in rows if r['variant']==v]
            if len(group)!=4:
                raise ValueError(f'{mode}: wrong phase count for {v}')
            comparisons.append(dict(mode=mode,variant=v,wall_ms=statistics.median(float(r['wall_ms']) for r in group),
                                    cycles_op=statistics.median(float(r['cycles_op']) for r in group)))
    analyze(root)
    analyze_wakeup(root)
    report=root/'dma-dispatch-summary.md'
    with report.open('a') as f:
        f.write('\n## Instrumentation impact (separate same-buffer groups)\n\n| Mode | Variant | Wall ms | RUN cycles/op |\n|---|---|---:|---:|\n')
        for r in comparisons:
            f.write(f'| {r["mode"]} | {r["variant"]} | {r["wall_ms"]:.3f} | {r["cycles_op"]:.3f} |\n')
        f.write('\nBaseline and traced invocations use separate allocations; compare V2/V3 within each group. No untraced per-stage durations are claimed.\n')
    (root/'instrumentation-impact.json').write_text(json.dumps(comparisons,indent=2)+'\n')


if __name__=='__main__':
    def terminate(signum,frame):
        raise KeyboardInterrupt('Dispatch experiment terminated')
    signal.signal(signal.SIGTERM,terminate)
    main()
