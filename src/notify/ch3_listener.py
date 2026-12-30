"""Standalone CH3 (BullRun Premium) listener — isolated from the main channel listener.

Listens to a single Telegram channel (BullRun Premium) and executes trades
independently. Code changes to the main listener cannot affect CH3.

Run:  python -m src.notify.ch3_listener
Env:  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL3_ID
"""
from __future__ import annotations

import asyncio
import os
import re
import requests
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv

load_dotenv()

import config
from src.utils.logging import get_logger

log = get_logger("ch3_listener")

_signal_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ch3-exec")
# Serialize only duplicate executions for the same contract.  A global lock here
# allowed one waiting/slow signal to block every other CH3 symbol.
_execute_locks: dict[str, threading.Lock] = {}
_execute_locks_guard = threading.Lock()

# "Avoid" suppression: tracks specific symbols to skip (from reply-to "Avoid" messages)
_avoid_symbols: set[str] = set()  # e.g. {"NIFTY 25700 CE"}

# Deleted-signal detection: maps telegram msg_id -> trade_symbol for open trades
_msg_id_to_symbol: dict[int, str] = {}


def _watchdog_ping():
    """Ping the systemd watchdog (no-op if not running under systemd)."""
    import socket
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        if addr[0] == "@":
            addr = "\0" + addr[1:]
        s.sendto(b"WATCHDOG=1", addr)
        s.close()
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Shared types & helpers
# ---------------------------------------------------------------------------
@dataclass
class ParsedSignal:
    action: str          # BUY / SELL
    symbol: str          # e.g. "SENSEX"
    strike: float
    option_type: str     # CE / PE
    trigger_price: float
    stop_loss: float
    targets: list[float]
    entry_low: float = 0.0
    entry_high: float = 0.0


def calc_charges(entry_price: float, exit_price: float, qty: int) -> dict[str, float]:
    buy_turnover = entry_price * qty
    sell_turnover = exit_price * qty
    total_turnover = buy_turnover + sell_turnover
    brokerage = 40.0
    stt = sell_turnover * 0.001
    exchange_txn = total_turnover * 0.000495
    sebi = total_turnover * 0.000001
    stamp_duty = buy_turnover * 0.00003
    gst = (brokerage + exchange_txn) * 0.18
    total = brokerage + stt + exchange_txn + sebi + stamp_duty + gst
    return {
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange_txn": round(exchange_txn, 2),
        "gst": round(gst, 2),
        "sebi": round(sebi, 2),
        "stamp_duty": round(stamp_duty, 2),
        "total": round(total, 2),
    }


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
MAX_LOSS_PER_TRADE = 8000
MAX_DAILY_LOSS_CH3 = 25000
SLIPPAGE_PCT = 0.005

_CH3_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".ch3_enabled")


def _ch3_is_enabled() -> bool:
    return os.path.exists(_CH3_FLAG_FILE)


# ---------------------------------------------------------------------------
# Notifications (non-blocking, best-effort)
# ---------------------------------------------------------------------------
def _notify(msg: str) -> None:
    import threading

    def _send():
        try:
            from src.notify.telegram_bot import TelegramNotifier
            TelegramNotifier().send_message(msg)
        except Exception:
            log.warning("Could not send Telegram notification: %s", msg[:80])

    threading.Thread(target=_send, daemon=True).start()


# ---------------------------------------------------------------------------
# Signal parser
# ---------------------------------------------------------------------------
def parse_signal_ch3(text: str) -> ParsedSignal | None:
    """Parse BullRun Premium format.

    Signal: SENSEX 76900 CE ABOVE 540 - 45  (shorthand: 540-545)
    Targets: TARGET 580 - 620 - 660++
    SL: SL 500
    """
    clean = text.replace("**", "").replace("__", "").replace("*", "").strip()
    clean = re.sub(r'[^\x00-\x7F]+', ' ', clean).strip()
    clean = re.sub(r'\s+', ' ', clean)

    if len(clean) < 10:
        return None

    upper = clean.upper()

    if any(kw in upper for kw in (
        "TRIGGERED", "TARGET ACHIEVED", "TARGETS ACHIEVED", "DONE FOR THE DAY",
        "PREMIUM PERFORMANCE",
    )):
        return None

    # Strip "Add to Watchlist: ..." header — the signal may follow in the same message
    clean = re.sub(r'(?im)^.*add\s+to\s+watchlist.*$', '', clean).strip()
    clean = re.sub(r'\s+', ' ', clean)
    upper = clean.upper()

    sym_m = re.search(r'(SENSEX|NIFTY|BANKNIFTY|BANK\s*NIFTY)\s+(\d+)\s*(CE|PE)', upper)
    if not sym_m:
        return None

    symbol_raw = sym_m.group(1).replace(" ", "")
    strike = float(sym_m.group(2))
    option_type = sym_m.group(3)

    # Fix truncated strikes (e.g. channel types "8270" instead of "82700" for SENSEX)
    if symbol_raw == "SENSEX" and strike < 10000:
        strike = strike * 10
        log.info("[CH3] SENSEX strike corrected: %s → %s (was < 10000)", sym_m.group(2), int(strike))
    elif symbol_raw in ("NIFTY", "BANKNIFTY") and strike < 10000:
        strike = strike * 10
        log.info("[CH3] %s strike corrected: %s → %s (was < 10000)", symbol_raw, sym_m.group(2), int(strike))

    entry_m = re.search(r'(?:BUY\s*)?ABOVE\s*[:\s]*(\d+)\s*[-–]\s*(\d+)', upper)
    if not entry_m:
        return None

    entry_low = int(entry_m.group(1))
    eh_raw = int(entry_m.group(2))
    if eh_raw < entry_low:
        entry_high = int(str(entry_low)[:-len(str(eh_raw))] + str(eh_raw))
    else:
        entry_high = eh_raw

    trigger = (entry_low + entry_high) / 2.0

    sl_m = re.search(r'(?:STOP\s*LOSS|SL)\s*[:\s]*(\d+)', upper)
    sl = int(sl_m.group(1)) if sl_m else round(trigger * 0.70, 2)

    tgt_m = re.search(r'(?:TARGET|TARGETS?)\s*[:\s]*([\d\s/\-+]+)', upper)
    targets = []
    if tgt_m:
        targets = [int(t) for t in re.findall(r'\d+', tgt_m.group(1))]

    if not targets:
        targets = [round(trigger + 40), round(trigger + 80), round(trigger + 120)]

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
# Follow-up classifier
# ---------------------------------------------------------------------------
_RE_CLOSE_NEAR_COST = re.compile(r'(?:CLOSE|CUT|EXIT)\s+(?:NEAR|AT)\s+COST|COST\s+TO\s+COST', re.I)
_RE_FULL_EXIT = re.compile(r'(?:CLOSE|CUT|EXIT)\s+(?:ALL|FULL|POSITION|NOW|IMMEDIATELY)', re.I)
_RE_BARE_SL = re.compile(r'^\s*SL\s*$', re.I)
_RE_BARE_CUT = re.compile(r'^\s*(?:CUT|EXIT|CLOSE)\s*$', re.I)
# "Book partial" / "book or trail" / "target achieved" are NOT exit signals —
# we handle partial booking internally via the position monitor.
_RE_PARTIAL_IGNORE = re.compile(r'BOOK\s+PARTIAL|TRAIL\s+(?:THE\s+)?REMAIN|TARGET\s+ACHIEVED', re.I)


