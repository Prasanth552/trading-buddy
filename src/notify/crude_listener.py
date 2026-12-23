"""Crude Oil MCX paper-trade listener.

Listens to "Crudeoil MCX Premium Calls" Telegram channel on the VIP account
and paper-trades signals using a fixed 40/80-point structure:
  Entry = signal price, SL = entry - 40, TGT1 = entry + 40, TGT2 = entry + 80.

Paper trade only — no real Upstox orders.

Run:  python -m src.notify.crude_listener
Env:  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_VIP_PHONE, SIGNAL_CHANNEL_CRUDE_ID
"""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import threading
import time as _time
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv

load_dotenv()

import config
from src.utils.logging import get_logger

log = get_logger("crude_listener")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
STRUCTURE_PTS = 40           # TGT1 = entry + 40, SL = entry - 40
TGT2_PTS = 80               # TGT2 = entry + 80
LOT_SIZE = 100               # CRUDEOIL regular lot
SLIPPAGE_PCT = 0.005
MAX_LOSS_PER_TRADE = 8000
MAX_DAILY_LOSS_CRUDE = 25000

_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".crude_enabled")


def _crude_is_enabled() -> bool:
    return os.path.exists(_FLAG_FILE)


# ---------------------------------------------------------------------------
# Signal parser
# ---------------------------------------------------------------------------
@dataclass
class CrudeSignal:
    strike: int
    option_type: str   # CE / PE
    entry: int
    channel_sl: int
    channel_targets: list[int]


def parse_crude_signal(text: str) -> CrudeSignal | None:
    """Parse: Buy 16 december crudeoil 7000ce@240-50 Sl 210 Target 350 400++++"""
    clean = text.replace("**", "").replace("*", "").strip()
    clean = re.sub(r'[^\x00-\x7F]+', ' ', clean).strip()
    clean = re.sub(r'\s+', ' ', clean)
    upper = clean.upper()

    if "CRUDE" not in upper:
        return None
    if "BUY" not in upper:
        return None

    # Match: 7000CE@240 or 7000 CE @240 or 7000ce@240-50
    m = re.search(r'(\d+)\s*(PE|CE)\s*@\s*(\d+)', upper)
    if not m:
        m = re.search(r'(\d+)(PE|CE)@(\d+)', upper.replace(" ", ""))
    if not m:
        return None

    strike = int(m.group(1))
    ot = m.group(2)
    entry = int(m.group(3))

    sl_m = re.search(r'SL\s*(\d+)', upper)
    ch_sl = int(sl_m.group(1)) if sl_m else entry - 40

    tgt_m = re.search(r'TARGET\s*([\d\s+]+)', upper)
    targets = []
    if tgt_m:
        targets = [int(t) for t in re.findall(r'\d+', tgt_m.group(1))]

    return CrudeSignal(
        strike=strike,
        option_type=ot,
        entry=entry,
        channel_sl=ch_sl,
        channel_targets=targets,
    )


# ---------------------------------------------------------------------------
# MCX instrument resolution
# ---------------------------------------------------------------------------
_mcx_index: dict[str, list[tuple]] = {}
_mcx_index_date: str | None = None


