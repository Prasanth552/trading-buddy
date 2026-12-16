"""Replay CH1 stock options in an isolated database. Run with PYTHONPATH=.

--folder contains messages.jsonl and candles.jsonl ([instrument, minute rows]
per line). Default fetches FYERS 5S bars, --minute uses the local comparison.
FYERS_CLIENT_ID and FYERS_ACCESS_TOKEN or FYERS_SECRET_KEY in private .env.
Authorization code is read from a hidden prompt. No trading service is started.
"""
import argparse
from datetime import date, datetime, timedelta
from getpass import getpass
import hashlib
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

import requests
from dotenv import dotenv_values

import config
from src.notify import ch1_paper as bot
from src.notify.ch1_rules import parse
from src.storage import db

IST = bot.mc.IST


def fetch(folder, day, instruments):
    env = dotenv_values(folder / ".env")
    client = env["FYERS_CLIENT_ID"]
    token = env.get("FYERS_ACCESS_TOKEN")
    if not token:
        code = env.get("FYERS_AUTH_CODE") or getpass("FYERS authorization code or redirect URL: ").strip()
        if "?" in code:
            code = parse_qs(urlparse(code).query)["auth_code"][0]
        digest = hashlib.sha256(f"{client}:{env['FYERS_SECRET_KEY']}".encode()).hexdigest()
        response = requests.post("https://api-t1.fyers.in/api/v3/validate-authcode",
                                 json={"grant_type": "authorization_code", "appIdHash": digest,
                                       "code": code}, timeout=15, allow_redirects=False)
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError(f"FYERS authentication failed ({payload.get('code')})")
    result = {}
    for row in instruments:
        expiry = bot._expiry_to_date(row["expiry"])
        symbol = (f"NSE:{row['asset_symbol']}{expiry:%y%b}"
                  f"{row['strike_price']:g}{row['instrument_type']}").upper()
        path = folder / f"{day}-{symbol[4:]}-5s.json"
        if path.exists():
            bars = json.loads(path.read_text())
        else:
            response = requests.get("https://api-t1.fyers.in/data/history",
                                    headers={"Authorization": f"{client}:{token}"},
                                    params=dict(symbol=symbol, resolution="5S", date_format=1,
                                                range_from=str(day), range_to=str(day), cont_flag=0),
                                    timeout=25, allow_redirects=False)
            data = response.json()
            bars = data.get("candles")
            if not bars:
                raise RuntimeError(f"{symbol}: FYERS returned no bars ({data.get('code')})")
            # FYERS may concatenate repeated session blocks for some symbols.
            # Keep one bar per timestamp, preferring the row with volume.
            dedup = {}
            for bar in bars:
                old = dedup.get(bar[0])
                if old is None or (bar[5] or 0) > (old[5] or 0):
                    dedup[bar[0]] = bar
            bars = sorted(dedup.values(), key=lambda bar: bar[0])
            path.write_text(json.dumps(bars))
        if path.exists():
            dedup = {}
            for bar in bars:
                old = dedup.get(bar[0])
                if old is None or (bar[5] or 0) > (old[5] or 0):
                    dedup[bar[0]] = bar
            bars = sorted(dedup.values(), key=lambda bar: bar[0])
        result[row["instrument_key"]] = bars
    return result


