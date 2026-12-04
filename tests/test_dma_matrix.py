import argparse
import copy
import unittest

from dma_matrix_case import check_stats
from dma_profile import cpu_delta, parse_profile
from run_dma_matrix import build_cells


def profile_text(lost=0, invalid=0):
    lines = [f'enabled=0 clock_hz=125000000 window_ns=1000000000 lost={lost} schedstats_config=1 spin_all_slowpaths=1']
    for name in ('metadata', 'io_sem', 'engine_h2c', 'engine_c2h', 'irq_h2c', 'irq_c2h', 'pending_h2c', 'pending_c2h'):
        lines.append(f'lock={name} n=0 ns=0 max=0 spin=0 sleep=0 rq=0 vcsw=0 ivcsw=0 fail=0')
    for prefix in ('ioctl_wait_', 'completion_wait_', 'queue_'):
        for name in ('h2c', 'c2h'):
            count = 2 if name == 'h2c' and prefix != 'queue_' else 0
            total, upper = (100, 127) if count else (0, 0)
            lines.append(f'metric={prefix}{name} n={count} ns={total} max={total} p50_hi={upper} p95_hi={upper}')
    lines += [f'engine=h2c cycles=12500000 beats=100 n=2 invalid={invalid}',
              'engine=c2h cycles=0 beats=0 n=0 invalid=0']
    return '\n'.join(lines)


class MatrixTests(unittest.TestCase):
    def test_fixed_byte_grid_and_explicit_extended_coverage(self):
        args = argparse.Namespace(processes=[1, 2, 4, 8, 16], extra_processes=[32, 64],
            extra_max_bytes=4096, sizes=[256, 4096, 1048576], depths=[1, 8, 64],
            modes=['h2c', 'c2h', 'duplex'], repeats=1, total_bytes=32 * 1024 * 1024, seed=0)
        cells = build_cells(args)
        self.assertEqual(len(cells), 456)
        self.assertEqual({c['total_bytes'] for c in cells}, {args.total_bytes})
        self.assertTrue(any(c['processes'] == 64 and c['bytes'] == 256 for c in cells))
        self.assertFalse(any(c['processes'] > 16 and c['bytes'] == 1048576 for c in cells))
        args.total_bytes = 1
        with self.assertRaises(ValueError):
            build_cells(args)

    def test_sync_only_preserves_profiling(self):
        args = argparse.Namespace(processes=[1, 4], extra_processes=[],
            extra_max_bytes=4096, sizes=[256, 4096], depths=[1, 8, 64],
            modes=['h2c', 'c2h'], repeats=3, total_bytes=32 * 1024 * 1024,
            seed=0, sync_only=True, legacy_sync=False, bare_only=False,
            profile_modes=['all'])
        cells = build_cells(args)
        self.assertEqual(len(cells), 48)
        self.assertEqual({c['interface'] for c in cells}, {'sync'})
        self.assertEqual({c['profile_mode'] for c in cells}, {'bare', 'all'})
        self.assertFalse(any(c['legacy_sync'] for c in cells))

    def test_final_async_only_and_diagnostic_sampling(self):
        args = argparse.Namespace(processes=[1, 4, 16], extra_processes=[],
            extra_max_bytes=4096, sizes=[1048576], depths=[8, 64],
            modes=['h2c'], repeats=1, total_bytes=4 * 1024 ** 3,
            seed=0, async_only=True, legacy_sync=False, bare_only=False,
            profile_modes=['all'], diagnostic_series=True, warmup=16)
        cells = build_cells(args)
        self.assertEqual(len(cells), 12)
        self.assertEqual({c['interface'] for c in cells}, {'async'})
        self.assertEqual({c['depth'] for c in cells}, {8, 64})
        self.assertTrue(all(c['sample_series'] == c['profiled'] for c in cells))
        self.assertTrue(all(c['warmup'] == 16 for c in cells))
        self.assertTrue(all(c['operations_per_process'] * c['processes'] == 4096 for c in cells))

    def test_hardware_idle_comes_from_counter_cycles(self):
        p = parse_profile(profile_text(), True)
        self.assertAlmostEqual(p['engines']['h2c']['run_idle_ratio'], 0.9)
        self.assertEqual(p['engines']['c2h']['run_idle_ratio'], 1)
        self.assertIsNone(parse_profile(profile_text(), False)['locks']['metadata']['sleep'])

    def test_fixed_operations_and_historical_coverage(self):
        args = argparse.Namespace(processes=[1, 4], extra_processes=[], extra_max_bytes=4096,
            sizes=[4096, 1048576], depths=[1, 64], modes=['h2c'], repeats=3,
            total_bytes=1, operations_per_process=64, seed=0, bare_only=True, legacy_sync=False)
        cells = build_cells(args)
        self.assertEqual(len(cells), 36)
        self.assertTrue(all(c['total_bytes'] == c['processes'] * c['bytes'] * 64 for c in cells))
        self.assertFalse(any(c['profiled'] for c in cells))
        args.legacy_sync = True
        cells = build_cells(args)
        self.assertEqual(len(cells), 12)
        self.assertTrue(all(c['interface'] == 'sync' for c in cells))

    def test_lost_or_invalid_instrumentation_is_rejected(self):
        for text in (profile_text(lost=1), profile_text(invalid=1),
                     profile_text().replace('spin_all_slowpaths=1', 'spin_all_slowpaths=0')):
            with self.assertRaises(ValueError):
                parse_profile(text, True)

    def test_cpu_distribution_and_zero_tick_availability(self):
        before = {'cpu': [0] * 8, 'cpu0': [0] * 8, 'ctxt': 10}
        after = {'cpu': [4, 0, 2, 0, 0, 1, 1, 0], 'cpu0': [0] * 8, 'ctxt': 15}
        delta = cpu_delta(before, after)
        self.assertEqual(delta['cpus']['cpu']['percent']['user'], 50)
        self.assertEqual(delta['cpus']['cpu']['percent']['hardirq'], 12.5)
        self.assertIsNone(delta['cpus']['cpu0']['percent']['system'])
        self.assertEqual(delta['system_context_switches'], 5)

    def test_polling_requires_completion_without_dma_irqs(self):
        before = dict(live_requests=0, async_jobs=0, async_bytes=0)
        for channel in ('h2c', 'c2h'):
            for field in ('done', 'irqs', 'timeouts', 'errors', 'drain_failures', 'faulted'):
                before[f'{channel}_{field}'] = 0
        after = dict(before, h2c_done=2)
        check_stats(before, after, (2, 0), polling=True)
        with self.assertRaises(ValueError):
            check_stats(before, after, (2, 0))
        with self.assertRaises(ValueError):
            check_stats(before, dict(after, h2c_irqs=1), (2, 0), polling=True)
        with self.assertRaises(ValueError):
            check_stats(before, dict(after, h2c_done=1), (2, 0), polling=True)

    def test_missing_irq_or_unreleased_metadata_is_rejected(self):
        before = dict(live_requests=0, async_jobs=0, async_bytes=0)
        for channel in ('h2c', 'c2h'):
            for field in ('done', 'irqs', 'timeouts', 'errors', 'drain_failures', 'faulted'):
                before[f'{channel}_{field}'] = 0
        after = copy.copy(before)
        after['h2c_done'] = 1
        with self.assertRaises(ValueError):
            check_stats(before, after, (1, 0))
        after.update(h2c_irqs=1, async_jobs=1)
        with self.assertRaises(ValueError):
            check_stats(before, after, (1, 0))


if __name__ == '__main__':
    unittest.main()
