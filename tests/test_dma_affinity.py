import unittest
from dma_affinity_policy import cpulist, mask


class AffinityPolicyTest(unittest.TestCase):
    def test_cpulist(self):
        self.assertEqual(cpulist('0-2,5,9-10\n'),{0,1,2,5,9,10})
        self.assertEqual(cpulist(''),set())

    def test_mask(self):
        for cpu in (0,9,31,32,63,64,127):
            self.assertEqual(int(mask(cpu).replace(',',''),16),1<<cpu)
