import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree
from run_dma_flame import fold, fold_offcpu, render, write_folded


class FlameTest(unittest.TestCase):
    def test_fold_and_render(self):
        sample = """benchmark_dma_p 123/124  123.456: cpu-clock:
        ffffffff fpgagpu_dma_transfer+0x10 ([fpgagpu_driver])
        123abc main (/tmp/benchmark_dma_process)

kworker/u24:2 24/24  123.457: cpu-clock:
        ffffffff channel_work+0x1 ([fpgagpu_driver])
        ffffffff worker_thread ([kernel.kallsyms])

unrelated task 5/5  123.458: cpu-clock:
        ffffffff schedule ([kernel.kallsyms])

"""
        system, dma, stats = fold(sample.splitlines())
        self.assertEqual(stats, dict(headers=3,empty_stacks=0,module_samples=2,system_samples=3,dma_samples=2))
        self.assertEqual(dma[('benchmark_dma_p','main','fpgagpu_dma_transfer')],1)
        self.assertEqual(dma[('kworker/u24:2','worker_thread','channel_work')],1)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            write_folded(p/'stacks.folded', dma)
            render(p/'graph.svg', dma, 'a < b & c')
            self.assertIn('worker_thread;channel_work 1', (p/'stacks.folded').read_text())
            self.assertTrue(ElementTree.parse(p/'graph.svg').getroot().tag.endswith('svg'))

    def test_empty_and_missing_symbols(self):
        system,dma,stats = fold(['benchmark_dma_p 1/1 1.000: cpu-clock:', ''])
        self.assertEqual(stats['empty_stacks'],1)
        self.assertFalse(system)
        self.assertFalse(dma)

    def test_offcpu_duration_weights(self):
        sample = """@caller_ns[
    __schedule+123
    mutex_lock+4
    fpgagpu_dma_transfer+12
]: 123456
@worker_ns[
    schedule+4
    channel_work+8
]: 987654
@worker_intervals: 42
"""
        counts = fold_offcpu(sample.splitlines())
        self.assertEqual(counts[('caller','fpgagpu_dma_transfer','mutex_lock','__schedule')],123456)
        self.assertEqual(counts[('worker','channel_work','schedule')],987654)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/'offcpu.svg'
            render(p, counts, 'blocked', 'ns')
            self.assertIn('ns', p.read_text())
            ElementTree.parse(p)
