"""Validate feature isolation, retained resources and paired tradeoff reports."""
import argparse
import csv
from pathlib import Path
import tempfile
import unittest

from dma_profile import FEATURES, MEMORY, STAGES, parse_memory, parse_profile
from dma_tradeoff_report import tradeoffs
from dma_matrix_report import report
from dma_profile import cpu_delta
from run_dma_matrix import build_cells
from test_dma_matrix import profile_text


def memory_text():
    lines = ['features=15 invalid=0 device_bytes=100 context_bytes=20 contexts=2 profiler_bytes=4096 page_size=4096']
    peaks = {'request_bytes': 100, 'job_bytes': 50, 'kernel_accounted_bytes': 120,
             'pinned_page_ref_bytes': 4096}
    return '\n'.join(lines + [f'memory={key} current=0 peak={peaks.get(key, 0)}' for key in MEMORY])


class ObservabilityTests(unittest.TestCase):
    def test_memory_is_not_added_to_aliases_or_summed_peaks(self):
        result = parse_memory(memory_text())
        self.assertEqual(result['resources']['kernel_accounted_bytes']['peak'], 120)
        self.assertEqual(result['resources']['pinned_page_ref_bytes']['peak'], 4096)
        for text in (memory_text().replace('current=0 peak=100', 'current=1 peak=100'),
                     memory_text().replace('invalid=0', 'invalid=1'),
                     memory_text().replace('peak=100', 'peak=-1')):
            with self.assertRaises(ValueError):
                parse_memory(text)

    def test_hardware_only_schema_has_no_fabricated_timing(self):
        raw = ('schema=2 enabled=0 features=12 clock_hz=125000000 window_ns=1000000000\n'
               'engine=h2c cycles=12500000 beats=100 n=2 invalid=0\n'
               'engine=c2h cycles=0 beats=0 n=0 invalid=0')
        profile = parse_profile(raw, False, memory_text=memory_text().replace('features=15','features=12'))
        self.assertEqual(profile['locks'], {})
        self.assertEqual(profile['metrics'], {})
        self.assertAlmostEqual(profile['engines']['h2c']['run_active_ratio'], 0.1)
        with self.assertRaises(ValueError):
            parse_profile(raw.replace('features=12','features=15'), False)

    def test_schema3_records_mapped_sg_shape(self):
        raw = ('schema=3 enabled=0 features=4 clock_hz=125000000 window_ns=1000000000\n'
               'engine=h2c cycles=12500000 beats=100 n=2 invalid=0 '
               'pages=512 orig_nents=32 mapped_nents=10 mapped_nents_min=4 mapped_nents_max=6\n'
               'engine=c2h cycles=0 beats=0 n=0 invalid=0 '
               'pages=0 orig_nents=0 mapped_nents=0 mapped_nents_min=0 mapped_nents_max=0')
        profile = parse_profile(raw, False)
        self.assertEqual(profile['engines']['h2c']['mapped_nents'], 10)
        self.assertEqual(profile['engines']['h2c']['mapped_nents_min'], 4)
        for invalid in (raw.replace('mapped_nents=10', 'mapped_nents=33'),
                        raw.replace('mapped_nents_min=4', 'mapped_nents_min=6')):
            with self.assertRaises(ValueError):
                parse_profile(invalid, False)

    def test_each_feature_is_independent(self):
        for mode, features in FEATURES.items():
            text = profile_text().replace('enabled=0', f'enabled=0 features={features}')
            if not features & 1:
                text = text.replace('n=2 ns=100 max=100 p50_hi=127 p95_hi=127',
                                    'n=0 ns=0 max=0 p50_hi=0 p95_hi=0')
            if not features & 4:
                text = text.replace('cycles=12500000 beats=100 n=2', 'cycles=0 beats=0 n=0')
            stages = '\n'.join(f'metric={stage}_{direction} n=0 ns=0 max=0 p50_hi=0 p95_hi=0'
                               for stage in STAGES for direction in ('h2c', 'c2h'))
            memory = memory_text().replace('features=15', f'features={features}')
            result = parse_profile(text, True, stages, memory)
            self.assertEqual('memory' in result, bool(features & 8))
            self.assertEqual(result['engines']['h2c']['run_idle_ratio'] is None, not bool(features & 4))
            if features & 8:
                with self.assertRaises(ValueError):
                    parse_profile(text, True, stages)

    def test_grid_has_one_bare_reference_per_workload(self):
        args = argparse.Namespace(processes=[1, 4], extra_processes=[], extra_max_bytes=4096,
            sizes=[4096], depths=[64], modes=['h2c'], repeats=1,
            total_bytes=1048576, seed=0, profile_modes=list(FEATURES))
        cells = build_cells(args)
        self.assertEqual(len(cells), 16)
        self.assertEqual(sum(not c['profiled'] for c in cells), 4)

    def test_tradeoffs_use_matched_bare_and_optional_memory(self):
        config = dict(processes=1, bytes=4096, mode='h2c', interface='async', depth=64, repeat=0)
        bare = dict(config=dict(config, profiled=False), kernel=None, workers=[],
                    aggregate_mib_s=100, latency_p95_ns=1000, wall_ns=100, submission_ns=20)
        sample = dict(config=dict(config, profiled=True, profile_mode='memory'),
                      kernel={'memory': parse_memory(memory_text())},
                      aggregate_mib_s=80, latency_p95_ns=1500, wall_ns=125)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            sync = dict(bare, config=dict(config, interface='sync', depth=1, profiled=False), aggregate_mib_s=50, submission_ns=100)
            tradeoffs(directory, [bare, sample, sync])
            row = next(csv.DictReader((directory / 'tradeoffs.csv').read_text().splitlines()))
            self.assertEqual(float(row['elapsed_change_pct']), 25)
            self.assertEqual(float(row['throughput_vs_sync']), 2)
            self.assertEqual(float(row['submission_speedup_vs_sync']), 5)
            self.assertEqual(row['diagnostic_peak_kernel_accounted_bytes'], '120')
            self.assertEqual(row['diagnostic_peak_pinned_page_ref_bytes'], '4096')

    def test_memory_only_overview_reports_idle_as_unavailable(self):
        config = dict(processes=1, bytes=4096, mode='h2c', interface='sync', depth=1,
                      repeat=0, total_bytes=4096)
        raw = profile_text().replace('enabled=0', 'enabled=0 features=8')
        raw = raw.replace('n=2 ns=100 max=100 p50_hi=127 p95_hi=127',
                          'n=0 ns=0 max=0 p50_hi=0 p95_hi=0')
        raw = raw.replace('cycles=12500000 beats=100 n=2', 'cycles=0 beats=0 n=0')
        kernel = parse_profile(raw, False, memory_text=memory_text().replace('features=15', 'features=8'))
        cpu = cpu_delta({'cpu': [0] * 8, 'ctxt': 0}, {'cpu': [1] * 8, 'ctxt': 1})
        base = dict(config=dict(config, profiled=False, profile_mode='bare'), kernel=None,
                    workers=[dict(pid=1, slots=1, peak=1)], cpu=cpu, aggregate_mib_s=100,
                    submission_ns=100, drain_after_submit_ns=0, wall_ns=100,
                    latency_p50_ns=500, latency_p95_ns=1000, latency_p99_ns=1100,
                    voluntary=0, involuntary=0, user_us=0, system_us=0, eagain=0, admission_ns=0)
        observed = dict(base, config=dict(config, profiled=True, profile_mode='memory'), kernel=kernel)
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / 'metadata.json').write_text('{"config": {}}')
            report(directory, [base, observed])
            self.assertIn('N/A', (directory / 'summary.md').read_text())
            self.assertTrue((directory / 'memory.csv').stat().st_size)
            self.assertTrue((directory / 'tradeoffs.csv').stat().st_size)


if __name__ == '__main__':
    unittest.main()
