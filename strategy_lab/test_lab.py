import unittest
from datetime import date
from lab import cost, stats, predictions, trade, marked_dd


def sample(day,price):
    prices = {15:(100,105,70,75,10),75:(price,price,price,price,10)}
    return (day,day,25000,65,dict(CE=prices,PE=prices),{},[1,2,3])


class LabTests(unittest.TestCase):
    def test_dd_from_initial_capital(self):
        result = stats([dict(pnl=x) for x in (-50,100,-80,-20,120)])
        self.assertEqual(result,dict(n=5,net=70,wr=40,dd=100))

    def test_execution(self):
        r = sample(date(2026,5,4),120)
        t = trade(r,'CE',75,.25)
        self.assertEqual(t['buy'],100.25)
        self.assertEqual(t['sell'],119.75)
        self.assertAlmostEqual(t['pnl'],19.5*65-t['fees'],places=2)
        self.assertGreater(marked_dd([(r,'CE')],[t],75),25*65)

    def test_model_cannot_see_current_or_future_returns(self):
        up = sample(date(2026,6,1),120)
        down = sample(date(2026,6,1),70)
        self.assertEqual(predictions([up]*62,75)[60],1)
        self.assertEqual(predictions([up]*60+[down]*2,75)[60],1)
        self.assertEqual(predictions([down]*60+[up],75)[60],0)

    def test_tax_change(self):
        self.assertAlmostEqual(cost(date(2026,4,1),100,100,65)-
                               cost(date(2026,3,31),100,100,65),3.25)