def _classify_followup(text: str) -> tuple[str, float | None]:
    text = text.strip()
    # Explicitly ignore partial-book / target-achieved messages
    if _RE_PARTIAL_IGNORE.search(text):
        return "unknown", None
    if _RE_CLOSE_NEAR_COST.search(text):
        return "book", None
    if _RE_FULL_EXIT.search(text):
        return "book", None
    if _RE_BARE_SL.search(text):
        return "book", None
    if _RE_BARE_CUT.search(text):
        return "book", None
    return "unknown", None


# ---------------------------------------------------------------------------
# Option resolution (reuse from main client)
# ---------------------------------------------------------------------------
_option_cache: dict[str, tuple] = {}  # (symbol, strike, ot) -> (opt, lot_size)
_instrument_index: dict[str, list[tuple]] = {}  # "SYM|STRIKE|CE" -> [(expiry_date, inst)]
_instrument_index_date: str | None = None

def _build_instrument_index(instruments: list) -> None:
    """Build a dict index keyed by (symbol, strike, option_type) for O(1) lookup."""
    global _instrument_index, _instrument_index_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_client import _expiry_to_date

    IST = ZoneInfo(config.TIMEZONE)
    today = datetime.now(IST).date()
    today_str = today.isoformat()

    if _instrument_index_date == today_str and _instrument_index:
        return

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
        exp = _expiry_to_date(inst.get("expiry"))
        if exp is None or exp < today:
            continue
        key = f"{sym}|{float(sp)}|{ot}"
        idx.setdefault(key, []).append((exp, inst))

    for v in idx.values():
        v.sort(key=lambda x: x[0])

    _instrument_index = idx
    _instrument_index_date = today_str
    log.info("Instrument index built: %d keys", len(idx))

def _resolve_channel_option(uc, symbol: str, strike: float, option_type: str):
    """Resolve option contract using the pre-built index (O(1) lookup)."""
    cache_key = f"{symbol}|{strike}|{option_type}"
    if cache_key in _option_cache:
        log.info("Option cache hit: %s", cache_key)
        return _option_cache[cache_key]

    from datetime import datetime
    from zoneinfo import ZoneInfo
    today_str = datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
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

    chosen = candidates[0][1]  # nearest expiry (already sorted)
    lot_size = int(chosen.get("lot_size", 1)) or 1
    _option_cache[cache_key] = (chosen, lot_size)
    return chosen, lot_size


# ---------------------------------------------------------------------------
# Today's realised PnL for CH3
# ---------------------------------------------------------------------------
def _todays_realised_pnl() -> float:
    from src.storage import db
    from src.utils.market_calendar import now_ist
    today = now_ist().strftime("%Y-%m-%d")
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) as total FROM trades "
            "WHERE status LIKE 'CLOSED%%' AND pnl IS NOT NULL AND ts LIKE ? AND channel='ch3'",
            (f"{today}%",),
        ).fetchone()
    return row["total"] if row else 0


# ---------------------------------------------------------------------------
# Trade execution
# ---------------------------------------------------------------------------
def execute_signal(sig: ParsedSignal, *, filter_score: int | None = None) -> dict[str, Any]:
    import time as _time
    from src.broker.upstox_client import UpstoxClient
    from src.storage import db

    trade_symbol = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"

    # Lock only this contract so duplicate poll/handler deliveries are safe
    # without serializing unrelated signals.
    with _execute_locks_guard:
        lock = _execute_locks.setdefault(trade_symbol, threading.Lock())
    if not lock.acquire(timeout=0.5):
        log.info("[CH3] execute_signal blocked by lock — another execution in progress for %s", trade_symbol)
        return {"placed": False, "reason": "Concurrent execution blocked"}

    try:
        return _execute_signal_locked(sig, trade_symbol, filter_score=filter_score)
    finally:
        lock.release()


