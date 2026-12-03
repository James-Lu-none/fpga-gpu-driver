#!/usr/bin/env python3
"""Native Linux tool diagnostics, separate from gated benchmark/PMON runs.

Tool-command windows intentionally include setup, warmup and validation.
They must not be compared as if they were the native loop's measured window.
An unavailable tool is reported; a failed benchmark is never a passing sample.
No packages, governors, global tracing options, or kernel settings are changed.
"""
import argparse
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import os
import signal

from dma_matrix_case import run_cell, dma_stats, check_stats
from dma_diagnostics import policy_settings

TOOLS = ('perf','bpftrace','trace-cmd','turbostat')
FUNCTIONS = ('fpgagpu_dma_prepare','fpgagpu_dma_execute','fpgagpu_dma_release',
             'fpgagpu_dma_transfer','fpgagpu_dma_submit','fpgagpu_dma_wait')
VARIANTS = {'v0':('sync',1,True,True), 'v1':('sync',1,False,True),
            'v2':('sync',1,False,False),'v3d8':('async',8,False,False),
            'v3d64':('async',64,False,False)}
WORK = {4096:1024**3, 1048576:4*1024**3}


def config(variant, size, profiled=False, traced=False):
    interface,depth,polling,_ = VARIANTS[variant]
    return dict(processes=16, bytes=size, mode='h2c', interface=interface,depth=depth,
                total_bytes=WORK[size],operations_per_process=WORK[size]//size//16,
                repeat=0,profiled=profiled,profile_mode='all' if profiled else 'bare',
                polling=polling,legacy_sync=False,warmup=16,sample_series=False,
                sched_trace=traced,trace_cmd_export=traced)


def native_workload(executable,c):
    args=[str(executable),'--processes',str(c['processes']),'--bytes',str(c['bytes']),
          '--total-bytes',str(c['total_bytes']),'--mode',c['mode'],'--depth',str(c['depth']),
          '--warmup',str(c['warmup'])]
    return args+(['--async'] if c['interface']=='async' else [])


def probe_script(symbols):
    # Public module functions are non-recursive. Per-function, per-TID start
    # maps avoid collisions between nested calls and concurrent clients.
    blocks=[]
    for i,fn in enumerate(symbols):
        key=f'@start{i}'
        hist=f'@{fn}_elapsed_ns'
        blocks += [f'kprobe:{fn} {{ {key}[tid] = nsecs; }}',
                   f'kretprobe:{fn} /{key}[tid]/ {{ {hist} = hist(nsecs - {key}[tid]); delete({key}[tid]); }}']
    if symbols:
        blocks += ['END { '+ ' '.join(f'clear(@start{i});' for i in range(len(symbols)))+' }']
    return '\n'.join(blocks)+'\n'


def version(name):
    path=shutil.which(name)
    if not path:
        return dict(status='unavailable',reason='not installed')
    try:
        p=subprocess.run([path,'--version'],capture_output=True,text=True,timeout=10)
        return dict(status='detected',path=path,version=(p.stdout+p.stderr).strip()[:1000],
                    version_exit=p.returncode)
    except (OSError,subprocess.SubprocessError) as error:
        return dict(status='unavailable',reason=str(error))


def validate_native_result(output,c):
    results=[]
    for line in output.splitlines():
        if line.startswith('{"stage":"result"'):
            results.append(json.loads(line))
    if len(results)!=1:
        raise ValueError('Missing or duplicate workload result')
    result=results[0]
    if result['completed_bytes']!=c['total_bytes'] or len(result['workers'])!=c['processes'] or any(w['error'] for w in result['workers']):
        raise ValueError('Native profiling workload failed validation')
    return result