def _load_mcx_instruments() -> None:
    """Download full instrument master and index MCX_FO crude options."""
    global _mcx_index, _mcx_index_date
    from datetime import datetime
    from zoneinfo import ZoneInfo

    IST = ZoneInfo(config.TIMEZONE)
    today = datetime.now(IST).date()
    today_str = today.isoformat()

    if _mcx_index_date == today_str and _mcx_index:
        return

    cache = os.path.join(config.DATA_DIR, f"instruments_mcx_{today_str}.json")
    if os.path.exists(cache):
        with open(cache) as f:
            mcx_list = json.load(f)
        log.info("Loaded %d MCX instruments from cache", len(mcx_list))
    else:
        import requests
        log.info("Downloading instrument master for MCX...")
        raw = requests.get(config.UPSTOX_INSTRUMENTS_URL, timeout=180).content
        all_inst = json.loads(gzip.decompress(raw))
        mcx_list = [i for i in all_inst if i.get("segment") == "MCX_FO"]
        del all_inst
        log.info("Filtered to %d MCX_FO instruments", len(mcx_list))
        with open(cache, "w") as f:
            json.dump(mcx_list, f, separators=(",", ":"))
        # clean old
        for name in os.listdir(config.DATA_DIR):
            if name.startswith("instruments_mcx_") and name.endswith(".json") and name != os.path.basename(cache):
                try:
                    os.remove(os.path.join(config.DATA_DIR, name))
                except OSError:
                    pass

    idx: dict[str, list[tuple]] = {}
    for inst in mcx_list:
        sym = (inst.get("asset_symbol") or "").upper()
        if "CRUDE" not in sym:
            continue
        ot = inst.get("instrument_type", "")
        if ot not in ("CE", "PE"):
            continue
        sp = inst.get("strike_price")
        exp = inst.get("expiry")
        if sp is None or not isinstance(exp, (int, float)) or exp <= 0:
            continue
        from datetime import datetime
        from zoneinfo import ZoneInfo
        ed = datetime.fromtimestamp(exp / 1000, tz=ZoneInfo(config.TIMEZONE)).date()
        if ed < today:
            continue
        key = f"{int(float(sp))}|{ot}"
        idx.setdefault(key, []).append((ed, inst))

    for v in idx.values():
        v.sort(key=lambda x: x[0])

    _mcx_index = idx
    _mcx_index_date = today_str
    log.info("MCX crude index built: %d keys", len(idx))


def _resolve_crude_option(strike: int, ot: str) -> tuple[dict | None, int]:
    """Find nearest-expiry CRUDEOIL (not CRUDEOILM) option."""
    _load_mcx_instruments()
    key = f"{strike}|{ot}"
    candidates = _mcx_index.get(key, [])
    # Prefer CRUDEOIL (lot=100) over CRUDEOILM (lot=10)
    for exp_date, inst in candidates:
        sym = (inst.get("asset_symbol") or "").upper()
        if "CRUDEOILM" in sym:
            continue
        lot = int(inst.get("lot_size", 1)) or 1
        return inst, lot
    # Fallback to any
    if candidates:
        inst = candidates[0][1]
        return inst, int(inst.get("lot_size", 1)) or 1
    return None, LOT_SIZE


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def _notify(msg: str) -> None:
    def _send():
        try:
            from src.notify.telegram_bot import TelegramNotifier
            TelegramNotifier().send_message(msg)
        except Exception:
            log.warning("Notification failed: %s", msg[:80])
    threading.Thread(target=_send, daemon=True).start()


# ---------------------------------------------------------------------------
# Today's realised PnL
# ---------------------------------------------------------------------------
def _todays_realised_pnl() -> float:
    from src.storage import db
    from src.utils.market_calendar import now_ist
    today = now_ist().strftime("%Y-%m-%d")
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) as total FROM trades "
            "WHERE status LIKE 'CLOSED%%' AND pnl IS NOT NULL AND ts LIKE ? AND channel='crude'",
            (f"{today}%",),
        ).fetchone()
    return row["total"] if row else 0


# ---------------------------------------------------------------------------
# Paper trade execution
# ---------------------------------------------------------------------------
_execute_lock = threading.Lock()


def execute_paper_trade(sig: CrudeSignal) -> dict[str, Any]:
    if not _execute_lock.acquire(timeout=0.5):
        return {"placed": False, "reason": "Concurrent execution blocked"}
    try:
        return _execute_locked(sig)
    finally:
        _execute_lock.release()


