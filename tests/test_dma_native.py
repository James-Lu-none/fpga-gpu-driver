import unittest
from run_dma_native import config, native_workload, probe_script, validate_native_result
from pathlib import Path
import json


class NativeProfileTests(unittest.TestCase):
    def test_controlled_modes(self):
        a=config('v0',4096)
        b=config('v3d64',4096,True)
        self.assertTrue(a['polling'])
        self.assertFalse(a['profiled'])
        self.assertEqual(b['profile_mode'],'all')
        self.assertEqual(a['total_bytes'],b['total_bytes'])
        self.assertIn('--async',native_workload(Path('/bin/benchmark'),b))
        self.assertNotIn('--controlled',native_workload(Path('/bin/benchmark'),b))

    def test_probes_distinguish_nested_functions(self):
        text=probe_script(['fpgagpu_dma_prepare','fpgagpu_dma_execute'])
        self.assertIn('@start0[tid]',text)
        self.assertIn('@start1[tid]',text)
        self.assertIn('clear(@start1)',text)

    def test_missing_result_rejected(self):
        with self.assertRaises(ValueError):
            validate_native_result('tool failure',config('v2',4096))


if __name__=='__main__':
    unittest.main()
