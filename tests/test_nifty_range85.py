from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from src.notify import nifty_open as n


class TestRange85(TestCase):
    def setUp(self):
        self.t = datetime(2027,1,4,9,15)
        self.bars = {self.t:(25300,25200,25250)}
        self.samples = {}

    def add(self,*bars):
        for bar in bars:
            self.bars[self.t+timedelta(minutes=len(self.bars))] = bar

    def replay(self, channel=n.RANGE85, limit=25000):
        def option(strike,side):
            return self.t.date(),65,{k:(102,98,100) for k in self.bars}
        pending = {}
        rows = n.replay(self.bars,option,limit,2000,self.samples,channel=channel,pending=pending)
        return rows,pending

    def test_wait_for_full_close_then_retest(self):
        self.add((25325,25250,25315),(25315,25270,25305),(25305,25210,25270))
        self.samples = {(n.INDEX,"09:18"):[("09:18:02",25212),("09:18:04",25230),("09:18:09",25215)],
                        ("NIFTY 25300 CE","09:18"):[("09:18:02",79),("09:18:04",85),("09:18:09",80)]}
        rows,pending = self.replay()
        self.assertEqual((len(rows),pending),(1,{}))
        self.assertEqual((rows[0]["stop"],rows[0]["qty"],rows[0]["exit"],rows[0]["mark"]),
                         (25215,130,"09:18:10",80))
        other,_ = self.replay("nifty_floor_2k")
        self.assertEqual((other[0]["stop"],other[0]["status"]),(25200,"OPEN"))
        self.add((25325,25265,25310),(25315,25200,25200))
        self.assertEqual(self.replay(),(rows,{}))
        self.add((25250,25180,25190))
        self.assertEqual(self.replay()[1],{n.RANGE85:"PE"})
        self.add((25210,25185,25195))
        trades,_ = self.replay()
        self.assertEqual((trades[1]["symbol"],trades[1]["entry"],trades[1]["stop"]),
                         ("NIFTY 25200 PE","09:23",25285))
        self.assertEqual(self.replay(limit=1000),(rows,{}))
        self.assertEqual(trades,self.replay()[0])

    def test_pe_minute_close_and_missing_quotes(self):
        self.add((25250,25190,25195),(25210,25180,25190),(25299,25190,25285))
        rows,pending=self.replay()
        self.assertEqual((rows[0]["status"],rows[0]["exit"],pending),("RANGE_SL","09:19",{}))
        self.assertEqual(self.replay("nifty_floor_2k")[0][0]["status"],"OPEN")

    def test_live_pairs_replay_and_floor(self):
        self.assertEqual(n.MAX_DAILY_LOSS_PER_STRATEGY[n.RANGE85],25000)
        self.assertEqual(n.PAPER_FLOORS[n.RANGE85],2000)
        self.add((25320,25280,25310),(25315,25290,25310))
        rows,_=self.replay()
        state={n.RANGE85:rows,"pending":{}}
        with patch.object(n,"master",return_value=(self.t.date(),{(25300,"CE"):("key",65)})), \
             patch.object(n,"quotes",side_effect=[[25210,82],[25250,101]]) as quotes, \
             patch.object(n.mc,"now_ist") as now, patch.object(n,"save") as save:
            for second in [4,6]:
                now.return_value=self.t.replace(minute=18,second=second)
                n.observe(state,now.return_value)
                quotes.assert_called_with([n.INDEX,"key"])
                for symbol,stamp,price in save.call_args.args[2]:
                    self.samples.setdefault((symbol,stamp[:5]),[]).append((stamp,price))
                self.assertEqual(rows[0]["status"],"OPEN" if second==4 else "RANGE_SL")
        self.add((25300,25210,25250))
        self.assertEqual(rows,self.replay()[0])
        self.assertEqual(rows[0]["exit"],"09:18:05")
        self.samples={("NIFTY 25300 CE","09:18"):[("09:18:10",117),("09:18:12",116.5),
                                                   ("09:18:14",124),("09:18:16",122)]}
        trade=self.replay()[0][0]
        self.assertEqual((trade["floor"],trade["exit"],trade["status"]),(3000,"09:18:16","FLOOR"))