def _execute_signal_locked(sig: ParsedSignal, trade_symbol: str, *, filter_score: int | None = None) -> dict[str, Any]:
    import time as _time
    from src.broker.upstox_client import UpstoxClient
    from src.storage import db

    t0 = _time.monotonic()
    db.init_db()

    if not _ch3_is_enabled():
        log.info("[CH3] execute_signal: disabled — blocking trade %s", trade_symbol)
        return {"placed": False, "reason": "CH3 disabled"}

    # Check if this symbol was marked "Avoid" by a channel reply
    if trade_symbol in _avoid_symbols:
        _avoid_symbols.discard(trade_symbol)
        log.info("[CH3] Signal SKIPPED (AVOID): %s", trade_symbol)
        _notify(f"🚫 [CH3] Signal skipped (AVOID): {trade_symbol}")
        return {"placed": False, "reason": f"Avoided: {trade_symbol}"}

    ch_pnl = _todays_realised_pnl()
    if ch_pnl <= -MAX_DAILY_LOSS_CH3:
        log.warning("DAILY LOSS LIMIT [CH3]: P&L ₹%.0f (limit -₹%d). Skipping.", ch_pnl, MAX_DAILY_LOSS_CH3)
        _notify(f"⛔ *DAILY LOSS LIMIT [CH3]*\nP&L: ₹{ch_pnl:+,.0f} (limit: -₹{MAX_DAILY_LOSS_CH3:,})\n"
                f"Skipping: {sig.symbol} {int(sig.strike)} {sig.option_type}")
        return {"placed": False, "reason": f"Daily loss limit [ch3]: ₹{ch_pnl:+,.0f}"}

    with db.get_conn() as conn:
        dup = conn.execute(
            "SELECT id FROM trades WHERE symbol = ? AND status = 'OPEN' LIMIT 1",
            (trade_symbol,),
        ).fetchone()
    if dup:
        log.info("Duplicate signal skipped — %s already OPEN (id=%d)", trade_symbol, dup["id"])
        return {"placed": False, "reason": f"Duplicate: {trade_symbol} already open"}

    risk_per_unit = sig.trigger_price - sig.stop_loss
    if risk_per_unit <= 0:
        return {"placed": False, "reason": "SL >= trigger price"}

    t1 = _time.monotonic()
    log.info("[CH3] TIMING: pre-checks %.1fs", t1 - t0)

    try:
        uc = UpstoxClient()
        t2 = _time.monotonic()
        log.info("[CH3] TIMING: UpstoxClient init %.1fs", t2 - t1)
        opt, master_lot_size = _resolve_channel_option(uc, sig.symbol, sig.strike, sig.option_type)
        t3 = _time.monotonic()
        log.info("[CH3] TIMING: resolve_option %.1fs", t3 - t2)
    except Exception as exc:
        return {"placed": False, "reason": f"Option resolution failed: {exc}"}

    if opt is None:
        return {"placed": False, "reason": f"Could not resolve {sig.symbol} {sig.strike} {sig.option_type}"}

    lot_key = sig.symbol.replace(" ", "").upper()
    lot_size = config.LOT_SIZES.get(lot_key, master_lot_size)
    qty = 1 * lot_size  # CH3: 1 lot

    instrument_token = opt.get("instrument_key") or opt.get("instrument_token", "")

    # Fetch live LTP and wait for trigger if needed
    from src.broker.upstox_data import UpstoxData

    def _fetch_ltp() -> float:
        try:
            ud = UpstoxData()
            # LTP is polled in the trigger loop.  Do not use UpstoxData._get
            # here because its exponential 429 retry can block execution for
            # 30+ seconds and make the signal look stale.  A missing quote is
            # reported as 0 and retried by the caller.
            response = requests.get(
                config.UPSTOX_API_BASE + "/v2/market-quote/ltp",
                params={"instrument_key": instrument_token},
                headers=ud._headers(),
                timeout=5,
            )
            if response.status_code == 429:
                log.warning("LTP rate-limited for %s; retrying on the next poll", instrument_token)
                return 0.0
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") == "error":
                log.warning("LTP fetch returned an error for %s: %s", instrument_token, payload)
                return 0.0
            ltp_data = payload.get("data", {})
            for item in ltp_data.values():
                lp = item.get("last_price")
                if lp and lp > 0:
                    return float(lp)
        except Exception as exc:
            log.warning("LTP fetch failed: %s", exc)
        return 0.0

    t4 = _time.monotonic()
    # Never substitute the channel trigger for a missing broker quote.  Doing
    # so can create a live order at a price that was never observed (especially
    # during Upstox rate limiting).
    entry_price = _fetch_ltp()
    log.info("Live LTP for %s: %.2f (signal: %.2f) [fetch %.1fs, total %.1fs]", instrument_token, entry_price, sig.trigger_price, _time.monotonic() - t4, _time.monotonic() - t0)

    # Wait for trigger: if LTP < entry_low, poll every 1s for up to 10 min
    if sig.entry_low > 0 and entry_price < sig.entry_low:
        log.info("[CH3] WAITING for trigger: LTP %.2f < ABOVE %d — polling every 1s (max 10 min)", entry_price, sig.entry_low)
        _notify(f"⏳ *Waiting for trigger*\nLTP ₹{entry_price:.2f} < ABOVE {sig.entry_low}\n{trade_symbol}")
        deadline = _time.time() + 600  # 10 minutes
        poll_sleep = 1.0
        while _time.time() < deadline:
            if trade_symbol in _avoid_symbols:
                _avoid_symbols.discard(trade_symbol)
                log.info("[CH3] Pending trigger cancelled (AVOID): %s", trade_symbol)
                _notify(f"🚫 [CH3] Pending signal cancelled (AVOID): {trade_symbol}")
                return {"placed": False, "reason": f"Avoided while waiting: {trade_symbol}"}
            _time.sleep(poll_sleep)
            entry_price = _fetch_ltp()
            if entry_price <= 0:
                poll_sleep = min(poll_sleep + 1.0, 5.0)
                continue
            poll_sleep = 1.0
            if entry_price >= sig.entry_low:
                log.info("[CH3] TRIGGER HIT: LTP %.2f >= %d — entering now", entry_price, sig.entry_low)
                break
        else:
            log.warning("[CH3] Trigger wait expired (10 min): LTP %.2f < %d", entry_price, sig.entry_low)
            _notify(f"⚠️ *Signal expired* — trigger {sig.entry_low} not hit in 10 min\n{trade_symbol}")
            return {"placed": False, "reason": f"Trigger {sig.entry_low} not hit in 10 min (LTP {entry_price})"}

    if entry_price <= 0:
        log.warning("[CH3] No live LTP for %s; refusing order", trade_symbol)
        return {"placed": False, "reason": f"No live LTP for {trade_symbol}"}

    entry_price = round(entry_price * (1 + SLIPPAGE_PCT), 2)

    # Reject if price already past T1
    max_entry = sig.targets[0] if sig.targets else (sig.entry_high + 30 if sig.entry_high > 0 else 0)
    if max_entry > 0 and entry_price > max_entry:
        log.warning("ENTRY REJECTED: LTP %.2f > T1 %.2f (too far past entry)", entry_price, max_entry)
        _notify(f"⚠️ *ENTRY REJECTED — price past T1*\nLTP ₹{entry_price:.2f} > T1 {max_entry}\n{trade_symbol}")
        return {"placed": False, "reason": f"LTP {entry_price} past T1 {max_entry}"}

    # SL cap
    sl_from_entry = entry_price - (MAX_LOSS_PER_TRADE / qty) if qty > 0 else sig.stop_loss
    actual_sl = round(max(sig.stop_loss, sl_from_entry), 2)

    trade_row = {
        "ts": __import__("src.utils.market_calendar", fromlist=["now_ist"]).now_ist().isoformat(timespec="seconds"),
        "symbol": trade_symbol,
        "side": "BUY",
        "qty": qty,
        "price": entry_price,
        "stop_price": actual_sl,
        "target_price": sig.targets[0] if sig.targets else 0,
        "broker_key": instrument_token,
        "mode": config.MODE,
        "status": "OPEN",
        "is_hedge": False,
        "index_entry": sig.strike,
        "pnl": None,
        "exit_price": None,
        "channel": "ch3",
        "filter_score": filter_score,
        "targets_remaining": ",".join(str(t) for t in sig.targets[1:]) if len(sig.targets) > 1 else None,
    }

    try:
        # CH3 is always LIVE — bypass UPSTOX_SIMULATE_ORDERS
        old_sim = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
        config.UPSTOX_SIMULATE_ORDERS = False
        try:
            result = uc.place_order(
                instrument_token=instrument_token,
                quantity=qty,
                transaction_type="BUY",
                price=0,
                trigger_price=0,
                order_type="MARKET",
            )
            order_id = (result.get("order_ids") or ["?"])[0]
        finally:
            config.UPSTOX_SIMULATE_ORDERS = old_sim
    except Exception as exc:
        return {"placed": False, "reason": f"Order failed: {exc}"}

    trade_id = db.insert_trade(trade_row)

    # Place GTT SL order on Upstox server for instant SL protection
    gtt_id = None
    try:
        old_sim2 = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
        config.UPSTOX_SIMULATE_ORDERS = False
        try:
            gtt_id = uc.place_gtt_sl(
                instrument_token=instrument_token,
                quantity=qty,
                trigger_price=actual_sl,
                product=config.UPSTOX_PRODUCT,
            )
        finally:
            config.UPSTOX_SIMULATE_ORDERS = old_sim2
        if gtt_id:
            with db.get_conn() as conn:
                conn.execute("UPDATE trades SET gtt_order_id=? WHERE id=?", (gtt_id, trade_id))
            log.info("[CH3] GTT SL placed: id=%s trade=%d trigger=%.2f", gtt_id, trade_id, actual_sl)
        else:
            log.warning("[CH3] GTT SL placement failed for trade %d — monitor SL only", trade_id)
    except Exception as gtt_exc:
        log.warning("[CH3] GTT SL error for trade %d: %s — monitor SL only", trade_id, gtt_exc)

    return {
        "placed": True,
        "trade_id": trade_id,
        "order_id": order_id,
        "symbol": trade_symbol,
        "qty": qty,
        "entry": entry_price,
        "sl": sig.stop_loss,
        "target": sig.targets[0] if sig.targets else 0,
        "broker_key": instrument_token,
        "gtt_order_id": gtt_id,
    }


