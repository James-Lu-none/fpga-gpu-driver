#!/usr/bin/env python3
"""Board validation of independent physical engines, packed IRQs and channel limits."""
import json
import subprocess
from dma_profile import SYSFS, parse_channels


def main():
    before = parse_channels((SYSFS / 'dma_channels').read_text())
    subprocess.run(['./benchmark_dma_process', '--processes', '4', '--bytes', '4096',
                    '--total-bytes', '8388608', '--mode', 'duplex', '--async', '--depth', '8'],
                   check=True, timeout=90)
    after = parse_channels((SYSFS / 'dma_channels').read_text())
    for name, end in after['channels'].items():
        start = before['channels'][name]
        direction = 'c2h' if end['direction'] else 'h2c'
        used = end['index'] // 2 < after[direction + '_usable']
        done, irqs = end['done'] - start['done'], end['irqs'] - start['irqs']
        if (used and (done <= 0 or irqs < done)) or (not used and (done or irqs)):
            raise ValueError(f'Unexpected DMA/IRQ activity: {name}, done={done}, irqs={irqs}')
        for key in ('timeouts', 'errors', 'drains'):
            if end[key] != start[key]:
                raise ValueError(f'Channel error: {name}/{key}')
    print(json.dumps(after, indent=2))
    print('PASS: every usable physical channel completed DMA with IRQ and released its request')


if __name__ == '__main__':
    main()
