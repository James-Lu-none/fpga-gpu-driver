import unittest
from dma_overview_report import validate,rapl_delta


class OverviewTest(unittest.TestCase):
    def test_v1_order(self):
        names=('lock_begin','acquired','prepare_begin','prepared','start','irq',
               'resume','release_begin','release_end','unlock_begin')
        req={k:(i+1,10,2 if k!='irq' else 9) for i,k in enumerate(names)}
        validate(req,'v1',0,20,9,{2})
        with self.assertRaises(ValueError):
            validate(req,'v2',0,20,9,{2})
        with self.assertRaises(ValueError):
            validate({k:v for k,v in req.items() if k!='irq'},'v1',0,20,9,{2})

    def test_rapl_wrap(self):
        a={'p':dict(name='package-0',energy_uj=9000000,range_uj=10000000,timestamp_ns=0)}
        b={'p':dict(name='package-0',energy_uj=1000000,range_uj=10000000,timestamp_ns=1000000000)}
        self.assertEqual(rapl_delta(a,b),(2.,2.))