# ---------------------------------------------------------------------------
# Close trade (with live sell order)
# ---------------------------------------------------------------------------
_peak_net: dict[int, float] = {}
_tgt_levels_hit: dict[int, int] = {}   # trade_id -> number of targets hit so far
_peak_ltp: dict[int, float] = {}       # trade_id -> peak LTP (for dynamic trailing)


def _close_trade_by_id(trade_id: int, exit_price: float, reason: str) -> None:
    try:
        exit_price = round(exit_price * (1 - SLIPPAGE_PCT), 2)

        from src.storage import db
        db.init_db()
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, price, qty, symbol, channel, broker_key, gtt_order_id FROM trades WHERE id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row:
                return

            # Cancel GTT SL order before placing sell
            gtt_id = row["gtt_order_id"] if "gtt_order_id" in row.keys() else None
            if gtt_id:
                try:
                    from src.broker.upstox_client import UpstoxClient as _Uc
                    _gc = _Uc()
                    old_sim_g = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
                    config.UPSTOX_SIMULATE_ORDERS = False
                    try:
                        _gc.cancel_gtt(gtt_id)
                    finally:
                        config.UPSTOX_SIMULATE_ORDERS = old_sim_g
                except Exception as gtt_exc:
                    log.warning("[LIVE-EXIT] GTT cancel failed for trade %d: %s", trade_id, gtt_exc)

            # Place real sell order
            if row["broker_key"]:
                try:
                    from src.broker.upstox_client import UpstoxClient
                    _uc = UpstoxClient()
                    old_sim = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
                    config.UPSTOX_SIMULATE_ORDERS = False
                    try:
                        _uc.place_order(
                            instrument_token=row["broker_key"],
                            quantity=row["qty"],
                            transaction_type="SELL",
                            order_type="MARKET",
                            price=0,
                            trigger_price=0,
                        )
                        log.info("[LIVE-EXIT] Sell order placed for trade %d (%s)", trade_id, row["symbol"])
                    finally:
                        config.UPSTOX_SIMULATE_ORDERS = old_sim
                except Exception as sell_exc:
                    log.error("[LIVE-EXIT] Failed to place sell order for trade %d: %s", trade_id, sell_exc)

            entry_price = row["price"]
            gross_pnl = (exit_price - entry_price) * row["qty"]
            charges = calc_charges(entry_price, exit_price, row["qty"])
            net_pnl = gross_pnl - charges["total"]
            status = "CLOSED" if reason != "sl_hit" else "CLOSED_SL"
            peak = _peak_net.get(row["id"])

            conn.execute(
                "UPDATE trades SET status = ?, exit_price = ?, pnl = ?, charges = ?, peak_price = ? WHERE id = ?",
                (status, exit_price, net_pnl, charges["total"], peak, row["id"]),
            )

            # Clean up msg_id mapping for closed trade
            _msg_id_to_symbol_inv = {v: k for k, v in _msg_id_to_symbol.items()}
            if row["symbol"] in _msg_id_to_symbol_inv:
                _msg_id_to_symbol.pop(_msg_id_to_symbol_inv[row["symbol"]], None)

            log.info(
                "AUTO-CLOSE (id=%d) %s: entry=%.2f exit=%.2f gross=%.2f charges=%.2f net=%.2f reason=%s",
                row["id"], row["symbol"], entry_price, exit_price, gross_pnl,
                charges["total"], net_pnl, reason,
            )
            _notify(
                f"*Auto-close: {reason}*\n"
                f"{row['symbol']}\n"
                f"Entry: {entry_price} | Exit: {exit_price}\n"
                f"Gross: {gross_pnl:+.0f} | Charges: {charges['total']:.0f} | Net: {net_pnl:+.0f}"
            )
    except Exception as exc:
        log.error("Failed to close trade %d: %s", trade_id, exc)


def _partial_sell(trade_id: int, sell_qty: int, ltp: float, reason: str) -> None:
    """Sell part of an open position and reduce DB qty accordingly."""
    try:
        from src.storage import db
        db.init_db()
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, qty, symbol, broker_key FROM trades WHERE id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row or row["qty"] <= sell_qty:
                _close_trade_by_id(trade_id, ltp, reason)
                return

            if row["broker_key"]:
                try:
                    from src.broker.upstox_client import UpstoxClient
                    _uc = UpstoxClient()
                    old_sim = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
                    config.UPSTOX_SIMULATE_ORDERS = False
                    try:
                        _uc.place_order(
                            instrument_token=row["broker_key"],
                            quantity=sell_qty,
                            transaction_type="SELL",
                            order_type="MARKET",
                            price=0,
                            trigger_price=0,
                        )
                        log.info("[PARTIAL-SELL] Sold %d of %d for trade %d (%s)",
                                 sell_qty, row["qty"], trade_id, row["symbol"])
                    finally:
                        config.UPSTOX_SIMULATE_ORDERS = old_sim
                except Exception as sell_exc:
                    log.error("[PARTIAL-SELL] Failed for trade %d: %s", trade_id, sell_exc)
                    return

            new_qty = row["qty"] - sell_qty
            conn.execute("UPDATE trades SET qty = ? WHERE id = ?", (new_qty, trade_id))
            log.info("[PARTIAL-SELL] Trade %d qty %d → %d (%s)", trade_id, row["qty"], new_qty, reason)
            _notify(f"📊 *Partial exit: {reason}*\n{row['symbol']}\nSold {sell_qty} @ ~{ltp:.0f} | Remaining: {new_qty}")
    except Exception as exc:
        log.error("Failed partial sell trade %d: %s", trade_id, exc)


