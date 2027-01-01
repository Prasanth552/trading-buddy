from datetime import date, datetime
from unittest import TestCase

from scripts.nifty_floor_study import m, net, run


class PaperContinuationTest(TestCase):
    def setUp(self):
        self.day = date(2026, 12, 30)
        self.expiry = date(2027, 1, 5)
        self.base = int(datetime(2026, 12, 30, 9, 15, tzinfo=m.IST).timestamp())
        self.bars = [(95,100,90,95)] + [(101,102,101,101)] * 374
        self.history = [dict(status="FLOOR", exit="09:18:43", net=3916.34,
                             qty=65, expiry=str(self.expiry))]

    def replay(self):
        return run(self.day, self.bars, self.fast, self.expiry, 2000, "close",
                   options=lambda *_: self.prices, recorded=self.history)

    def test_requires_fresh_cross_and_keeps_historical_quantity(self):
        self.bars[5:8] = [(101,102,95,95), (95,102,95,101), (101,101,100,101)]
        t = self.base + 7*60
        self.fast = {t:self.bars[7]}
        self.prices = {t:(100,100,100,100), t+5:(140,140,140,140), t+10:(130,130,130,130)}
        row, = self.replay()
        self.assertEqual((row["entry"],row["exit"],row["floor"]), (t+5,t+15,2000))
        self.assertEqual(row["net"],net(100,130,65))

    def test_does_not_replay_completed_or_loss_limited_sessions(self):
        self.fast = self.prices = {}
        self.history.insert(0,dict(net=-30000,status="SL"))
        self.assertEqual(self.replay(),[])
        for status in ("EOD","SL"):
            self.history = [dict(status=status)]
            self.assertEqual(self.replay(),[])
        self.history = []
        self.assertEqual(self.replay(),[])
