"""Isolated CH1 paper engine. No broker order path. State survives reconnects."""
from __future__ import annotations

import asyncio
from datetime import datetime, time
import os
from pathlib import Path
import re
import time as clock

import requests

import config
from src.broker.upstox_client import load_fo_instruments, _expiry_to_date
from src.broker.upstox_data import load_cached_token
from src.notify.ch1_rules import ALIASES, clean, decision, floor_for, parse
from src.notify.channel_listener import (
    MAX_DAILY_LOSS_PER_STRATEGY, MAX_LOSS_PER_TRADE, SLIPPAGE_PCT,
    _normalize_channel_id, _notify, calc_charges,
)
from src.storage import db
from src.utils import market_calendar as mc
from src.utils.logging import get_logger

log = get_logger("ch1_paper")
CUTOFF = time(15, 20)
MAX_SIGNAL_AGE = 60
MAX_QUOTE_AGE = 10
DAILY_LIMIT = MAX_DAILY_LOSS_PER_STRATEGY["ch1"]


def initialize():
    db.init_db()
    with db.get_conn() as conn:
        if "ts_exit" not in {r[1] for r in conn.execute("PRAGMA table_info(trades)")}:
            conn.execute("ALTER TABLE trades ADD COLUMN ts_exit TEXT")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS ch1_calls(
                msg INTEGER PRIMARY KEY, sent TEXT NOT NULL, received TEXT NOT NULL,
                body TEXT NOT NULL, state TEXT NOT NULL, trade_id INTEGER UNIQUE,
                reason TEXT, updated TEXT, force_exit TEXT, at_cost INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ch1_replies(
                msg INTEGER PRIMARY KEY, root INTEGER, sent TEXT, body TEXT
            );
        """)


def record(msg, when, text, reply, now, edited=False):
    """Persist Telegram events in delivery order. Only a linked reply changes a call."""
    body = clean(text)
    sent = when.astimezone(mc.IST)
    stamp = now.isoformat(timespec="seconds")
    call = parse(body)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if edited:
            old = conn.execute("SELECT * FROM ch1_calls WHERE msg=?", (msg,)).fetchone()
            if old:
                if old["body"] != body and old["state"] == "pending":
                    if call and "IGNORE" not in body:
                        conn.execute("UPDATE ch1_calls SET body=?,updated=? WHERE msg=?", (body, stamp, msg))
                    else:
                        update(conn, msg, now, "cancelled", "edited_or_withdrawn")
                return
        if call or (body.startswith("BUY ") and re.search(r"\d+ *(CE|PE)\b", body)):
            age = (now - sent).total_seconds()
            reason = None
            if not call:
                reason = "incomplete_or_ambiguous"
            elif not mc.is_market_open(sent) or sent.time() >= CUTOFF:
                reason = "outside_session"
            elif not -3 <= age <= MAX_SIGNAL_AGE:
                reason = "stale_delivery"
            state = "skipped" if reason else "pending"
            result = conn.execute(
                "INSERT OR IGNORE INTO ch1_calls(msg,sent,received,body,state,reason,updated) "
                "VALUES(?,?,?,?,?,?,?)", (msg, sent.isoformat(), stamp, body, state, reason, stamp))
            if result.rowcount:
                log.info("msg=%s sent=%s lag=%.1fs %s %s", msg, sent, age, state, reason or call.symbol)
            return
        if not reply:
            return
        parent = conn.execute("SELECT root FROM ch1_replies WHERE msg=?", (reply,)).fetchone()
        root = parent[0] if parent else reply
        if not conn.execute("INSERT OR IGNORE INTO ch1_replies VALUES(?,?,?,?)",
                            (msg, root, sent.isoformat(), body)).rowcount:
            return
        cancel = re.search(r"\b(IGNORE|CANCEL|MISSED|MOVED FAST)\b", body)
        close = re.fullmatch(r"(?:[\d.]+,? )?(?:CLOSE(?: NEAR COST| AT COST| [\d.]+)?|BOOK(?: SMALL| PROFIT)?|SL)", body)
        trail = re.search(r"\bBOOK (?:OR|/) TRAIL\b|\bSL COST\b", body)
        if cancel or close or trail:
            conn.execute("UPDATE ch1_calls SET state='cancelled',reason=?,updated=? "
                         "WHERE msg=? AND state='pending'", (body, stamp, root))
        if close:
            conn.execute("UPDATE ch1_calls SET force_exit=? WHERE msg=? AND state='open'", (body, root))
        elif re.search(r"\bSL COST\b", body):
            conn.execute("UPDATE ch1_calls SET at_cost=1 WHERE msg=? AND state='open'", (root,))
        log.info("reply=%s root=%s instruction=%s", msg, root, body[:90])


def index_contracts(rows, day):
    index = {}
    for row in rows:
        if row.get("segment") != "NSE_FO" or row.get("instrument_type") not in ("CE", "PE"):
            continue
        expiry = _expiry_to_date(row["expiry"])
        if not expiry or expiry < day or row.get("weekly"):
            continue
        key = row.get("instrument_key")
        lot = int(row.get("lot_size") or 0)
        if not key or not lot:
            continue
        # Stock names can be full company names, e.g. BANK OF MAHARASHTRA.
        for name in {row.get("name"), row.get("asset_symbol")} - {None, ""}:
            ident = (name.replace(" ", "").upper(), float(row["strike_price"]), row["instrument_type"])
            index.setdefault(ident, []).append((expiry, key, lot))
    return index


def resolve(call, index):
    name = call.name.replace(" ", "")
    choices = index.get((ALIASES.get(name, name), call.strike, call.side), ())
    return min((v for v in choices if not call.month or v[0].month == call.month), default=None)


def fresh_quote(quote, now, earliest):
    try:
        last = datetime.fromtimestamp(int(quote["last_trade_time"]) / 1000, mc.IST)
        price = float(quote["last_price"])
        if last >= earliest and -2 <= (now - last).total_seconds() <= MAX_QUOTE_AGE and 0 < price < float("inf"):
            return price
    except (KeyError, ValueError, TypeError, OSError, OverflowError):
        pass
    return None


def update(conn, msg, now, state, reason):
    conn.execute("UPDATE ch1_calls SET state=?,reason=?,updated=? WHERE msg=?",
                 (state, reason, now.isoformat(timespec="seconds"), msg))
    log.info("msg=%s %s %s", msg, state, reason)


def enter(conn, row, contract, price, now):
    call = parse(row["body"])
    expiry, key, qty = contract
    if decision(call, price, qty) != "enter":
        reason = "below_trigger" if price < call.low else "above_entry_band"
        if row["reason"] != reason:
            update(conn, row["msg"], now, "pending", reason)
        return
    fill = round(price * (1 + SLIPPAGE_PCT), 2)
    day = now.date().isoformat()
    pnl = conn.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE channel='ch1' "
                       "AND status LIKE 'CLOSED%' AND ts LIKE ?", (day + "%",)).fetchone()[0]
    locked = conn.execute("SELECT COALESCE(SUM(price*qty),0) FROM trades WHERE "
                          "channel IN ('ch1','ch1b') AND status='OPEN'").fetchone()[0]
    duplicate = conn.execute("SELECT 1 FROM trades WHERE channel='ch1' AND status='OPEN' "
                             "AND (broker_key=? OR symbol=?)", (key, call.symbol)).fetchone()
    if conn.execute("SELECT 1 FROM daily_state WHERE date=? AND kill_switch_tripped=1",
                    (day,)).fetchone():
        return update(conn, row["msg"], now, "skipped", "kill_switch")
    if duplicate:
        return update(conn, row["msg"], now, "skipped", "duplicate_open")
    if pnl <= -DAILY_LIMIT:
        return update(conn, row["msg"], now, "skipped", "daily_loss_limit")
    if locked + qty * fill > config.CH1_CAPITAL:
        return update(conn, row["msg"], now, "skipped", "capital_insufficient")
    stamp = now.isoformat(timespec="seconds")
    tid = conn.execute(
        """INSERT INTO trades(ts,symbol,side,qty,price,order_id,mode,status,stop_price,
            broker_key,expiry,index_entry,channel,peak_price,is_hedge)
            VALUES(?,?,'BUY',?,?,?,'PAPER','OPEN',?,?,?,?,'ch1',0,0)""",
        (stamp, call.symbol, qty, fill, f"CH1-PAPER-{row['msg']}", call.sl, key,
         expiry.isoformat(), call.strike)).lastrowid
    conn.execute("UPDATE ch1_calls SET trade_id=? WHERE msg=?", (tid, row["msg"]))
    update(conn, row["msg"], now, "open", f"trade={tid} ltp={price} fill={fill}")
    return f"[CH1 PAPER] {call.symbol} x{qty} @ {fill} SL {call.sl} · #{tid}"


def monitor(conn, row, price, now):
    trade = conn.execute("SELECT * FROM trades WHERE id=? AND channel='ch1' "
                         "AND mode='PAPER' AND status='OPEN'", (row["trade_id"],)).fetchone()
    if not trade:
        return update(conn, row["msg"], now, "closed", "external_close")
    fill = round(price * (1 - SLIPPAGE_PCT), 2)
    fees = calc_charges(trade["price"], fill, trade["qty"])["total"]
    net = round((fill - trade["price"]) * trade["qty"] - fees, 2)
    previous = trade["peak_price"] or 0
    peak = max(previous, net)
    floor = floor_for(previous)
    stop = max(trade["stop_price"], trade["price"] if row["at_cost"] else 0)
    reason = None
    if net <= -MAX_LOSS_PER_TRADE:
        reason = "max_loss"
    elif price <= stop:
        reason = "sl"
    elif floor and net <= floor and net < previous:
        reason = f"floor_{floor}"
    elif row["force_exit"]:
        reason = "channel_close"
    elif now.time() >= CUTOFF:
        reason = "eod"
    if not reason:
        if peak > previous or stop != trade["stop_price"]:
            conn.execute("UPDATE trades SET peak_price=?,stop_price=? WHERE id=?", (peak, stop, trade["id"]))
            if floor_for(peak) > floor:
                log.info("trade=%s net=%s floor=%s", trade["id"], net, floor_for(peak))
        return
    # The floor is the protection price itself.  Reprice this exit at the
    # observed quote rather than applying a second sell-slippage haircut.
    if reason.startswith("floor_"):
        fill = round(price, 2)
        fees = calc_charges(trade["price"], fill, trade["qty"])["total"]
        net = round((fill - trade["price"]) * trade["qty"] - fees, 2)
    status = {"sl": "CLOSED_SL", "eod": "CLOSED_EOD"}.get(reason, "CLOSED")
    conn.execute("UPDATE trades SET status=?,exit_price=?,pnl=?,charges=?,peak_price=?,"
                 "ts_exit=?,stop_price=? WHERE id=? AND status='OPEN'",
                 (status, fill, net, fees, peak, now.isoformat(timespec="seconds"), stop, trade["id"]))
    update(conn, row["msg"], now, "closed", reason)
    return f"[CH1 PAPER] #{trade['id']} {trade['symbol']} {reason} @ {fill} net ₹{net}"


def apply_quotes(work, quotes, now_fn=mc.now_ist):
    alerts = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for msg, contract, expected, original_body in work:
            row = conn.execute("SELECT * FROM ch1_calls WHERE msg=? AND state=?", (msg, expected)).fetchone()
            now = now_fn()
            if not row or row["body"] != original_body or not mc.is_market_open(now):
                continue
            quote = quotes.get(contract[1], {})
            price = fresh_quote(quote, now, datetime.fromisoformat(row["sent"]))
            if price is None:
                if row["reason"] != "stale_or_missing_quote" and expected == "pending":
                    update(conn, msg, now, "pending", "stale_or_missing_quote")
                continue
            if expected == "open":
                alert = monitor(conn, row, price, now)
            elif now.time() < CUTOFF and row["sent"][:10] == now.date().isoformat():
                alert = enter(conn, row, contract, price, now)
            else:
                continue
            if alert:
                alerts.append(alert)
    return alerts


def pending_work(index, now):
    with db.get_conn() as conn:
        rows = conn.execute("""
            SELECT c.*,t.broker_key,t.qty,t.status FROM ch1_calls c
            LEFT JOIN trades t ON c.trade_id=t.id
            WHERE c.state IN ('pending','open') ORDER BY c.state,c.msg
        """).fetchall()
        work = []
        for row in rows:
            if row["state"] == "open":
                if row["status"] != "OPEN":
                    update(conn, row["msg"], now, "closed", "external_close")
                    continue
                contract = (None, row["broker_key"], row["qty"])
            elif row["sent"][:10] != now.date().isoformat() or now.time() >= CUTOFF:
                update(conn, row["msg"], now, "expired", "session_end")
                continue
            else:
                if index is None:
                    continue
                contract = resolve(parse(row["body"]), index)
                if not contract:
                    update(conn, row["msg"], now, "skipped", "no_exact_contract")
                    continue
            work.append((row["msg"], contract, row["state"], row["body"]))
        return work


def quotes_for(session, work):
    token = load_cached_token()
    if not token:
        raise RuntimeError("No current Upstox data token")
    keys = sorted({contract[1] for _, contract, _, _ in work})
    response = session.get("https://api.upstox.com/v2/market-quote/quotes",
                           params={"instrument_key": ",".join(keys)},
                           headers={"Authorization": "Bearer " + token}, timeout=(2, 3))
    response.raise_for_status()
    return {q["instrument_token"]: q for q in response.json()["data"].values()
            if q.get("instrument_token") in keys}


async def run():
    from telethon import TelegramClient, events

    await asyncio.to_thread(initialize)
    channel = _normalize_channel_id(os.environ["SIGNAL_CHANNEL_ID"])
    if not channel:
        raise RuntimeError("Invalid CH1 ID")
    path = Path(config.DATA_DIR) / "telegram_reader.session"
    if not path.exists():
        raise RuntimeError("Missing authorized CH1 reader")
    client = TelegramClient(str(path), int(os.environ["TELEGRAM_API_ID"]),
                            os.environ["TELEGRAM_API_HASH"], sequential_updates=True)
    wake = asyncio.Event()
    received = set()
    serial = asyncio.Lock()

    async def ingest(message):
        async with serial:
            identity = (message.id, message.edit_date)
            if identity in received or not message.raw_text:
                return
            await asyncio.to_thread(record, message.id, message.date, message.raw_text,
                                    message.reply_to_msg_id, mc.now_ist(), bool(message.edit_date))
            received.add(identity)
            wake.set()

    @client.on(events.MessageEdited(chats=[channel]))
    @client.on(events.NewMessage(chats=[channel]))
    async def on_message(event):
        try:
            await ingest(event.message)
        except Exception:
            log.exception("CH1 event failed; reconciliation will retry")

    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("CH1 reader authorization required")
    entity = await client.get_entity(channel)
    if entity.id != int(str(channel)[4:]):
        raise RuntimeError("Unexpected CH1 entity")
    # The shared listener checks this marker even after a future manual restart.
    (Path(config.DATA_DIR) / ".ch1_isolated").touch()
    log.info("CH1 PAPER connected; awaiting trading session")

    ready = asyncio.Event()

    async def reconcile():
        # A successful ping alone does not establish that updates are arriving.
        day = None
        failures = 0
        while True:
            now = mc.now_ist()
            if day != now.date():
                day = now.date()
                received.clear()
            try:
                if mc.is_market_open(now):
                    recent = await asyncio.wait_for(client.get_messages(entity, limit=30), 10)
                    for message in reversed(recent):
                        if message.date.astimezone(mc.IST).date() == day:
                            await ingest(message)
                    ready.set()
                else:
                    ready.clear()
                    await asyncio.wait_for(client.get_me(), 15)
                failures = 0
            except Exception:
                ready.clear()
                failures += 1
                log.exception("CH1 Telegram reconciliation failed")
                if failures >= 3:
                    raise
            await asyncio.sleep(10 if time(9, 14) <= now.time() <= time(15, 30) else 60)

    contracts = {}

    async def warmup():
        while True:
            now = mc.now_ist()
            if mc.is_trading_day(now.date()) and time(9) <= now.time() < CUTOFF and now.date() not in contracts:
                try:
                    index = await asyncio.to_thread(lambda: index_contracts(load_fo_instruments(), now.date()))
                    if not index:
                        raise ValueError("Empty instrument index")
                    contracts.clear()
                    contracts[now.date()] = index
                    log.info("CH1 instruments ready: %d keys", len(index))
                    wake.set()
                except Exception:
                    log.exception("CH1 instrument warmup failed")
            await asyncio.sleep(30)

    async def prices():
        session = requests.Session()
        last_warning = -60
        while True:
            wake.clear()
            now = mc.now_ist()
            delay = 15
            try:
                if mc.is_market_open(now):
                    delay = 1
                    work = await asyncio.to_thread(pending_work, contracts.get(now.date()), now)
                    if not ready.is_set():
                        work = [w for w in work if w[2] == "open"]
                    if work:
                        quotes = await asyncio.to_thread(quotes_for, session, work)
                        if not ready.is_set():
                            work = [w for w in work if w[2] == "open"]
                        alerts = await asyncio.to_thread(apply_quotes, work, quotes)
                        for alert in alerts:
                            log.info(alert)
                            _notify(alert)
                        now = mc.now_ist()
                        for msg, contract, state, _ in work:
                            if state == "open" and fresh_quote(
                                    quotes.get(contract[1], {}), now, now.replace(hour=0, minute=0)) is None:
                                raise RuntimeError(f"No fresh quote for open CH1 msg={msg}")
            except Exception:
                if clock.monotonic() - last_warning >= 30:
                    log.exception("CH1 quote cycle failed; retrying without synthetic prices")
                    last_warning = clock.monotonic()
            try:
                await asyncio.wait_for(wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def watch_connection():
        await client.run_until_disconnected()
        raise RuntimeError("CH1 Telegram connection stopped")

    try:
        await asyncio.gather(reconcile(), warmup(), prices(), watch_connection())
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(run())
