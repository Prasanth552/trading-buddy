"""Public paper-signal publisher for Market Pulse - Free Practice Signal.

This process only reads paper state and posts sanitized lifecycle messages. It
does not place orders, modify trades, or reuse the CH3 listener's execution
path. Telegram authentication uses the dedicated account-2 session.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import config
from src.storage import db
from src.utils.logging import get_logger

load_dotenv()
log = get_logger("free_signal_publisher")
IST = ZoneInfo(config.TIMEZONE)
DISCLAIMER = (
    "Research-based recommendation for informational purposes only. Markets are "
    "subject to risks and there is no assurance of returns. Investors should make "
    "decisions based on their own risk profile and objectives."
)
CHANNEL_TITLE = "GREENS - Free Nifty Practice Signals"
POLL_SECONDS = float(os.getenv("FREE_SIGNAL_POLL_SECONDS", "2"))
MORNING_QUOTES = (
    "Discipline protects capital. Patience protects decisions. Avoid overtrading.",
    "A good trader waits for a clear setup and accepts that no trade is also a decision.",
    "Protect your capital first. Consistent process matters more than one exciting trade.",
    "Patience gives the setup time to prove itself. Discipline keeps risk under control.",
)


def _now() -> str:
    return datetime.now(IST).strftime("%d %b %Y %H:%M:%S IST")


def _money(value: Any) -> str:
    try:
        amount = float(value)
        return f"-₹{abs(amount):,.2f}" if amount < 0 else f"₹{amount:,.2f}"
    except (TypeError, ValueError):
        return "₹—"


def _index(value: Any) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def _lots(qty: Any) -> int:
    try:
        return max(1, round(float(qty) / 65))
    except (TypeError, ValueError):
        return 1


def _ensure_state_table() -> None:
    with db.get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS free_signal_posts (
                source_key TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                state_hash TEXT NOT NULL,
                telegram_message_id INTEGER,
                posted_at TEXT NOT NULL
            )
        """)


def _hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _already_posted(source_key: str, state_hash: str) -> bool:
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT state_hash FROM free_signal_posts WHERE source_key=?",
            (source_key,),
        ).fetchone()
    return bool(row and row["state_hash"] == state_hash)


