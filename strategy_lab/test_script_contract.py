import unittest

from strategy_lab.script_contract import validate_script


class ScriptContractTests(unittest.TestCase):
    def test_valid_contract(self):
        result = validate_script("def generate_signals(candles, config):\n    return []\n")
        self.assertTrue(result.valid)

    def test_rejects_import_and_missing_function(self):
        result = validate_script("import os\nprint('x')\n# deliberately invalid strategy script with enough text\n")
        self.assertFalse(result.valid)
        self.assertTrue(any("Imports" in error for error in result.errors))
        self.assertTrue(any("generate_signals" in error for error in result.errors))
