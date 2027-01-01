import unittest

from src.notify.free_signal_publisher import format_morning_message


class FreeSignalMorningTests(unittest.TestCase):
    def test_morning_message_has_label_quote_and_disclaimer(self):
        text = format_morning_message("2026-12-31")
        self.assertIn("GOOD MORNING", text)
        self.assertIn("avoid overtrading", text.lower())
        self.assertNotIn("Research-based recommendation", text)


if __name__ == "__main__":
    unittest.main()
