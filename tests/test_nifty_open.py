from datetime import datetime, timedelta
from unittest import TestCase

from src.notify.nifty_open import replay


class TestNiftyPaper(TestCase):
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
