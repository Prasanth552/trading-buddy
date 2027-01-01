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
from src.notify.channel_listener import MAX_DAILY_LOSS_PER_STRATEGY
from src.notify.nifty_rules import advance_floor, calc_charges, retested, signal

INDEX = "NSE_INDEX|Nifty 50"
CHANNELS = ("nifty035", "nifty_all")
EIGHT_LOTS = "nifty_floor_4k_8lot"
FLOORS = {"nifty_floor_1k": 1000, "nifty_floor_2k": 2000, EIGHT_LOTS: 4000}
RANGE85 = "nifty_floor_2k_sl85"
PAPER_FLOORS = {**FLOORS, RANGE85: 2000}


def sized_leg(leg, channel):
    """Always size a fresh copy of the one-lot signal, including on restart."""
    if channel == EIGHT_LOTS:
        return dict(leg, qty=leg["qty"] * 8, floor_step=4000)
    if channel == RANGE85:
        # Keep the original boundary for reversal confirmation. Never mutate touch.
        stop = round(leg["spot"] + .85 * (leg["stop"] - leg["spot"]), 4)
        return dict(leg, qty=leg["qty"] * 2, stop=stop, range85=True)
    if channel == "nifty_floor_2k":
        return dict(leg, qty=leg["qty"] * 2)
    return leg.copy()


def mark_position(position, mark, stamp, threshold=None):
    """Arm on a crossing. Only a later observation can stop the position."""
    buy, qty = position["buy"], position["qty"]
    gross = round((mark - buy) * qty, 2)
    net = round(gross - calc_charges(buy, mark, qty)["total"], 2)
    position.update(mark=mark, gross=gross, net=net, checked=stamp)
    if threshold is None:
        return False
    floor = position.get("floor", 0)
    if floor and net <= floor:
        position.update(exit=stamp, status="FLOOR")
        return True
    if net >= threshold:
        position["floor"] = advance_floor(net, threshold, floor, position.get("floor_step", 1000))
    return False


def range_crossed(position, index):
    return index <= position["stop"] if position["symbol"].endswith(" CE") else index >= position["stop"]


def finish_bucket(position, stamp):
    """Only the last paired quote in a completed five-second interval counts."""
    bucket = position.get("_bucket")
    if not bucket or stamp < bucket[0]:
        return False
    end, index, price = position.pop("_bucket")
    if not range_crossed(position, index):
        return False
    mark_position(position, price, end)
    position.update(status="RANGE_SL", exit=end, exit_index=index)
    return True


def sample_position(position, price, stamp, threshold, index=None):
    if position.get("range85") and finish_bucket(position, stamp):
        return True
    if mark_position(position, price, stamp, threshold):
        position.pop("_bucket", None)
        return True
    if position.get("range85") and index is not None:
        second = int(stamp[-2:])
        # The completed one-minute candle supplies the close at :00.
        if second < 55:
            end = f"{stamp[:5]}:{(second//5+1)*5:02d}"
            position["_bucket"] = (end, index, price)
    return False


def restore_quotes(position, threshold, samples, minute, until):
    indices = dict(samples.get((INDEX, minute), ())) if position.get("range85") else {}
    for stamp, price in samples.get((position["symbol"], minute), ()):
        if stamp <= position["entry"]:
            continue
        if sample_position(position, price, stamp, threshold, indices.get(stamp)):
            return True
    return finish_bucket(position, until)


def new_leg(strike, side, expiry, qty, stamp, buy, level, high, low):
    return dict(symbol=f"NIFTY {strike} {side}", expiry=str(expiry), qty=qty,
                entry=stamp, buy=buy, mark=buy, gross=0, net=0, status="OPEN",
                stop=low if side == "CE" else high, spot=level)


