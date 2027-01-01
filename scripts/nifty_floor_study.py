"""Run python3 -m scripts.nifty_floor_study from repo root with the FYERS study cache."""
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from strategy_lab import market as m
from src.notify.nifty_rules import advance_floor, calc_charges, retested, signal
from src.notify.channel_listener import MAX_DAILY_LOSS_PER_STRATEGY

ROOT = Path(os.getenv("NIFTY_STUDY", "../ch1-audit/floor6"))
START, END = date(2026, 11, 20), date(2026, 12, 24)
LEVELS = (1000, 1500, 2000, 2500, 3000)
LIMIT = MAX_DAILY_LOSS_PER_STRATEGY["nifty_floor_2k"]
QTY = 130
OFFLINE = "--fetch" not in sys.argv


def load():
    spot = m.spot(True)
    spot.update(m.bars(set(map(tuple, json.loads((ROOT / "spot.json").read_text())))))
    expiries = m.expiries(True) + [date(2026, 12, 22), date(2026, 12, 29)]
    fast = defaultdict(dict)
    for path in ROOT.glob("index5_*.json"):
        for ts, o, h, l, c, *_ in json.loads(path.read_text()):
            fast[datetime.fromtimestamp(ts, m.IST).date()][ts] = (o, h, l, c)
    sessions = {d: spot[d] for d in sorted(spot) if START <= d <= END}
    assert len(sessions) == 24
    for day, bars in sessions.items():
        base = int(datetime.combine(day, datetime.min.time(), m.IST).timestamp()) + 33300
        for i in range(375):
            group = [fast[day][base+i*60+j] for j in range(0,60,5)]
            assert group[-1][3] == bars[i][3], (day,i)
    return sessions, expiries, fast


@lru_cache(12)
def premium(expiry, strike, side):
    name = f"contracts_{expiry}.json"
    path = m.ROOT / "cache" / name
    if expiry > END:
        path = ROOT / "dec.json"
    elif not path.exists():
        path = ROOT / name
    symbol, = [s for s in json.loads(path.read_text()) if s.endswith(f"{strike}{side}")]
    params = dict(m.period(expiry - timedelta(days=9), min(END, expiry), symbol), resolution="5S")
    rows = m.request(symbol.replace(":", "_") + "_5S",
                     "history" if expiry > END else "fno_historical_data", params, "candles", OFFLINE)
    return {ts: (o,h,l,c) for ts,o,h,l,c,*_ in rows if c > 0}


def net(buy, sell, qty=QTY):
    return round(round((sell-buy)*qty, 2) - calc_charges(buy,sell,qty)["total"], 2)


def hit(buy, bar, floor, level, order, qty=QTY, step=1000):
    """Simulate continuous crossing after the open. Gaps fill at the observed open."""
    if level is None:
        return 0, None
    o,h,l,c = bar
    path = [c] if order == "close" else [o,h,l,c] if order == "HL" else [o,l,h,c]
    for i, price in enumerate(path):
        value = net(buy, price, qty)
        if floor and value <= floor:
            if i:
                # First tradable premium tick at or below the stop on a descent.
                lo, hi = round(price*20), round(path[i-1]*20)
                while hi-lo > 1:
                    mid = (lo+hi)//2
                    if net(buy,mid/20,qty) <= floor:
                        lo = mid
                    else:
                        hi = mid
                price = lo/20
            return floor, price
        floor = advance_floor(value, level, floor, step)
    return floor, None


def run(day, bars, fast, expiry, level, order, *, qty=QTY, step=1000, options=premium,
        limit=LIMIT, recorded=None):
    """Return simulated legs only. A supplied DB history fixes the starting state."""
    assert len(bars) == 375
    base = int(datetime.combine(day, datetime.min.time(), m.IST).timestamp()) + 33300
    high, low = bars[0][1:3]
    side = required = None
    start = 1
    trades = []
    realized = 0
    if recorded is not None:
        if not recorded or recorded[-1]["status"] != "FLOOR":
            return []
        last = recorded[-1]
        realized = sum(round(r["net"]*100) for r in recorded)
        if realized <= -limit*100:
            return []
        qty, step = last["qty"], last.get("floor_step", 1000)
        exit_time = datetime.fromisoformat(f"{day}T{last['exit']}").replace(tzinfo=m.IST)
        start = (int(exit_time.timestamp()) - base + 59)//60
        if not 1 <= start <= 375 or str(expiry) != last["expiry"] or not level:
            raise ValueError("Invalid recorded floor exit")
    while start < 375:
        for i in range(start,375):
            after_floor = trades[-1]["reason"] == "FLOOR" if trades else recorded is not None
            prior_close = bars[i-1][3] if after_floor else None
            side, spot = signal(high, low, side, bars[i][1:4], required, prior_close)
            if spot is not None:
                break
        else:
            break
        minute = base + 60*i
        touch = next((t for t in range(minute, minute+60, 5)
                      if t in fast and retested(side, spot, fast[t][1], fast[t][2])), None)
        if touch is None:
            raise RuntimeError("Index minute and five-second touch disagree")
        entry = touch+5
        if entry >= base+22500:
            break
        source = "Retest 5s" if trades or recorded else "5s"
        strike = round(spot/50)*50
        prices = options(expiry, strike, side)
        buy = prices[entry-5][3]
        floor = 0
        for t in range(entry, base+22500, 5):
            floor, sell = hit(buy, prices[t], floor, level, order, qty, step)
            end = t+5
            if sell is not None:
                reason = "FLOOR"
                break
            if (end-base)%60:
                continue
            close = bars[(end-base)//60-1][3]
            eod = end == base+22500
            if eod or (close < low if side == "CE" else close > high):
                reason = "EOD" if eod else "SL"
                sell = prices[t][3]
                break
        trades.append(dict(entry=entry, exit=end, source=source, expiry=str(expiry),
                           strike=strike, side=side, buy=buy, sell=sell, floor=floor,
                           net=net(buy,sell,qty), reason=reason))
        realized += round(trades[-1]["net"]*100)
        if reason == "EOD" or realized <= -limit*100:
            break
        required = side = None if reason == "FLOOR" else ("PE" if side == "CE" else "CE")
        start = (end-base+59)//60
    return trades


if __name__ == "__main__":
    sessions, expiries, fast = load()
    m.CACHE = ROOT
    output = {order:{level:{} for level in LEVELS} for order in ("HL","LH","close")}
    errors = []
    for d,bars in sessions.items():
        expiry = next(e for e in expiries if e >= d)
        try:
            for order, variants in output.items():
                for level, days in variants.items():
                    days[str(d)] = run(d,bars,fast[d],expiry,level,order)
        except (RuntimeError, KeyError) as exc:
            print("Incomplete", d, exc, flush=True)
            errors.append(d)
    if errors:
        raise SystemExit("Incomplete sessions: "+str(len(errors)))
    (ROOT/"nov20-dec24-per-trade.json").write_text(json.dumps(output))
    for order,variants in output.items():
        for level,days in variants.items():
            pnl = [round(t["net"]*100) for trades in days.values() for t in trades]
            eq = peak = dd = 0
            for x in pnl:
                eq += x
                peak = max(peak,eq)
                dd = max(dd,peak-eq)
            print(order,level,len(pnl),sum(x>0 for x in pnl),round(100*sum(x>0 for x in pnl)/len(pnl),2),eq/100,dd/100)
