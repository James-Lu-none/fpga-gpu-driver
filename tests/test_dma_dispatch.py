import tempfile
from pathlib import Path
import unittest
from dma_dispatch_report import Scheduler, gap, read_events, V2_STAGES, V3_STAGES


def req(**kw):
    return {k:(v,11) if isinstance(v,int) else v for k,v in kw.items()}


class DispatchTest(unittest.TestCase):
    def test_v2_additive(self):
        a=req(start=10,irq=100,resume=130,unlock_begin=150,release_begin=151,release_end=170)
        b=req(lock_begin=(50,22),acquired=(185,22),start=(200,22),irq=(300,22))
        sched=Scheduler({11:[(20,False,2),(120,True,0)],22:[(60,False,2),(180,True,0)]},
                        {11:[110],22:[160]})
        row,detail=gap(a,b,'v2',sched)
        self.assertTrue(row['detailed'])
        self.assertEqual(list(detail['segments_ns']),list(V2_STAGES))
        self.assertEqual(sum(detail['segments_ns'].values()),100)
        self.assertEqual(row['next_runqueue_ns'],20)

    def test_mutex_resume_split(self):
        a=req(start=10,irq=100,resume=130,unlock_begin=150,release_begin=151,release_end=170)
        b=req(lock_begin=(50,22),acquired=(185,22),start=(200,22),irq=(300,22))
        switches={11:[(20,False,2),(120,True,0)],22:[(60,False,2),(180,True,0)]}
        wakes={11:[110],22:[160]}
        sched=Scheduler(switches,wakes,{(22,123):[(55,182)]})
        row,detail=gap(a,b,'v2',sched,next_id=123)
        self.assertTrue(row['mutex_split_resolved'])
        self.assertEqual(row['next_scheduler_resume_ns'],2)
        self.assertEqual(row['next_mutex_retry_to_acquired_ns'],3)
        self.assertEqual(row['next_scheduler_resume_ns']+row['next_mutex_retry_to_acquired_ns'],
                         row['next_lock_acquire_ns'])
        # Missing, wrong-ID, or ambiguous call never fabricates a duration.
        for entries in ({},{(22,999):[(55,182)]},{(22,123):[(55,182),(56,183)]}):
            row,_=gap(a,b,'v2',Scheduler(switches,wakes,entries),next_id=123)
            self.assertTrue(row['detailed'])
            self.assertFalse(row['mutex_split_resolved'])
            self.assertNotIn('next_scheduler_resume_ns',row)
        # Another switch-out before lock acquired is not a clean split.
        row,_=gap(a,b,'v2',Scheduler({**switches,22:switches[22]+[(183,False,0),(184,True,0)]},
                                    wakes,{(22,123):[(55,182)]}),next_id=123)
        self.assertFalse(row['mutex_split_resolved'])

    def test_mutex_schedule_event_count(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'trace'
            p.write_text('M 10 5 0 123 22\nS 12 22 11 2\nW 13 22\nL 20 22 123 11\n@marks: 1\n@switches: 1\n@wakes: 1\n@lock_schedule_returns: 1\n')
            self.assertEqual(read_events(p)[4],{(22,123):[(11,20)]})
            p.write_text(p.read_text().replace('@lock_schedule_returns: 1','@lock_schedule_returns: 2'))
            with self.assertRaises(ValueError):
                read_events(p)

    def test_v3_additive(self):
        a=req(start=10,irq=100,resume=130,unlock_begin=150,
              publish=155,release_begin=(190,22),release_end=(230,22))
        b=req(enqueue=(50,22),dequeue=180,lock_begin=182,acquired=185,start=200,irq=300)
        sched=Scheduler({11:[(20,False,2),(120,True,0)]},{11:[110]})
        row,detail=gap(a,b,'v3d1',sched)
        self.assertTrue(row['detailed'])
        self.assertEqual(list(detail['segments_ns']),list(V3_STAGES))
        self.assertEqual(row['release_ns'],40)
        self.assertEqual(row['release_overlap_next_dma_ns'],30)
        self.assertNotIn('release',detail['segments_ns'])
        self.assertEqual(sum(detail['segments_ns'].values()),100)

    def test_no_fabricated_wakeup(self):
        a=req(start=10,irq=100,resume=130,unlock_begin=150,release_begin=151,release_end=170)
        b=req(lock_begin=(50,22),acquired=(185,22),start=(200,22),irq=(300,22))
        sched=Scheduler({11:[(20,False,2),(120,True,0)]},{11:[90]})
        row,detail=gap(a,b,'v2',sched)
        self.assertTrue(row['eligible'])
        self.assertFalse(row['detailed'])
        self.assertIsNone(detail)

    def test_loss_detection(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'trace'
            p.write_text('M 10 1 0 1 11\nS 12 11 22 2\nW 13 11\n@marks: 1\n@switches: 1\n@wakes: 1\n')
            self.assertEqual(read_events(p)[3],dict(M=1,S=1,W=1))
            p.write_text(p.read_text().replace('@marks: 1','@marks: 2'))
            with self.assertRaises(ValueError):
                read_events(p)
