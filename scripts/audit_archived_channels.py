#!/usr/bin/env python3
"""Audit archived Telegram signal channels and replay resolvable index options.

This is read-only.  It exports the last N days of archived channel messages,
extracts signals with transparent regex fields, and (when FYERS credentials are
provided) checks each unique index-option contract against 5-second candles.

Run on the VM with the account-9087355125 Telegram session copied to a temporary
path.  No broker orders or Telegram messages are sent.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from telethon import TelegramClient
from telethon.tl.types import Channel

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc
MONTH_CODE = "123456789OND"
MONTHS = {name.lower(): i for i, name in enumerate(
    ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"), 1
)}
INDEXES = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}

STRIKE = r"(?:\d{1,3}(?:,\d{3})+|\d{4,6})"
CONTRACT_RE = re.compile(
    rf"(?P<strike>{STRIKE})\s*(?P<otype>CE|PE|CALL|PUT)\b|"
    rf"\b(?P<otype2>CE|PE|CALL|PUT)\s*(?P<strike2>{STRIKE})",
    re.I,
)
SYMBOL_RE = re.compile(
    r"\b(BANK\s*NIFTY|BANKNIFTY|NIFTY|SENSEX|FINNIFTY|MIDCAP\s*NIFTY|"
    r"MIDCPNIFTY|CRUDE\s*OIL|CRUDEOIL|GOLD|SILVER)\b", re.I,
)
NUMBER = r"(?:₹|RS\.?|INR\s*)?\d+(?:\.\d+)?"
ENTRY_RE = re.compile(
    rf"(?:ABOVE|LEVEL|NEAR|BUY\s+(?:ABOVE|LEVEL|NEAR|AT)|ENTRY\s*(?:PRICE)?|ENTER|AT|@)"
    rf"\s*[:=-]?\s*({NUMBER})"
    rf"(?:\s*(?:-|TO|–|—)\s*({NUMBER}))?", re.I,
)
SL_RE = re.compile(rf"(?:S/?L|STOP\s*LOSS|STOPLOSS|STOP)\s*[:=\-]{{0,2}}\s*({NUMBER})", re.I)
TARGET_RE = re.compile(
    r"(?:TARGETS?|TG(?:T|TS)?|TRGT)\s*[:=\-]{0,2}\s*(.*?)(?=\s+(?:S/?L|STOP\s*LOSS|STOPLOSS|STOP)\b|$)",
    re.I,
)
ACTION_RE = re.compile(r"\b(BUY|SELL|ABOVE|ENTRY|ENTER|CALL|PUT)\b", re.I)


def clean_number(value: str | None) -> float | None:
    if not value:
        return None
    value = re.sub(r"[^0-9.]", "", value)
    try:
        return float(value)
    except ValueError:
        return None


def parse_targets(raw: str | None) -> list[float]:
    if not raw:
        return []
    return [n for n in (clean_number(x) for x in re.findall(NUMBER, raw)) if n is not None]


def normalize_range(low: float | None, high: float | None) -> float | None:
    """Expand shorthand ranges such as 240-45 to 240-245."""
    if low is None or high is None or high >= low:
        return high
    high_text = str(int(high)) if float(high).is_integer() else str(high)
    low_int = int(low)
    digits = len(high_text.split(".", 1)[0])
    base = (low_int // (10 ** digits)) * (10 ** digits)
    candidate = base + int(high)
    while candidate < low:
        candidate += 10 ** digits
    return float(candidate)


def parse_signal(text: str) -> dict | None:
    """Extract signal fields without pretending follow-up price-only posts are signals."""
    raw = re.sub(r"\s+", " ", text or "").strip()
    if not raw:
        return None
    sm = SYMBOL_RE.search(raw)
    cm = CONTRACT_RE.search(raw)
    if not sm or not cm:
        return None
    strike = clean_number(cm.group("strike") or cm.group("strike2"))
    typ = (cm.group("otype") or cm.group("otype2") or "").upper()
    typ = {"CALL": "CE", "PUT": "PE"}.get(typ, typ)
    if strike is None or typ not in {"CE", "PE"}:
        return None
    em = ENTRY_RE.search(raw)
    slm = SL_RE.search(raw)
    tm = TARGET_RE.search(raw)
    has_action = bool(ACTION_RE.search(raw))
    # Require an entry/SL/target context.  A bare "NIFTY 25000 CE" watchlist
    # post is context, not an executable signal.
    if not (em or slm or tm) or not has_action:
        return None
    low = clean_number(em.group(1)) if em else None
    high = normalize_range(low, clean_number(em.group(2)) if em and em.group(2) else low)
    targets = parse_targets(tm.group(1)) if tm else []
    symbol = re.sub(r"\s+", "", sm.group(1).upper())
    if symbol == "MIDCAPNIFTY":
        symbol = "MIDCPNIFTY"
    if symbol == "CRUDEOIL":
        symbol = "CRUDEOIL"
    pattern = "entry-range" if em and em.group(2) else "entry-single" if em else "sl/target-only"
    entry_mode = None
    if em:
        if re.search(r"NEAR", raw, re.I):
            entry_mode = "near"
            pattern += "+near"
        elif re.search(r"LEVEL", raw, re.I):
            entry_mode = "level"
            pattern += "+level"
        elif re.search(r"ABOVE", raw, re.I):
            entry_mode = "above"
            pattern += "+above"
        elif "@" in raw:
            entry_mode = "at"
            pattern += "+at"
        else:
            entry_mode = "at"
    return {
        "symbol": symbol,
        "strike": strike,
        "option_type": typ,
        "entry_low": low,
        "entry_high": high,
        "entry_mode": entry_mode,
        "stop_loss": clean_number(slm.group(1)) if slm else None,
        "targets": targets,
        "pattern": pattern,
        "text_normalized": raw,
    }


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:80] or "channel"


async def export_messages(args: argparse.Namespace, out: Path) -> tuple[list[dict], list[dict]]:
    out.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(args.session, args.api_id, args.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram session is not authorized")
    me = await client.get_me()
    end = datetime.now(IST)
    start = end - timedelta(days=args.days)
    channels = []
    async for dialog in client.iter_dialogs():
        if isinstance(dialog.entity, Channel) and getattr(dialog, "folder_id", None) == 1:
            channels.append(dialog)
    if args.channel_ids:
        wanted = {int(x) for x in args.channel_ids.split(",") if x.strip()}
        channels = [d for d in channels if d.id in wanted]
    all_messages: list[dict] = []
    signals: list[dict] = []
    channel_rows = []
    for dialog in channels:
        channel = {"id": dialog.id, "name": dialog.name, "username": getattr(dialog.entity, "username", None)}
        messages = []
        async for message in client.iter_messages(dialog.entity):
            dt = message.date.astimezone(IST)
            if dt < start:
                break
            text = message.message or ""
            row = {"channel_id": dialog.id, "channel_name": dialog.name, "message_id": message.id,
                   "ts": dt.isoformat(timespec="seconds"), "text": text,
                   "reply_to": getattr(message.reply_to, "reply_to_msg_id", None),
                   "views": message.views, "forwards": message.forwards}
            messages.append(row)
            all_messages.append(row)
            parsed = parse_signal(text)
            if parsed:
                sig = {**row, **parsed}
                signals.append(sig)
        path = out / f"{slug(dialog.name)}-messages.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for row in reversed(messages):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        pattern_counts = Counter(x["pattern"] for x in signals if x["channel_id"] == dialog.id)
        channel_rows.append({**channel, "messages": len(messages),
                             "signals": sum(1 for x in signals if x["channel_id"] == dialog.id),
                             "patterns": dict(pattern_counts)})
    (out / "messages.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in all_messages) + "\n", encoding="utf-8")
    (out / "signals.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in signals) + "\n", encoding="utf-8")
    meta = {"account_id": me.id, "phone": me.phone, "window_start": start.isoformat(), "window_end": end.isoformat(),
            "channels": channel_rows, "messages": len(all_messages), "signals": len(signals)}
    (out / "export_summary.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    await client.disconnect()
    return all_messages, signals


def exchange_fyers(args: argparse.Namespace) -> str:
    if args.fyers_access_token:
        return args.fyers_access_token
    code = args.fyers_auth_code or os.getenv("FYERS_AUTH_CODE")
    secret = args.fyers_secret or os.getenv("FYERS_SECRET_KEY")
    if not code or not secret:
        return ""
    if "?" in code:
        code = parse_qs(urlparse(code).query).get("auth_code", [code])[0]
    digest = hashlib.sha256(f"{args.fyers_client_id}:{secret}".encode()).hexdigest()
    r = requests.post("https://api-t1.fyers.in/api/v3/validate-authcode",
                      json={"grant_type": "authorization_code", "appIdHash": digest, "code": code}, timeout=20)
    payload = r.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError(f"FYERS auth failed: {payload.get('code')} {payload.get('message')}")
    return token


def expiry_hint(text: str, day: date) -> date | None:
    lower = text.lower()
    if "tomorrow" in lower:
        return day + timedelta(days=1)
    names = "|".join(MONTHS)
    m = re.search(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(" + names + r")\b", lower)
    if not m:
        return None
    year = day.year
    month = MONTHS[m.group(2)]
    if month < day.month - 6:
        year += 1
    elif month > day.month + 6:
        year -= 1
    try:
        return date(year, month, int(m.group(1)))
    except ValueError:
        return None


def fyers_symbols(symbol: str, strike: int, typ: str, day: date, hinted_expiry: date | None = None) -> list[str]:
    if symbol not in INDEXES:
        return []
    exchange = "BSE" if symbol == "SENSEX" else "NSE"
    out = []
    expiry_weekday = {"NIFTY": 1, "BANKNIFTY": 2, "SENSEX": 3}.get(symbol, 3)
    # The nearest weekly expiry is overwhelmingly the contract used by free
    # intraday calls.  Try that expiry and the next three weekly expiries,
    # followed by the monthly encoding. This keeps the FYERS audit bounded.
    first = hinted_expiry or (day + timedelta(days=(expiry_weekday - day.weekday()) % 7))
    if first < day:
        first += timedelta(days=7)
    for n in range(4):
        exp = first + timedelta(days=7 * n)
        code = f"{exp:%y}{MONTH_CODE[exp.month - 1]}{exp:%d}"
        out.append(f"{exchange}:{symbol}{code}{strike}{typ}")
    out.append(f"{exchange}:{symbol}{first:%y%b}{strike}{typ}".upper())
    return list(dict.fromkeys(out))


def fetch_candles(symbol: str, day: date, client: str, token: str, cache: Path) -> tuple[str | None, list[list]]:
    key = f"{day.isoformat()}-{symbol.replace(':', '_')}-5s.json"
    path = cache / key
    miss = cache / (key + ".miss")
    if path.exists():
        return symbol, json.loads(path.read_text())
    if miss.exists():
        return None, []
    r = requests.get("https://api-t1.fyers.in/data/history",
                     headers={"Authorization": f"{client}:{token}"},
                     params={"symbol": symbol, "resolution": "5S", "date_format": 1,
                             "range_from": str(day), "range_to": str(day), "cont_flag": 0}, timeout=30)
    try:
        data = r.json()
    except Exception:
        return None, []
    raw = data.get("candles") or []
    if not raw:
        cache.mkdir(parents=True, exist_ok=True)
        miss.touch()
        return None, []
    dedup = {row[0]: row for row in raw}
    rows = sorted(dedup.values(), key=lambda x: x[0])
    cache.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows), encoding="utf-8")
    return symbol, rows


UNDERLYING_SYMBOLS = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX",
}


def _fyers_get(path: str, params: dict, client: str, token: str) -> dict:
    r = requests.get("https://api-t1.fyers.in/data" + path,
                     headers={"Authorization": f"{client}:{token}"}, params=params, timeout=30)
    payload = r.json()
    if payload.get("s") not in {"ok", "no_data"}:
        raise RuntimeError(f"FYERS {path} failed: {payload.get('code')} {payload.get('message')}")
    return payload


def official_expiries(underlying: str, start: date, end: date, client: str, token: str, cache: Path) -> list[date]:
    key = f"expiry-{underlying}-{start}-{end}.json"
    path = cache / key
    if path.exists():
        return [date.fromisoformat(x) for x in json.loads(path.read_text())]
    payload = _fyers_get("/history/fno/expired/expiry-dates", {
        "symbol": UNDERLYING_SYMBOLS[underlying], "range_from": str(start), "range_to": str(end), "date_format": 1,
    }, client, token)
    values = payload.get("data", {}).get("expiry_dates", {}).get("options", [])
    dates = sorted({date.fromisoformat(x) for x in values})
    cache.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([x.isoformat() for x in dates]))
    return dates


def official_contracts(underlying: str, expiry: date, client: str, token: str, cache: Path) -> list[str]:
    key = f"contracts-{underlying}-{expiry}.json"
    path = cache / key
    if path.exists():
        return json.loads(path.read_text())
    payload = _fyers_get("/history/fno/expired/underlying-symbols", {
        "symbol": UNDERLYING_SYMBOLS[underlying], "expiry_date": str(expiry),
    }, client, token)
    values = payload.get("data", {}).get("contracts", {}).get("options", [])
    cache.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values))
    return values


def resolve_official_contract(sig: dict, expiries: list[date], client: str, token: str, cache: Path) -> tuple[date | None, str | None]:
    if not expiries:
        return None, None
    day = date.fromisoformat(sig["ts"][:10])
    hint = expiry_hint(sig.get("text_normalized", ""), day)
    if hint:
        candidates = sorted(expiries, key=lambda x: abs((x - hint).days))
    else:
        future = [x for x in expiries if x >= day]
        candidates = future or expiries[-3:]
    suffix = f"{int(sig['strike'])}{sig['option_type']}"
    for expiry in candidates[:4]:
        options = official_contracts(sig["symbol"], expiry, client, token, cache)
        matches = [x for x in options if x.upper().endswith(suffix.upper())]
        if matches:
            return expiry, matches[0]
    return None, None


def fetch_expired_candles(symbol: str, day: date, client: str, token: str, cache: Path) -> tuple[str | None, list[list]]:
    key = f"expired-{day.isoformat()}-{symbol.replace(':', '_')}-5s.json"
    path = cache / key
    miss = cache / (key + ".miss")
    if path.exists():
        return symbol, json.loads(path.read_text())
    if miss.exists():
        return None, []
    try:
        payload = _fyers_get("/history/fno/expired/historical-data", {
            "symbol": symbol, "resolution": "5S", "date_format": 1,
            "range_from": str(day), "range_to": str(day), "include_oi": 0, "include_greeks": 0,
        }, client, token)
    except Exception:
        cache.mkdir(parents=True, exist_ok=True)
        miss.touch()
        return None, []
    rows = payload.get("candles") or []
    cache.mkdir(parents=True, exist_ok=True)
    if not rows:
        miss.touch()
        return None, []
    rows = sorted({row[0]: row for row in rows}.values(), key=lambda x: x[0])
    path.write_text(json.dumps(rows), encoding="utf-8")
    return symbol, rows


def replay(signal: dict, bars: list[list]) -> dict:
    entry = signal.get("entry_low")
    stop = signal.get("stop_loss")
    targets = signal.get("targets") or []
    if not bars or entry is None:
        return {"outcome": "no-data"}
    start_ts = datetime.fromisoformat(signal["ts"]).timestamp()
    rows = [x for x in bars if x[0] >= start_ts]
    if not rows:
        return {"outcome": "no-bars-after-signal"}
    triggered = None
    for row in rows:
        if row[2] >= entry:
            triggered = row
            break
    if triggered is None:
        return {"outcome": "not-triggered", "max_high": max(x[2] for x in rows)}
    entry_ts = triggered[0]
    after = [x for x in rows if x[0] >= entry_ts]
    max_high = max(x[2] for x in after)
    first_target = targets[0] if targets else None
    stop_ts = target_ts = None
    ambiguous = False
    for row in after:
        hi, lo = row[2], row[3]
        hit_t = first_target is not None and hi >= first_target
        hit_s = stop is not None and lo <= stop
        if hit_t and hit_s:
            ambiguous = True
        if target_ts is None and hit_t:
            target_ts = row[0]
        if stop_ts is None and hit_s:
            stop_ts = row[0]
        if target_ts is not None or stop_ts is not None:
            break
    if target_ts is not None and (stop_ts is None or target_ts <= stop_ts):
        outcome = "target-first" if not ambiguous else "same-bar-ambiguous"
    elif stop_ts is not None:
        outcome = "stop-first"
    else:
        outcome = "open-at-eod"
    return {"outcome": outcome, "trigger_ts": datetime.fromtimestamp(triggered[0], IST).isoformat(timespec="seconds"),
            "trigger_price": entry, "max_high": max_high, "first_target": first_target,
            "bars_after": len(after), "ambiguous": ambiguous}


def run_replay(signals: list[dict], args: argparse.Namespace, out: Path) -> list[dict]:
    token = exchange_fyers(args)
    if not token:
        return []
    client = args.fyers_client_id
    cache = out / "fyers_cache"
    unique = {}
    for sig in signals:
        if sig["symbol"] in INDEXES and sig.get("entry_low") is not None:
            key = (sig["channel_id"], sig["message_id"], sig["symbol"], int(sig["strike"]), sig["option_type"], sig["ts"][:10])
            unique[key] = sig
    results = []
    expiry_cache: dict[str, list[date]] = {}
    end_date = min(date.today() - timedelta(days=1), max(date.fromisoformat(s["ts"][:10]) for s in unique.values()))
    start_date = min(date.fromisoformat(s["ts"][:10]) for s in unique.values())
    for underlying in {s["symbol"] for s in unique.values()}:
        if underlying in UNDERLYING_SYMBOLS:
            expiry_cache[underlying] = official_expiries(underlying, start_date, end_date, client, token, cache)
    for i, sig in enumerate(unique.values(), 1):
        day = date.fromisoformat(sig["ts"][:10])
        found = None
        expiry, fsym = resolve_official_contract(sig, expiry_cache.get(sig["symbol"], []), client, token, cache)
        if fsym:
            fsym, bars = fetch_expired_candles(fsym, day, client, token, cache)
            if bars:
                found = (expiry, fsym, bars)
        result = {"channel_id": sig["channel_id"], "channel_name": sig["channel_name"], "message_id": sig["message_id"],
                  "ts": sig["ts"], "signal": f"{sig['symbol']} {int(sig['strike'])} {sig['option_type']}",
                  "entry_low": sig.get("entry_low"), "stop_loss": sig.get("stop_loss"), "targets": sig.get("targets", [])}
        if found:
            result["expiry_date"] = found[0].isoformat() if found[0] else None
            result["fyers_symbol"] = found[1]
            result.update(replay(sig, found[2]))
        else:
            result["outcome"] = "contract-unresolved"
        results.append(result)
        if i % 25 == 0:
            print(f"FYERS replay {i}/{len(unique)}", flush=True)
    (out / "candle_replay.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


def write_report(out: Path, meta: dict, signals: list[dict], replay_rows: list[dict]) -> None:
    by_channel = defaultdict(list)
    for s in signals:
        by_channel[s["channel_id"]].append(s)
    replay_by = defaultdict(list)
    for row in replay_rows:
        replay_by[row["channel_id"]].append(row)
    lines = ["# Archived Telegram Signal Audit", "", f"Window: `{meta['window_start']}` to `{meta['window_end']}` (IST)",
             f"Account: `{meta['account_id']}`", "", "## Channel summary", "", "| Channel | Messages | Parsed signals | Candle rows | Target-first | Stop-first | Not triggered | Unresolved |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for ch in meta["channels"]:
        rows = replay_by[ch["id"]]
        counts = Counter(r.get("outcome") for r in rows)
        lines.append(f"| {ch['name']} (`{ch['id']}`) | {ch['messages']} | {ch['signals']} | {len(rows)} | {counts['target-first']} | {counts['stop-first']} | {counts['not-triggered']} | {counts['contract-unresolved']} |")
    lines += ["", "## Parsing notes", "", "Signals are counted only when a message contains an index/commodity symbol, a strike plus CE/PE, an action word, and at least one entry/SL/target field. Price-only follow-ups are excluded.", "", "## Regex patterns", ""]
    patterns = Counter(s["pattern"] for s in signals)
    for p, n in patterns.most_common():
        lines.append(f"- `{p}`: {n}")
    lines += ["", "## Candle methodology", "", "For resolvable index options, FYERS 5-second bars are queried using candidate weekly/monthly contract encodings. Trigger is the first bar high at or above entry-low after the Telegram timestamp. Stop/target ordering is reported with same-bar ambiguity called out. `contract-unresolved` means FYERS did not return a candle series for any generated expiry; it is not a win or loss.", "", "## Examples"]
    for ch in meta["channels"]:
        examples = by_channel[ch["id"]][:3]
        if examples:
            lines += [f"", f"### {ch['name']}"]
            for s in examples:
                lines.append(f"- `{s['ts']}` `{s['symbol']} {int(s['strike'])} {s['option_type']}` entry `{s.get('entry_low')}` SL `{s.get('stop_loss')}` targets `{s.get('targets')}` — {s['text_normalized'][:180]}")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def main_async(args: argparse.Namespace) -> None:
    out = Path(args.output_dir).expanduser()
    if args.reparse_from:
        source = Path(args.reparse_from).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        messages = [json.loads(line) for line in (source / "messages.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        signals = []
        for row in messages:
            parsed = parse_signal(row.get("text", ""))
            if parsed:
                signals.append({**row, **parsed})
        meta = json.loads((source / "export_summary.json").read_text(encoding="utf-8"))
        meta["signals"] = len(signals)
        for channel in meta.get("channels", []):
            channel_signals = [s for s in signals if s["channel_id"] == channel["id"]]
            channel["signals"] = len(channel_signals)
            channel["patterns"] = dict(Counter(s["pattern"] for s in channel_signals))
        (out / "signals.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in signals) + "\n", encoding="utf-8")
        (out / "export_summary.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    elif args.reuse_export:
        messages = []
        signals = [json.loads(line) for line in (out / "signals.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    else:
        messages, signals = await export_messages(args, out)
    meta = json.loads((out / "export_summary.json").read_text())
    replay_rows = run_replay(signals, args, out) if args.replay else []
    if replay_rows:
        meta["replay_rows"] = len(replay_rows)
        (out / "export_summary.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    write_report(out, meta, signals, replay_rows)
    print(json.dumps({"output": str(out), "messages": len(messages), "signals": len(signals), "replay_rows": len(replay_rows)}, indent=2))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--session", required=True)
    p.add_argument("--api-id", type=int, required=True)
    p.add_argument("--api-hash", required=True)
    p.add_argument("--days", type=int, default=45)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--channel-ids", default="")
    p.add_argument("--replay", action="store_true")
    p.add_argument("--reuse-export", action="store_true", help="reuse messages/signals already exported to output-dir")
    p.add_argument("--reparse-from", default="", help="reparse an existing messages.jsonl export with the current regexes")
    p.add_argument("--fyers-client-id", default="VI9X1PBPCK-200")
    p.add_argument("--fyers-secret", default=os.getenv("FYERS_SECRET_KEY", ""))
    p.add_argument("--fyers-auth-code", default=os.getenv("FYERS_AUTH_CODE", ""))
    p.add_argument("--fyers-access-token", default=os.getenv("FYERS_ACCESS_TOKEN", ""))
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
