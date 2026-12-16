from datetime import date, datetime
import unittest

from scripts.backtest_ch1_day import replay
import config


class DayReplayTests(unittest.TestCase):
    day = date(2026, 12, 16)
    message = dict(id=5, reply=None, ts="2026-12-16T09:27:33+05:30",
                   text="BUY MAHABANK 100 PE ABOVE 5.25 SL 4.75 TARGET 5.9 7")
    row = dict(name="BANK OF MAHARASHTRA", asset_symbol="MAHABANK", segment="NSE_FO",
               strike_price=100.0, instrument_type="PE", expiry="2026-12-29",
               instrument_key="FO|test", lot_size=6500)

    @staticmethod
    def bar(second, price, volume=6500):
        stamp = datetime.fromisoformat(f"2026-12-16T09:27:{second}+05:30")
        return [int(stamp.timestamp()), price, price, price, price, volume]

    def run_replay(self, bars, messages=None):
        return replay(self.day, messages or [self.message], [(self.row, bars)], 5, "close")

    def test_partial_and_zero_volume_excluded(self):
        path = config.DB_PATH
        bars = [self.bar(30, 5.25), self.bar(35, 5.26, 0), self.bar(40, 5.27),
                self.bar(45, 5.6), self.bar(50, 5.5)]
        result = self.run_replay(bars)["results"][0]
        self.assertEqual(result["ts"][11:19], "09:27:44")
        self.assertEqual(result["reason"], "floor_1500")
        self.assertEqual(config.DB_PATH, path)

    def test_cancel_before_observation(self):
        cancel = dict(id=6, reply=5, ts="2026-12-16T09:27:37+05:30", text="MOVED FAST IGNORE")
        result = self.run_replay([self.bar(35, 5.25)], [self.message, cancel])
        self.assertEqual(result["results"][0]["state"], "cancelled")

    def test_no_invented_exit(self):
        with self.assertRaisesRegex(RuntimeError, "Open position"):
            self.run_replay([self.bar(35, 5.25)])
