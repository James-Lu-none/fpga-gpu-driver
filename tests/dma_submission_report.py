"""Batch admission and retirement are separate endpoints, never mean latency."""
import statistics


def submission_summary(cells, metadata):
    fixed_operations = metadata['config'].get('operations_per_process')
    scope = (f'Each process performs M={fixed_operations} operations; total bytes=N*M*request bytes.'
             if fixed_operations else 'Each cell has a fixed aggregate byte budget, equally divided among processes.')
    lines = ['## DMA batch submission and completion', '', scope,
             'Times use earliest process start. Submission ends at the last successful submission return across all processes.',
             'Completion ends after every process has completed/reaped every operation. Remaining drain is completion minus submission.',
             'Synchronous ioctl returns mean DMA completed; async SUBMIT returns mean accepted. Admission is not hardware completion.',
             'Bounded async queues can require earlier WAIT calls before all M submissions fit. Submission time includes that backpressure.',
             'Medians below are across repeated runs, not mean per-request latency. Raw runs and per-process endpoints are in CSV/JSON.', '']
    if metadata['config'].get('legacy_sync'):
        lines += ['Historical KMD: no async interface or profiling counters; unavailable measurements are empty files/fields.', '']
    for mode in sorted({c['mode'] for c in cells}):
        lines += [f'### {mode}', '',
                  '| N | M/process | Bytes/request | Interface/depth | Submit all ms | Remaining drain ms | Complete all ms | MiB/s | Actual slots min-max | EAGAIN |',
                  '| ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | --- | ---: |']
        keys = sorted({(c['bytes'], c['processes'], c['interface'], c['depth'])
                       for c in cells if c['mode'] == mode})
        for size, count, interface, depth in keys:
            runs = [c for c in cells if (c['bytes'], c['processes'], c['mode'], c['interface'], c['depth'])
                    == (size, count, mode, interface, depth)]
            if len({(c['total_bytes'], c['operations_per_process']) for c in runs}) != 1:
                raise ValueError('Work changed across repetitions')
            median = lambda key: statistics.median(c[key] for c in runs)
            lines.append(f'| {count} | {runs[0]["operations_per_process"]} | {size} | {interface}/{depth} | '
                         f'{median("submission_ns") / 1e6:.3f} | {median("drain_after_submit_ns") / 1e6:.3f} | '
                         f'{median("wall_ns") / 1e6:.3f} | {median("mib_s"):.2f} | '
                         f'{min(c["min_slots"] for c in runs)}-{max(c["max_slots"] for c in runs)} | {median("eagain"):g} |')
        lines.append('')
    lines += ['Per-column medians need not add exactly; every raw run satisfies submission + remaining drain = completion.',
              'All waits and payload validation must succeed; correctness is gated, performance has no speed threshold.']
    return '\n'.join(lines) + '\n'
