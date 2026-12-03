"""Flatten raw cells without mixing bare throughput and instrumented diagnostics."""
import csv
import json
import statistics
from dma_submission_report import submission_summary
from dma_tradeoff_report import tradeoffs


def write_csv(path, rows):
    if not rows:
        path.write_text('')  # Explicitly unavailable, never fabricated zero samples.
        return
    with path.open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def report(directory, records):
    metadata = json.loads((directory / 'metadata.json').read_text())
    accounting = metadata.get('kernel_accounting_config') or {}
    irq_accounting = accounting.get('CONFIG_IRQ_TIME_ACCOUNTING')
    cells, workers, cpus, locks, stages, hardware, channels = [], [], [], [], [], [], []
    for result in records:
        c = result['config']
        identity = {key: c[key] for key in ('processes', 'bytes', 'mode', 'interface', 'depth', 'repeat', 'profiled')}
        identity['profile_mode'] = c.get('profile_mode', 'all' if c['profiled'] else 'bare')
        row = dict(identity, total_bytes=c['total_bytes'], mib_s=result['aggregate_mib_s'],
                   operations_per_process=c['total_bytes'] // c['processes'] // c['bytes'],
                   submission_ns=result['submission_ns'],
                   drain_after_submit_ns=result['drain_after_submit_ns'], wall_ns=result['wall_ns'],
                   p50_ns=result['latency_p50_ns'], p95_ns=result['latency_p95_ns'],
                   p99_ns=result['latency_p99_ns'], voluntary=result['voluntary'],
                   involuntary=result['involuntary'], user_us=result['user_us'], system_us=result['system_us'],
                   eagain=result['eagain'], admission_ns=result['admission_ns'],
                   min_slots=min(w['slots'] for w in result['workers']),
                   max_slots=max(w['slots'] for w in result['workers']),
                   min_peak=min(w['peak'] for w in result['workers']),
                   max_peak=max(w['peak'] for w in result['workers']),
                   system_context_switches=result['cpu']['system_context_switches'])
        for name in ('user', 'system', 'hardirq', 'softirq', 'idle'):
            row['system_' + name + '_pct'] = result['cpu']['cpus']['cpu']['percent'][name]
        kernel = result['kernel']
        for name in ('h2c', 'c2h'):
            row[name + '_idle_profiled_pct'] = kernel['engines'][name]['run_idle_ratio'] * 100 if kernel and kernel['engines'][name]['run_idle_ratio'] is not None else None
        cells.append(row)
        workers.extend(dict(identity, **worker) for worker in result['workers'])
        for name, cpu in result['cpu']['cpus'].items():
            cpus.append(dict(identity, cpu=name, ticks=cpu['ticks'], irq_time_accounting=irq_accounting,
                             decreased_fields=','.join(cpu['decreased_fields']), **cpu['percent']))
        physical = result.get('channels_after')
        if physical:
            for name, sample in physical['channels'].items():
                begin = result['channels_before']['channels'][name]
                row = dict(identity, channel=name, direction=sample['direction'], index=sample['index'], irq_bit=sample['irq_bit'])
                for key in ('irqs', 'done', 'timeouts', 'errors', 'drains'):
                    row[key] = sample[key] - begin[key]
                pmon = kernel and kernel.get('features', 7) & 4
                for key in ('cycles', 'beats', 'n', 'invalid'):
                    row[key] = sample[key] if pmon else None
                row['run_active_ratio'] = sample['cycles'] / (physical['clock_hz'] * physical['window_ns'] / 1e9) if pmon else None
                channels.append(row)
        if kernel:
            for name, sample in kernel['engines'].items():
                hardware.append(dict(identity, engine=name, window_ns=kernel['window_ns'],
                                     clock_hz=kernel['clock_hz'], **sample))
            for name, sample in kernel['locks'].items():
                locks.append(dict(identity, lock=name, mean_ns=sample['ns'] / sample['n'] if sample['n'] else None, **sample))
            for name, sample in kernel['metrics'].items():
                stages.append(dict(identity, metric=name, mean_ns=sample['ns'] / sample['n'] if sample['n'] else None, **sample))
    for name, rows in [('matrix', cells), ('workers', workers), ('cpu', cpus),
                       ('locks', locks), ('kernel-stages', stages), ('hardware', hardware), ('channels', channels)]:
        write_csv(directory / f'{name}.csv', rows)

    tradeoffs(directory, records)
    if not any(c['profiled'] for c in cells):
        (directory / 'summary.md').write_text(submission_summary(cells, metadata))
        return

    lines = ['## DMA process matrix', '',
             ('Fixed operations per process; per-cell total bytes=N*M*size.'
              if metadata['config'].get('operations_per_process') else
              'Fixed aggregate bytes per cell; each process receives an equal share.'),
             'Bare performance and profiled diagnostics are separate runs. Percentiles in kernel-stages.csv are log2 upper bounds.',
             'All depth variants and per-process/per-CPU details are in CSV/JSON; tables select sync and the largest requested async depth.', '']
    lines += ['Tables use medians of per-run measurements across configured repetitions.', '']
    if irq_accounting is False:
        lines += ['DUT CONFIG_IRQ_TIME_ACCOUNTING=n: Hardirq/Softirq percentages use coarse tick sampling; zero is not proof of zero IRQ execution time.', '']
    elif irq_accounting is None:
        lines += ['Kernel IRQ time-accounting configuration is unavailable; interpret IRQ CPU percentages as tick-based observations.', '']
    overview_mode = 'all' if any(c['profile_mode'] == 'all' for c in cells) else next(c['profile_mode'] for c in cells if c['profiled'])
    cells = [c for c in cells if not c['profiled'] or c['profile_mode'] == overview_mode]
    variants = {(c['interface'], c['depth']) for c in cells}
    maximum = max((depth for interface, depth in variants if interface == 'async'), default=1)
    selected = [c for c in cells if c['interface'] == 'sync' or c['depth'] == maximum]
    for mode in sorted({c['mode'] for c in selected}):
        lines += [f'### {mode}', '',
                  '| Processes | Bytes | Interface/depth | Bare MiB/s | Bare p95 us | Profile time change | Profile H2C idle | Profile C2H idle |',
                  '| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |']
        keys = sorted({(c['bytes'], c['processes'], c['interface'], c['depth'])
                       for c in selected if c['mode'] == mode})
        for size, processes, interface, depth in keys:
            matching = [c for c in selected if (c['bytes'], c['processes'], c['mode'], c['interface'], c['depth'])
                        == (size, processes, mode, interface, depth)]
            bare = [c for c in matching if not c['profiled']]
            observed = [c for c in matching if c['profiled']]
            if len({c['total_bytes'] for c in matching}) != 1:
                raise ValueError('Changed fixed byte budget in comparison')
            if not bare or not observed:
                raise ValueError('Missing matched bare/profiled comparison')
            speed = statistics.median(c['mib_s'] for c in bare)
            prof_speed = statistics.median(c['mib_s'] for c in observed)
            latency = statistics.median(c['p95_ns'] for c in bare) / 1000
            idle = [statistics.median(c[name + '_idle_profiled_pct'] for c in observed) if all(c[name + '_idle_profiled_pct'] is not None for c in observed) else None for name in ('h2c', 'c2h')]
            idle_text = ['N/A' if value is None else f'{value:.1f}%' for value in idle]
            lines.append(f'| {processes} | {size} | {interface}/{depth} | {speed:.2f} | {latency:.2f} | '
                         f'{(speed / prof_speed - 1) * 100:+.1f}% | {idle_text[0]} | {idle_text[1]} |')
        lines.append('')
    lines += ['Detailed per-feature overhead and memory peaks: see tradeoffs.md, tradeoffs.csv and memory.csv.',
              'Profiling changes timing; reported hardware idle is PMON RUN duty over the profiled window, using the configured AXI clock.',
              'Mutex/rwsem timings use native events. DMA spinlocks time failed trylock through acquisition, including the short qspinlock pending path. Contention events exclude hold time; engine_acquire/engine_hold stage metrics include successful fast-path acquisitions and hold intervals.',
              'Mutex sleep/runqueue fields require enabled scheduler statistics; unavailable fields are blank, not zero.',
              'Caller CPU excludes async kernel workers; whole-system/per-CPU /proc/stat includes them and background activity.',
              'CPU percentages are tick-quantized; zero-tick windows are unavailable. Results are observational; no speed threshold.']
    (directory / 'summary.md').write_text('\n'.join(lines) + '\n')
