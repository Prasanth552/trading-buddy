import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import config
from src.notify import ch1_paper as bot
from src.notify.ch1_rules import decision, floor_for, parse
from src.storage import db

CALL = "BUY MAHABANK\n100 PE ABOVE 5.25\nSL 4.75 TARGET 5.9 7"


class PaperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = patch.multiple(config, DATA_DIR=tmp.name, DB_PATH=tmp.name + "/test.db")
        cfg.start()
        self.addCleanup(cfg.stop)
        bot.initialize()
        self.now = datetime.fromisoformat("2026-12-16T09:27:33+05:30")
        self.index = bot.index_contracts([
            dict(name="BANK OF MAHARASHTRA", asset_symbol="MAHABANK", segment="NSE_FO",
                 expiry="2026-12-29", strike_price=100.0, instrument_type="PE",
                 instrument_key="FO|1", lot_size=6500)], self.now.date())

    def send(self, msg=1, text=CALL, reply=None, lag=0):
        bot.record(msg, self.now - timedelta(seconds=lag), text, reply, self.now)

    def tick(self, price, age=0, work=None):
        self.now += timedelta(seconds=1)
        quote = {"last_price": price, "last_trade_time": int((self.now.timestamp()-age)*1000)}
        if work is None:
            work = bot.pending_work(self.index, self.now)
        return bot.apply_quotes(work, {"FO|1": quote}, lambda: self.now)

    def rows(self, table="trades"):
        with db.get_conn() as c:
            return c.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()

    def test_replay_and_stale_signals(self):
        self.send(lag=282)
        self.send()
        self.tick(5.26)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows("ch1_calls")[0]["reason"], "stale_delivery")

    def test_range_and_no_channel_target(self):
        call = parse("BUY PGEL 560 CE AT 37-38 SL 34")
        self.assertEqual(decision(call, 38.1, 100), "wait")
        self.assertEqual(decision(call, 37.2, 100), "enter")
        self.assertEqual(decision(parse(CALL), 6.79, 6500), "wait")
        self.assertIsNone(parse("BUY BSE 4100 CE ABOVE 155"))
        self.assertEqual(parse(CALL + " DECEMBER SERIES WAIT TO ACTIVATE").month, 12)
        self.assertIsNone(bot.resolve(parse(CALL.replace("100 PE", "101 PE")), self.index))

    def test_stale_quotes_and_bad_keys(self):
        self.send()
        self.tick(5.26, age=12)
        self.tick(5.24)
        self.tick(6.79)
        bot.apply_quotes(bot.pending_work(self.index, self.now), {"FO|11": {}}, lambda: self.now)
        self.assertFalse(self.rows())
        self.tick(5.30)
        self.send()
        self.tick(5.31)
        self.assertEqual(len(self.rows()), 1)
        trade = self.rows()[0]
        self.assertEqual((trade["mode"], trade["stop_price"], trade["target_price"]), ("PAPER", 4.75, None))

    def test_cancel_during_quote_request_and_chain(self):
        self.send()
        self.send(2, CALL.replace("100 PE", "101 PE"))
        self.send(3, "WAIT TO ACTIVATE", 1)
        work = bot.pending_work(self.index, self.now)
        self.send(4, "NOT ACTIVATED IGNORE", 3)
        self.tick(5.26, work=work)
        self.assertFalse(self.rows())
        self.assertEqual(self.rows("ch1_calls")[0]["state"], "cancelled")

    def test_floors_and_restart(self):
        self.assertEqual([floor_for(x) for x in [999, 1000, 1499, 1500, 2000, 12510]],
                         [0, 1000, 1000, 1500, 2000, 12500])
        self.send()
        self.tick(5.25)
        self.tick(5.58)
        bot.initialize()
        self.assertEqual(floor_for(self.rows()[0]["peak_price"]), 1500)
        self.tick(5.54)
        self.assertEqual(self.rows("ch1_calls")[0]["reason"], "floor_1500")
        self.assertLess(self.rows()[0]["pnl"], 1500)
        self.assertTrue(self.rows()[0]["ts_exit"])

    def test_channel_target_ignored(self):
        self.send()
        self.tick(5.25)
        self.tick(5.95)
        self.send(2, "6.51, BOOK OR TRAIL", 1)
        self.tick(6.51)
        self.assertEqual(self.rows()[0]["status"], "OPEN")
        self.assertEqual(self.rows()[0]["stop_price"], 4.75)

    def test_sl_and_eod(self):
        self.send()
        self.tick(5.25)
        self.tick(4.6)
        self.assertEqual(self.rows()[0]["status"], "CLOSED_SL")
        self.send(2)
        self.tick(5.25)
        self.now = self.now.replace(hour=15, minute=20)
        self.tick(5.28)
        self.assertEqual(self.rows()[1]["status"], "CLOSED_EOD")

    def test_daily_cap_and_capital(self):
        with db.get_conn() as c:
            c.execute("INSERT INTO trades(ts,symbol,side,channel,status,pnl) "
                      "VALUES(?,'OTHER','BUY','ch1','CLOSED',-25000)", (self.now.isoformat(),))
        self.send()
        self.tick(5.26)
        self.assertEqual(self.rows("ch1_calls")[0]["reason"], "daily_loss_limit")
        with db.get_conn() as c:
            c.execute("UPDATE trades SET pnl=0")
        self.send(2)
        with patch.object(config, "CH1_CAPITAL", 100):
            self.tick(5.26)
        self.assertEqual(self.rows("ch1_calls")[1]["reason"], "capital_insufficient")

    def test_two_pending_only_replied_signal_cancelled(self):
        self.send()
        self.send(2, CALL.replace("5.25", "5.28"))
        self.send(3, "MOVED FAST IGNORE", 1)
        self.tick(5.3)
        self.assertEqual(self.rows()[0]["order_id"], "CH1-PAPER-2")
        self.send(4, "CLOSE NEAR COST", 1)
        self.tick(5.3)
        self.assertEqual(self.rows()[0]["status"], "OPEN")
        self.send(5, "CLOSE NEAR COST", 2)
        self.tick(5.31)
        self.assertEqual(self.rows()[0]["status"], "CLOSED")

    def test_edit_invalidates_outstanding_quote(self):
        self.send()
        work = bot.pending_work(self.index, self.now)
        bot.record(1, self.now, CALL.replace("100 PE", "101 PE"), None, self.now, True)
        self.tick(5.26, work=work)
        self.assertFalse(self.rows())

    def test_legacy_rows_are_never_managed(self):
        with db.get_conn() as c:
            c.execute("INSERT INTO trades(ts,symbol,side,channel,status,price,qty,mode) "
                      "VALUES(?,'OTHER','BUY','ch1','OPEN',1,1,'PAPER')", (self.now.isoformat(),))
            c.execute("INSERT INTO daily_state(date,kill_switch_tripped) VALUES('2026-12-16',1)")
        self.send()
        self.tick(5.26)
        self.assertEqual(self.rows("ch1_calls")[0]["reason"], "kill_switch")
        self.assertEqual(self.rows()[0]["status"], "OPEN")

    def test_bharat_forge_alias_requires_exact_strike(self):
        call = parse("BUY BHARATFORGE 1940 CE ABOVE 85 SL 77 TARGET 90 95")
        contract = (self.now.date(), "NSE_FO|76162", 1)
        index = {("BHARATFORG", 1940.0, "CE"): [contract]}
        self.assertEqual(bot.resolve(call, index), contract)