def _execute_locked(sig: CrudeSignal) -> dict[str, Any]:
    from src.storage import db
    from src.utils.market_calendar import now_ist

    db.init_db()
    trade_symbol = f"CRUDEOIL {sig.strike} {sig.option_type}"

    if not _crude_is_enabled():
        return {"placed": False, "reason": "Crude disabled"}

    ch_pnl = _todays_realised_pnl()
    if ch_pnl <= -MAX_DAILY_LOSS_CRUDE:
        return {"placed": False, "reason": f"Daily loss limit: ₹{ch_pnl:+,.0f}"}

    with db.get_conn() as conn:
        dup = conn.execute(
            "SELECT id FROM trades WHERE symbol = ? AND status = 'OPEN' AND channel = 'crude' LIMIT 1",
            (trade_symbol,),
        ).fetchone()
    if dup:
        return {"placed": False, "reason": f"Duplicate: {trade_symbol} already open"}

    inst, lot_size = _resolve_crude_option(sig.strike, sig.option_type)
    if not inst:
        return {"placed": False, "reason": f"Could not resolve {trade_symbol}"}

    instrument_key = inst.get("instrument_key", "")

    # Fetch LTP for realistic paper entry
    entry_price = float(sig.entry)
    try:
        from src.broker.upstox_data import UpstoxData
        ud = UpstoxData()
        ltp_data = ud._get("/v2/market-quote/ltp",
                           params={"instrument_key": instrument_key}).get("data", {})
        for item in ltp_data.values():
            lp = item.get("last_price")
            if lp and lp > 0:
                entry_price = float(lp)
                break
    except Exception as exc:
        log.warning("LTP fetch failed, using signal price: %s", exc)

    entry_price = round(entry_price * (1 + SLIPPAGE_PCT), 2)

    # 40-point structure
    sl_price = round(entry_price - STRUCTURE_PTS, 2)
    ladder = [round(entry_price + STRUCTURE_PTS * step, 2) for step in range(1, 6)]
    tgt1_price = ladder[0]
    tgt2_price = ladder[1]
    qty = lot_size

    trade_row = {
        "ts": now_ist().isoformat(timespec="seconds"),
        "symbol": trade_symbol,
        "side": "BUY",
        "qty": qty,
        "price": entry_price,
        "stop_price": sl_price,
        "target_price": tgt1_price,
        "broker_key": instrument_key,
        "mode": "PAPER",
        "status": "OPEN",
        "is_hedge": False,
        "index_entry": sig.strike,
        "pnl": None,
        "exit_price": None,
        "channel": "crude",
        "filter_score": None,
        "targets_remaining": ",".join(str(t) for t in ladder[1:]),
    }

    trade_id = db.insert_trade(trade_row)
    log.info("[CRUDE] Paper trade opened: id=%d %s @%.2f SL=%.2f TGT1=%.2f TGT2=%.2f",
             trade_id, trade_symbol, entry_price, sl_price, tgt1_price, tgt2_price)

    _notify(
        f"📝 *[CRUDE] Paper trade*\n"
        f"{trade_symbol} x{qty}\n"
        f"Entry: {entry_price:.2f} | SL: {sl_price:.0f} | TGT1: {tgt1_price:.0f} | TGT2: {tgt2_price:.0f}"
    )

    return {
        "placed": True,
        "trade_id": trade_id,
        "symbol": trade_symbol,
        "qty": qty,
        "entry": entry_price,
        "sl": sl_price,
        "target": tgt1_price,
        "broker_key": instrument_key,
    }


# ---------------------------------------------------------------------------
# Paper close
# ---------------------------------------------------------------------------
_peak_net: dict[int, float] = {}


def _close_paper_trade(trade_id: int, exit_price: float, reason: str) -> None:
    try:
        exit_price = round(exit_price * (1 - SLIPPAGE_PCT), 2)
        from src.storage import db
        db.init_db()
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, price, qty, symbol FROM trades WHERE id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row:
                return

            gross_pnl = (exit_price - row["price"]) * row["qty"]
            status = "CLOSED" if reason != "sl_hit" else "CLOSED_SL"
            peak = _peak_net.get(row["id"])

            conn.execute(
                "UPDATE trades SET status = ?, exit_price = ?, pnl = ?, charges = 0, peak_price = ?, ts_exit = ?, exit_reason = ? WHERE id = ?",
                (status, exit_price, gross_pnl, peak,
                 now_ist().isoformat(timespec="seconds"), reason, row["id"]),
            )

            log.info("[CRUDE] Paper close (id=%d) %s: entry=%.2f exit=%.2f pnl=%.2f reason=%s",
                     row["id"], row["symbol"], row["price"], exit_price, gross_pnl, reason)
            _notify(
                f"{'🛑' if gross_pnl < 0 else '🎯'} *[CRUDE] Paper close: {reason}*\n"
                f"{row['symbol']}\n"
                f"Entry: {row['price']:.2f} | Exit: {exit_price:.2f} | P&L: {gross_pnl:+,.0f}"
            )
    except Exception as exc:
        log.error("Failed to close paper trade %d: %s", trade_id, exc)


