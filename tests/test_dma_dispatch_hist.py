import tempfile
from pathlib import Path
import unittest

from dma_dispatch_hist_report import parse, percentile, report, STAGES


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
