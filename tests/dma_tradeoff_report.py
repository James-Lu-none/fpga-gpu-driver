"""Pair diagnostics with bare performance without adding aliased memory categories."""
import csv

KEYS = ('processes', 'bytes', 'mode', 'interface', 'depth', 'repeat')


def write_rows(path, rows):
    if not rows:
        path.write_text('')
        return
    with path.open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def tradeoffs(directory, records):
    bare = {tuple(r['config'][k] for k in KEYS): r for r in records if not r['config']['profiled']}
    diagnostics = {tuple(r['config'][k] for k in KEYS) + (r['config'].get('profile_mode', 'all'),): r
                   for r in records if r['config']['profiled']}
    rows, memory = [], []
    for result in records:
        c = result['config']
        identity = {k: c[k] for k in KEYS}
        profile = result['kernel']
        measured = profile.get('memory') if profile else None
        if measured:
            fixed = {k: measured[k] for k in ('device_bytes', 'context_bytes', 'contexts', 'profiler_bytes', 'page_size')}
            for name, sample in measured['resources'].items():
                memory.append(dict(identity, profile_mode=c.get('profile_mode', 'all'), resource=name,
                                   unit='count' if name in ('pending_requests', 'completed_results') else 'bytes',
                                   **fixed, **sample))
        if not c['profiled']:
            continue
        reference = bare[tuple(c[k] for k in KEYS)]
        sync_key = tuple(c[k] if k not in ('interface', 'depth') else ('sync' if k == 'interface' else 1) for k in KEYS)
        sync = bare.get(sync_key)
        sync_diagnostic = diagnostics.get(sync_key + (c.get('profile_mode', 'all'),))
        sync_memory = sync_diagnostic['kernel'].get('memory') if sync_diagnostic else None
        workers = reference['workers']
        row = dict(identity, profile_mode=c.get('profile_mode', 'all'),
                   bare_mib_s=reference['aggregate_mib_s'], diagnostic_mib_s=result['aggregate_mib_s'],
                   bare_p95_ns=reference['latency_p95_ns'], diagnostic_p95_ns=result['latency_p95_ns'],
                   elapsed_change_pct=(result['wall_ns'] / reference['wall_ns'] - 1) * 100)
        for key in ('buffer_bytes', 'scratch_bytes', 'latency_bytes', 'maxrss_bytes',
                    'rss_ready_bytes', 'pss_ready_bytes', 'rss_done_bytes', 'pss_done_bytes'):
            available = all(key in w for w in workers)
            if key.startswith(('rss_', 'pss_')):
                available &= all(w.get('resident_available') for w in workers)
            row['user_sum_' + key] = sum(w[key] for w in workers) if available else None
        row['throughput_vs_sync'] = reference['aggregate_mib_s'] / sync['aggregate_mib_s'] if sync else None
        row['p95_vs_sync'] = reference['latency_p95_ns'] / sync['latency_p95_ns'] if sync and sync['latency_p95_ns'] else None
        row['submission_speedup_vs_sync'] = sync['submission_ns'] / reference['submission_ns'] if sync and reference.get('submission_ns') else None
        for name in ('slots', 'peak'):
            row['bare_min_' + name] = min((w[name] for w in workers), default=None)
            row['bare_max_' + name] = max((w[name] for w in workers), default=None)
        # Requests reuse the same per-process device region, independently of depth.
        row['vram_exercised_bytes'] = c['processes'] * c['bytes'] * (2 if c['mode'] == 'duplex' else 1)
        for key in ('kernel_accounted_bytes', 'pinned_page_ref_bytes', 'async_reserved_bytes',
                    'pending_requests', 'completed_results'):
            row['diagnostic_peak_' + key] = measured['resources'][key]['peak'] if measured else None
        for key in ('kernel_accounted_bytes', 'pinned_page_ref_bytes'):
            row['diagnostic_peak_delta_vs_sync_' + key] = measured['resources'][key]['peak'] - sync_memory['resources'][key]['peak'] if measured and sync_memory else None
        row['profiler_fixed_bytes'] = measured['profiler_bytes'] if measured else None
        rows.append(row)
    write_rows(directory / 'memory.csv', memory)
    write_rows(directory / 'tradeoffs.csv', rows)
    lines = ['## Performance and memory tradeoffs', '',
             'Each row compares the same workload and repeat with instrumentation off/on.',
             'Diagnostic peaks belong to the instrumented run; user memory snapshots belong to its bare reference.', '',
             '| P | Bytes | Direction | API/depth | Diagnostics | Bare MiB/s | Throughput vs sync | Bare p95 us | Diagnostic time change | User buffers MiB | Kernel peak KiB | Pinned peak MiB |',
             '| ---: | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    def number(value, scale):
        return f'{value / scale:.2f}' if value is not None else 'N/A'
    for r in rows:
        lines.append(f'| {r["processes"]} | {r["bytes"]} | {r["mode"]} | {r["interface"]}/{r["depth"]} | '
                     f'{r["profile_mode"]} | {r["bare_mib_s"]:.2f} | {number(r["throughput_vs_sync"], 1)} | {r["bare_p95_ns"] / 1000:.2f} | '
                     f'{r["elapsed_change_pct"]:+.1f}% | {number(r["user_sum_buffer_bytes"], 2**20)} | '
                     f'{number(r["diagnostic_peak_kernel_accounted_bytes"], 1024)} | '
                     f'{number(r["diagnostic_peak_pinned_page_ref_bytes"], 2**20)} |')
    lines += ['', 'kernel_accounted_bytes sums requested object/vector/descriptor bytes and logical SG entry bytes; '
              'it excludes allocator padding/chaining, IOMMU tables, SWIOTLB bounce storage and workqueue infrastructure.',
              'Pinned page references, DMA mappings, quota reservations and user RSS overlap: never sum these as extra RAM.',
              'Individual category peaks need not occur simultaneously; the aggregate kernel peak is measured separately.',
              'RSS/PSS snapshots are outside the measured window. RSS sums double-count shared pages; PSS apportions them.',
              'maxrss is a process lifetime high-water mark including setup/warmup, and its sum is not a simultaneous system peak.',
              'VRAM exercised bytes describe benchmark address regions, not allocator ownership or physical DDR utilization.',
              'Profiler bytes are fixed device-wide instrumentation storage, allocated even in bare runs.']
    (directory / 'tradeoffs.md').write_text('\n'.join(lines) + '\n')
