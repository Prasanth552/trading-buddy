import unittest
from datetime import date
from unittest.mock import patch

from strategy_lab.replay import run_backtest
from strategy_lab.spec import StrategySpec


def _bars():
    rows = {i: (100.0, 100.5, 99.5, 100.0, 100) for i in range(375)}
    rows[140] = (95.0, 96.0, 90.0, 95.0, 100)
    # 11:40–11:45 reference range, then breakout and a later retest.
    for i in range(145, 150):
        rows[i] = (100.0, 101.0, 99.0, 100.0, 100)
    rows[150] = (100.0, 102.0, 100.0, 102.0, 100)
    rows[151] = (102.0, 103.0, 100.0, 101.0, 100)
    rows[152] = (101.0, 102.0, 100.5, 101.5, 100)
    return rows


class ReplayTests(unittest.TestCase):
    def test_breakout_requires_later_retest_and_exits_eod(self):
        bars = _bars()
        option = {i: (10.0, 10.2, 9.8, 10.0, 100) for i in range(375)}
        option[153] = (10.0, 10.3, 9.9, 10.2, 100)
        option[360] = (12.0, 12.2, 11.8, 12.0, 100)
        spec = StrategySpec(underlying="NIFTY", reference_start="11:40", reference_end="11:45",
                            entry_confirmation="breakout_close_then_later_retest",
                            ce_entry="nearest_atm_ce", pe_entry="nearest_atm_pe",
                            ce_stop="most_recent_prior_low_below_reference_low",
                            pe_stop="most_recent_prior_high_above_reference_high",
                            exit_mode="sl_or_eod", eod_time="15:15", floor_enabled=False,
                            lots=1, max_trades_per_day=4, expiry_rule="nearest_weekly_expiry")
        with patch("strategy_lab.market.spot", return_value={date(2026, 1, 5): bars}), \
             patch("strategy_lab.market.expiries", return_value=[date(2026, 1, 8)]), \
             patch("strategy_lab.market.premium", return_value={date(2026, 1, 5): option}):
            result = run_backtest(spec, "2026-01-05", "2026-01-05")
        self.assertEqual(result.summary["trades"], 1)
        self.assertEqual(result.trades[0]["entry_minute"], 152)
        self.assertEqual(result.trades[0]["exit_reason"], "eod")


if __name__ == "__main__":
    unittest.main()