# ---------------------------------------------------------------------------
# Handle follow-up (BOOK / CLOSE)
# ---------------------------------------------------------------------------
def _handle_followup(exit_price: float | None, original_sig: ParsedSignal | None = None) -> None:
    from src.storage import db
    from src.broker.upstox_data import UpstoxData
    db.init_db()
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, symbol, price, qty, broker_key FROM trades "
            "WHERE status = 'OPEN' AND channel = 'ch3' ORDER BY id DESC"
        ).fetchall()

    if not rows:
        log.info("[CH3] Close instruction but no open trades.")
        _notify("[CH3] Received close instruction but no open CH3 trades.")
        return

    target_trade = None
    if original_sig:
        match_sym = f"{original_sig.symbol} {int(original_sig.strike)} {original_sig.option_type}"
        for trade in rows:
            if trade["symbol"].upper() == match_sym.upper():
                target_trade = trade
                break
        if not target_trade:
            log.info("[CH3] Reply-to trade already closed, skipping.")
            _notify("[CH3] Close skipped: replied-to trade already closed.")
            return
    else:
        target_trade = rows[0]

    if exit_price:
        ltp = exit_price
    elif target_trade["broker_key"]:
        try:
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": target_trade["broker_key"]}).get("data", {})
            ltp = None
            for item in ltp_data.values():
                ltp = item.get("last_price")
                break
            if not ltp:
                _notify(f"[CH3] Close failed: no LTP for {target_trade['symbol']}")
                return
        except Exception:
            _notify("[CH3] Close failed: LTP fetch error")
            return
    else:
        _notify(f"[CH3] Close failed: no broker key for {target_trade['symbol']}")
        return

    _close_trade_by_id(target_trade["id"], ltp, "channel_exit")
    log.info("[CH3] Close executed: %s at %.2f", target_trade["symbol"], ltp)
    _notify(f"[CH3] Close executed: {target_trade['symbol']} at {ltp}")


# ---------------------------------------------------------------------------
# Position monitor (CH3 trades only)
# ---------------------------------------------------------------------------
async def _monitor_positions():
    import random
    from src.storage import db
    fail_count = 0
    _wd_counter = 0
    # Stagger CH3 monitor: 0.3s offset so it doesn't collide with CH4/CH5 polls
    await asyncio.sleep(0.3)
    while True:
        await asyncio.sleep(1.0 + random.uniform(0, 0.3))
        _wd_counter += 1
        if _wd_counter >= 60:
            _watchdog_ping()
            _wd_counter = 0
        try:
            db.init_db()
            with db.get_conn() as conn:
                rows = conn.execute(
                    "SELECT id, symbol, price, qty, stop_price, target_price, "
                    "broker_key, channel, targets_remaining, peak_price, ts, gtt_order_id "
                    "FROM trades WHERE status = 'OPEN' AND channel = 'ch3' AND broker_key IS NOT NULL"
                ).fetchall()
            if not rows:
                continue

            keys = {r["broker_key"]: r for r in rows}
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": ",".join(keys)}).get("data", {})

            if not ltp_data:
                fail_count += 1
                if fail_count % 60 == 0:
                    log.warning("[CH3] Monitor: LTP API empty for %d trades", len(rows))
                continue

            fail_count = 0

            for item in ltp_data.values():
                ikey = item.get("instrument_token", "")
                ltp = item.get("last_price")
                if not ltp or ikey not in keys:
                    continue
                trade = keys[ikey]
                tid = trade["id"]
                entry = trade["price"]
                qty = trade["qty"]
                gross_pnl = (ltp - entry) * qty
                charges_est = calc_charges(entry, ltp, qty)["total"]
                net_pnl = gross_pnl - charges_est

                prev_peak = _peak_net.get(tid)
                if prev_peak is None:
                    prev_peak = trade["peak_price"] or 0
                _peak_net[tid] = max(prev_peak, net_pnl)

                if _peak_net[tid] > prev_peak:
                    with db.get_conn() as conn:
                        conn.execute("UPDATE trades SET peak_price = ? WHERE id = ?",
                                     (_peak_net[tid], tid))

                # Max loss cap
                if net_pnl <= -MAX_LOSS_PER_TRADE:
                    log.warning("MAX LOSS CAP for %s: net=₹%.0f hit -₹%d", trade["symbol"], net_pnl, MAX_LOSS_PER_TRADE)
                    _close_trade_by_id(tid, ltp, "max_loss_cap")
                    _peak_net.pop(tid, None)
                    _notify(f"🛑 *MAX LOSS CAP* — {trade['symbol']}\nLoss: ₹{abs(net_pnl):,.0f} (cap: ₹{MAX_LOSS_PER_TRADE:,})")

                # Target trailing — SL = target - 10 (breathing room)
                elif trade["target_price"] and ltp >= trade["target_price"]:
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
                            # Modify GTT SL — retry once, then cancel+re-place as fallback
                            _gtt_id = trade["gtt_order_id"] if "gtt_order_id" in trade.keys() else None
                            if _gtt_id:
                                try:
                                    from src.broker.upstox_client import UpstoxClient as _Uc2
                                    _guc = _Uc2()
                                    _old_s = getattr(config, "UPSTOX_SIMULATE_ORDERS", False)
                                    config.UPSTOX_SIMULATE_ORDERS = False
                                    try:
                                        _gtt_ok = _guc.modify_gtt_sl(_gtt_id, new_sl, qty)
                                        if not _gtt_ok:
                                            log.warning("[CH3] GTT modify rejected — cancel+re-place fallback")
                                            _guc.cancel_gtt(_gtt_id)
                                            _new_gtt = _guc.place_gtt_sl(
                                                instrument_token=trade["broker_key"],
                                                quantity=qty,
                                                trigger_price=new_sl,
                                                product=config.UPSTOX_PRODUCT,
                                            )
                                            if _new_gtt:
                                                with db.get_conn() as _gc:
                                                    _gc.execute("UPDATE trades SET gtt_order_id=? WHERE id=?", (_new_gtt, tid))
                                                log.info("[CH3] GTT SL re-placed: %s → %.0f", _new_gtt, new_sl)
                                            else:
                                                log.error("[CH3] GTT SL re-place also failed for trade %d", tid)
                                        else:
                                            log.info("[CH3] GTT SL modified: %s → %.0f", _gtt_id, new_sl)
                                    finally:
                                        config.UPSTOX_SIMULATE_ORDERS = _old_s
                                except Exception as _ge:
                                    log.warning("[CH3] GTT SL modify failed: %s", _ge)
                            log.info("[CH3] TGT TRAIL %s: SL→%.0f TGT→%.0f remaining=%s",
                                     trade["symbol"], new_sl, new_tgt, new_remaining)
                            _notify(f"🎯 *TGT hit* — {trade['symbol']}\nSL → {new_sl:.0f} | Next TGT → {new_tgt:.0f}")
                        else:
                            log.info("[CH3] ALL TGT hit for %s: LTP=%.2f", trade["symbol"], ltp)
                            _close_trade_by_id(tid, ltp, "all_tgt_hit")
                            _peak_net.pop(tid, None)
                    else:
                        log.info("[CH3] TARGET hit for %s: LTP=%.2f >= target=%.2f",
                                 trade["symbol"], ltp, trade["target_price"])
                        _close_trade_by_id(tid, ltp, "target_hit")
                        _peak_net.pop(tid, None)

                # SL hit
                elif trade["stop_price"] and ltp <= trade["stop_price"]:
                    log.info("[CH3] SL HIT for %s: LTP=%.2f <= SL=%.2f net=₹%.0f",
                             trade["symbol"], ltp, trade["stop_price"], net_pnl)
                    _close_trade_by_id(tid, ltp, "sl_hit")
                    _peak_net.pop(tid, None)

        except Exception as exc:
            fail_count += 1
            if fail_count % 60 == 0:
                log.error("[CH3] Monitor error (repeated %dx): %s", fail_count, exc)
            else:
                log.warning("[CH3] Monitor error: %s", exc)


