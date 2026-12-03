"""Hardware register layout cases for one- and two-channel XDMA configurations."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from dma_profile import parse_channels, parse_profile
from test_dma_matrix import profile_text


class TopologyTests(unittest.TestCase):
    def test_aggregate_utilization_uses_channel_capacity(self):
        profile = parse_profile(profile_text().replace('engine=h2c ', 'engine=h2c channels=2 '), True)
        self.assertAlmostEqual(profile['engines']['h2c']['run_idle_ratio'], 0.95)

    def test_physical_snapshot_rejects_old_irq_packing(self):
        lines = ['h2c_channels=2 c2h_channels=2 h2c_usable=2 c2h_usable=2 clock_hz=125000000 window_ns=100']
        for index, name, direction, irq in ((0,'h2c0',0,0),(1,'c2h0',1,2),(2,'h2c1',0,1),(3,'c2h1',1,3)):
            lines.append(f'channel={name} direction={direction} index={index} irq_bit={irq} irqs=0 done=0 '
                         'timeouts=0 errors=0 drains=0 active=0 faulted=0 cycles=0 beats=0 n=0 invalid=0')
        text = '\n'.join(lines)
        self.assertEqual(len(parse_channels(text)['channels']), 4)
        limited = text.replace('h2c_usable=2 c2h_usable=2', 'h2c_usable=1 c2h_usable=1')
        self.assertEqual(parse_channels(limited)['channels']['c2h0']['irq_bit'], 2)
        for invalid in (text.replace('index=1 irq_bit=2', 'index=1 irq_bit=1'),
                        text.replace('active=0', 'active=1'), '\n'.join(lines[:-1])):
            with self.assertRaises(ValueError):
                parse_channels(invalid)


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
