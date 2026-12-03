"""Hardware register layout cases for one- and two-channel XDMA configurations."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class TopologyTests(unittest.TestCase):
    def test_identifiers_and_packed_interrupt_bits(self):
        include = Path(__file__).resolve().parents[1] / 'include/kmd'
        source = '''#include <assert.h>
#include "fpgagpu_dma_topology.h"
int main(void) {
    assert(fpgagpu_dma_identifier(0x1fc00006, 0, 0));
    assert(fpgagpu_dma_identifier(0x1fc00106, 0, 1));
    assert(fpgagpu_dma_identifier(0x1fc10006, 1, 0));
    assert(fpgagpu_dma_identifier(0x1fc10106, 1, 1));
    assert(!fpgagpu_dma_identifier(0xffffffff, 0, 0));
    assert(!fpgagpu_dma_identifier(0x1fc08006, 0, 0));
    assert(!fpgagpu_dma_identifier(0x1fc00006, 0, 1));
    assert(!fpgagpu_dma_identifier(0x1fc10006, 0, 0));
    assert(fpgagpu_dma_irq_bit(0, 0, 1) == 0);
    assert(fpgagpu_dma_irq_bit(1, 0, 1) == 1);
    assert(fpgagpu_dma_irq_bit(0, 1, 2) == 1);
    assert(fpgagpu_dma_irq_bit(1, 0, 2) == 2);
    assert(fpgagpu_dma_irq_bit(1, 1, 2) == 3);
    assert(fpgagpu_dma_index(0, 1) == 2);
    assert(fpgagpu_dma_index(1, 1) == 3);
    return 0;
}'''
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / 'test.c').write_text(source)
            subprocess.run(['cc', '-Wall', '-Wextra', '-Werror', '-std=c11', '-I', str(include),
                            str(directory / 'test.c'), '-o', str(directory / 'test')], check=True)
            subprocess.run([str(directory / 'test')], check=True)
