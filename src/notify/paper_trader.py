"""Paper trading bot for the free Telegram channel.

Listens to "Banknifty and nifty premium calls" (same as CH6),
simulates trades using live LTP data (no real orders),
writes to the main trades DB with channel='paper' so the
channel dashboard (port 8001) shows them.

Run:  python -m src.notify.paper_trader
Env:  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL6_ID
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time as _time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

import config
from src.storage import db
from src.utils.logging import get_logger

log = get_logger("paper_trader")

IST = ZoneInfo(config.TIMEZONE)

# ---------------------------------------------------------------------------
# Signal types
# ---------------------------------------------------------------------------
@dataclass
class ParsedSignal:
    action: str
    symbol: str
    strike: float
    option_type: str
    trigger_price: float
    stop_loss: float
    targets: list[float]
    entry_low: float = 0.0
    entry_high: float = 0.0


# ---------------------------------------------------------------------------
# Signal parser (same as CH6)
# ---------------------------------------------------------------------------
def parse_signal(text: str) -> ParsedSignal | None:
    clean = text.replace("**", "").replace("__", "").replace("*", "").strip()
    clean = re.sub(r'[^\x00-\x7F]+', ' ', clean).strip()
    clean = re.sub(r'\s+', ' ', clean)

    if len(clean) < 10:
        return None

    upper = clean.upper()

    if any(kw in upper for kw in (
        "TRIGGERED", "TARGET ACHIEVED", "TARGETS ACHIEVED", "DONE FOR THE DAY",
        "PREMIUM PERFORMANCE", "PROFIT", "LOSS", "RESULT", "BOOKED",
    )):
        return None

    sym_m = re.search(r'(SENSEX|NIFTY|BANKNIFTY|BANK\s*NIFTY)\s+(\d+)\s*(CE|PE)', upper)
    if not sym_m:
        return None

    symbol_raw = sym_m.group(1).replace(" ", "")
    strike = float(sym_m.group(2))
    option_type = sym_m.group(3)

    if symbol_raw == "SENSEX" and strike < 10000:
        strike *= 10
    elif symbol_raw in ("NIFTY", "BANKNIFTY") and strike < 10000:
        strike *= 10

    entry_m = re.search(r'@\s*(\d+)\s*[-–]\s*(\d+)', upper)
    if not entry_m:
        entry_m2 = re.search(r'@\s*(\d+)', upper)
        if entry_m2:
            v = int(entry_m2.group(1))
            entry_low = v
            entry_high = v + 10
        else:
            return None
    else:
        v1 = int(entry_m.group(1))
        v2 = int(entry_m.group(2))
        if v2 < v1:
            digits = len(entry_m.group(2))
            base = v1 // (10 ** digits) * (10 ** digits)
            entry_high = base + v2
            if entry_high <= v1:
                entry_high = v1 + v2
            entry_low = v1
        else:
            entry_low = v1
            entry_high = v2

    trigger = (entry_low + entry_high) / 2.0

    # Paper-channel risk rule: fixed 30-point SL, independent of the channel's
    # displayed SL text.  Targets use the same 30-point ladder.
    sl = round(trigger - 30, 2)

    # Paper-channel ladder: fixed +30-point target steps.  After each target
    # the exact target becomes the trailing SL; no rupee-floor calculation is
    # applied to this channel.
    step = 30
    targets = [round(trigger + step * n) for n in range(1, 6)]

    return ParsedSignal(
        action="BUY",
        symbol=symbol_raw,
        strike=strike,
        option_type=option_type,
        trigger_price=round(trigger, 2),
        stop_loss=sl,
        targets=targets,
        entry_low=float(entry_low),
        entry_high=float(entry_high),
    )


# ---------------------------------------------------------------------------
# Charges
# ---------------------------------------------------------------------------
def _calc_charges(entry: float, exit_p: float, qty: int) -> float:
    buy_to = entry * qty
    sell_to = exit_p * qty
    total_to = buy_to + sell_to
    brokerage = 40.0
    stt = sell_to * 0.001
    exchange_txn = total_to * 0.000495
    gst = (brokerage + exchange_txn) * 0.18
    return round(brokerage + stt + exchange_txn + gst + total_to * 0.000001 + buy_to * 0.00003, 2)


# ---------------------------------------------------------------------------
# Instrument resolution
# ---------------------------------------------------------------------------
_instrument_index: dict[str, list[tuple]] = {}
_instrument_index_date: str | None = None


def _build_instrument_index(instruments: list) -> None:
    global _instrument_index, _instrument_index_date
    today = datetime.now(IST).date()
    today_str = today.isoformat()

    idx: dict[str, list[tuple]] = {}
    for inst in instruments:
        seg = inst.get("segment", "")
        if seg not in ("NSE_FO", "BSE_FO"):
            continue
        sym = (inst.get("asset_symbol") or "").upper()
        ot = inst.get("instrument_type", "")
        sp = inst.get("strike_price")
        if not sym or not ot or sp is None:
            continue
        exp_str = inst.get("expiry")
        try:
            if isinstance(exp_str, (int, float)):
                from datetime import timezone
                exp = datetime.fromtimestamp(exp_str / 1000, tz=timezone.utc).date()
            elif "T" in str(exp_str):
                exp = datetime.fromisoformat(str(exp_str)).date()
            else:
                exp = datetime.strptime(str(exp_str)[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if exp < today:
            continue
        key = f"{sym}|{float(sp)}|{ot}"
        idx.setdefault(key, []).append((exp, inst))

    for v in idx.values():
        v.sort(key=lambda x: x[0])

    _instrument_index = idx
    _instrument_index_date = today_str
    log.info("Instrument index built: %d keys", len(idx))


def _resolve_option(symbol: str, strike: float, option_type: str):
    today_str = datetime.now(IST).date().isoformat()
    if _instrument_index_date != today_str or not _instrument_index:
        from src.broker.upstox_client import load_fo_instruments
        instruments = load_fo_instruments()
        _build_instrument_index(instruments)
        del instruments

    sym = symbol.replace(" ", "").upper()
    idx_key = f"{sym}|{strike}|{option_type}"
    candidates = _instrument_index.get(idx_key, [])
    if not candidates:
        return None, 1
    chosen = candidates[0][1]
    lot_size = int(chosen.get("lot_size", 1)) or 1
    return chosen, lot_size


# ---------------------------------------------------------------------------
# Paper trade execution — writes to main trades DB with channel='paper'
# ---------------------------------------------------------------------------
_execute_lock = threading.Lock()

MAX_DAILY_LOSS = 4000
MAX_DAILY_PROFIT = 3000


def _todays_pnl() -> float:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) as total FROM trades "
            "WHERE channel = 'paper' AND ts LIKE ? AND status LIKE 'CLOSED%'",
            (today_str + "%",)
        ).fetchone()
    return row["total"]


def _execute_signal(sig: ParsedSignal, msg_text: str) -> dict:
    with _execute_lock:
        pnl = _todays_pnl()
        if pnl >= MAX_DAILY_PROFIT:
            log.info("DAILY PROFIT TARGET: ₹%.0f >= ₹%d", pnl, MAX_DAILY_PROFIT)
            return {"placed": False, "reason": f"Daily profit target reached: ₹{pnl:+,.0f}"}

        if pnl <= -MAX_DAILY_LOSS:
            log.info("DAILY LOSS CAP: ₹%.0f <= -₹%d", pnl, MAX_DAILY_LOSS)
            return {"placed": False, "reason": f"Daily loss cap hit: ₹{pnl:+,.0f}"}

        inst, lot_size = _resolve_option(sig.symbol, sig.strike, sig.option_type)
        if not inst:
            return {"placed": False, "reason": "Instrument not found"}

        ikey = inst.get("instrument_key", "")

        from src.broker.upstox_data import UpstoxData
        ud = UpstoxData()
        ltp = None
        for attempt in range(3):
            try:
                ltp_data = ud._get("/v2/market-quote/ltp",
                                   params={"instrument_key": ikey}).get("data", {})
                for item in ltp_data.values():
                    ltp = item.get("last_price")
                    break
                if ltp:
                    break
            except Exception as e:
                log.warning("LTP fetch attempt %d failed: %s", attempt + 1, e)
                if attempt < 2:
                    import time; time.sleep(3)
        if not ltp:
            return {"placed": False, "reason": "LTP fetch failed after 3 attempts"}

        if not ltp:
            return {"placed": False, "reason": "No LTP available"}

        # This channel is intentionally momentum-oriented.  Do not discard a
        # valid call when its premium has already moved beyond the advertised
        # entry band; enter at the current quote and retain the channel SL and
        # targets.  The late-entry marker makes the decision visible in logs.
        late_entry = ltp > sig.entry_high
        if late_entry:
            log.info("LATE ENTRY: LTP %.2f above entry range %.0f-%.0f; taking current quote",
                     ltp, sig.entry_low, sig.entry_high)

        entry_price = ltp
        qty = lot_size
        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
        sym_display = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"

        # Risk/target distances are measured from the actual fill, especially
        # for momentum entries above the advertised range.
        step = 30.0
        effective_sl = round(entry_price - step, 2)
        effective_targets = [round(entry_price + step * n, 2) for n in range(1, 6)]
        targets_remaining = ",".join(str(t) for t in effective_targets[1:])

        with db.get_conn() as conn:
            conn.execute(
                """INSERT INTO trades
                (symbol, price, qty, stop_price, target_price, targets_remaining,
                 status, side, broker_key, channel, ts)
                VALUES (?, ?, ?, ?, ?, ?, 'OPEN', 'BUY', ?, 'paper', ?)""",
                (sym_display, entry_price, qty, effective_sl,
                 effective_targets[0], targets_remaining, ikey, now_str)
            )

        log.info("PAPER TRADE: %s entry=%.2f SL=%.2f TGT1=%.2f qty=%d",
                 sym_display, entry_price, effective_sl, effective_targets[0], qty)

        return {"placed": True, "entry": entry_price, "qty": qty, "late_entry": late_entry}


# ---------------------------------------------------------------------------
# Position monitor via LTP polling
# ---------------------------------------------------------------------------
async def _monitor_positions():
    await asyncio.sleep(1)
    while True:
        await asyncio.sleep(2)
        try:
            with db.get_conn() as conn:
                rows = conn.execute(
                    "SELECT id, symbol, price, qty, stop_price, target_price, "
                    "broker_key, targets_remaining FROM trades "
                    "WHERE status = 'OPEN' AND channel = 'paper' AND broker_key IS NOT NULL"
                ).fetchall()

            if not rows:
                continue

            keys = {r["broker_key"]: dict(r) for r in rows}
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = {}
            for attempt in range(3):
                try:
                    ltp_data = ud._get("/v2/market-quote/ltp",
                                       params={"instrument_key": ",".join(keys)}).get("data", {})
                    if ltp_data:
                        break
                except Exception as e:
                    log.warning("Monitor LTP attempt %d failed: %s", attempt + 1, e)
                    await asyncio.sleep(3)

            if not ltp_data:
                continue

            for item in ltp_data.values():
                ikey = item.get("instrument_token", "")
                ltp = item.get("last_price")
                if not ltp or ikey not in keys:
                    continue
                trade = keys[ikey]
                tid = trade["id"]
                entry = trade["price"]
                qty = trade["qty"]

                # SL check
                if ltp <= trade["stop_price"]:
                    _close_paper_trade(tid, trade["stop_price"], "CLOSED_SL", entry, qty)
                    log.info("SL HIT #%d %s at %.2f", tid, trade["symbol"], trade["stop_price"])
                    continue

                # Target trailing
                if trade["target_price"] and ltp >= trade["target_price"]:
                    remaining = trade["targets_remaining"] or ""
                    if remaining:
                        next_tgts = [float(t) for t in remaining.split(",") if t.strip()]
                        new_sl = trade["target_price"]
                        if next_tgts:
                            new_tgt = next_tgts.pop(0)
                            new_remaining = ",".join(str(t) for t in next_tgts) if next_tgts else None
                            with db.get_conn() as conn:
                                conn.execute(
                                    "UPDATE trades SET stop_price=?, target_price=?, targets_remaining=? WHERE id=?",
                                    (new_sl, new_tgt, new_remaining, tid))
                            log.info("TGT TRAIL #%d %s: SL->%.0f TGT->%.0f", tid, trade["symbol"], new_sl, new_tgt)
                        else:
                            _close_paper_trade(tid, ltp, "CLOSED_TGT", entry, qty)
                            log.info("ALL TGT #%d %s at %.2f", tid, trade["symbol"], ltp)
                    else:
                        _close_paper_trade(tid, ltp, "CLOSED_TGT", entry, qty)

        except Exception as e:
            log.warning("Monitor error: %s", e, exc_info=True)


def _close_paper_trade(tid, exit_price, status, entry_price, qty):
    gross = (exit_price - entry_price) * qty
    charges = _calc_charges(entry_price, exit_price, qty)
    net = round(gross - charges, 2)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE trades SET exit_price=?, status=?, pnl=?, ts_exit=? WHERE id=?",
            (exit_price, status, net, now_str, tid)
        )


# ---------------------------------------------------------------------------
# EOD squareoff
# ---------------------------------------------------------------------------
async def _eod_squareoff():
    while True:
        now = datetime.now(IST)
        target = now.replace(hour=15, minute=20, second=0, microsecond=0)
        if now >= target:
            from datetime import timedelta
            target += timedelta(days=1)
        wait = (target - now).total_seconds()
        await asyncio.sleep(max(wait, 60))

        now = datetime.now(IST)
        if now.hour == 15 and 20 <= now.minute <= 25:
            with db.get_conn() as conn:
                rows = conn.execute(
                    "SELECT id, symbol, price, qty FROM trades WHERE status = 'OPEN' AND channel = 'paper'"
                ).fetchall()
            for r in rows:
                _close_paper_trade(r["id"], r["price"], "CLOSED_EOD", r["price"], r["qty"])
                log.info("EOD squareoff #%d %s", r["id"], r["symbol"])


# ---------------------------------------------------------------------------
# Telegram listener
# ---------------------------------------------------------------------------
async def _telegram_loop():
    from telethon import TelegramClient, events

    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]
    channel_id = int(os.environ.get("SIGNAL_CHANNEL6_ID", "4472645733"))

    session_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "..", "data", "telegram_paper.session")

    client = TelegramClient(session_path, api_id, api_hash)
    await client.start()
    log.info("Telegram connected")

    try:
        entity = await client.get_entity(channel_id)
        log.info("Listening to channel: %s (id=%d)", getattr(entity, "title", "?"), channel_id)
    except Exception as e:
        log.error("Could not resolve channel %d: %s", channel_id, e)
        return

    @client.on(events.NewMessage(chats=entity))
    async def handler(event):
        text = event.raw_text or ""
        if not text.strip():
            return

        sig = parse_signal(text)
        if sig:
            sym_display = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"
            log.info("Signal parsed: %s entry=%.0f-%.0f SL=%.0f TGT=%s",
                     sym_display, sig.entry_low, sig.entry_high, sig.stop_loss, sig.targets)
            # LTP lookup, instrument resolution and SQLite writes are blocking.
            # Keep Telethon's event loop free so later signals are not missed.
            result = await asyncio.to_thread(_execute_signal, sig, text[:300])
            log.info("Result: %s", result)

    asyncio.create_task(_monitor_positions())
    asyncio.create_task(_eod_squareoff())

    log.info("Paper trader running — trades visible on dashboard :8001 under PAPER tab")
    await client.run_until_disconnected()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    db.init_db()
    asyncio.run(_telegram_loop())


if __name__ == "__main__":
    main()
