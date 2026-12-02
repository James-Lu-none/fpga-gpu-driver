"""Host-only verification of cross-process batch timestamp aggregation."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


class SubmissionTests(unittest.TestCase):
    def test_batch_uses_latest_submission_and_latest_completion(self):
        tests = Path(__file__).resolve().parent
        source = '''#include "dma_process_bench.h"
int main(void) {
    struct process_options o = {.processes=2, .bytes=4096, .depth=2, .asynchronous=true};
    struct process_result r[2] = {
        {.start_ns=100, .last_submit_ns=120, .end_ns=500, .completed=2, .slots=2, .peak=2},
        {.start_ns=200, .last_submit_ns=300, .end_ns=700, .completed=2, .slots=2, .peak=2}};
    uint64_t samples[4] = {10,20,30,40};
    process_output(&o,r,samples);
    r[0].last_submit_ns=r[0].end_ns; r[1].last_submit_ns=r[1].end_ns;
    process_output(&o,r,samples);
    return 0;
}'''
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            (p / 'test.c').write_text(source)
            subprocess.run(['cc', '-Wall', '-Wextra', '-Werror', '-std=c11', '-I', str(tests),
                            str(p / 'test.c'), str(tests / 'dma_process_output.c'), '-o', str(p / 'test')], check=True)
            lines = subprocess.check_output([str(p / 'test')], text=True).splitlines()
        asynchronous, synchronous = map(json.loads, lines)
        self.assertEqual(asynchronous['submission_ns'], 200)
        self.assertEqual(asynchronous['drain_after_submit_ns'], 400)
        self.assertEqual(asynchronous['wall_ns'], 600)
        self.assertEqual(asynchronous['workers'][0]['submission_ns'], 20)
        self.assertEqual(synchronous['submission_ns'], 600)
        self.assertEqual(synchronous['drain_after_submit_ns'], 0)
