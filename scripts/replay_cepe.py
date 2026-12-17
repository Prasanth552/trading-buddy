"""After-close replay of today's CEPE candles, isolated from trading records."""
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
import config
from src.notify.cepe_crossover import CepeStrategy, IST, db


def main():
    now = datetime.now(IST)
    if now.hour * 60 + now.minute < 930:
        raise SystemExit("Run after 15:30 IST")
    with TemporaryDirectory() as folder, patch.multiple(config, DATA_DIR=folder, DB_PATH=folder+"/test.db"):
        db.init_db()
        s = CepeStrategy()
        s.setup_day()
        if not s.init_strike():
            raise SystemExit("No strike")
        ce, pe = [s.bars(k, now) for k in (s.ce_key, s.pe_key)]
        print("bars", len(ce), len(pe))
        if len(ce) != 125 or len(pe) != 125:
            raise SystemExit("Incomplete session")
        for a,b in zip(ce,pe):
            count = len(s.trades_today)
            old = s.trade
            s.consume([a],[b])
            if a is ce[-1] and s.state == "IN_TRADE":
                s._exit_trade("EOD")
            stamp = (a.ts+timedelta(minutes=3)).strftime("%H:%M")
            for trade in s.trades_today[count:]:
                print(stamp, trade, "confirmation close", a.c if trade["side"]=="CE" else b.c)
            if s.trade is not old:
                print(stamp, s.trade)
        print("gross", sum(t["pnl"] for t in s.trades_today))


if __name__ == "__main__":
    main()