def replay(bars, option, limit, threshold=None, samples=None, touch=None, pending=None,
           channel=None, retests=None):
    """bars maps minute start to (high, low, close). Rebuild after restart."""
    first = min(bars)
    high, low, _ = bars[first]
    side = None
    required = None
    position = None
    trades = []
    realized = 0
    last = max(bars)
    times = sorted(bars)
    for i, t in enumerate(times[1:], 1):
        h, l, spot = bars[t]
        end = (t + timedelta(minutes=1)).strftime("%H:%M")
        eod = end == "15:30"
        if not position:
            previous = side
            after_floor = trades and trades[-1]["status"] == "FLOOR"
            prior_close = bars[times[i-1]][2] if after_floor else None
            side, level = signal(high, low, side, bars[t], required, prior_close)
            if previous and touch and touch["entry"][:5] == t.strftime("%H:%M"):
                side = previous
                position = sized_leg(touch, channel)
                trades.append(position)
                strike = int(position["symbol"].split()[1])
                expiry, qty, premiums = option(strike, side)
            elif level is None:
                continue
            else:
                spot = level
        if position:
            stopped = spot < low if side == "CE" else spot > high
            early = channel == RANGE85 and range_crossed(position, spot)
            if threshold:
                restore_quotes(position, threshold, samples or {}, t.strftime("%H:%M"), end)
            if position["status"] == "OPEN":
                if not (stopped or early or eod or t == last or threshold):
                    continue
                if t not in premiums and not (stopped or early or eod or t == last):
                    continue
                if not mark_position(position, premiums[t][2], end, threshold):
                    if not (stopped or early or eod):
                        continue
                    reason = "EOD" if eod else ("RANGE_SL" if early else "SL")
                    position.update(exit=end, status=reason)
                    if reason == "RANGE_SL":
                        position["exit_index"] = spot
            realized += position["net"]
            if eod or realized <= -limit:
                return trades
            floor_exit = position["status"] == "FLOOR"
            # An early exit alone cannot confirm the opposite breakout.
            required = None if floor_exit else ("PE" if side == "CE" else "CE")
            side = required if stopped else None
            saved = retests or {}
            touch = saved.get(f"{channel}/{position['exit']}")
            if channel != RANGE85 and not floor_exit and touch is None:
                touch = saved.get(end)  # older, shared SL observations
            position = None
            continue
        if eod:
            break
        strike = round(spot / 50) * 50
        expiry, qty, premiums = option(strike, side)
        buy = premiums[t][2]
        position = sized_leg(new_leg(strike, side, expiry, qty, end, buy, spot, high, low), channel)
        position["source"] = "Retest · minute close" if trades else "Minute close fallback"
        trades.append(position)
    if not position and side and touch and touch["entry"][:5] == (last + timedelta(minutes=1)).strftime("%H:%M"):
        trades.append(sized_leg(touch, channel))
    elif not position and side and pending is not None and last.strftime("%H:%M") < "15:29":
        pending[channel] = side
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


def data_token():
    from dotenv import dotenv_values
    from src.broker.upstox_data import load_cached_token
    token = (load_cached_token() or dotenv_values(".env").get("UPSTOX_ACCESS_TOKEN")
             or os.environ.get("UPSTOX_ACCESS_TOKEN"))
    if not token:
        raise ValueError("Missing data token")
    return token


def snapshot(now, samples=None, touch=None, retests=None):
    token = data_token()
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
    pending = {}
    result["touch"] = touch
    result["retests"] = retests or {}
    for channel in CHANNELS:
        if channel == "nifty035" and result["filtered"]:
            result[channel] = []
        else:
            result[channel] = replay(bars, option, MAX_DAILY_LOSS_PER_STRATEGY[channel],
                                     touch=touch, pending=pending, channel=channel, retests=retests)
    for channel, threshold in PAPER_FLOORS.items():
        result[channel] = replay(bars, option, MAX_DAILY_LOSS_PER_STRATEGY[channel],
                                 threshold, samples, touch, pending, channel, retests)
    result["pending"] = pending
    return result


def open_floors(result):
    for channel, threshold in PAPER_FLOORS.items():
        trades = result.get(channel)
        if trades and trades[-1]["status"] == "OPEN":
            yield trades[-1], threshold


def quotes(keys):
    response = requests.get("https://api.upstox.com/v2/market-quote/ltp",
                            params={"instrument_key": ",".join(keys)},
                            headers={"Authorization": "Bearer " + data_token()}, timeout=4)
    response.raise_for_status()
    prices = {item["instrument_token"]: item["last_price"]
              for item in response.json()["data"].values() if item.get("last_price", 0) > 0}
    return [prices.get(key) for key in keys]