def _record_post(source_key: str, source_kind: str, state_hash: str, message_id: int) -> None:
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO free_signal_posts
               (source_key,source_kind,state_hash,telegram_message_id,posted_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(source_key) DO UPDATE SET
                 state_hash=excluded.state_hash,
                 telegram_message_id=excluded.telegram_message_id,
                 posted_at=excluded.posted_at""",
            (source_key, source_kind, state_hash, message_id, _now()),
        )


def _parent_message_id(source_key: str) -> int | None:
    if source_key.startswith("nifty:"):
        parts = source_key.split(":")
        parent = ":".join(parts[:3]) + ":entry"
    elif source_key.startswith("cepe:"):
        parent = source_key.split(":")[0] + ":" + source_key.split(":")[1] + ":entry"
    else:
        return None
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT telegram_message_id FROM free_signal_posts WHERE source_key=?",
            (parent,),
        ).fetchone()
    return int(row["telegram_message_id"]) if row and row["telegram_message_id"] else None


def _header(kind: str) -> str:
    return "FREE PAPER SIGNAL\n\n"


def _footer() -> str:
    return ""


def format_morning_message(day: str) -> str:
    quote = MORNING_QUOTES[datetime.fromisoformat(day).toordinal() % len(MORNING_QUOTES)]
    return ("🌅 GOOD MORNING · MARKET PULSE\n\n"
            f"{quote}\n\n"
            "Today’s reminder: follow the plan, respect risk and avoid overtrading."
            + _footer())


def format_daily_summary(day: str, trades: list[dict[str, Any]]) -> str:
    total = sum(float(t.get("pnl") or t.get("net") or 0) for t in trades)
    wins = sum(float(t.get("pnl") or t.get("net") or 0) > 0 for t in trades)
    losses = sum(float(t.get("pnl") or t.get("net") or 0) < 0 for t in trades)
    tone = ("Tough session, buddy. We will recover in tomorrow’s session. "
            "Stay disciplined and avoid overtrading." if total < 0 else
            "Good session. Protect the process and stay disciplined tomorrow.")
    lines = [
        "DAILY SUMMARY",
        "",
        f"Date: {day}",
        f"Trades: {len(trades)}",
        f"Wins: {wins} | Losses: {losses}",
        f"Total paper P&L: {_money(total)}",
        "",
        tone,
    ]
    return "\n".join(lines)


def _today_summary_trades(day: str) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    with db.get_conn() as conn:
        row = conn.execute("SELECT payload FROM nifty_paper WHERE day=?", (day,)).fetchone()
        if row:
            payload = json.loads(row["payload"])
            for trade in payload.get("nifty_floor_2k") or []:
                trades.append({"net": trade.get("net", 0)})
        rows = conn.execute(
            "SELECT pnl FROM trades WHERE channel='cepe' AND ts LIKE ?", (day + "%",)
        ).fetchall()
        trades.extend({"pnl": row["pnl"] or 0} for row in rows)
    return trades


def format_nifty_event(day: str, index: int, trade: dict[str, Any], event: str) -> str:
    symbol = str(trade.get("symbol", "NIFTY"))
    entry = _money(trade.get("buy"))
    stop = _index(trade.get("stop"))
    if event == "ENTRY":
        body = (f"{_header('NIFTY 1m')}"
                f"{symbol}\nLots: {_lots(trade.get('qty'))}\nEntry: {entry}\n"
                f"Stop-loss trigger: NIFTY below {stop}\n"
                "Target: ₹2,000 profit")
    elif event == "FLOOR":
        body = ("Target hit\n"
                "Target point: ₹2,000 profit\n"
                f"P&L: {_money(trade.get('net'))}")
    else:
        body = (f"Closed: {trade.get('status', 'CLOSED')}\n"
                f"P&L: {_money(trade.get('net'))}")
    return body + _footer()


def _nifty_events(payload: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return (source key, state hash, message) for approved NIFTY events."""
    out: list[tuple[str, str, str]] = []
    trades = payload.get("nifty_floor_2k") or []
    day = str(payload.get("day") or datetime.now(IST).date())
    for index, trade in enumerate(trades):
        base = f"nifty:{day}:{index}"
        entry_state = {k: trade.get(k) for k in ("symbol", "buy", "stop", "entry")}
        out.append((base + ":entry", _hash(entry_state), format_nifty_event(day, index, trade, "ENTRY")))
        if trade.get("floor"):
            state = {"floor": trade.get("floor")}
            out.append((base + ":floor:" + str(trade.get("floor")), _hash(state), format_nifty_event(day, index, trade, "FLOOR")))
        if trade.get("status") and trade.get("status") not in ("OPEN", "FLOOR"):
            state = {k: trade.get(k) for k in ("status", "exit")}
            out.append((base + ":close", _hash(state), format_nifty_event(day, index, trade, "CLOSE")))
    return out


def _cepe_events(day: str | None = None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    today = day or datetime.now(IST).date().isoformat()
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT id,symbol,qty,price,status,exit_price,pnl,stop_price,target_price,ts,ts_exit
               FROM trades WHERE channel='cepe' AND ts LIKE ? ORDER BY id""",
            (today + "%",),
        ).fetchall()
    for row in rows:
        trade = dict(row)
        key = f"cepe:{trade['id']}"
        entry = (f"{_header('PECE')}"
                 f"{trade['symbol']}\nLots: {_lots(trade.get('qty'))}\nEntry: {_money(trade.get('price'))}\n"
                 f"SL: {_money(trade.get('stop_price'))}\nTarget: ₹1,000 profit")
        state = {k: trade.get(k) for k in ("symbol", "price", "stop_price", "ts")}
        out.append((key + ":entry", _hash(state), entry + _footer()))
        update_state = {k: trade.get(k) for k in ("status", "stop_price", "target_price")}
        if trade.get("status") == "OPEN" and trade.get("stop_price"):
            out.append((key + ":update", _hash(update_state),
                        f"{_header('PECE')}{trade['symbol']}\nStop-loss updated\n"
                        f"SL: {_money(trade.get('stop_price'))}" + _footer()))
        if trade.get("status") and trade.get("status") != "OPEN":
            close_state = {k: trade.get(k) for k in ("status", "exit_price", "pnl", "ts_exit")}
            out.append((key + ":close", _hash(close_state),
                        f"{_header('PECE')}{trade['symbol']}\nClosed: {trade.get('status')}\n"
                        f"Exit: {_money(trade.get('exit_price'))}\n"
                        f"P&L: {_money(trade.get('pnl'))}" + _footer()))
    return out


async def _client():
    from telethon import TelegramClient
    api_id = int(os.environ.get("TELEGRAM_API_ID", "0"))
    api_hash = os.environ.get("TELEGRAM_API_HASH", "")
    session = os.environ.get("FREE_SIGNAL_TELEGRAM_SESSION", "data/telegram_vip.session")
    expected_id = os.environ.get("FREE_SIGNAL_ACCOUNT_ID", "")
    expected_phone = os.environ.get("FREE_SIGNAL_ACCOUNT_PHONE", "8903212575")
    if not api_id or not api_hash:
        raise RuntimeError("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")
    client = TelegramClient(session, api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(f"Telegram session is not authorized: {session}")
    me = await client.get_me()
    phone = str(getattr(me, "phone", "") or "")
    if expected_id and str(me.id) != str(expected_id):
        raise RuntimeError(f"Wrong Telegram account id {me.id}, expected {expected_id}")
    if expected_phone and not phone.endswith(str(expected_phone).lstrip("+")):
        raise RuntimeError(f"Wrong Telegram account phone +{phone}, expected suffix {expected_phone}")
    return client


async def run() -> None:
    _ensure_state_table()
    destination = os.environ.get("FREE_SIGNAL_CHANNEL_ID")
    if not destination:
        raise RuntimeError("FREE_SIGNAL_CHANNEL_ID is required")
    client = await _client()
    access_hash = os.environ.get("FREE_SIGNAL_CHANNEL_ACCESS_HASH", "")
    if access_hash and str(destination).startswith("-100"):
        from telethon.tl.types import InputPeerChannel
        entity = InputPeerChannel(int(str(destination)[4:]), int(access_hash))
    else:
        entity = await client.get_entity(destination)
    log.info("Free publisher connected to %s using Telegram account phone suffix %s", destination, os.environ.get("FREE_SIGNAL_ACCOUNT_PHONE", "8903212575"))
    try:
        while True:
            now = datetime.now(IST)
            if now.hour == 9 and now.minute < 5:
                day = now.date().isoformat()
                key = f"morning:{day}"
                state_hash = _hash({"day": day, "kind": "morning"})
                if not _already_posted(key, state_hash):
                    message = await client.send_message(entity, format_morning_message(day))
                    _record_post(key, "morning", state_hash, message.id)
                    log.info("Posted morning message as Telegram message %s", message.id)
            if now.hour >= 15 and (now.hour > 15 or now.minute >= 30):
                day = now.date().isoformat()
                key = f"summary:{day}"
                summary_trades = _today_summary_trades(day)
                state_hash = _hash(summary_trades)
                if summary_trades and not _already_posted(key, state_hash):
                    message = await client.send_message(entity, format_daily_summary(day, summary_trades))
                    _record_post(key, "summary", state_hash, message.id)
                    log.info("Posted EOD summary as Telegram message %s", message.id)
            events: list[tuple[str, str, str]] = []
            with db.get_conn() as conn:
                row = conn.execute("SELECT day,payload FROM nifty_paper ORDER BY day DESC LIMIT 1").fetchone()
            if row:
                today = datetime.now(IST).date().isoformat()
                if row["day"] == today:
                    payload = json.loads(row["payload"])
                    payload["day"] = row["day"]
                    events.extend(_nifty_events(payload))
            events.extend(_cepe_events())
            for key, state_hash, text in events:
                if _already_posted(key, state_hash):
                    continue
                parent_id = _parent_message_id(key)
                message = await client.send_message(entity, text, reply_to=parent_id or None)
                _record_post(key, "nifty" if key.startswith("nifty:") else "cepe", state_hash, message.id)
                log.info("Posted %s as Telegram message %s", key, message.id)
            await asyncio.sleep(POLL_SECONDS)
    finally:
        await client.disconnect()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
