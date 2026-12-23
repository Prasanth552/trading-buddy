"""Run in a separate process, with no broker or Telegram connection."""
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from src.notify.ch3_second_rules import advance, ladder

with tempfile.TemporaryDirectory() as folder, patch("src.notify.ch3_second_broker.ROOT", Path(folder)):
    sys.argv.append("--offline-test")
    ns = runpy.run_module("src.notify.ch3_second", run_name="__main__")
    from src.storage import db
    db.init_db()
    for sym, amount in [("NIFTY",5), ("BANKNIFTY",10), ("SENSEX",10)]:
        stored = ladder([540,580,620])
        assert advance(sym,510.30,stored,540) == (510.30+amount,580)
        assert advance(sym,510.30,stored,585) == (540+amount,620)
        assert advance(sym,510.30,stored,621) is None
    close = ns["_close_trade_by_id"]
    broker = Mock()
    market = Mock()
    market._get.return_value = {"data":[dict(order_ref_id="G", instrument_token="K",
        transaction_type="SELL",status="complete",filled_quantity=20,average_price=560)]}
    close.__globals__.update(broker=broker, market=market, position=lambda *args: 0, _notify=Mock())
    with db.get_conn() as conn:
        conn.execute("INSERT INTO trades(id,ts,symbol,side,qty,price,channel,broker_key,gtt_order_id,status,mode) VALUES(1,'2026-12-23','SENSEX 83200 PE','BUY',20,523,'ch3','K','G','OPEN','LIVE')")
    close(1,559,"sl_hit")
    broker.place_order.assert_not_called()
    with db.get_conn() as conn:
        assert conn.execute("SELECT exit_price FROM trades WHERE id=1").fetchone()[0] == 560
    print("Offsets, target jumps, T3 and already-filled GTT checks passed")
