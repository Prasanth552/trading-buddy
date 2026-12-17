import unittest
from datetime import datetime, timedelta
from src.notify.cepe_crossover import IST, aggregate, CepeStrategy, CepeCandleBar


class TestReplay(unittest.TestCase):
    def test_complete(self):
        t = datetime(2026,12,17,9,27,tzinfo=IST)
        rows = [[(t+timedelta(minutes=i)).isoformat(),1,3+i,1,2+i] for i in range(3)]
        self.assertFalse(aggregate(rows,t+timedelta(minutes=2)))
        self.assertFalse(aggregate(rows[1:],t+timedelta(minutes=3)))
        self.assertEqual(aggregate(rows[::-1],t+timedelta(minutes=3)),[CepeCandleBar(t,1,5,1,4)])

    def test_once(self):
        s = CepeStrategy()
        s.state = "WAIT_CROSS"
        t = datetime(2026,12,17,9,15,tzinfo=IST)
        def bars(prices):
            return [CepeCandleBar(t+timedelta(minutes=i*3),p,p,p,p) for i,p in enumerate(prices)]
        ce,pe = bars([1]*5+[4,5]),bars([3]*5+[2,1])
        for _ in range(3):
            s.consume(ce,pe)
        self.assertTrue(s.bc1 and s.oc1)
        self.assertFalse(s.bc2 or s.oc2)
        self.assertEqual(len(s.ce_bars),7)
