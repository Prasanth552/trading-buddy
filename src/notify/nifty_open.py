"""Paper-only, deterministic replay of today's completed Upstox minutes."""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import quote

import requests

from src.storage import db
from src.utils import market_calendar as mc
from src.notify.channel_listener import MAX_DAILY_LOSS_PER_STRATEGY, calc_charges

INDEX = "NSE_INDEX|Nifty 50"
CHANNELS = ("nifty035", "nifty_all")


def replay(bars, option, limit):
    """bars maps minute start to (high, low, close). Rebuild after restart."""
    first = min(bars)
    high, low, _ = bars[first]
    side = None
    position = None
    trades = []
    realized = 0
    last = max(bars)
    for t in sorted(bars)[1:]:
        h, l, spot = bars[t]
        end = (t + timedelta(minutes=1)).strftime("%H:%M")
        eod = end == "15:30"
        if not side:
            side = "CE" if h > high else "PE" if l < low else None
            continue
        if position:
            stopped = spot < low if side == "CE" else spot > high
            if not (stopped or eod or t == last):
                continue
            mark = premiums[t][2]
            gross = round((mark - position["buy"]) * qty, 2)
            net = round(gross - calc_charges(position["buy"], mark, qty)["total"], 2)
            position.update(mark=mark, gross=gross, net=net)
            if not (stopped or eod):
                continue
            position.update(exit=end, status="EOD" if eod else "SL")
            realized += net
            if eod or realized <= -limit:
                break
            side = "PE" if side == "CE" else "CE"
        elif (l > high if side == "CE" else h < low):
            continue
        if eod:
            break
        strike = round(spot / 50) * 50
        expiry, qty, premiums = option(strike, side)
        buy = premiums[t][2]
        position = dict(symbol=f"NIFTY {strike} {side}", expiry=str(expiry), qty=qty,
                        entry=end, buy=buy, mark=buy, gross=0, net=0, status="OPEN",
                        stop=low if side == "CE" else high, spot=spot)
        trades.append(position)
    return trades


@lru_cache(maxsize=1)
def master(day):
    from src.broker.upstox_client import load_fo_instruments
    contracts = {}
    for item in load_fo_instruments():
        if item.get("segment") != "NSE_FO" or item.get("name") != "NIFTY":
            continue
        if item["instrument_type"] not in ("CE", "PE"):
            continue
        value = item["expiry"]
        expiry = (datetime.fromtimestamp(value / 1000, timezone.utc).date()
                  if isinstance(value, (int, float)) else datetime.fromisoformat(value).date())
        if expiry >= day:
            key = (float(item["strike_price"]), item["instrument_type"])
            contracts.setdefault(expiry, {})[key] = (item["instrument_key"], int(item["lot_size"]))
    if not contracts:
        raise ValueError("Missing NIFTY master")
    expiry = min(contracts)
    return expiry, contracts[expiry]


def snapshot(now):
    from dotenv import dotenv_values
    from src.broker.upstox_data import load_cached_token
    token = (load_cached_token() or dotenv_values(".env").get("UPSTOX_ACCESS_TOKEN")
             or os.environ.get("UPSTOX_ACCESS_TOKEN"))
    if not token:
        raise ValueError("Missing data token")
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    cutoff = min(now.replace(second=0, microsecond=0), start + timedelta(minutes=375))

    @lru_cache(None)
    def candles(key):
        url = "https://api.upstox.com/v2/historical-candle/intraday/" + quote(key, safe="") + "/1minute"
        r = requests.get(url, headers={"Authorization": "Bearer " + token}, timeout=8)
        r.raise_for_status()
        data = {}
        for stamp, _, h, l, c, *_ in r.json()["data"]["candles"]:
            t = datetime.fromisoformat(stamp).astimezone(now.tzinfo)
            if start <= t < cutoff and 0 < l <= c <= h:
                data[t] = (h, l, c)
        return data

    def option(strike, side):
        expiry, contracts = master(now.date())
        key, qty = contracts[strike, side]
        return expiry, qty, candles(key)

    bars = candles(INDEX)
    if any(start + timedelta(minutes=i) not in bars for i in range(int((cutoff-start).total_seconds()/60))):
        raise ValueError("Waiting for complete NIFTY candles")
    high, low, _ = bars[start]
    result = dict(high=high, low=low, pct=(high-low)*100/high, asof=cutoff.strftime("%H:%M"))
    # Compare in paise so an opening range of exactly 0.35% is excluded.
    result["filtered"] = round((high-low)*100) * 10000 >= round(high*100) * 35
    for channel in CHANNELS:
        if channel == "nifty035" and result["filtered"]:
            result[channel] = []
        else:
            result[channel] = replay(bars, option, MAX_DAILY_LOSS_PER_STRATEGY[channel])
    return result


def main():
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS nifty_paper(day TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    completed = None
    while True:
        now = mc.now_ist()
        minute = now.replace(second=0, microsecond=0)
        if (mc.is_trading_day(now.date()) and "09:16" <= now.strftime("%H:%M") <= "16:00"
                and now.second >= 4 and completed != minute
                and completed != minute.replace(hour=15, minute=30)):
            try:
                result = snapshot(now)
                with db.get_conn() as conn:
                    conn.execute("INSERT OR REPLACE INTO nifty_paper VALUES (?,?)",
                                 (str(now.date()), json.dumps(result)))
                completed = min(minute, minute.replace(hour=15, minute=30))
            except Exception:
                logging.exception("NIFTY paper refresh incomplete, retrying")
                time.sleep(10)
        time.sleep(2)


if __name__ == "__main__":
    main()
