import unittest
from datetime import date
import numpy as np
from advanced import execute, forecast, DEFAULT


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.b = {15:(100,120,95,110,1),16:(90,100,89,98,1),17:(110,115,90,99,1)}
        self.row = (date(2026,1,1),date(2026,1,6),25500,65,{'CE':self.b},{},[])

    def test_next_bar_trail_and_gap(self):
        t = execute(self.row,'CE',17,5,3,4)
        self.assertEqual((t['minute'],t['sell']),(16,89.75))

    def test_no_fill_on_zero_volume(self):
        self.b[16] = (90,100,89,98,0)
        t = execute(self.row,'CE',17,5,3,4)
        self.assertEqual((t['minute'],t['sell']),(17,109.75))

    def test_stop_at_touch(self):
        self.b[15] = (100,120,85.25,110,1)
        t = execute(self.row,'CE',17,5,3,4)
        self.assertEqual((t['minute'],t['sell']),(15,85))

    def test_future_labels(self):
        rng = np.random.default_rng(42)
        x = rng.normal(size=(64,5))
        for kind in ('xgb','lgb'):
            y = rng.normal(size=(64,2))
            a = forecast(kind,DEFAULT,x,y,60,64)
            y[60:] += 10000
            np.testing.assert_allclose(a,forecast(kind,DEFAULT,x,y,60,64))
