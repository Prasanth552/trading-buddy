"""Run python3 -m scripts.nifty_paper_reentries PATH/paper.json.

Input is a date-keyed export of completed nifty_paper payloads and one FYERS
5-second file per symbol/day alongside it (DD_NIFTY50-INDEX.json, DD_SYMBOL.json).
Keep each export within one month. All timestamps use IST.
"""
import csv
import json
from datetime import date, datetime
from pathlib import Path
from sys import argv

from scripts.nifty_floor_study import m, run
from src.notify.nifty_open import FLOORS, MAX_DAILY_LOSS_PER_STRATEGY


def session(folder, day, payload, order="close"):
    base = int(datetime(day.year, day.month, day.day, 9, 15, tzinfo=m.IST).timestamp())

    def load(suffix):
        path, = folder.glob(f"{day.day:02}_NIFTY{suffix}.json")
        bars = {}
        for ts, o, h, l, c, *_ in json.loads(path.read_text()):
            if base <= ts < base+22500:
                if ts in bars or ts % 5 or not 0 < l <= min(o,c) <= max(o,c) <= h:
                    raise ValueError(f"Invalid candle {path} {ts}")
                bars[ts] = (o,h,l,c)
        if len(bars) != 4500:
            raise ValueError(f"Incomplete session {path}")
        return bars

    def options(expiry, strike, side):
        # FYERS monthly contracts use YYMMM, weekly contracts use YYMDD.
        month = "123456789OND"[expiry.month-1]
        weekly = f"{expiry:%y}{month}{expiry:%d}"
        monthly = expiry.strftime("%y%b").upper()
        prefix = weekly if (folder / f"{day.day:02}_NIFTY{weekly}{strike}{side}.json").exists() else monthly
        return load(f"{prefix}{strike}{side}")

    fast = load("50-INDEX")
    bars = []
    for t in range(base, base+22500, 60):
        g = [fast[t+j] for j in range(0,60,5)]
        bars.append((g[0][0],max(x[1] for x in g),min(x[2] for x in g),g[-1][3]))
    if payload["asof"] != "15:30" or bars[0][1:3] != (payload["high"],payload["low"]):
        raise ValueError(f"Check session and opening range for {day}")

    def clock(ts):
        return datetime.fromtimestamp(ts,m.IST).strftime("%H:%M:%S")

    for channel, level in {"nifty_all":None, **FLOORS}.items():
        db = payload[channel]
        for r in db:
            if r["status"] not in ("SL","FLOOR","EOD"):
                raise ValueError("Expected closed paper trades")
            yield [day,channel,"DB paper",r["symbol"],r["expiry"],r["qty"],r["entry"],r["buy"],
                   r["exit"],r["mark"],r["status"],r["net"]]
        if not db:
            continue
        expiry = date.fromisoformat(db[-1]["expiry"])
        extras = run(day,bars,fast,expiry,level,order,options=options,recorded=db,
                     limit=MAX_DAILY_LOSS_PER_STRATEGY[channel])
        for r in extras:
            symbol = f"NIFTY {r['strike']} {r['side']}"
            yield [day,channel,"Simulated 5s",symbol,expiry,db[-1]["qty"],clock(r["entry"]),
                   r["buy"],clock(r["exit"]),r["sell"],r["reason"],r["net"]]


def report(path):
    days = json.loads(path.read_text())
    ledger, summary = [], []
    for key, payload in sorted(days.items()):
        rows = list(session(path.parent,date.fromisoformat(key),payload))
        ledger.extend(rows)
        for ch in ["nifty_all", *FLOORS]:
            db, extra = [[round(r[-1]*100) for r in rows if r[1]==ch and r[2]==source]
                         for source in ("DB paper","Simulated 5s")]
            summary.append([key,ch,len(db),len(extra),sum(db)/100,sum(extra)/100,
                            (sum(db)+sum(extra))/100])
    for name, fields, rows in [
        ("paper-ledger", "Date,Variant,Source,Symbol,Expiry,Quantity,Entry IST,Buy,Exit IST,Sell,Reason,Net INR",ledger),
        ("paper-comparison", "Date,Variant,Recorded trades,Extra trades,Recorded INR,Extra INR,Combined INR",summary)
    ]:
        with path.with_name(name+".csv").open("w",newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fields.split(","))
            writer.writerows(rows)


if __name__ == "__main__":
    report(Path(argv[1]))
