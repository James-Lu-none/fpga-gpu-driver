import unittest
from collections import Counter
from run_dma_evaluation import build_plan, VARIANTS, WORK, REPEATS, TRACE_VARIANTS, aggregate


class EvaluationTest(unittest.TestCase):
    def test_plan(self):
        plan=list(build_plan())
        self.assertEqual(len(plan),136)
        self.assertEqual(plan,list(build_plan()))
        self.assertEqual(Counter(m for m,_,_,_ in plan),dict(bare=72,hardware=48,trace=16))
        keys=set()
        for mode,rnd,v,c in plan:
            key=(mode,rnd,v,c['bytes'])
            self.assertNotIn(key,keys)
            keys.add(key)
            self.assertEqual((c['interface'],c['depth']),VARIANTS[v])
            self.assertEqual(c['total_bytes'],WORK[c['bytes']])
            self.assertEqual(c['operations_per_process']*16*c['bytes'],c['total_bytes'])
            self.assertEqual(c['profiled'],mode=='hardware')
            self.assertEqual(c['sched_trace'],mode=='trace')
            if mode=='trace':
                self.assertIn(v,TRACE_VARIANTS)
                self.assertNotEqual(c['bytes'],256)

    def test_aggregate(self):
        rows=[]
        for mode,rnd,v,c in build_plan():
            rows.append(dict(mode=mode,round=rnd,variant=v,bytes=c['bytes'],processes=16,
                             depth=c['depth'],total_bytes=c['total_bytes'],
                             operations=c['total_bytes']//c['bytes'],
                             operations_per_process=c['operations_per_process'],
                             wall_ms=rnd*10,optional=None))
        summary=aggregate(rows)
        self.assertEqual(len(summary),56)
        for row in summary:
            self.assertEqual(row['n'],REPEATS[row['mode']])
            self.assertEqual(row['wall_ms'],20 if row['mode']=='bare' else 15)
            self.assertEqual(row['wall_ms_min'],10)
            self.assertIsNone(row['optional'])
        with self.assertRaises(ValueError):
            aggregate(rows[:-1])