# ---------------------------------------------------------------------------
# Position monitor
# ---------------------------------------------------------------------------
async def _monitor_positions():
    from src.storage import db
    fail_count = 0
    while True:
        await asyncio.sleep(2)
        try:
            db.init_db()
            with db.get_conn() as conn:
                rows = conn.execute(
                    "SELECT id, symbol, price, qty, stop_price, target_price, "
                    "broker_key, targets_remaining, peak_price "
                    "FROM trades WHERE status = 'OPEN' AND channel = 'crude' AND broker_key IS NOT NULL"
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
                    log.warning("[CRUDE] Monitor: LTP empty for %d trades", len(rows))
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
                net_pnl = (ltp - entry) * qty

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
                    log.warning("[CRUDE] MAX LOSS CAP %s: net=₹%.0f", trade["symbol"], net_pnl)
                    _close_paper_trade(tid, ltp, "max_loss_cap")
                    _peak_net.pop(tid, None)

                # Target hit — trail to next
                elif trade["target_price"] and ltp >= trade["target_price"]:
                    remaining = trade["targets_remaining"] or ""
                    if remaining:
                        next_tgts = [float(t) for t in remaining.split(",") if t.strip()]
                        new_sl = trade["target_price"]  # SL = target price exactly
                        if next_tgts:
                            new_tgt = next_tgts.pop(0)
                            new_remaining = ",".join(str(t) for t in next_tgts) if next_tgts else None
                            with db.get_conn() as conn:
                                conn.execute(
                                    "UPDATE trades SET stop_price=?, target_price=?, targets_remaining=? WHERE id=?",
                                    (new_sl, new_tgt, new_remaining, tid))
                            log.info("[CRUDE] TGT TRAIL %s: SL→%.0f TGT→%.0f", trade["symbol"], new_sl, new_tgt)
                            _notify(f"🎯 *[CRUDE] TGT1 hit* — {trade['symbol']}\nSL → {new_sl:.0f} | Next TGT → {new_tgt:.0f}")
                        else:
                            _close_paper_trade(tid, ltp, "all_tgt_hit")
                            _peak_net.pop(tid, None)
                    else:
                        _close_paper_trade(tid, ltp, "target_hit")
                        _peak_net.pop(tid, None)

                # SL hit
                elif trade["stop_price"] and ltp <= trade["stop_price"]:
                    log.info("[CRUDE] SL HIT %s: LTP=%.2f <= SL=%.2f", trade["symbol"], ltp, trade["stop_price"])
                    _close_paper_trade(tid, ltp, "sl_hit")
                    _peak_net.pop(tid, None)

        except Exception as exc:
            fail_count += 1
            if fail_count % 60 == 0:
                log.error("[CRUDE] Monitor error (x%d): %s", fail_count, exc)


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
    phone = os.getenv("TELEGRAM_VIP_PHONE", "")
    crude_id = os.getenv("SIGNAL_CHANNEL_CRUDE_ID", "")

    if not all([api_id, api_hash, phone, crude_id]):
        log.error("Missing env vars: TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_VIP_PHONE, SIGNAL_CHANNEL_CRUDE_ID")
        return

    crude_int = _normalize_channel_id(crude_id)
    if not crude_int:
        log.error("Invalid SIGNAL_CHANNEL_CRUDE_ID: %s", crude_id)
        return

    session_path = os.path.join(os.path.dirname(__file__), "..", "..", "data", "telegram_vip")
    client = TelegramClient(session_path, api_id, api_hash, catch_up=True)

    try:
        await client.start(phone=phone)
        me = await client.get_me()
        log.info("Logged in as %s (id=%s)", me.first_name, me.id)
        _notify(f"🛢️ Crude listener started as {me.first_name} (PAPER)")
    except Exception as err:
        log.error("Telegram connection failed: %s", err)
        return

    # Do not block Telegram startup on the MCX instrument download.  The
    # executor-backed handler can resolve lazily while this warm-up runs.
    async def _warm_mcx_index():
        try:
            await asyncio.to_thread(_load_mcx_instruments)
            log.info("[CRUDE] MCX instrument warm-up complete")
        except Exception as exc:
            log.warning("[CRUDE] Instrument pre-load failed: %s", exc)

    asyncio.create_task(_warm_mcx_index())

    # Start position monitor
    asyncio.get_event_loop().create_task(_monitor_positions())
    log.info("[CRUDE] Position monitor started")

    _last_seen_msg_id = [0]
    try:
        entity = await client.get_entity(crude_int)
        msgs = await client.get_messages(entity, limit=1)
        if msgs:
            _last_seen_msg_id[0] = msgs[0].id
    except Exception:
        pass

    @client.on(events.NewMessage(chats=[crude_int]))
    async def handler(event):
        _last_seen_msg_id[0] = event.message.id
        text = event.message.text or ""
        if not text.strip():
            return

        log.info("[CRUDE] Message: %s", text[:120])

        if not _crude_is_enabled():
            log.info("[CRUDE] Disabled — ignoring")
            return

        sig = parse_crude_signal(text)
        if not sig:
            return

        log.info("[CRUDE] Signal: %d %s @%d", sig.strike, sig.option_type, sig.entry)

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, execute_paper_trade, sig)
        if result["placed"]:
            log.info("[CRUDE] Paper trade placed: %s", result)
        else:
            log.info("[CRUDE] Signal skipped: %s", result["reason"])

    # Health check / poll fallback
    async def _health_check():
        while True:
            from src.utils.market_calendar import now_ist
            ist_now = now_ist()
            # MCX hours: ~9:00 - 23:30
            is_market = ist_now.weekday() < 5 and 9 <= ist_now.hour < 24
            await asyncio.sleep(5 if is_market else 60)
            try:
                if not client.is_connected():
                    await client.connect()
                    continue

                if not is_market:
                    await client.get_me()
                    continue

                entity = await client.get_entity(crude_int)
                msgs = await client.get_messages(entity, limit=1)
                if msgs and msgs[0].id > _last_seen_msg_id[0]:
                    if _last_seen_msg_id[0] > 0:
                        missed = await client.get_messages(entity, min_id=_last_seen_msg_id[0], limit=10)
                        for m in reversed(list(missed)):
                            if not m.text:
                                continue
                            if not _crude_is_enabled():
                                break
                            sig = parse_crude_signal(m.text)
                            if sig:
                                log.info("[CRUDE] POLL signal: %d %s @%d", sig.strike, sig.option_type, sig.entry)
                                _notify(f"📡 [CRUDE] Poll caught: CRUDEOIL {sig.strike} {sig.option_type} @{sig.entry}")
                                loop = asyncio.get_event_loop()
                                await loop.run_in_executor(None, execute_paper_trade, sig)
                    _last_seen_msg_id[0] = msgs[0].id
                else:
                    await client.get_me()
            except Exception as exc:
                log.warning("[CRUDE] Health check: %s", exc)
                try:
                    await client.connect()
                except Exception:
                    pass

    asyncio.get_event_loop().create_task(_health_check())

    log.info("Listening for crude signals: %s ... (Ctrl-C to stop)", crude_int)
    print(f"Listening for crude signals: {crude_int} ... (PAPER mode)")
    await client.run_until_disconnected()


def main():
    asyncio.run(start_listener())


if __name__ == "__main__":
    main()
