import unittest

from src.notify.free_signal_publisher import _nifty_events, format_nifty_event


class FreeSignalPublisherTests(unittest.TestCase):
    def setUp(self):
        self.trade = {
            "symbol": "NIFTY 25200 CE",
            "qty": 130,
            "buy": 137.35,
            "stop": 25138.8,
            "entry": "09:17:05",
            "status": "OPEN",
            "floor": 2000,
            "mark": 160.0,
            "net": 2500.0,
        }

    def test_nifty_entry_sanitizes_internal_fields(self):
        text = format_nifty_event("2027-01-01", 0, self.trade, "ENTRY")
        self.assertIn("FREE PAPER SIGNAL", text)
        self.assertIn("Lots: 2", text)
        self.assertIn("Entry: ₹137.35", text)
        self.assertIn("Stop-loss trigger: NIFTY below 25,138.80", text)
        self.assertIn("Target: ₹2,000 profit", text)
        self.assertNotIn("Time:", text)
        self.assertNotIn("nifty_floor_2k", text)

    def test_nifty_floor_event_is_stable_until_floor_changes(self):
        events = _nifty_events({"day": "2027-01-01", "nifty_floor_2k": [self.trade]})
        floor = [x for x in events if ":floor:" in x[0]]
        self.assertEqual(len(floor), 1)
        self.trade["mark"] = 170.0
        events2 = _nifty_events({"day": "2027-01-01", "nifty_floor_2k": [self.trade]})
        floor2 = [x for x in events2 if ":floor:" in x[0]]
        self.assertEqual(floor[0][0], floor2[0][0])
        self.assertEqual(floor[0][1], floor2[0][1])

    def test_nifty_floor_reply_is_compact(self):
        text = format_nifty_event("2027-01-01", 0, self.trade, "FLOOR")
        self.assertTrue(text.startswith("Target hit\n"))
        self.assertIn("Target point:", text)
        self.assertIn("P&L:", text)
        self.assertIn("Target point: ₹2,000 profit", text)
        self.assertNotIn("Time:", text)


if __name__ == "__main__":
    unittest.main()
