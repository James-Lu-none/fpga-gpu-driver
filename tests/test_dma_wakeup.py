import unittest
from dma_wakeup_report import split, summarize


class WakeupTest(unittest.TestCase):
    def test_split(self):
        r=split({1:(100,0)}, {7:[(110,0,3)]}, {(7,150):(3,3)}, {(7,160):(3,)},
            dict(prev_id='1',prev_tid='7',irq_to_wake_ns='50',executor_runqueue_ns='10',
                 variant='v2',phase='r1'))
        self.assertTrue(r['resolved'])
        self.assertTrue(r['different_activation_cpu'])
        self.assertEqual(r['irq_to_waking_ns'],10)
        self.assertEqual(r['waking_to_wakeup_ns'],40)
        self.assertEqual(summarize([r],'v2','all')['irq_to_wakeup_mean_us'],.05)

    def test_no_guess(self):
        r=split({1:(100,0)}, {7:[(110,0,3),(120,0,3)]}, {(7,150):(3,3)}, {(7,160):(3,)},
            dict(prev_id='1',prev_tid='7',irq_to_wake_ns='50',executor_runqueue_ns='10',
                 variant='v2',phase='r1'))
        self.assertFalse(r['resolved'])
        self.assertEqual(r['waking_to_wakeup_ns'],'')