def command_run(directory,name,argv,c):
    """Run a profiler with native output files; no fabricated unsupported data."""
    directory.mkdir(parents=True)
    (directory/'command.json').write_text(json.dumps(argv,indent=2)+'\n')
    before=dma_stats()
    proc=None
    try:
        with (directory/'stdout.log').open('w') as out,(directory/'stderr.log').open('w') as err:
            proc=subprocess.Popen(argv,stdout=out,stderr=err,text=True,start_new_session=True)
            try:
                rc=proc.wait(timeout=240)
            except BaseException:
                os.killpg(proc.pid,signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid,signal.SIGKILL)
                    proc.wait()
                raise
    except (OSError,subprocess.SubprocessError) as error:
        return dict(status='failed',reason=str(error),tool=name)
    after=dma_stats()
    (directory/'dma-stats.json').write_text(json.dumps(dict(before=before,after=after),indent=2)+'\n')
    # Whole command includes H2C warmup and C2H verification. Keep actual
    # counts, but enforce no resource leaks, timeouts or channel errors.
    counts=tuple(after[f'{d}_done']-before[f'{d}_done'] for d in ('h2c','c2h'))
    check_stats(before,after,counts,polling=c['polling'])
    if rc:
        return dict(status='failed',exit_code=rc,tool=name)
    result=validate_native_result((directory/'stdout.log').read_text(),c)
    expected=(c['total_bytes']//c['bytes'] + c['processes']*c['warmup'], c['processes'])
    if counts!=expected:
        raise ValueError(f'Wrong whole-command DMA completion counts: {counts} != {expected}')
    (directory/'workload.json').write_text(json.dumps(result,indent=2)+'\n')
    status=dict(status='ok',tool=name,scope='whole command; includes setup/warmup/validation',
                workload_mib_s=result['aggregate_mib_s'])
    if name in ('perf-caller','perf-system'):
        csv=(directory/'perf-stat.csv').read_text()
        if '<not supported>' in csv or '<not counted>' in csv:
            status.update(status='partial',reason='Some perf events are unsupported or not counted')
    if name=='bpftrace-functions':
        hist=(directory/'histograms.txt').read_text()
        if '_elapsed_ns:' not in hist:
            status.update(status='partial',reason='No function histogram was emitted')
    return status


def run_tools(root,c,executable,tools):
    args=native_workload(executable,c)
    results={}
    def launch(label,tool,make_command):
        path=tools[tool].get('path')
        if not path:
            results[label]=dict(status='unavailable',reason=tools[tool].get('reason','not installed'))
            return
        directory=root/label
        results[label]=command_run(directory,label,make_command(path,directory),c)
    launch('perf-caller','perf',lambda p,d:[p,'stat','-x,','-o',str(d/'perf-stat.csv'),
        '-e','task-clock,cycles,instructions,cache-misses,context-switches,cpu-migrations','--',*args])
    launch('perf-system','perf',lambda p,d:[p,'stat','-a','-x,','-o',str(d/'perf-stat.csv'),
        '-e','cycles,instructions,cache-misses,context-switches,cpu-migrations','--',*args])
    launch('perf-lock','perf',lambda p,d:[p,'lock','contention','-a','-b','--',*args])
    if tools['bpftrace'].get('path'):
        p=tools['bpftrace']['path']
        symbols=[]
        for fn in FUNCTIONS:
            try:
                listing=subprocess.run([p,'-l','kprobe:'+fn],capture_output=True,text=True,timeout=15)
                if listing.returncode==0 and any(line.strip().endswith(':'+fn) for line in listing.stdout.splitlines()):
                    symbols.append(fn)
            except (OSError,subprocess.SubprocessError):
                break
        if symbols:
            root.mkdir(parents=True,exist_ok=True)
            script=root/'dma-functions.bt'
            script.write_text(probe_script(symbols))
            launch('bpftrace-functions','bpftrace',lambda p,d:[p,'-o',str(d/'histograms.txt'),
                   str(script),'-c',shlex.join(args)])
            results['bpftrace-functions']['symbols']=symbols
            results['bpftrace-functions']['missing_symbols']=[fn for fn in FUNCTIONS if fn not in symbols]
        else:
            results['bpftrace-functions']=dict(status='unavailable',reason='No attachable DMA symbols')
    else:
        results['bpftrace-functions']=dict(status='unavailable',reason='bpftrace not installed')
    launch('turbostat','turbostat',lambda p,d:[p,'--quiet','--out',str(d/'turbostat.txt'),'--',*args])
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant',choices=VARIANTS,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--strict-tools',action='store_true',help='Fail if any requested native tool is unavailable')
    args=parser.parse_args()
    root=args.output.resolve()
    root.mkdir(parents=True,exist_ok=True)
    if any(root.iterdir()):
        raise ValueError('Output directory must be empty')
    interface,depth,polling,coarse=VARIANTS[args.variant]
    params=Path('/sys/module/fpgagpu_driver/parameters')
    expected=dict(dma_polling='Y' if polling else 'N',dma_coarse_locking='Y' if coarse else 'N',
                  dma_channel_limit='2')
    assert {k:(params/k).read_text().strip() for k in expected}==expected
    tools={name:version(name) for name in TOOLS}
    (root/'tool-versions.json').write_text(json.dumps(tools,indent=2)+'\n')
    (root/'cpu-policies.json').write_text(json.dumps(policy_settings(),indent=2)+'\n')
    executable=Path(__file__).resolve().parent/'benchmark_dma_process'
    rows=[]
    for size in WORK:
        for profiled in (False,True):
            c=config(args.variant,size,profiled)
            label=f'b{size}-{"hardware" if profiled else "bare"}'
            result=run_cell(c,root/label,executable)
            row=dict(label=label,bytes=size,profiled=profiled,mib_s=result['aggregate_mib_s'],
                p95_us=result['latency_p95_ns']/1000,caller_cpu_us_op=(result['user_us']+result['system_us'])/(c['total_bytes']//size))
            if profiled:
                p=result['kernel']
                row.update(run_duty=p['engines']['h2c']['run_active_ratio'],
                           pinned_peak_bytes=p['memory']['resources']['pinned_page_ref_bytes']['peak'])
            rows.append(row)
            print(f'PASS {args.variant} {label}: {row["mib_s"]:.2f} MiB/s',flush=True)
    # Native tool smoke on a single matched long small-request workload.
    # Separate the tracing/PMON and perf/bpf/turbostat passes.
    c=config(args.variant,4096)
    diagnostics=run_tools(root/'native-tools',c,executable,tools)
    # Polling has no device IRQ events. The previous exclusive-runtime parser
    # expects IRQs, so only use it for IRQ-driven variants.
    if not polling:
        result=run_cell(config(args.variant,4096,traced=True),root/'scheduler-trace',executable)
        diagnostics['trace-cmd']=result['trace_cmd_export']
        diagnostics['scheduler-attribution']=dict(status='ok',scope='controlled loop',
                                                   metrics=result['sched_attribution'])
    else:
        diagnostics['trace-cmd']=dict(status='not_requested',reason='polling has no device IRQ completion')
    summary=dict(variant=args.variant,controlled=rows,diagnostics=diagnostics)
    (root/'native-profile-summary.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(json.dumps({k:v['status'] for k,v in diagnostics.items()}),flush=True)
    if args.strict_tools and any(v['status'] not in ('ok','not_requested') for v in diagnostics.values()):
        raise RuntimeError('Native tool support check failed; inspect per-tool logs')


if __name__=='__main__':
    main()
