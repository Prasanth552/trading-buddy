import unittest

from spec import parse_strategy


class SpecParserTests(unittest.TestCase):
    TEXT = """Take NIFTY from 11:40 to 11:45 five-minute candle. Breakout close and later retest. Buy nearest ATM CE or PE. Use the most recent prior low/high as stop. Reverse immediately after stop-loss. Close at EOD 15:15. No floor. Use 2 lots, maximum 4 trades per day and weekly expiry."""

    def test_complete_spec_is_confirmation_ready(self):
        result = parse_strategy(self.TEXT)
        self.assertTrue(result.ready_for_confirmation, result.ambiguities)
        self.assertEqual(result.spec.reference_start, "11:40")
        self.assertEqual(result.spec.reference_end, "11:45")
        self.assertEqual(result.spec.reference_timeframe, "5m")
        self.assertEqual(result.spec.floor_enabled, False)
        self.assertEqual(result.spec.max_trades_per_day, 4)

    def test_missing_risk_rule_is_not_guessed(self):
        result = parse_strategy("Trade NIFTY from 09:15 to 09:16 one-minute candle, buy ATM CE.")
        self.assertFalse(result.ready_for_confirmation)
        self.assertTrue(any("Stop" in item for item in result.ambiguities))

