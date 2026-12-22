from datetime import datetime, timedelta
from unittest import TestCase

from src.notify.nifty_open import FLOORS, mark_position, replay
from unittest.mock import patch


class TestNiftyPaper(TestCase):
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
            return [replay(bars, option, 25000, floor, samples)
                    for floor in (None, *FLOORS.values())]
        original, one, two = run()
        self.assertEqual([original, one, two], run())
        self.assertEqual([r["status"] for r in original], ["SL", "OPEN"])
        self.assertEqual([r["status"] for r in two], ["SL", "OPEN"])
        self.assertEqual(len(one), 1)
        self.assertEqual((one[0]["status"], one[0]["floor"], one[0]["exit"]),
                         ("FLOOR", 1000, "09:18:10"))
        self.assertNotIn("floor", two[-1])

    def test_reversal_and_restart(self):
        t = datetime(2026, 11, 11, 9, 15)
        bars = {t + timedelta(minutes=i): row for i, row in enumerate([
            (25300, 25250, 25280), (25350, 25280, 25340),
            (25320, 25290, 25310), (25300, 25200, 25220)])}
        bars[t.replace(hour=15, minute=29)] = (25240, 25210, 25215)

        def option(strike, side):
            price = 100 if side == "CE" else 80
            return t.date(), 65, {k: (0, 0, price-i) for i, k in enumerate(bars)}

        rows = replay(bars, option, 25000)
        self.assertEqual(rows, replay(bars, option, 25000))
        self.assertEqual([r["symbol"] for r in rows], ["NIFTY 25300 CE", "NIFTY 25200 PE"])
        self.assertEqual(rows[0]["exit"], rows[1]["entry"])
        self.assertEqual(rows[1]["exit"], "15:30")
        self.assertEqual(len(replay(bars, option, 50)), 1)
        bars.pop(max(bars))
        self.assertEqual(replay(bars, option, 25000)[-1]["status"], "OPEN")