def observe(result, now):
    """Quote pending entries and open positions together, once per instrument."""
    pending = result["pending"]
    expiry, contracts = master(now.date())
    keys = [INDEX] if pending else []
    active = list(open_floors(result))
    monitor_index = any(p.get("range85") for p, _ in active)
    if monitor_index and not pending:
        keys.append(INDEX)
    symbols = {}
    for position, _ in active:
        symbol = position["symbol"]
        _, strike, kind = symbol.split()
        symbols[symbol] = contracts[int(strike), kind][0]
    keys.extend(symbols.values())
    setups = {}
    for channel, side in pending.items():
        level = result["high" if side == "CE" else "low"]
        strike = round(level / 50) * 50
        key, qty = contracts[strike, side]
        setups[channel] = (side, level, strike, key, qty)
        keys.append(key)
    keys = list(dict.fromkeys(keys))
    prices = dict(zip(keys, quotes(keys)))
    if not any(prices.values()):
        raise ValueError("No usable NIFTY quotes")
    observed = mc.now_ist()
    if observed.replace(second=0, microsecond=0) != now.replace(second=0, microsecond=0):
        return
    stamp = observed.strftime("%H:%M:%S")
    for position, threshold in active:
        price = prices[symbols[position["symbol"]]]
        if price is not None:
            sample_position(position, price, stamp, threshold, prices.get(INDEX))
    samples = [(symbol, stamp, prices[key]) for symbol, key in symbols.items() if prices[key] is not None]
    if monitor_index and prices.get(INDEX) is not None:
        samples.append((INDEX, stamp, prices[INDEX]))
    for channel, (side, level, strike, key, qty) in setups.items():
        if prices[INDEX] is None or prices[key] is None:
            continue
        if not retested(side, level, prices[INDEX], prices[INDEX]):
            continue
        leg = new_leg(strike, side, expiry, qty, stamp, prices[key], level, result["high"], result["low"])
        prior = result[channel]
        if prior:
            leg["source"] = "Observed retest after " + prior[-1]["status"]
            result["retests"][f"{channel}/{prior[-1]['exit']}"] = leg
        else:
            leg["source"] = "Observed retest"
            result["touch"] = leg
        prior.append(sized_leg(leg, channel))
        del pending[channel]
    if samples or len(pending) != len(setups):
        save(str(now.date()), result, samples)


def save(day, result, samples=()):
    with db.get_conn() as conn:
        conn.executemany("INSERT INTO nifty_symbol_quotes VALUES (?,?,?,?)",
                         [(day, *sample) for sample in samples])
        conn.execute("INSERT OR REPLACE INTO nifty_paper VALUES (?,?)",
                     (day, json.dumps(result)))


def read_samples(day):
    samples = {}
    with db.get_conn() as conn:
        for symbol, stamp, price in conn.execute("""
                SELECT symbol,stamp,price FROM nifty_floor_quotes WHERE day=?
                UNION ALL
                SELECT symbol,stamp,price FROM nifty_symbol_quotes WHERE day=? ORDER BY stamp
                """, (day, day)):
            samples.setdefault((symbol, stamp[:5]), []).append((stamp, price))
    return samples


def main():
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS nifty_paper(day TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS nifty_floor_quotes(
            day TEXT, symbol TEXT, stamp TEXT, price REAL, PRIMARY KEY(day,stamp))""")
        # Legacy quotes allow only one contract per second. Keep history intact.
        conn.execute("""CREATE TABLE IF NOT EXISTS nifty_symbol_quotes(
            day TEXT, symbol TEXT, stamp TEXT, price REAL, PRIMARY KEY(day,stamp,symbol))""")
    completed = None
    next_poll = 0
    result = None
    while True:
        now = mc.now_ist()
        minute = now.replace(second=0, microsecond=0)
        if (mc.is_trading_day(now.date()) and "09:16" <= now.strftime("%H:%M") <= "16:00"
                and now.second >= 4 and completed != minute
                and completed != minute.replace(hour=15, minute=30)):
            try:
                day = str(now.date())
                samples = read_samples(day)
                with db.get_conn() as conn:
                    row = conn.execute("SELECT payload FROM nifty_paper WHERE day=?", (day,)).fetchone()
                saved = json.loads(row[0]) if row else {}
                result = snapshot(now, samples, saved.get("touch"), saved.get("retests"))
                # Restore observations already recorded this minute after restart.
                for position, threshold in open_floors(result):
                    restore_quotes(position, threshold, samples, result["asof"], now.strftime("%H:%M:%S"))
                save(day, result)
                completed = min(minute, minute.replace(hour=15, minute=30))
            except Exception:
                logging.exception("NIFTY paper refresh incomplete, retrying")
                time.sleep(10)
        if (completed == minute and minute.strftime("%H:%M") < "15:30"
                and time.monotonic() >= next_poll and (result.get("pending") or any(open_floors(result)))):
            try:
                observe(result, now)
                next_poll = time.monotonic() + 1
            except Exception:
                logging.exception("NIFTY floor quote unavailable")
                # Rebuild from committed samples if a write failed mid-update.
                completed = None
                time.sleep(5)
        time.sleep(0.5 if completed == minute else 2)


if __name__ == "__main__":
    main()
