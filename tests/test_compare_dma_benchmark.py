import csv
from pathlib import Path
import tempfile
import unittest

from compare_dma_benchmark import CASES, EXPECTED, VARIANTS, compare


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.rows = {}
        for index, (name, (mode, depth)) in enumerate(VARIANTS.items()):
            self.rows[name] = [dict(
                case=case, bytes=size, mode=mode, queue_depth=depth,
                workers=2 if case in CASES - {'h2c', 'c2h'} else 1,
                iterations=32, operations=64 if 'contended' in case or case == 'duplex' else 32,
                live_requests=0, mib_per_s=100 * (1 + index * 0.1),
                latency_p50_us=10, latency_p95_us=20,
            ) for case, size in sorted(EXPECTED, reverse=bool(index % 2))]
        self.write()

    def write(self):
        for name, rows in self.rows.items():
            with (self.directory / f'dma-benchmark-{name}.csv').open('w') as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)

    def test_matches_by_workload_not_file_order(self):
        result = compare(self.directory)
        self.assertEqual(len(result), 20)
        self.assertAlmostEqual(result[0]['depth4_change_pct'], 20)

    def test_rejects_partial_or_duplicate_matrix(self):
        self.rows['async-depth4'][-1] = self.rows['async-depth4'][0]
        self.write()
        with self.assertRaises(ValueError):
            compare(self.directory)

    def test_rejects_nonfinite_measurements(self):
        self.rows['sync'][0]['mib_per_s'] = float('nan')
        self.write()
        with self.assertRaises(ValueError):
            compare(self.directory)

    def test_rejects_changed_sample_counts(self):
        self.rows['async-depth1'][0]['iterations'] = 16
        self.write()
        with self.assertRaises(ValueError):
            compare(self.directory)


if __name__ == '__main__':
    unittest.main()