def events(day, messages, candles, seconds, path):
    """No interpolation. Alternative paths stress-test unknown OHLC ordering."""
    calls = {m["id"]: parse(m["text"]) for m in messages if parse(m["text"])}
    index = bot.index_contracts([r for r, _ in candles], day)
    starts = {}
    items = []
    for m in messages:
        stamp = datetime.fromisoformat(m["ts"]).astimezone(IST)
        if m["id"] in calls:
            contract = bot.resolve(calls[m["id"]], index)
            if not contract:
                raise ValueError(f"No exact contract for {m['id']}")
            starts[contract[1]] = stamp
        items.append((stamp, 0, m["id"], m))
    if len(starts) != len(calls) or not calls:
        raise ValueError("Expected one distinct contract per signal")
    for row, bars in candles:
        key = row["instrument_key"]
        if key not in starts:
            continue
        seen = set()
        for raw, o, h, l, c, volume, *_ in bars:
            stamp = (datetime.fromtimestamp(raw, IST) if isinstance(raw, (int, float))
                     else datetime.fromisoformat(raw).astimezone(IST))
            if stamp.date() != day or stamp.second % seconds or stamp in seen:
                raise ValueError(f"Invalid or duplicate candle {key} {stamp}")
            seen.add(stamp)
            if stamp < starts[key] or volume <= 0 or stamp.time() >= bot.time(15, 30):
                continue
            if not (0 < l <= min(o, c) <= max(o, c) <= h):
                raise ValueError(f"Invalid OHLC {key} {stamp}")
            points = {"close": [(seconds-1, c)], "open": [(0, o)],
                      "OHLC": [(0, o), (seconds//3, h), (2*seconds//3, l), (seconds-1, c)],
                      "OLHC": [(0, o), (seconds//3, l), (2*seconds//3, h), (seconds-1, c)]}[path]
            for offset, price in points:
                items.append((stamp + timedelta(seconds=offset), 1, key, price))
        if not seen or (seconds == 5 and not any(t.second for t in seen)):
            raise ValueError(f"Missing or wrong resolution for {key}")
    return sorted(items), index, calls


def replay(day, messages, candles, seconds, path):
    timeline, index, calls = events(day, messages, candles, seconds, path)
    with TemporaryDirectory() as tmp, patch.multiple(config, DATA_DIR=tmp, DB_PATH=tmp+"/replay.db"):
        bot.initialize()
        work = []
        for now, kind, key, value in timeline:
            if kind == 0:
                bot.record(key, now, value["text"], value["reply"], now)
            else:
                active = [w for w in work if w[1][1] == key]
                if not active:
                    continue
                tick = {"last_price": value, "last_trade_time": int(now.timestamp()*1000)}
                bot.apply_quotes(active, {key: tick}, lambda: now)
            work = bot.pending_work(index, now)
        with db.get_conn() as conn:
            rows = [dict(x) for x in conn.execute("""
                SELECT c.msg,c.sent,c.state,c.reason,t.symbol,t.qty,t.ts,t.price,t.ts_exit,
                       t.exit_price,t.charges,t.pnl,t.peak_price FROM ch1_calls c
                LEFT JOIN trades t ON t.id=c.trade_id ORDER BY c.msg""")]
        for r in rows:
            if r["msg"] in calls:
                r["symbol"] = calls[r["msg"]].symbol
        if any(r["state"] == "open" for r in rows):
            raise RuntimeError("Open position without exit data; refusing to report partial P&L")
        return dict(path=path, net=round(sum(r["pnl"] or 0 for r in rows), 2), results=rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, default=date(2026, 12, 16))
    parser.add_argument("--minute", action="store_true")
    parser.add_argument("--cached", action="store_true")
    args = parser.parse_args()
    folder, day = args.folder, args.day
    logging.getLogger("trading_buddy").setLevel(logging.WARNING)
    messages = [m for m in map(json.loads, (folder/"messages.jsonl").read_text().splitlines())
                if m["ts"][:10] == str(day)]
    candles = list(map(json.loads, (folder/"candles.jsonl").read_text().splitlines()))
    seconds = 60 if args.minute else 5
    if seconds == 5:
        cache = folder / f"{day}-fyers.json"
        if args.cached:
            data = json.loads(cache.read_text())
        else:
            data = fetch(folder, day, [r for r, _ in candles])
            cache.write_text(json.dumps(data))
        candles = [(r, data[r["instrument_key"]]) for r, _ in candles]
    reports = [replay(day, messages, candles, seconds, path) for path in ("close", "open", "OHLC", "OLHC")]
    output = dict(day=str(day), seconds=seconds, source="Upstox" if args.minute else "FYERS",
                  capital=config.CH1_CAPITAL, reports=reports)
    (folder/f"{day}-ch1-{seconds}s.json").write_text(json.dumps(output, indent=2))
    for report in reports:
        print(report["path"], report["net"])
        for r in report["results"]:
            print(r["symbol"], (r["ts"] or "")[11:19], r["price"], (r["ts_exit"] or "")[11:19],
                  r["exit_price"], r["reason"], r["pnl"])


if __name__ == "__main__":
    main()
