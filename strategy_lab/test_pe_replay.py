from datetime import date
import unittest
from unittest.mock import patch
import pe_replay as pe


class PriorYears(unittest.TestCase):
    def test_lots(self):
        for expiry, expected in [('2024-04-25',50), ('2024-05-02',25),
                                 ('2025-01-02',75), ('2025-01-30',25),
                                 ('2025-02-27',75)]:
            self.assertEqual(pe.quantity(date.fromisoformat(expiry)),expected)

    def test_volume_and_matched_entries(self):
        d = date(2023,1,5)
        b = {i:(100,101,99,100,10) for i in range(375)}
        with patch.object(pe,'candidates',return_value=[(d,d,18000)]), \
             patch.object(pe,'quotes',return_value=b):
            b[15]=(100,101,99,100,100000)
            self.assertEqual(pe.replay(2023)['no_stop'],[])
            b[14]=(100,101,99,100,11)
            b[16]=(80,81,79,80,10)
            results=pe.replay(2023)
            a=results['no_stop'][0][0]
            s=results['atr_stop'][0][0]
            self.assertEqual(a['buy'],s['buy'])
            self.assertEqual(a['minute'],360)
            self.assertEqual(s['minute'],16)
            self.assertEqual(s['sell'],79.75)
