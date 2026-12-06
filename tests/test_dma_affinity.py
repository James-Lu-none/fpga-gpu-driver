import unittest
from dma_affinity_policy import cpulist, mask, qos_target
from run_dma_affinity import validate_affinity_request


class AffinityPolicyTest(unittest.TestCase):
    def test_cpulist(self):
        self.assertEqual(cpulist('0-2,5,9-10\n'),{0,1,2,5,9,10})
        self.assertEqual(cpulist(''),set())

    def test_mask(self):
        for cpu in (0,9,31,32,63,64,127):
            self.assertEqual(int(mask(cpu).replace(',',''),16),1<<cpu)

    def test_missing_irq_only(self):
        names=('prepare_begin','prepared','enqueue','dequeue','lock_begin',
               'acquired','start','irq','resume','unlock_begin','publish',
               'release_begin','release_end')
        req={name:(i+1,11 if name in ('prepare_begin','prepared','enqueue','release_begin','release_end') else 22)
             for i,name in enumerate(names)}
        self.assertTrue(validate_affinity_request(1,req,{1:(8,9)},20,9))
        missing={k:v for k,v in req.items() if k!='irq'}
        self.assertFalse(validate_affinity_request(1,missing,{},20,9))
        with self.assertRaises(ValueError):
            validate_affinity_request(1,missing,{1:(8,9)},20,9)
        with self.assertRaises(ValueError):
            validate_affinity_request(1,{k:v for k,v in missing.items() if k!='publish'}, {},20,9)
        with self.assertRaises(ValueError):
            validate_affinity_request(1,req,{1:(8,0)},20,9)

    def test_qos_targets(self):
        plan={'qos_targets_us':{'same':None,'same_qos_25':25,'same_qos_0':0}}
        self.assertIsNone(qos_target(plan,'same'))
        self.assertEqual(qos_target(plan,'same_qos_25'),25)
        self.assertEqual(qos_target(plan,'same_qos_0'),0)
        self.assertEqual(qos_target({},'remote_qos'),0)
