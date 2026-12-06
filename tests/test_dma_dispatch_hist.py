import tempfile
from pathlib import Path
import unittest

from dma_dispatch_hist_report import parse, percentile, report, scaled_integer, STAGES


class DispatchHistogramTest(unittest.TestCase):
    def test_parse_and_percentile(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'hist.txt'
            raw.write_text('@stage_ns[1]:\n[0, 500) 2 |@@|\n[500, 1000) 2 |@@|\n'
                           '[128000, ...) 1 |@|\n@gap_ns:\n[0, 1000) 4 |@@@@|\n'
                           '@complete: 4\n@incomplete: 1\n')
            histograms, scalars = parse(raw)
            self.assertEqual(histograms['stage', 1]['overflow'], 1)
            self.assertEqual(scalars, {'complete': 4, 'incomplete': 1})
            self.assertEqual(percentile(histograms['stage', 1]['bins'], .5), 500)

    def test_bpftrace_binary_suffixes(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'hist.txt'
            raw.write_text('@gap_ns:\n[127000, 125K) 150 |@@|\n'
                           '[125K, 129000) 72 |@|\n[500K, ...) 5 |@|\n')
            histograms, _ = parse(raw)
            histogram = histograms['gap', 0]
            self.assertEqual(scaled_integer('125K'), 128000)
            self.assertEqual(sum(count for _, _, count in histogram['bins']), 222)
            self.assertEqual(histogram['overflow'], 5)

    def test_percentile_in_overflow_is_unknown(self):
        self.assertIsNone(percentile([(0, 500, 4)], .5, overflow=6))

    def test_v1_prepare_map_is_stage_12(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'hist.txt'
            raw.write_text('@prepare_ns:\n[200000, 202000) 3 |@@@|\n')
            histograms, _ = parse(raw)
            self.assertEqual(histograms['stage', 12]['bins'], [(200000, 202000, 3)])

    def test_report_requires_every_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / 'hist.txt'
            blocks = []
            for number in range(1, len(STAGES['v2']) + 1):
                blocks.append(f'@stage_ns[{number}]:\n[0, 500) 3 |@@@|\n')
            blocks.append('@gap_ns:\n[0, 1000) 3 |@@@|\n@complete: 3\n')
            raw.write_text('\n'.join(blocks))
            payload = report('v2', raw, root / 'out')
            self.assertEqual(payload['stages'][0]['samples'], 3)
            self.assertEqual(payload['stages'][0]['median_us'], .25)


if __name__ == '__main__':
    unittest.main()
