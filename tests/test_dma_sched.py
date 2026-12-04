import gzip
from pathlib import Path
import tempfile
import unittest

from dma_sched_profile import attribute
from run_dma_sched import build_plan


class AttributionTests(unittest.TestCase):
    def test_plan(self):
        plan=list(build_plan())
        self.assertEqual(len(plan),72)
        self.assertEqual(sum(c['sched_trace'] for _,_,c in plan),36)
        self.assertTrue(all(not c['profiled'] and c['processes']==16 for _,_,c in plan))
        self.assertEqual(len({(r,v,c['bytes'],c['sched_trace']) for r,v,c in plan}),72)

    def test_worker_migration_and_nested_irq(self):
        events=[
            ('idle',0,0,1000,'sched_switch','prev_pid=0 prev_state=R ==> next_pid=10'),
            ('idle',0,1,1100,'sched_switch','prev_pid=0 prev_state=R ==> next_pid=20'),
            ('worker',20,1,2900,'workqueue_execute_start','work struct abc: function channel_work [fpgagpu_driver]'),
            ('caller',10,0,3000,'irq_handler_entry','irq=42 name=fpgagpu'),
            ('caller',10,0,3200,'irq_handler_entry','irq=7 name=other'),
            ('caller',10,0,3400,'irq_handler_exit','irq=7 ret=handled'),
            ('caller',10,0,4000,'irq_handler_exit','irq=42 ret=handled'),
            ('caller',10,0,4200,'softirq_entry','vec=3 [action=NET_RX]'),
            ('caller',10,0,4500,'softirq_exit','vec=3 [action=NET_RX]'),
            ('caller',10,0,5000,'sched_switch','prev_pid=10 prev_state=S ==> next_pid=0'),
            ('worker',20,1,6000,'sched_switch','prev_pid=20 prev_state=S ==> next_pid=0'),
            ('idle',0,0,7000,'sched_switch','prev_pid=0 prev_state=R ==> next_pid=20'),
            ('worker',20,0,8000,'workqueue_execute_end','work struct abc: function channel_work [fpgagpu_driver]'),
            ('worker',20,0,8000,'sched_switch','prev_pid=20 prev_state=S ==> next_pid=10'),
            ('caller',10,0,10000,'sched_switch','prev_pid=10 prev_state=S ==> next_pid=0'),
            ('idle',0,0,12000,'sched_switch','prev_pid=0 prev_state=R ==> next_pid=1'),
        ]
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'trace.gz'
            with gzip.open(path,'wt') as f:
                for comm,pid,cpu,us,event,body in events:
                    f.write(f'{comm}-{pid} [{cpu:03d}] d..2 {us/1e6:.6f}: {event}: {body}\n')
            result=attribute(path,[dict(pid=10,start_ns=2000000,end_ns=9000000)],
                             1000000,11000000,42)
        self.assertEqual(result['caller_scheduled_ns'],4000000)
        self.assertEqual(result['caller_exclusive_ns'],2700000)
        self.assertEqual(result['worker_exclusive_ns'],4100000)
        self.assertEqual(result['device_irq_handler_ns'],800000)
        self.assertEqual(result['total_attributed_ns'],7600000)
        self.assertEqual(result['caller_switch_out'],1)
        self.assertEqual(result['worker_switch_out'],1)
        self.assertEqual(result['worker_callbacks'],1)


if __name__=='__main__':
    unittest.main()
