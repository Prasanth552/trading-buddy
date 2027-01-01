import unittest

from src.notify.free_signal_publisher import format_daily_summary


class FreeSignalSummaryTests(unittest.TestCase):
    def test_loss_summary_has_recovery_message(self):
        text = format_daily_summary("2026-12-29", [{"net": -1000}, {"pnl": 500}])
        self.assertIn("DAILY SUMMARY", text)
        self.assertIn("Total paper P&L: -₹500.00", text)
        self.assertIn("recover in tomorrow", text.lower())

    def test_profit_summary_has_trade_count(self):
        text = format_daily_summary("2026-12-31", [{"net": 2000}])
        self.assertIn("Trades: 1", text)
        self.assertIn("Good session", text)


if __name__ == "__main__":
    unittest.main()
