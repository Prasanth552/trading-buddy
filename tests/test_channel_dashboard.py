"""Regression checks for the channel dashboard using an isolated WAL database."""
import json
import tempfile
import unittest
from unittest.mock import patch

import config
from src.dashboard import channel_app as dashboard


class ChannelDashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target in [
            patch.multiple(config, DATA_DIR=tmp.name, DB_PATH=tmp.name + "/test.db"),
            patch.multiple(dashboard, _db_ready=False, _api_cache={}),
        ]:
            target.start()
            self.addCleanup(target.stop)
        dashboard._ensure_db()

    def insert(self, rows):
        with dashboard.db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO trades(ts,symbol,side,qty,price,channel,status,pnl) "
                "VALUES (?,?,'BUY',25,100,?,?,?)", rows
            )

    def test_stream_matches_channel_api(self):
        today = dashboard.mc.now_ist().date().isoformat()
        self.insert([
            (today, "NIFTY 100 CE", None, "CLOSED", -30),
            (today, "NIFTY 100 CE", "ch1", "CLOSED", 10),
            ("2026-01-01", "NIFTY 100 CE", "ch2", "CLOSED", 100),
            (today, "CRUDEOIL", "crude", "CLOSED", 12),
            (today, "BANKNIFTY 100 PE", "paper", "OPEN", None),
            (today, "pair", "cepe", "CLOSED", -42),
        ])
        channels, _ = dashboard._read_stats()
        for ch in ("oeh", "ch1", "ch2", "ch3", "crude", "paper", "cepe"):
            stats = json.loads(dashboard.api_all(ch, True).body)["stats"]
            for key, value in channels[ch].items():
                self.assertEqual(stats[key], value, (ch, key))
        self.assertEqual(channels["cepe"]["total_pnl"], -42)
        self.assertEqual(channels["ch1"]["total_pnl"], -20)
        self.assertEqual(channels["ch2"]["total"], 0)

    def test_compact_curve_and_older_open_trade(self):
        row = ("2026-01-01", "NIFTY 100 CE", "paper")
        self.insert([(*row, "OPEN", None)] + [(*row, "CLOSED", 5)] * 101)
        full = json.loads(dashboard.api_all("paper").body)
        compact = json.loads(dashboard.api_all("paper", True).body)
        self.assertEqual(compact["stats"]["pnl_curve"],
                         [r["cumulative"] for r in full["stats"]["pnl_curve"]])
        self.assertEqual(compact["trades"][-1]["status"], "OPEN")
        self.assertEqual(len(full["trades"]), 100)
