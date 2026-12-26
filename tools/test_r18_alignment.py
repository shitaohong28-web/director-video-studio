"""The user's first audition should observe the same speech margin as rendered cuts."""
from fractions import Fraction as F
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parent))
import plan_drafter as pd


class AutomaticWordMargin(unittest.TestCase):
    def align(self, *, start=False, text='end', later='1.06', words=True, protect=False):
        # The spoken row ends between frames 25 and 26. The next word is
        # 20 ms after the outer frame, 60 ms after the inner frame.
        first = dict(id='K1', in_sec=0, out_sec='1.02')
        rows = [dict(start=F(0),end=F('1.02'),text=text),
                dict(start=F('1.02'),end=F(2),text='after')]
        items = [dict(start='.3',end='.82',word='end'),dict(start=later,end='1.6',word='after')]
        if start:
            first.update(in_sec='1.02',out_sec=2)
            items[0]['end']='.98'
            items[1]['start']='1.18'
        if protect:
            first['protect']=[[.8,1.02]]
        opt = dict(option_id='OPT_A_CHRONO_ARC',keeps=[first])
        rec = pd._align_automatic_option(opt,rows,items if words else [],dict(probe=dict(duration=2)),F(1,25))
        return opt, rec['adjustments'][0]

    def test_clearance_exit_has_no_change_to_spoken_text(self):
        opt, row = self.align()
        self.assertEqual(row['frame'],25)
        self.assertEqual(row['outward_frame'],26)
        self.assertEqual(row['status'],'HUMAN_LISTENING_REQUIRED')
        self.assertEqual(opt['keeps'][0]['out_sec'],opt['deletes'][0]['in_sec'])

    def test_clearance_entry_is_symmetric(self):
        opt, row = self.align(start=True)
        self.assertEqual(row['frame'],26)
        self.assertEqual(row['outward_frame'],25)
        self.assertEqual(opt['keeps'][0]['in_sec'],opt['deletes'][0]['out_sec'])

    def test_no_shortening_when_word_coverage_is_missing(self):
        for changes in (dict(text='end another'),dict(words=False),dict(protect=True)):
            with self.subTest(changes=changes):
                _,row=self.align(**changes)
                self.assertEqual(row['frame'],26)
                self.assertNotIn('outward_frame',row)

    def test_keeps_outer_edge_with_exact_40ms(self):
        _,row = self.align(later='1.08')
        self.assertEqual(row['frame'],26)
        self.assertNotIn('outward_frame',row)
