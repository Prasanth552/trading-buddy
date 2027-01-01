from datetime import datetime, timedelta
from unittest import TestCase

from src.notify.nifty_open import EIGHT_LOTS, FLOORS, mark_position, replay
from unittest.mock import patch
from src.notify.nifty_rules import advance_floor, calc_charges, signal
from src.notify.nifty_open import new_leg, observe


class TestNiftyPaper(TestCase):
    def test_pending_quote_arms_only_unfiltered_variants_on_return(self):
        t = datetime(2026,12,24,9,17,12)
        state = dict(high=25300, low=25200, filtered=True, pending=dict.fromkeys(["nifty_all", *FLOORS], "CE"), nifty035=[])
        state.update({key: [] for key in state["pending"]})
        with patch("src.notify.nifty_open.master", return_value=(t.date(),{(25300,"CE"):("key",65)})), \
             patch("src.notify.nifty_open.quotes", side_effect=[[25301,101],[25300,102]]), \
             patch("src.notify.nifty_open.mc.now_ist", return_value=t), \
             patch("src.notify.nifty_open.save") as save:
            observe(state,t)
            save.assert_not_called()
            observe(state,t)
            save.assert_called_once()
        self.assertEqual(state["nifty035"], [])
        self.assertEqual(state["nifty_all"][0]["buy"],102)
        self.assertIsNot(state["nifty_floor_1k"][0],state["nifty_floor_2k"][0])
        self.assertEqual(state[EIGHT_LOTS][0]["qty"], 520)
        self.assertEqual(state["touch"]["qty"], 65)
        self.assertEqual(state["nifty_floor_2k"][0]["qty"], 130)

    def test_eight_lot_touch_restart_and_net_steps(self):
        t = datetime(2026,12,24,9,15)
        bars = {t:(25300,25200,25240), t+timedelta(minutes=1):(25360,25290,25355)}
        touch = new_leg(25300, "CE", t.date(), 65, "09:17:15", 100, 25300,25300,25200)
        def restored():
            return replay(bars, None, 25000, 4000, touch=touch, channel=EIGHT_LOTS)[0]
        leg = restored()
        self.assertEqual(leg["qty"], 520)
        for price, floor in [(108,0),(109,4000),(115,4000),(116,8000),(124,12000)]:
            self.assertFalse(mark_position(leg,price,"09:18",4000))
            self.assertEqual(leg.get("floor",0),floor)
        self.assertTrue(mark_position(leg,123,"09:19",4000))
        self.assertEqual(leg["status"], "FLOOR")
        self.assertEqual(restored()["qty"],520)
        self.assertNotIn("floor",touch)

    def test_wicks_gaps_and_retests(self):
        self.assertEqual(signal(100, 90, None, (101, 91, 99)), (None, None))
        self.assertEqual(signal(100, 90, None, (101, 91, 101)), ("CE", None))
        self.assertEqual(signal(100, 90, "CE", (99, 95, 96)), ("CE", 100))
        self.assertEqual(signal(100, 90, "PE", (99, 91, 92)), ("PE", 90))
        self.assertEqual(signal(100, 90, "CE", (103, 100.05, 102)), ("CE", None))
        self.assertEqual(signal(100, 90, "PE", (89.95, 85, 88)), ("PE", None))
        self.assertEqual(signal(100, 90, "PE", (91, 89, 90)), ("PE", 90))
        self.assertEqual(signal(100, 90, "CE", (101, 100, 101)), ("CE", 100))

    def test_jan1_gap_matches_live_and_minute_replay(self):
        t = datetime(2027, 1, 1, 9, 15)
        bars = {t:(25216.55,25138.80,25184.40),
                t+timedelta(minutes=1):(25218.15,25166.10,25216.65)}
        pending = {}
        channel = "nifty_floor_2k"
        self.assertEqual(replay(bars, None, 25000, pending=pending, channel=channel), [])
        state = dict(high=25216.55, low=25138.80, pending=pending, nifty_floor_2k=[])
        now = t+timedelta(minutes=2)
        with patch("src.notify.nifty_open.master", return_value=(t.date(),{(25200,"CE"):("key",65)})), \
             patch("src.notify.nifty_open.quotes", return_value=[25216.15,99]), \
             patch("src.notify.nifty_open.mc.now_ist", return_value=now), \
             patch("src.notify.nifty_open.save"):
            observe(state, now)
        bars[now] = (25216.15,25195.50,25208.60)
        def option(strike, side):
            return t.date(),65,{now:(0,0,96)}
        fallback, = replay(bars, option, 25000, channel=channel)
        restored, = replay(bars, option, 25000, channel=channel, touch=state["touch"])
        self.assertEqual(fallback["symbol"], restored["symbol"])
        self.assertEqual((fallback["entry"],fallback["buy"]), ("09:18",96))
        self.assertEqual((restored["entry"],restored["buy"]), ("09:17:00",99))

    def test_charges_and_half_steps(self):
        self.assertEqual(advance_floor(2499.99, 1500, 0), 1500)
        self.assertEqual(advance_floor(2500, 1500, 1500), 2500)
        self.assertEqual(advance_floor(3999, 2500, 0), 3500)
        expected = 40 + 150 + 71.06 + .20 + 3 + (40 + 71.06)*.18
        self.assertEqual(calc_charges(1000, 1000, 100)["total"], round(expected, 2))

    def test_observed_entry_uses_touch_quote_and_excludes_earlier_prices(self):
        t = datetime(2026, 12, 24, 9, 15)
        bars = {t+timedelta(minutes=i): b for i,b in enumerate([
            (25300,25200,25240),(25360,25290,25355),(25350,25250,25255)])}
        touch = new_leg(25300, "CE", t.date(), 65, "09:17:15", 100, 25300,25300,25200)
        samples = {(touch["symbol"], "09:17"): [
            ("09:17:10",180), ("09:17:20",120), ("09:17:25",115)]}
        rows = replay(bars, lambda k,s:(t.date(),65,{b:(0,0,95) for b in bars}),
                      25000,1000,samples,touch)
        self.assertEqual((rows[0]["floor"], rows[0]["exit"], rows[0]["buy"]), (1000,"09:17:25",100))
        self.assertEqual(touch["status"], "OPEN")

    @patch("src.notify.nifty_open.calc_charges", return_value={"total": 50})
    def test_net_steps_and_gap(self, charges):
        position = dict(buy=100, qty=100)
        for price, expected in [(110, 0), (110.5, 1000), (115, 1000), (131, 3000)]:
            self.assertFalse(mark_position(position, price, "10:00", 1000))
            self.assertEqual(position.get("floor", 0), expected)
        self.assertTrue(mark_position(position, 130, "10:01", 1000))
        self.assertEqual(position["net"], 2950)

    def test_independent_replay_after_restart(self):
        t = datetime(2026, 12, 22, 9, 15)
        bars = {t + timedelta(minutes=i): row for i, row in enumerate([
            (25300, 25200, 25280), (25350, 25280, 25340),
            (25320, 25290, 25310), (25300, 25100, 25120)])}
        def option(strike, side):
            return t.date(), 65, {k: (0, 0, 100) for k in bars}
        samples = {("NIFTY 25300 CE", "09:18"): [("09:18:05", 120), ("09:18:10", 115)]}
        def run():
            return [replay(bars, option, 25000, floor, samples, channel=key)
                    for key,floor in [(None,None), *FLOORS.items()]]
        original, one, two, eight = run()
        self.assertEqual([original, one, two, eight], run())
        self.assertEqual((eight[0]["qty"],eight[0]["floor"],eight[0]["status"]),(520,8000,"FLOOR"))
        self.assertEqual([r["status"] for r in original], ["SL"])
        self.assertEqual((two[0]["qty"],two[0]["floor"],two[0]["status"]), (130,2000,"FLOOR"))
        bars[t+timedelta(minutes=4)] = (25190,25100,25180)
        self.assertEqual(len(run()[0]),1)
        bars[t+timedelta(minutes=5)] = (25255,25180,25230)
        original, one, two, eight = run()
        reversed_rows = replay(bars,option,25000,4000,channel=EIGHT_LOTS)
        self.assertEqual([r["qty"] for r in reversed_rows],[520,520])
        self.assertEqual([r["status"] for r in original], ["SL", "OPEN"])
        self.assertEqual(len(two), 1)
        two = replay(bars, option, 25000, 2000, channel="nifty_floor_2k")
        self.assertEqual([r["qty"] for r in two], [130,130])
        self.assertEqual([r["status"] for r in two], ["SL", "OPEN"])
        self.assertEqual(len(one), 1)
        self.assertEqual((one[0]["status"], one[0]["floor"], one[0]["exit"]),
                         ("FLOOR", 1000, "09:18:10"))
        self.assertNotIn("floor", two[-1])

    def test_observed_opposite_retest_survives_restart(self):
        t = datetime(2026, 12, 29, 9, 15)
        bars = {t + timedelta(minutes=i): row for i, row in enumerate([
            (25401.30,25332.85,25350), (25350,25320,25330),
            (25336,25320,25331), (25420,25320,25417.15), (25425,25408,25412)])}
        def option(strike, side):
            return t.date(), 65, {k: (0,0,100) for k in bars}
        pending = {}
        rows = replay(bars, option, 25000, pending=pending, channel="nifty_all")
        self.assertEqual(pending, {"nifty_all":"CE"})
        self.assertEqual([r["status"] for r in rows], ["SL"])
        state = dict(high=25401.30, low=25332.85, pending=pending, retests={}, nifty_all=rows,
                     nifty_floor_1k=[{"status":"FLOOR"}])
        now = t + timedelta(minutes=5, seconds=12)
        with patch("src.notify.nifty_open.master", return_value=(t.date(),{(25400,"CE"):("key",65)})), \
             patch("src.notify.nifty_open.quotes", return_value=[25400.05,97]), \
             patch("src.notify.nifty_open.mc.now_ist", return_value=now), \
             patch("src.notify.nifty_open.save"):
            observe(state, now)
        self.assertEqual(len(state["nifty_floor_1k"]), 1)
        self.assertEqual([r["status"] for r in rows], ["SL","OPEN"])
        self.assertEqual(state["retests"]["nifty_all/09:19"]["entry"], "09:20:12")
        for _ in range(2):
            restored = replay(bars, option, 25000, channel="nifty_all", retests=state["retests"])
            self.assertEqual([r["buy"] for r in restored], [100,97])
            bars[now.replace(second=0)] = (25407,25400.05,25400.60)

    def test_floor_requires_new_cross_and_later_retest(self):
        t = datetime(2026, 12, 28, 9, 15)
        bars = {t + timedelta(minutes=i): row for i,row in enumerate([
            (25300,25200,25250), (25320,25250,25310), (25315,25290,25305),
            (25325,25301,25320), (25340,25305,25330), (25340,25250,25280)])}
        samples = {("NIFTY 25300 CE","09:18"): [("09:18:05",120),("09:18:15",114)]}
        def option(strike, side):
            return t.date(),65,{k:(0,0,100) for k in bars}
        def run():
            return replay(bars,option,25000,1000,samples,channel="nifty_floor_1k")
        self.assertEqual([r["status"] for r in run()], ["FLOOR"])
        for breakout, retest, side in [
                ((25315,25270,25310),(25315,25300,25305),"CE"),
                ((25280,25175,25190),(25210,25180,25198),"PE")]:
            bars[t+timedelta(minutes=6)] = breakout
            bars[t+timedelta(minutes=7)] = retest
            first, second = run()
            self.assertEqual(first["floor"],1000)
            self.assertEqual(second["entry"],"09:23")
            self.assertTrue(second["symbol"].endswith(side))
            self.assertNotIn("floor",second)
            self.assertEqual(run(),[first,second])

    def test_independent_quotes_during_reentry(self):
        t = datetime(2026,12,28,10,20,10)
        ce = new_leg(25300,"CE",t.date(),130,"09:40",100,25300,25300,25200)
        pe = new_leg(25200,"PE",t.date(),520,"09:55",80,25200,25300,25200)
        ch = "nifty_floor_1k"
        state = dict(high=25300,low=25200,pending={ch:"CE"},retests={},
                     nifty_floor_1k=[dict(status="FLOOR",exit="10:02:05",floor=1000)],
                     nifty_floor_2k=[ce])
        state[EIGHT_LOTS] = [pe]
        contracts = {(25300,"CE"):("call",65),(25200,"PE"):("put",65)}
        with patch("src.notify.nifty_open.master", return_value=(t.date(),contracts)), \
             patch("src.notify.nifty_open.quotes",return_value=[25299,120,72]), \
             patch("src.notify.nifty_open.mc.now_ist",return_value=t), \
             patch("src.notify.nifty_open.save") as save:
            observe(state,t)
        self.assertEqual((ce["mark"],pe["mark"]),(120,72))
        self.assertEqual(len(save.call_args.args[2]),2)
        self.assertEqual(state["retests"][ch+"/10:02:05"]["buy"],120)
        self.assertNotIn("floor",state[ch][-1])
        self.assertEqual(state["pending"],{})

    def test_reversal_and_restart(self):
        t = datetime(2026, 11, 11, 9, 15)
        bars = {t + timedelta(minutes=i): row for i, row in enumerate([
            (25300, 25250, 25280), (25350, 25280, 25340),
            (25320, 25290, 25310), (25300, 25200, 25220)])}
        bars[t+timedelta(minutes=4)] = (25245,25200,25230)
        bars[t+timedelta(minutes=5)] = (25255,25200,25230)
        bars[t.replace(hour=15, minute=29)] = (25240, 25210, 25215)

        def option(strike, side):
            price = 100 if side == "CE" else 80
            return t.date(), 65, {k: (0, 0, price-i) for i, k in enumerate(bars)}

        rows = replay(bars, option, 25000)
        self.assertEqual(rows, replay(bars, option, 25000))
        self.assertEqual([r["symbol"] for r in rows], ["NIFTY 25300 CE", "NIFTY 25250 PE"])
        self.assertEqual((rows[0]["exit"], rows[1]["entry"]), ("09:19","09:21"))
        self.assertEqual(rows[1]["exit"], "15:30")
        self.assertEqual(len(replay(bars, option, 50)), 1)
        bars.pop(max(bars))
        self.assertEqual(replay(bars, option, 25000)[-1]["status"], "OPEN")