# ---------------------------------------------------------------------------
# Channel ID normalization
# ---------------------------------------------------------------------------
def _normalize_channel_id(raw: str | int) -> int | None:
    try:
        raw_id = int(str(raw).strip())
        if raw_id > 0:
            return int(f"-100{raw_id}")
        elif not str(raw_id).startswith("-100"):
            return int(f"-100{abs(raw_id)}")
        return raw_id
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Main listener
# ---------------------------------------------------------------------------
async def start_listener() -> None:
    from telethon import TelegramClient, events

    api_id = int(os.getenv("TELEGRAM_API_ID", "0"))
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    phone = os.getenv("TELEGRAM_PHONE", "")
    ch3_id = os.getenv("SIGNAL_CHANNEL3_ID", "")

    if not all([api_id, api_hash, phone, ch3_id]):
        log.error("Missing env vars: TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL3_ID")
        return

    ch3_int = _normalize_channel_id(ch3_id)
    if not ch3_int:
        log.error("Invalid SIGNAL_CHANNEL3_ID: %s", ch3_id)
        return

    session_path = os.path.join(os.path.dirname(__file__), "..", "..", "data", "telegram_ch3.session")
    client = TelegramClient(session_path, api_id, api_hash, catch_up=True)

    _telegram_connected = False
    try:
        await client.start(phone=phone)
        me = await client.get_me()
        log.info("Logged in as %s (id=%s)", me.first_name, me.id)
        _notify(f"CH3 listener started as {me.first_name}")
        _telegram_connected = True
        try:
            await client.get_entity(ch3_int)
            log.info("Resolved entity for CH3 channel %s", ch3_int)
        except Exception as err:
            log.warning("Could not resolve CH3 entity %s: %s", ch3_int, err)
    except Exception as err:
        log.error("Telegram connection failed: %s", err)
        return

    # Pre-load instrument master so first trade doesn't wait 87s for download
    try:
        from src.broker.upstox_client import load_fo_instruments
        instruments = load_fo_instruments()
        _build_instrument_index(instruments)
        del instruments
        log.info("[CH3] Instrument master pre-loaded + indexed (%d symbols in index)", len(_instrument_index))
    except Exception as exc:
        log.warning("[CH3] Instrument pre-load failed (will retry on first trade): %s", exc)

    # Start position monitor
    asyncio.get_event_loop().create_task(_monitor_positions())
    log.info("[CH3] Position monitor started (check every 1s)")

    # Catch-up: check recent messages we may have missed during restart
    try:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        _IST = ZoneInfo(config.TIMEZONE)
        _cutoff = datetime.now(_IST) - timedelta(seconds=120)
        _entity = await client.get_entity(ch3_int)
        async for _msg in client.iter_messages(_entity, limit=5):
            if not _msg.text or _msg.date.astimezone(_IST) < _cutoff:
                continue
            _sig = parse_signal_ch3(_msg.text)
            if _sig:
                log.info("[CH3] CATCH-UP signal found (%s ago): %s %s %s",
                         datetime.now(_IST) - _msg.date.astimezone(_IST), _sig.symbol, _sig.strike, _sig.option_type)
                loop = asyncio.get_event_loop()
                _res = await loop.run_in_executor(_signal_executor, lambda: execute_signal(_sig))
                if _res["placed"]:
                    _notify(f"*[CH3] CATCH-UP order placed*\n{_res['symbol']} x{_res['qty']}\nEntry: {_res['entry']}")
                    log.info("[CH3] Catch-up order placed: %s", _res)
                else:
                    log.info("[CH3] Catch-up signal not executed: %s", _res["reason"])
                break  # only process the most recent signal
        log.info("[CH3] Catch-up check done")
    except Exception as exc:
        log.warning("[CH3] Catch-up check failed: %s", exc)

    _last_msg_time = [__import__("time").time()]  # mutable container for closure
    _last_seen_msg_id = [0]
    try:
        _init_entity = await client.get_entity(ch3_int)
        _init_msgs = await client.get_messages(_init_entity, limit=1)
        if _init_msgs:
            _last_seen_msg_id[0] = _init_msgs[0].id
            log.info("[CH3] Seeded last_seen_msg_id=%d", _last_seen_msg_id[0])
    except Exception as _e:
        log.warning("[CH3] Could not seed last_seen_msg_id: %s", _e)

    @client.on(events.NewMessage(chats=[ch3_int] if _telegram_connected else []))
    async def handler(event):
        _last_msg_time[0] = __import__("time").time()
        _last_seen_msg_id[0] = event.message.id
        text = event.message.text or ""
        if not text.strip():
            return

        log.info("[CH3] Channel message: %s", text[:120])

        # Check enable flag
        if not _ch3_is_enabled():
            log.info("[CH3] Disabled — ignoring signal")
            return

        # "Avoid" reply detection — when channel replies "Avoid" to a signal,
        # close that specific trade if open, or mark it to skip
        stripped_upper = text.strip().upper()
        if stripped_upper == "AVOID" or re.match(r'^AVOID\b', stripped_upper):
            replied_sig = None
            if event.message.reply_to and event.message.reply_to.reply_to_msg_id:
                try:
                    orig_msg = await client.get_messages(event.chat_id, ids=event.message.reply_to.reply_to_msg_id)
                    if orig_msg and orig_msg.text:
                        replied_sig = parse_signal_ch3(orig_msg.text)
                except Exception as exc:
                    log.warning("[CH3] Could not fetch Avoid reply-to message: %s", exc)

            if replied_sig:
                avoid_sym = f"{replied_sig.symbol} {int(replied_sig.strike)} {replied_sig.option_type}"
                log.info("[CH3] AVOID for specific signal: %s", avoid_sym)
                from src.storage import db
                db.init_db()
                with db.get_conn() as conn:
                    open_trade = conn.execute(
                        "SELECT id, broker_key FROM trades WHERE symbol = ? AND status = 'OPEN' AND channel = 'ch3' LIMIT 1",
                        (avoid_sym,),
                    ).fetchone()
                if open_trade:
                    log.info("[CH3] AVOID — closing open trade %d: %s", open_trade["id"], avoid_sym)
                    from src.broker.upstox_data import UpstoxData
                    try:
                        ud = UpstoxData()
                        ltp_data = ud._get("/v2/market-quote/ltp",
                                           params={"instrument_key": open_trade["broker_key"]}).get("data", {})
                        ltp = None
                        for item in ltp_data.values():
                            ltp = item.get("last_price")
                            break
                        if ltp:
                            _close_trade_by_id(open_trade["id"], ltp, "channel_avoid")
                            _notify(f"🚫 [CH3] AVOID — closed {avoid_sym} at {ltp:.0f}")
                        else:
                            log.warning("[CH3] AVOID — no LTP for %s, cannot close", avoid_sym)
                    except Exception as exc:
                        log.error("[CH3] AVOID close failed: %s", exc)
                else:
                    _avoid_symbols.add(avoid_sym)
                    log.info("[CH3] AVOID — %s not open yet, added to skip set", avoid_sym)
                    _notify(f"🚫 [CH3] AVOID noted — will skip {avoid_sym}")
            else:
                log.info("[CH3] AVOID message without reply-to signal, ignoring")
            return

        # Try parsing as entry signal
        sig = parse_signal_ch3(text)

        if sig is not None:
            log.info("[CH3] Parsed signal: %s %s %s trigger=%.2f SL=%.2f targets=%s",
                     sig.symbol, sig.strike, sig.option_type,
                     sig.trigger_price, sig.stop_loss, sig.targets)

            # Smart filter (1s timeout — never delay entry for filter)
            filt = None
            filter_score = None
            try:
                from src.signals.smart_filter import evaluate_signal
                loop = asyncio.get_event_loop()
                filt = await asyncio.wait_for(
                    loop.run_in_executor(None, evaluate_signal, sig.symbol, sig.option_type, "ch3", sig.trigger_price),
                    timeout=1,
                )
                filter_score = filt.score
                log.info("[CH3] FILTER: score=%d action=%s reasons=%s", filt.score, filt.action, filt.reasons)
            except asyncio.TimeoutError:
                log.warning("[CH3] Smart filter timed out (1s) — proceeding without filter")
            except Exception as exc:
                log.warning("[CH3] Smart filter failed: %s", exc)

            filter_line = f"Filter: {filt.action} (score {filt.score}/100)" if filt else "Filter: unavailable"
            reason_lines = "\n".join(f"  • {r}" for r in filt.reasons[:5]) if filt else ""
            filter_tag = ""
            if filt and filt.action == "SKIP":
                filter_tag = " (filter: SKIP)"
            elif filt and filt.action == "REDUCE":
                filter_tag = " (filter: REDUCE)"

            # Fire-and-forget: execute in background so handler returns immediately
            # and new signals are processed without waiting for trigger/order completion
            _handler_msg_id = event.message.id

            async def _execute_in_background(_sig=sig, _fs=filter_score, _fl=filter_line, _rl=reason_lines, _ft=filter_tag, _mid=_handler_msg_id):
                try:
                    loop = asyncio.get_event_loop()
                    result = await loop.run_in_executor(_signal_executor, lambda: execute_signal(_sig, filter_score=_fs))
                    _notify(
                        f"*[CH3] Signal received — {'executed' if result['placed'] else 'skipped'}{_ft}*\n"
                        f"{_sig.action} {_sig.symbol} {int(_sig.strike)} {_sig.option_type}\n"
                        f"Entry ABOVE {_sig.trigger_price} | SL: {_sig.stop_loss} | "
                        f"Targets: {', '.join(str(t) for t in _sig.targets)}\n"
                        f"{_fl}\n{_rl}"
                    )
                    if result["placed"]:
                        _msg_id_to_symbol[_mid] = result["symbol"]
                        log.info("[CH3] Mapped msg_id=%d -> %s for delete detection", _mid, result["symbol"])
                        _notify(
                            f"*[CH3] Order placed*\n"
                            f"{result['symbol']} x{result['qty']}\n"
                            f"Entry: {result['entry']} | SL: {result['sl']} | "
                            f"Target: {result['target']}\n"
                            f"{_fl}"
                        )
                        log.info("[CH3] Order placed: %s", result)
                    else:
                        _notify(f"[CH3] Signal not executed: {result['reason']}")
                        log.warning("[CH3] Signal not executed: %s", result["reason"])
                except Exception as exc:
                    log.error("[CH3] Background execute error: %s", exc)

            asyncio.get_event_loop().create_task(_execute_in_background())
            return

        # Follow-up: close/book/exit
        action, exit_price = _classify_followup(text)
        if action == "book":
            original_sig = None
            if event.message.reply_to and event.message.reply_to.reply_to_msg_id:
                try:
                    orig_msg = await client.get_messages(event.chat_id, ids=event.message.reply_to.reply_to_msg_id)
                    if orig_msg and orig_msg.text:
                        original_sig = parse_signal_ch3(orig_msg.text)
                except Exception as exc:
                    log.warning("[CH3] Could not fetch replied-to message: %s", exc)
            log.info("[CH3] Close instruction detected")
            _handle_followup(exit_price, original_sig)
            return

        log.info("[CH3] Not an entry signal or follow-up, skipping.")

    # Deleted-signal detection — treat as "Avoid" (close the trade immediately)
    @client.on(events.MessageDeleted(chats=[ch3_int] if _telegram_connected else []))
    async def on_delete(event):
        for mid in event.deleted_ids:
            sym = _msg_id_to_symbol.pop(mid, None)
            if sym is None:
                continue
            log.info("[CH3] Signal msg %d DELETED — treating as Avoid for %s", mid, sym)
            from src.storage import db
            db.init_db()
            with db.get_conn() as conn:
                open_trade = conn.execute(
                    "SELECT id, broker_key FROM trades WHERE symbol = ? AND status = 'OPEN' AND channel = 'ch3' LIMIT 1",
                    (sym,),
                ).fetchone()
            if open_trade:
                log.info("[CH3] DELETED — closing open trade %d: %s", open_trade["id"], sym)
                from src.broker.upstox_data import UpstoxData
                try:
                    ltp = UpstoxData().ltp(open_trade["broker_key"])
                    if ltp and ltp > 0:
                        _close_trade_by_id(open_trade["id"], ltp, "signal_deleted")
                        _notify(f"🗑️ [CH3] Signal DELETED — closed {sym} at {ltp:.0f}")
                    else:
                        log.warning("[CH3] DELETED — no LTP for %s, cannot close", sym)
                except Exception as exc:
                    log.error("[CH3] DELETED close error: %s", exc)
            else:
                _avoid_symbols.add(sym)
                log.info("[CH3] DELETED — %s not open yet, added to skip set", sym)
                _notify(f"🗑️ [CH3] Signal DELETED — will skip {sym}")

    # Polling fallback — poll channel every second during market hours.
    # If event handler misses messages, fetch and process them here.
    async def _health_check():
        import time as _t
        _consecutive_stale = [0]
        while True:
            from src.utils.market_calendar import now_ist
            ist_now = now_ist()
            is_market = ist_now.weekday() < 5 and 9 <= ist_now.hour < 16
            await asyncio.sleep(1 if is_market else 60)
            try:
                if not client.is_connected():
                    log.warning("[CH3] Health: connection lost — reconnecting...")
                    await client.connect()
                    log.info("[CH3] Health: reconnected (was disconnected)")
                    continue

                # Pre-build instrument index before market open so first trade is instant
                if ist_now.weekday() < 5 and ist_now.hour == 9 and ist_now.minute == 14:
                    from datetime import datetime as _dt
                    _today_str = ist_now.date().isoformat()
                    if _instrument_index_date != _today_str or not _instrument_index:
                        try:
                            from src.broker.upstox_client import load_fo_instruments
                            _insts = load_fo_instruments()
                            _build_instrument_index(_insts)
                            del _insts
                            log.info("[CH3] Pre-market index refresh: %d keys", len(_instrument_index))
                        except Exception as _ie:
                            log.warning("[CH3] Pre-market index refresh failed: %s", _ie)

                if not is_market:
                    await client.get_me()
                    _consecutive_stale[0] = 0
                    continue

                entity = await client.get_entity(ch3_int)
                msgs = await client.get_messages(entity, limit=1)
                if msgs and msgs[0].id > _last_seen_msg_id[0]:
                    if _last_seen_msg_id[0] > 0:
                        missed_count = msgs[0].id - _last_seen_msg_id[0]
                        log.warning("[CH3] Poll: handler missed %d msg(s) (last_seen=%d, channel=%d) — fetching & processing",
                                    missed_count, _last_seen_msg_id[0], msgs[0].id)
                        _consecutive_stale[0] += 1
                        try:
                            missed = await client.get_messages(entity, min_id=_last_seen_msg_id[0], limit=20)
                            missed = list(reversed(missed))
                            for m in missed:
                                if not m.text or not m.text.strip():
                                    continue
                                log.info("[CH3] Poll processing msg %d: %s", m.id, m.text[:120])
                                # Check enable flag in poll too
                                if not _ch3_is_enabled():
                                    log.info("[CH3] Poll: disabled — skipping")
                                    continue
                                # Detect "Avoid" reply in polled messages
                                _m_upper = m.text.strip().upper()
                                if _m_upper == "AVOID" or re.match(r'^AVOID\b', _m_upper):
                                    if m.reply_to and m.reply_to.reply_to_msg_id:
                                        try:
                                            _orig = await client.get_messages(entity, ids=m.reply_to.reply_to_msg_id)
                                            if _orig and _orig.text:
                                                _rsig = parse_signal_ch3(_orig.text)
                                                if _rsig:
                                                    _asym = f"{_rsig.symbol} {int(_rsig.strike)} {_rsig.option_type}"
                                                    _avoid_symbols.add(_asym)
                                                    log.info("[CH3] Poll: AVOID reply for %s", _asym)
                                        except Exception:
                                            pass
                                    continue
                                sig = parse_signal_ch3(m.text)
                                if sig:
                                    log.info("[CH3] POLL signal: %s %s %s trigger=%.2f",
                                             sig.symbol, sig.strike, sig.option_type, sig.trigger_price)

                                    _poll_msg_id = m.id

                                    async def _poll_exec(_s=sig, _pmid=_poll_msg_id):
                                        try:
                                            _notify(f"📡 [CH3] Poll caught signal: {_s.symbol} {_s.strike} {_s.option_type}")
                                            import time as _pt
                                            _pt0 = _pt.monotonic()
                                            log.info("[CH3] TIMING: poll_exec dispatching to executor")
                                            _loop = asyncio.get_event_loop()
                                            res = await _loop.run_in_executor(_signal_executor, lambda: execute_signal(_s))
                                            log.info("[CH3] TIMING: poll_exec total (incl execute_signal) %.1fs", _pt.monotonic() - _pt0)
                                            if res["placed"]:
                                                _msg_id_to_symbol[_pmid] = res["symbol"]
                                                log.info("[CH3] Poll mapped msg_id=%d -> %s for delete detection", _pmid, res["symbol"])
                                                _notify(f"✅ [CH3] POLL order placed\n{res['symbol']} x{res['qty']}\nEntry: {res['entry']}")
                                                log.info("[CH3] Poll order placed: %s", res)
                                            else:
                                                log.info("[CH3] Poll signal not executed: %s", res.get("reason"))
                                        except Exception as _e:
                                            log.error("[CH3] Poll execute error: %s", _e)
                                    asyncio.get_event_loop().create_task(_poll_exec())
                                else:
                                    log.info("[CH3] Poll msg %d: not a signal, skipping", m.id)
                        except Exception as fetch_exc:
                            log.error("[CH3] Poll fetch failed: %s", fetch_exc)
                        _last_seen_msg_id[0] = msgs[0].id
                        if _consecutive_stale[0] >= 20:
                            log.error("[CH3] Stream stale 20 times in a row — restarting process")
                            _notify("⚠️ [CH3] Stream permanently stale — restarting")
                            os._exit(1)
                    else:
                        _last_seen_msg_id[0] = msgs[0].id
                else:
                    _consecutive_stale[0] = 0
                    await client.get_me()
            except Exception as exc:
                log.warning("[CH3] Health check failed (%s) — reconnecting...", exc)
                try:
                    await client.connect()
                    log.info("[CH3] Health: reconnected after failure")
                except Exception as exc2:
                    log.error("[CH3] Health: reconnect failed: %s — will retry", exc2)

    asyncio.get_event_loop().create_task(_health_check())

    log.info("Listening for CH3 signals: ch3=%s ...", ch3_int)
    print(f"Listening for CH3 signals: ch3={ch3_int} ... (Ctrl-C to stop)")
    await client.run_until_disconnected()


def main():
    asyncio.run(start_listener())


if __name__ == "__main__":
    main()
