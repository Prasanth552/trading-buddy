"""Standalone channel trades dashboard — runs on port 8001.

Lightweight FastAPI app showing only channel signal trades.
Separate from the main dashboard (port 8000) for independent operation.

Run:  python -m src.dashboard.channel_app
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

import asyncio
import json
import time as _time

from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

import config
from src.storage import db
from src.utils import market_calendar as mc

load_dotenv()
app = FastAPI(title="Channel Trades", docs_url=None, redoc_url=None)

app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=4)

_db_ready = False

_api_cache: dict[str, tuple[float, dict]] = {}
_API_CACHE_TTL = 10  # seconds

# ---------------------------------------------------------------------------
# WebSocket hub — push updates to all connected clients
# ---------------------------------------------------------------------------
_ws_clients: set[WebSocket] = set()
_ws_last_message: dict | None = None


async def _ws_broadcast(data: dict) -> None:
    msg = json.dumps(data)
    async def send(ws: WebSocket):
        try:
            await asyncio.wait_for(ws.send_text(msg), timeout=2)
        except Exception:
            _ws_clients.discard(ws)

    await asyncio.gather(*(send(ws) for ws in tuple(_ws_clients)))


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    _ws_clients.add(websocket)
    # A newly opened dashboard should not wait for the next 3-second loop
    # tick.  Reuse the latest snapshot when available; otherwise build one
    # once in a worker thread without blocking the event loop.
    try:
        message = _ws_last_message
        if message is None:
            payload, live_data = await asyncio.wait_for(
                asyncio.to_thread(_read_stats), timeout=5
            )
            message = {"type": "tick", "channels": payload,
                       "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST")}
            if live_data:
                message["live_strategies"] = live_data
        await websocket.send_text(json.dumps(message))
    except Exception:
        pass
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(websocket)


async def _ws_stats_loop():
    """Background task: push trade stats to WebSocket clients every 3s."""
    global _ws_last_message
    while True:
        if not _ws_clients:
            await asyncio.sleep(3)
            continue
        try:
            payload, live_data = await asyncio.to_thread(_read_stats)
            msg = {"type": "tick", "channels": payload,
                   "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST")}
            if live_data:
                msg["live_strategies"] = live_data
            _ws_last_message = msg
            await _ws_broadcast(msg)
        except Exception:
            pass
        await asyncio.sleep(3)


async def _ws_ltp_loop():
    """Background task: push live LTP for open trades every 1s via Upstox WS feed."""
    from src.broker.live_feed import get_feed, start_feed
    from src.broker.upstox_data import load_cached_token
    _feed_retry_ts = 0
    while True:
        await asyncio.sleep(1)
        if not _ws_clients:
            continue
        feed = get_feed()
        if not feed or not feed.connected:
            now = _time.time()
            if now - _feed_retry_ts > 60:
                _feed_retry_ts = now
                token = load_cached_token()
                if token:
                    try:
                        # Never let a broker/WebSocket connection stall the
                        # dashboard event loop.  The dashboard must remain
                        # usable even when the broker feed is unavailable.
                        await asyncio.wait_for(start_feed(token), timeout=5)
                        feed = get_feed()
                    except Exception:
                        pass
            if not feed or not feed.connected:
                continue
        try:
            open_trades = await asyncio.to_thread(
                _rows, f"""SELECT id, price, qty, broker_key, channel FROM trades
                WHERE status='OPEN' AND broker_key IS NOT NULL AND ({_STREAM_FILTER})"""
            )
            if not open_trades:
                continue
            needed_keys = {t["broker_key"] for t in open_trades}
            current_subs = feed._subscribed
            new_keys = needed_keys - current_subs
            stale_keys = current_subs - needed_keys
            if new_keys:
                feed.subscribe(list(new_keys))
            if stale_keys:
                feed.unsubscribe(list(stale_keys))
            ltp_data: dict[str, dict] = {}
            for t in open_trades:
                ltp = feed.get_ltp(t["broker_key"])
                if ltp is not None:
                    upnl = round((ltp - t["price"]) * t["qty"], 2)
                    pnl_pct = round((ltp - t["price"]) / t["price"] * 100, 2) if t["price"] else 0
                    ltp_data[str(t["id"])] = {
                        "ltp": round(ltp, 2),
                        "upnl": upnl,
                        "pnl_pct": pnl_pct,
                        "ch": t["channel"],
                    }
            if ltp_data:
                await _ws_broadcast({
                    "type": "tick_ltp",
                    "ltp": ltp_data,
                    "now": mc.now_ist().strftime("%H:%M:%S"),
                    "feed_age": round(feed.last_tick_age, 1),
                })
        except Exception:
            pass


async def _start_live_feed():
    """Start the Upstox WebSocket feed for live market data."""
    try:
        from src.broker.upstox_data import load_cached_token
        from src.broker.live_feed import start_feed
        token = load_cached_token()
        if token:
            await start_feed(token)
            log_msg = "LiveFeed WebSocket started"
        else:
            log_msg = "LiveFeed skipped — no token (will retry when token available)"
        import logging
        logging.getLogger("channel_app").info(log_msg)
    except Exception as e:
        import logging
        logging.getLogger("channel_app").warning("LiveFeed startup failed: %s", e)


@app.on_event("startup")
async def _start_ws_push():
    asyncio.create_task(_ws_stats_loop())
    asyncio.create_task(_ws_ltp_loop())
    # Do not connect to Upstox during ASGI startup.  A slow/unreachable broker
    # feed previously left Uvicorn stuck in "Waiting for application startup"
    # with port 8001 never listening.  _ws_ltp_loop retries lazily after a
    # browser has connected, with a bounded timeout.

_CHANNEL_FILTER_BASE = "(symbol LIKE '% % CE' OR symbol LIKE '% % PE')"

# Channel 1 = old trades (channel IS NULL or 'ch1'), Channel 2 = 'ch2'
_CH_FILTERS = {
    "ch1": f"({_CHANNEL_FILTER_BASE} AND (channel IS NULL OR channel = 'ch1'))",
    "ch1b": f"({_CHANNEL_FILTER_BASE} AND channel = 'ch1b')",
    "ch2": f"({_CHANNEL_FILTER_BASE} AND channel = 'ch2' AND ts >= '2026-08-20')",
    "ch3": f"({_CHANNEL_FILTER_BASE} AND channel = 'ch3')",
    "ch5": f"({_CHANNEL_FILTER_BASE} AND channel = 'ch5')",
    "oeh": f"({_CHANNEL_FILTER_BASE} AND channel = 'oeh')",
    "oel": f"({_CHANNEL_FILTER_BASE} AND channel = 'oel')",
    "orb": f"({_CHANNEL_FILTER_BASE} AND channel IN ('orb','orb_ce','orb_pe'))",
    "orb_ce": f"({_CHANNEL_FILTER_BASE} AND channel = 'orb_ce')",
    "orb_pe": f"({_CHANNEL_FILTER_BASE} AND channel = 'orb_pe')",
    "pdhl": f"({_CHANNEL_FILTER_BASE} AND channel = 'pdhl')",
    "orf": f"({_CHANNEL_FILTER_BASE} AND channel = 'orf')",
    "aft": f"({_CHANNEL_FILTER_BASE} AND channel = 'aft')",
    "bsq": f"({_CHANNEL_FILTER_BASE} AND channel IN ('bsq','bsq_ce','bsq_pe'))",
    "bsq_ce": f"({_CHANNEL_FILTER_BASE} AND channel = 'bsq_ce')",
    "bsq_pe": f"({_CHANNEL_FILTER_BASE} AND channel = 'bsq_pe')",
    "ch2f": f"({_CHANNEL_FILTER_BASE} AND channel = 'ch2f')",
    "ch1f": f"({_CHANNEL_FILTER_BASE} AND (channel IS NULL OR channel = 'ch1') AND filter_score >= 50)",
    "crude": "(symbol LIKE 'CRUDEOIL%' AND channel = 'crude')",
    "paper": "(channel = 'paper')",
    "cepe": "(channel = 'cepe')",
    "cepe_v3": "(channel = 'cepe_v3')",
}


# Keep the existing stream channels and include all visible tabs.
_STREAM_CHANNELS = ("oeh", "ch1", "ch2", "ch3", "ch5", "crude", "paper", "cepe",
                    "oel", "orb_ce", "orb_pe", "bsq_ce", "bsq_pe", "pdhl", "orf", "aft", "cepe_v3")
# The heartbeat only needs channel aggregates.  Keep the legacy NULL-channel
# CH1 symbol guard, but use the indexed channel column for explicit channels;
# repeating the `% % CE/PE` scan for every branch made WebSocket ticks slow.
_STREAM_FILTER = " OR ".join(
    [f"({_CHANNEL_FILTER_BASE} AND (channel IS NULL OR channel = 'ch1'))"]
    + [f"(channel = '{ch}')" for ch in _STREAM_CHANNELS if ch != "ch1"]
)


def _read_stats():
    today = mc.now_ist().date().isoformat()
    rows = _rows(f"""
        SELECT COALESCE(channel,'ch1') AS ch, COUNT(*) AS total,
               SUM(status='OPEN') AS open, SUM(status LIKE 'CLOSED%') AS closed,
               COUNT(CASE WHEN pnl>0 THEN 1 END) AS wins,
               COUNT(CASE WHEN pnl<=0 THEN 1 END) AS losses,
               COALESCE(SUM(pnl),0) AS total_pnl,
               COALESCE(SUM(CASE WHEN ts>=? THEN pnl END),0) AS today_pnl,
               SUM(ts>=?) AS today_count
        FROM trades WHERE {_STREAM_FILTER} GROUP BY COALESCE(channel,'ch1')
    """, (today, today))
    payload = {ch: dict(total=0, open=0, closed=0, wins=0, losses=0,
                        total_pnl=0, today_pnl=0, today_count=0, win_rate=0)
               for ch in _STREAM_CHANNELS}
    for row in rows:
        row["win_rate"] = round(row["wins"] / row["closed"] * 100, 1) if row["closed"] else 0
        for key in ("today_pnl", "total_pnl"):
            row[key] = round(row[key], 2)
        ch = row.pop("ch")
        payload[ch] = row
    # Strategy positions have their own endpoint and refresh timer.  Do not
    # initialize/query that separate database on every channel heartbeat: it
    # made the normal dashboard appear offline whenever the strategy DB was
    # busy.
    return payload, None


def _ch_filter(channel: str) -> str:
    return _CH_FILTERS.get(channel, _CH_FILTERS["ch1"])


def _ensure_db():
    global _db_ready
    if not _db_ready:
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_channel ON trades(channel)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts)")
        _db_ready = True


def _rows(query: str, params: tuple = ()) -> list[dict[str, Any]]:
    _ensure_db()
    with db.get_read_conn() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


@app.get("/api/trades")
def api_trades(channel: str = "ch1") -> JSONResponse:
    _ensure_db()
    cf = _ch_filter(channel)
    rows = _rows(
        f"SELECT id, ts, symbol, side, qty, price, exit_price, pnl, mode, status, "
        f"stop_price, target_price, index_entry, broker_key, charges "
        f"FROM trades WHERE {cf} ORDER BY id DESC LIMIT 100")
    return JSONResponse(rows)


@app.get("/api/stats")
def api_stats(channel: str = "ch1") -> JSONResponse:
    _ensure_db()
    cf = _ch_filter(channel)
    today_iso = mc.now_ist().date().isoformat()
    with db.get_read_conn() as conn:
        row = conn.execute(f"""SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS open_count,
            SUM(CASE WHEN status LIKE 'CLOSED%' THEN 1 ELSE 0 END) AS closed,
            SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
            SUM(CASE WHEN pnl IS NOT NULL AND pnl <= 0 THEN 1 ELSE 0 END) AS losses,
            COALESCE(SUM(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS total_pnl,
            COALESCE(MAX(pnl),0) AS best,
            COALESCE(MIN(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS worst,
            COALESCE(AVG(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS avg_pnl,
            COALESCE(SUM(CASE WHEN pnl IS NOT NULL AND ts >= '{today_iso}' THEN pnl END),0) AS today_pnl,
            SUM(CASE WHEN ts >= '{today_iso}' THEN 1 ELSE 0 END) AS today_count,
            COALESCE(SUM(CASE WHEN charges IS NOT NULL THEN charges END),0) AS total_charges,
            COALESCE(SUM(CASE WHEN charges IS NOT NULL AND ts >= '{today_iso}' THEN charges END),0) AS today_charges,
            COALESCE(SUM(CASE WHEN status='OPEN' THEN price * qty END),0) AS utilized
        FROM trades WHERE {cf}""").fetchone()
        s = dict(row)
        pnl_series = [dict(r) for r in conn.execute(
            f"SELECT ts, pnl FROM trades WHERE {cf} AND pnl IS NOT NULL ORDER BY id"
        ).fetchall()]

    closed = s["closed"] or 0
    wins = s["wins"] or 0
    win_rate = (wins / closed * 100) if closed > 0 else 0
    cumulative = []
    running = 0
    for r in pnl_series:
        running += r["pnl"]
        cumulative.append({"ts": r["ts"], "pnl": r["pnl"], "cumulative": round(running, 2)})

    return JSONResponse({
        "total": s["total"], "open": s["open_count"] or 0, "closed": closed,
        "wins": wins, "losses": s["losses"] or 0, "win_rate": round(win_rate, 1),
        "total_pnl": round(s["total_pnl"], 2), "best_trade": round(s["best"], 2),
        "worst_trade": round(s["worst"], 2), "avg_pnl": round(s["avg_pnl"], 2),
        "today_pnl": round(s["today_pnl"], 2), "today_count": s["today_count"] or 0,
        "total_charges": round(s["total_charges"], 2), "today_charges": round(s["today_charges"], 2),
        "capital": config.CH1_CAPITAL if channel == "ch1" else 100000, "utilized": round(s["utilized"], 2),
        "pnl_curve": cumulative,
        "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
    })


@app.get("/api/nifty-open")
def nifty_open():
    with db.get_conn() as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nifty_paper'").fetchone()
        rows = conn.execute("SELECT day,payload FROM nifty_paper ORDER BY day DESC LIMIT 60") if exists else []
        now = mc.now_ist()
        days = [dict(day=r["day"], **json.loads(r["payload"])) for r in rows]
        today = str(now.date())
        stamp = days[0]["asof"] if days and days[0]["day"] == today else "00:00"
        minutes = int(stamp[:2])*60 + int(stamp[3:])
        stale = (mc.is_trading_day(now.date()) and now.strftime("%H:%M") >= "09:18"
                 and minutes < min(930, now.hour*60 + now.minute - 2))
        return {"today": today, "days": days, "stale": stale}


@app.get("/api/all")
def api_all(channel: str = "ch1", compact: bool = False) -> JSONResponse:
    """Combined stats + trades in one call to reduce round trips."""
    if channel not in _CH_FILTERS:
        return JSONResponse({"error": "Unknown channel"}, status_code=400)
    cache_key = f"all:{channel}:{compact}"
    now = _time.monotonic()
    cached = _api_cache.get(cache_key)
    if cached and now - cached[0] < 2:
        return JSONResponse(cached[1])
    _ensure_db()
    cf = _ch_filter(channel)
    today_iso = mc.now_ist().date().isoformat()
    with db.get_read_conn() as conn:
        stats_row = conn.execute(f"""SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS open_count,
            SUM(CASE WHEN status LIKE 'CLOSED%' THEN 1 ELSE 0 END) AS closed,
            SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
            SUM(CASE WHEN pnl IS NOT NULL AND pnl <= 0 THEN 1 ELSE 0 END) AS losses,
            COALESCE(SUM(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS total_pnl,
            COALESCE(MAX(pnl),0) AS best,
            COALESCE(MIN(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS worst,
            COALESCE(AVG(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS avg_pnl,
            COALESCE(SUM(CASE WHEN pnl IS NOT NULL AND ts >= '{today_iso}' THEN pnl END),0) AS today_pnl,
            SUM(CASE WHEN ts >= '{today_iso}' THEN 1 ELSE 0 END) AS today_count,
            COALESCE(SUM(CASE WHEN charges IS NOT NULL THEN charges END),0) AS total_charges,
            COALESCE(SUM(CASE WHEN charges IS NOT NULL AND ts >= '{today_iso}' THEN charges END),0) AS today_charges,
            COALESCE(SUM(CASE WHEN status='OPEN' THEN price * qty END),0) AS utilized
        FROM trades WHERE {cf}""").fetchone()
        s = dict(stats_row)
        pnl_series = [dict(r) for r in conn.execute(
            f"SELECT ts, pnl FROM trades WHERE {cf} AND pnl IS NOT NULL ORDER BY id"
        ).fetchall()]
        columns = {r[1] for r in conn.execute("PRAGMA table_info(trades)")}
        exit_time = "ts_exit" if "ts_exit" in columns else "NULL"
        fields = ("id, ts, symbol, side, qty, price, exit_price, pnl, mode, status, "
                  f"stop_price, target_price, index_entry, broker_key, charges, {exit_time} AS exit_ts")
        trades = [dict(r) for r in conn.execute(
            f"SELECT {fields} FROM trades WHERE {cf} ORDER BY id DESC LIMIT 100"
        )]
        if compact and s["open_count"] and sum(t["status"] == "OPEN" for t in trades) < s["open_count"]:
            trades.extend(dict(r) for r in conn.execute(
                f"SELECT {fields} FROM trades WHERE {cf} AND status='OPEN' AND id<? ORDER BY id DESC",
                (trades[-1]["id"],)
            ))

    closed = s["closed"] or 0
    wins = s["wins"] or 0
    win_rate = (wins / closed * 100) if closed > 0 else 0
    cumulative = []
    running = 0
    for r in pnl_series:
        running += r["pnl"]
        cumulative.append(round(running, 2) if compact else
                          {"ts": r["ts"], "pnl": r["pnl"], "cumulative": round(running, 2)})

    payload = {
        "stats": {
            "total": s["total"], "open": s["open_count"] or 0, "closed": closed,
            "wins": wins, "losses": s["losses"] or 0, "win_rate": round(win_rate, 1),
            "total_pnl": round(s["total_pnl"], 2), "best_trade": round(s["best"], 2),
            "worst_trade": round(s["worst"], 2), "avg_pnl": round(s["avg_pnl"], 2),
            "today_pnl": round(s["today_pnl"], 2), "today_count": s["today_count"] or 0,
            "total_charges": round(s["total_charges"], 2), "today_charges": round(s["today_charges"], 2),
            "capital": config.CH1_CAPITAL if channel == "ch1" else 100000, "utilized": round(s["utilized"], 2),
            "pnl_curve": cumulative,
            "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        },
        "trades": trades,
    }
    _api_cache[cache_key] = (now, payload)
    return JSONResponse(payload)


@app.get("/api/ltp")
def api_ltp(channel: str = "ch1") -> JSONResponse:
    """Fetch live LTP for all open channel trades — uses WebSocket feed first, REST fallback."""
    _ensure_db()
    cf = _ch_filter(channel)
    with db.get_read_conn() as conn:
        rows = conn.execute(
            f"SELECT id, broker_key FROM trades WHERE {cf} "
            "AND status = 'OPEN' AND broker_key IS NOT NULL"
        ).fetchall()
    if not rows:
        return JSONResponse({})

    keys = {r["broker_key"]: r["id"] for r in rows}
    result: dict[str, float] = {}
    missing_keys: dict[str, int] = {}

    # Try live feed cache first (instant, no API call)
    from src.broker.live_feed import get_feed
    feed = get_feed()
    for bkey, tid in keys.items():
        ltp = feed.get_ltp(bkey) if feed else None
        if ltp is not None:
            result[str(tid)] = ltp
        else:
            missing_keys[bkey] = tid

    # REST fallback for any instruments not in the feed
    if missing_keys:
        try:
            import requests as _req
            from src.broker.upstox_data import load_cached_token
            token = load_cached_token()
            if token:
                resp = _req.get("https://api.upstox.com/v2/market-quote/ltp",
                                params={"instrument_key": ",".join(missing_keys.keys())},
                                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                timeout=10)
                data = resp.json().get("data", {})
                for item in data.values():
                    ikey = item.get("instrument_token", "")
                    tid = missing_keys.get(ikey)
                    if tid is not None:
                        result[str(tid)] = item.get("last_price", 0)
        except Exception:
            pass

    return JSONResponse(result)


@app.get("/api/feed-status")
def api_feed_status() -> JSONResponse:
    """Live feed diagnostics."""
    from src.broker.live_feed import get_feed
    feed = get_feed()
    if not feed:
        return JSONResponse({"connected": False, "reason": "not started"})
    age = feed.last_tick_age
    return JSONResponse({
        "connected": feed.connected,
        "subscribed": feed.subscribed_count,
        "last_tick_age": round(age, 1) if age < 1e9 else None,
        "cached_instruments": len(feed.get_all_ltp()),
    })


@app.get("/api/ml")
def api_ml() -> JSONResponse:
    try:
        _ensure_db()
        with db.get_conn() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='ml_signals'"
            ).fetchone()
            if not tbl:
                return JSONResponse({"enabled": False})
            today = mc.now_ist().date().isoformat()
            sigs = [dict(r) for r in conn.execute(
                "SELECT * FROM ml_signals WHERE date=? ORDER BY id DESC", (today,)
            ).fetchall()]
            closed = [s for s in sigs if s["status"] == "CLOSED"]
            wins = sum(1 for s in closed if (s["pnl"] or 0) > 0)
            total_pnl = sum(s["pnl"] or 0 for s in closed)
            return JSONResponse({
                "enabled": True, "date": today, "signals": sigs,
                "open_count": sum(1 for s in sigs if s["status"] == "OPEN"),
                "closed_count": len(closed),
                "summary": {
                    "total_trades": len(closed),
                    "wins": wins, "losses": len(closed) - wins,
                    "win_rate": f"{wins/len(closed)*100:.0f}%" if closed else "—",
                    "net_pnl": round(total_pnl, 2),
                    "open_trades": sum(1 for s in sigs if s["status"] == "OPEN"),
                },
            })
    except Exception:  # noqa: BLE001
        return JSONResponse({"enabled": False})


@app.get("/api/strategy/summary")
def api_strategy_summary(days: int = 30) -> JSONResponse:
    cache_key = f"strat_sum:{days}"
    now = _time.monotonic()
    cached = _api_cache.get(cache_key)
    if cached and now - cached[0] < 30:
        return JSONResponse(cached[1])
    try:
        from src.strategy.live_runner import get_daily_summary
        payload = get_daily_summary(days)
        _api_cache[cache_key] = (now, payload)
        return JSONResponse(payload)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/strategy/today")
def api_strategy_today() -> JSONResponse:
    try:
        from src.strategy.live_runner import get_today_detail
        return JSONResponse(get_today_detail())
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/strategy/live")
def api_strategy_live() -> JSONResponse:
    """Live intraday positions with OPEN/CLOSED status and unrealized P&L."""
    try:
        from src.strategy.intraday_tracker import get_live_summary, get_live_positions
        summary = get_live_summary()
        positions = get_live_positions()
        return JSONResponse({"summary": summary, "positions": positions})
    except Exception as exc:
        return JSONResponse({"error": str(exc), "summary": {}, "positions": []}, status_code=200)


@app.get("/api/strategy/history")
def api_strategy_history(days: int = 30) -> JSONResponse:
    try:
        from src.strategy.live_runner import get_history
        return JSONResponse(get_history(days))
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.post("/api/strategy/run")
def api_strategy_run(run_date: str = None) -> JSONResponse:
    """Trigger strategy run for a specific date (or today)."""
    try:
        from datetime import date as _date
        from src.strategy.live_runner import run_day
        d = _date.fromisoformat(run_date) if run_date else mc.now_ist().date()
        res = run_day(d, lots=1, force=True)
        summary = {s: {"day_pnl": data["day_pnl"]} for s, data in res.items()}
        return JSONResponse({"date": d.isoformat(), "results": summary})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.post("/api/strategy/backfill")
def api_strategy_backfill(from_date: str = None, to_date: str = None) -> JSONResponse:
    """Backfill strategy results for a date range."""
    try:
        from datetime import date as _date
        from src.strategy.live_runner import backfill
        fd = _date.fromisoformat(from_date) if from_date else _date.today() - __import__('datetime').timedelta(days=30)
        td = _date.fromisoformat(to_date) if to_date else _date.today()
        backfill(fd, td)
        return JSONResponse({"status": "ok", "from": fd.isoformat(), "to": td.isoformat()})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


# ---------------------------------------------------------------------------
# Stock Strategy API endpoints
# ---------------------------------------------------------------------------
@app.get("/api/stock-strategy/summary")
def api_stock_strategy_summary(days: int = 90) -> JSONResponse:
    cache_key = f"stock_sum:{days}"
    now = _time.monotonic()
    cached = _api_cache.get(cache_key)
    if cached and now - cached[0] < 30:
        return JSONResponse(cached[1])
    try:
        from src.strategy.stock_runner import get_daily_summary
        payload = get_daily_summary(days)
        _api_cache[cache_key] = (now, payload)
        return JSONResponse(payload)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

@app.get("/api/stock-strategy/today")
def api_stock_strategy_today() -> JSONResponse:
    try:
        from src.strategy.stock_runner import get_today_detail
        return JSONResponse(get_today_detail())
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

@app.get("/api/stock-strategy/stocks")
def api_stock_strategy_stocks(days: int = 90) -> JSONResponse:
    try:
        from src.strategy.stock_runner import get_stock_summary
        return JSONResponse(get_stock_summary(days))
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

@app.post("/api/stock-strategy/backfill")
def api_stock_strategy_backfill(from_date: str = None, to_date: str = None) -> JSONResponse:
    try:
        from datetime import date as _date
        from src.strategy.stock_runner import backfill
        fd = _date.fromisoformat(from_date) if from_date else _date.today() - __import__('datetime').timedelta(days=30)
        td = _date.fromisoformat(to_date) if to_date else _date.today()
        backfill(fd, td)
        return JSONResponse({"status": "ok", "from": fd.isoformat(), "to": td.isoformat()})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/strategy/trades")
def api_strategy_trades(strategy: str = None, date: str = None, days: int = 45) -> JSONResponse:
    """Full trade detail rows for strategy tab drill-down."""
    try:
        from src.strategy.live_runner import init_strategy_db
        init_strategy_db()
        with db.get_conn() as conn:
            if date:
                rows = conn.execute(
                    "SELECT * FROM strategy_results WHERE date=? ORDER BY strategy, idx",
                    (date,)).fetchall()
            elif strategy:
                from datetime import date as _d, timedelta as _td
                cutoff = (_d.today() - _td(days=days)).isoformat()
                rows = conn.execute(
                    "SELECT * FROM strategy_results WHERE strategy=? AND date>=? ORDER BY date DESC, idx",
                    (strategy, cutoff)).fetchall()
            else:
                from datetime import date as _d, timedelta as _td
                cutoff = (_d.today() - _td(days=days)).isoformat()
                rows = conn.execute(
                    "SELECT * FROM strategy_results WHERE date>=? ORDER BY date DESC, strategy, idx",
                    (cutoff,)).fetchall()
        return JSONResponse([dict(r) for r in rows])
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/stock-strategy/active")
def api_stock_strategy_active() -> JSONResponse:
    """Active stock spread positions — entered before today, not yet exited."""
    try:
        from src.strategy.stock_runner import init_stock_strategy_db
        init_stock_strategy_db()
        today = mc.now_ist().date().isoformat()
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM stock_strategy_results "
                "WHERE skipped=0 AND entry_date <= ? AND exit_date >= ? "
                "ORDER BY strategy, stock",
                (today, today)).fetchall()
        result = {}
        for r in rows:
            r = dict(r)
            s = r["strategy"]
            if s not in result:
                result[s] = {"day_pnl": 0.0, "stocks": {}}
            result[s]["stocks"][r["stock"]] = r
            result[s]["day_pnl"] += r["net_pnl"] or 0
        for s in result:
            result[s]["day_pnl"] = round(result[s]["day_pnl"], 2)
        return JSONResponse(result)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/stock-strategy/trades")
def api_stock_strategy_trades(strategy: str = None, date: str = None, days: int = 120) -> JSONResponse:
    """Full trade detail rows for stocks tab drill-down."""
    try:
        from src.strategy.stock_runner import init_stock_strategy_db
        init_stock_strategy_db()
        with db.get_conn() as conn:
            if date:
                rows = conn.execute(
                    "SELECT * FROM stock_strategy_results WHERE date=? AND skipped=0 ORDER BY strategy, stock",
                    (date,)).fetchall()
            elif strategy:
                from datetime import date as _d, timedelta as _td
                cutoff = (_d.today() - _td(days=days)).isoformat()
                rows = conn.execute(
                    "SELECT * FROM stock_strategy_results WHERE strategy=? AND date>=? AND skipped=0 ORDER BY date DESC, stock",
                    (strategy, cutoff)).fetchall()
            else:
                from datetime import date as _d, timedelta as _td
                cutoff = (_d.today() - _td(days=days)).isoformat()
                rows = conn.execute(
                    "SELECT * FROM stock_strategy_results WHERE date>=? AND skipped=0 ORDER BY date DESC, strategy, stock",
                    (cutoff,)).fetchall()
        return JSONResponse([dict(r) for r in rows])
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.post("/api/stock-strategy/refresh")
def api_stock_strategy_refresh() -> JSONResponse:
    """Re-evaluate active positions with fresh candle data."""
    try:
        from src.strategy.stock_runner import refresh_active_positions
        updated = refresh_active_positions()
        _api_cache.pop("stock_sum:120", None)
        _api_cache.pop("stock_sum:90", None)
        return JSONResponse({"updated": updated, "count": len(updated)})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/stock-strategy/daily-pnl")
def api_stock_strategy_daily_pnl(days: int = 120, strategy: str = None) -> JSONResponse:
    """Per-exit-date P&L breakdown for the daily view."""
    try:
        from datetime import date as _d, timedelta as _td
        from src.strategy.stock_runner import init_stock_strategy_db
        init_stock_strategy_db()
        cutoff = (_d.today() - _td(days=days)).isoformat()
        with db.get_conn() as conn:
            if strategy:
                rows = conn.execute(
                    "SELECT * FROM stock_strategy_results WHERE date>=? AND skipped=0 "
                    "AND strategy=? ORDER BY exit_date DESC, stock",
                    (cutoff, strategy)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stock_strategy_results WHERE date>=? AND skipped=0 "
                    "ORDER BY exit_date DESC, stock",
                    (cutoff,)).fetchall()
        by_exit = {}
        for r in rows:
            r = dict(r)
            ed = r.get("exit_date") or r.get("date")
            if ed not in by_exit:
                by_exit[ed] = {"date": ed, "pnl": 0, "trades": [], "wins": 0}
            by_exit[ed]["pnl"] += r.get("net_pnl") or 0
            by_exit[ed]["trades"].append(r)
            if (r.get("net_pnl") or 0) > 0:
                by_exit[ed]["wins"] += 1
        result = []
        for d in sorted(by_exit, reverse=True):
            v = by_exit[d]
            v["pnl"] = round(v["pnl"], 2)
            v["count"] = len(v["trades"])
            result.append(v)
        return JSONResponse(result)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@app.get("/api/stock-strategy/live")
def api_stock_strategy_live() -> JSONResponse:
    """Live stock spread positions (real prices via ema20_rsi60)."""
    try:
        from src.strategy.stock_executor import get_open_positions, get_all_positions
        return JSONResponse({
            "open": get_open_positions(),
            "history": get_all_positions(days=90),
        })
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


_ML_EMPTY = lambda: JSONResponse({"stats": {
    "total": 0, "open": 0, "closed": 0, "wins": 0, "losses": 0,
    "win_rate": 0, "total_pnl": 0, "best_trade": 0, "worst_trade": 0,
    "avg_pnl": 0, "today_pnl": 0, "today_count": 0,
    "total_charges": 0, "today_charges": 0, "capital": 0, "utilized": 0,
    "pnl_curve": [], "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
}, "trades": []})


@app.get("/api/ml/all")
def api_ml_all() -> JSONResponse:
    """ML signals shaped like /api/all so the ML tab renders identically to channel tabs."""
    try:
        _ensure_db()
        with db.get_conn() as conn:
            # Check if ml_signals table exists
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='ml_signals'"
            ).fetchone()
            if not tbl:
                return _ML_EMPTY()

            today_iso = mc.now_ist().date().isoformat()
            row = conn.execute(f"""SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) AS open_count,
                SUM(CASE WHEN status='CLOSED' THEN 1 ELSE 0 END) AS closed,
                SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN pnl IS NOT NULL AND pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                COALESCE(SUM(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS total_pnl,
                COALESCE(MAX(pnl),0) AS best,
                COALESCE(MIN(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS worst,
                COALESCE(AVG(CASE WHEN pnl IS NOT NULL THEN pnl END),0) AS avg_pnl,
                COALESCE(SUM(CASE WHEN pnl IS NOT NULL AND date='{today_iso}' THEN pnl END),0) AS today_pnl,
                SUM(CASE WHEN date='{today_iso}' THEN 1 ELSE 0 END) AS today_count,
                COALESCE(SUM(CASE WHEN status='OPEN' THEN entry*qty END),0) AS utilized
            FROM ml_signals""").fetchone()
            s = dict(row)
            pnl_series = [dict(r) for r in conn.execute(
                "SELECT ts, pnl FROM ml_signals WHERE pnl IS NOT NULL AND status='CLOSED' ORDER BY id"
            ).fetchall()]
            signals = [dict(r) for r in conn.execute(
                "SELECT * FROM ml_signals ORDER BY id DESC LIMIT 100"
            ).fetchall()]

        closed = s["closed"] or 0
        wins = s["wins"] or 0
        win_rate = (wins / closed * 100) if closed > 0 else 0
        cumulative, running = [], 0
        for r in pnl_series:
            running += r["pnl"]
            cumulative.append({"ts": r["ts"], "pnl": r["pnl"], "cumulative": round(running, 2)})

        trades = []
        for sig in signals:
            trades.append({
                "id": sig["id"], "ts": sig["ts"],
                "symbol": f"{sig['index_sym']} PE {sig['strike']}",
                "side": "BUY", "qty": sig["qty"],
                "price": sig["entry"], "exit_price": sig.get("exit_price"),
                "pnl": sig.get("pnl"), "mode": "ML",
                "status": sig["status"],
                "stop_price": sig["sl"], "target_price": sig["tgt"],
                "index_entry": sig["spot"], "broker_key": None, "charges": None,
                "confidence": sig["confidence"],
                "exit_reason": sig.get("exit_reason"),
            })

        return JSONResponse({
            "stats": {
                "total": s["total"], "open": s["open_count"] or 0, "closed": closed,
                "wins": wins, "losses": s["losses"] or 0, "win_rate": round(win_rate, 1),
                "total_pnl": round(s["total_pnl"], 2),
                "best_trade": round(s["best"], 2), "worst_trade": round(s["worst"], 2),
                "avg_pnl": round(s["avg_pnl"], 2),
                "today_pnl": round(s["today_pnl"], 2), "today_count": s["today_count"] or 0,
                "total_charges": 0, "today_charges": 0,
                "capital": 0, "utilized": round(s["utilized"], 2),
                "pnl_curve": cumulative,
                "now": mc.now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
            },
            "trades": trades,
        })
    except Exception as exc:  # noqa: BLE001
        return _ML_EMPTY()


@app.get("/api/scan")
def api_scan() -> JSONResponse:
    """Run the market scanner and return today's top signals."""
    try:
        from src.signals.market_scanner import MarketScanner
        scanner = MarketScanner()
        signals = scanner.scan()
        return JSONResponse([{
            "symbol": s.symbol,
            "option_type": s.option_type,
            "confidence": s.confidence,
            "strategy": s.strategy,
            "reasons": s.reasons,
            "entry_window": s.entry_window,
        } for s in signals])
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


_CH3_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".ch3_enabled")

@app.get("/api/ch3/status")
def api_ch3_status() -> JSONResponse:
    try:
        enabled = open(_CH3_FLAG_FILE).read().strip() != "0"
    except FileNotFoundError:
        enabled = True
    return JSONResponse({"enabled": enabled})

@app.post("/api/ch3/toggle")
def api_ch3_toggle() -> JSONResponse:
    try:
        enabled = open(_CH3_FLAG_FILE).read().strip() != "0"
    except FileNotFoundError:
        enabled = True
    new_state = not enabled
    os.makedirs(os.path.dirname(_CH3_FLAG_FILE), exist_ok=True)
    with open(_CH3_FLAG_FILE, "w") as f:
        f.write("1" if new_state else "0")
    return JSONResponse({"enabled": new_state})


_CRUDE_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".crude_enabled")

@app.get("/api/crude/status")
def api_crude_status() -> JSONResponse:
    try:
        enabled = open(_CRUDE_FLAG_FILE).read().strip() != "0"
    except FileNotFoundError:
        enabled = False
    return JSONResponse({"enabled": enabled})

@app.post("/api/crude/toggle")
def api_crude_toggle() -> JSONResponse:
    try:
        enabled = open(_CRUDE_FLAG_FILE).read().strip() != "0"
    except FileNotFoundError:
        enabled = False
    new_state = not enabled
    os.makedirs(os.path.dirname(_CRUDE_FLAG_FILE), exist_ok=True)
    with open(_CRUDE_FLAG_FILE, "w") as f:
        f.write("1" if new_state else "0")
    return JSONResponse({"enabled": new_state})


@app.post("/api/close/{trade_id}")
def api_close_trade(trade_id: int) -> JSONResponse:
    _ensure_db()
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT id, price, qty, broker_key FROM trades WHERE id = ? AND status = 'OPEN'",
            (trade_id,)).fetchone()
        if not row:
            return JSONResponse({"closed": False, "reason": "Trade not found or already closed"}, status_code=404)

    ltp = None
    if row["broker_key"]:
        try:
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": row["broker_key"]}).get("data", {})
            for item in ltp_data.values():
                ltp = item.get("last_price")
                break
        except Exception:
            pass

    if not ltp:
        return JSONResponse({"closed": False, "reason": "Could not fetch LTP"}, status_code=503)

    exit_price = float(ltp)
    gross_pnl = (exit_price - row["price"]) * row["qty"]
    from src.notify.channel_listener import calc_charges
    charges = calc_charges(row["price"], exit_price, row["qty"])
    net_pnl = gross_pnl - charges["total"]

    from src.utils.market_calendar import now_ist
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE trades SET status='CLOSED', exit_price=?, pnl=?, charges=?, ts_exit=?, exit_reason=? WHERE id=?",
            (exit_price, net_pnl, charges["total"], now_ist().isoformat(timespec="seconds"),
             "manual_dashboard", trade_id))
    import logging
    logging.getLogger("trading_buddy.dashboard").warning(
        "MANUAL CLOSE via dashboard: trade=%d exit=%.2f pnl=%.2f", trade_id, exit_price, net_pnl)
    return JSONResponse({"closed": True, "trade_id": trade_id,
                         "exit_price": exit_price, "pnl": round(net_pnl, 2)})


# --------------------------------------------------------------------------
# Forex Paper Trading endpoints (proxied from forex_app)
# --------------------------------------------------------------------------
from src.dashboard.forex_app import (
    api_status as _fx_status, api_trades as _fx_trades,
    api_daily as _fx_daily, api_equity as _fx_equity,
    api_start as _fx_start, api_stop as _fx_stop, api_reset as _fx_reset,
)
from src.dashboard import forex_app as _fxmod
import asyncio as _aio


@app.on_event("startup")
async def _forex_init():
    _fxmod._loop = _aio.get_event_loop()
    _fxmod._load_state()
    # Auto-start forex bot
    if not _fxmod._state["running"]:
        import threading
        _fxmod._state["running"] = True
        _fxmod._state["started_at"] = _fxmod._state["started_at"] or __import__('datetime').datetime.now(_fxmod.IST).strftime("%Y-%m-%d %H:%M")
        _fxmod._stop_event.clear()
        t = threading.Thread(target=_fxmod._poll_loop, daemon=True)
        t.start()
        _fxmod._save_state()


@app.get("/api/forex/status")
def fx_status():
    return _fx_status()

@app.get("/api/forex/trades")
def fx_trades(limit: int = 50):
    return _fx_trades(limit)

@app.get("/api/forex/daily")
def fx_daily():
    return _fx_daily()

@app.get("/api/forex/equity")
def fx_equity():
    return _fx_equity()

@app.post("/api/forex/start")
def fx_start():
    return _fx_start()

@app.post("/api/forex/stop")
def fx_stop():
    return _fx_stop()

@app.post("/api/forex/reset")
def fx_reset():
    return _fx_reset()


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return _PAGE


_PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Trading Buddy</title>
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#080b10">
<style>
:root{
  --bg:#080b10;--sf:#0d1117;--el:#151b25;--bd:#1e2736;
  --tx:#e2e8f0;--mt:#5e6d82;--ft:#2a3545;
  --gn:#10b981;--gd:rgba(16,185,129,.12);
  --rd:#f43f5e;--rdd:rgba(244,63,94,.12);
  --bl:#6366f1;--bld:rgba(99,102,241,.12);
  --ac:#6366f1;
  --am:#f59e0b;--amd:rgba(245,158,11,.12);
  --cy:#06b6d4;--cyd:rgba(6,182,212,.12);
  --pp:#a855f7;--ppd:rgba(168,85,247,.12);
  --glow-gn:0 0 20px rgba(16,185,129,.3);
  --glow-rd:0 0 20px rgba(244,63,94,.3);
  --glass:rgba(13,17,23,.7);
  --glass-bd:rgba(255,255,255,.06);
  --mn:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --sn:'Inter',-apple-system,system-ui,Segoe UI,Roboto,sans-serif;
}
@media(prefers-color-scheme:light){:root:not([data-theme=dark]){
  --bg:#f0f2f5;--sf:#fff;--el:#f8fafc;--bd:#e2e8f0;
  --tx:#1e293b;--mt:#64748b;--ft:#cbd5e1;
  --gn:#16a34a;--gd:rgba(22,163,74,.08);
  --rd:#dc2626;--rdd:rgba(220,38,38,.08);
  --bl:#4f46e5;--bld:rgba(79,70,229,.06);--ac:#4f46e5;
  --am:#d97706;--amd:rgba(217,119,6,.08);
  --cy:#0891b2;--cyd:rgba(8,145,178,.08);
  --pp:#9333ea;--ppd:rgba(147,51,234,.08);
  --glass:rgba(255,255,255,.7);--glass-bd:rgba(0,0,0,.06);
  --glow-gn:0 0 12px rgba(22,163,74,.2);--glow-rd:0 0 12px rgba(220,38,38,.2);
}}
:root[data-theme=light]{
  --bg:#f0f2f5;--sf:#fff;--el:#f8fafc;--bd:#e2e8f0;
  --tx:#1e293b;--mt:#64748b;--ft:#cbd5e1;
  --gn:#16a34a;--gd:rgba(22,163,74,.08);
  --rd:#dc2626;--rdd:rgba(220,38,38,.08);
  --bl:#4f46e5;--bld:rgba(79,70,229,.06);--ac:#4f46e5;
  --am:#d97706;--amd:rgba(217,119,6,.08);
  --cy:#0891b2;--cyd:rgba(8,145,178,.08);
  --pp:#9333ea;--ppd:rgba(147,51,234,.08);
  --glass:rgba(255,255,255,.7);--glass-bd:rgba(0,0,0,.06);
  --glow-gn:0 0 12px rgba(22,163,74,.2);--glow-rd:0 0 12px rgba(220,38,38,.2);
}
:root[data-theme=dark]{
  --bg:#080b10;--sf:#0d1117;--el:#151b25;--bd:#1e2736;
  --tx:#e2e8f0;--mt:#5e6d82;--ft:#2a3545;
  --gn:#10b981;--gd:rgba(16,185,129,.12);
  --rd:#f43f5e;--rdd:rgba(244,63,94,.12);
  --bl:#6366f1;--bld:rgba(99,102,241,.1);--ac:#6366f1;
  --am:#f59e0b;--amd:rgba(245,158,11,.12);
  --cy:#06b6d4;--cyd:rgba(6,182,212,.12);
  --pp:#a855f7;--ppd:rgba(168,85,247,.12);
  --glass:rgba(13,17,23,.7);--glass-bd:rgba(255,255,255,.06);
  --glow-gn:0 0 20px rgba(16,185,129,.3);--glow-rd:0 0 20px rgba(244,63,94,.3);
}

*{box-sizing:border-box;margin:0;-webkit-tap-highlight-color:transparent}
body{font-family:var(--sn);background:var(--bg);color:var(--tx);padding:0;
  line-height:1.5;-webkit-font-smoothing:antialiased;overflow-x:hidden}
.wrap{max-width:480px;margin:0 auto;padding:0 0 80px}

/* Fade-in animation for sections */
@keyframes fadeUp{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:translateY(0)}}
.sec,.hero,.chips,.cw,.pos-card,.trade-card,.str-card,.live-card,.scan-panel,.chip{
  animation:fadeUp .4s ease-out both}
.sec:nth-child(2){animation-delay:.05s}.sec:nth-child(3){animation-delay:.1s}
.sec:nth-child(4){animation-delay:.15s}.sec:nth-child(5){animation-delay:.2s}

/* Header */
.hdr{background:var(--glass);border-bottom:1px solid var(--glass-bd);padding:12px 16px;
  position:sticky;top:0;z-index:100;backdrop-filter:blur(20px) saturate(1.4);
  -webkit-backdrop-filter:blur(20px) saturate(1.4)}
.hdr-top{display:flex;align-items:center;gap:8px}
.hdr h1{font-size:18px;font-weight:800;letter-spacing:-.02em;flex:1;
  background:linear-gradient(135deg,var(--tx),var(--ac));-webkit-background-clip:text;
  -webkit-text-fill-color:transparent;background-clip:text}
.hdr h1 span{-webkit-text-fill-color:var(--ac)}
.live-dot{width:8px;height:8px;border-radius:50%;background:var(--gn);
  box-shadow:0 0 8px var(--gn),0 0 16px rgba(16,185,129,.2);animation:pulse 2s infinite}
.live-dot.off{background:var(--rd);box-shadow:0 0 8px var(--rd);animation:none}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.5;transform:scale(.85)}}
.hdr-time{font-size:10px;color:var(--mt);font-family:var(--mn)}
.feed-status{font-size:9px;font-weight:700;font-family:var(--mn);padding:2px 8px;border-radius:6px;margin-left:6px;
  backdrop-filter:blur(8px)}
.feed-status.live{color:var(--gn);background:rgba(16,185,129,.12);border:1px solid rgba(16,185,129,.2)}
.feed-status.stale{color:var(--rd);background:rgba(244,63,94,.1);border:1px solid rgba(244,63,94,.2)}
.ltp-val{transition:color .3s,text-shadow .3s}.ltp-val.flash{color:var(--ac)!important;text-shadow:0 0 8px var(--ac)}

/* Channel tabs */
.tabs{display:flex;gap:0;overflow-x:auto;-webkit-overflow-scrolling:touch;
  scrollbar-width:none;padding:8px 16px 0;background:var(--glass);
  border-bottom:1px solid var(--glass-bd);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px)}
.tabs::-webkit-scrollbar{display:none}
.tab{flex-shrink:0;padding:8px 14px;font-size:12px;font-weight:700;cursor:pointer;
  border:none;background:none;color:var(--mt);border-bottom:2px solid transparent;
  margin-bottom:-1px;font-family:var(--sn);transition:all .2s ease;white-space:nowrap;
  position:relative}
.tab:active{transform:scale(.96)}
.tab.active{color:var(--ac);border-bottom-color:var(--ac)}
.tab .ico{margin-right:3px}
.ws-badge{margin-left:4px;font-size:9px;font-family:var(--mn);font-weight:700;opacity:.9}
.ws-badge.pos{color:var(--gn);text-shadow:var(--glow-gn)}.ws-badge.neg{color:var(--rd);text-shadow:var(--glow-rd)}

/* Hero P&L card */
.hero{padding:16px;margin:12px 16px;display:flex;gap:14px;align-items:center;overflow:hidden;
  background:var(--glass);border:1px solid var(--glass-bd);border-radius:16px;
  backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  box-shadow:0 4px 24px rgba(0,0,0,.2),inset 0 1px 0 rgba(255,255,255,.04);
  position:relative}
.hero::before{content:'';position:absolute;top:0;left:0;right:0;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.08),transparent)}
.hero-pnl{flex:1;min-width:0}
.hero-pnl .label{font-size:10px;color:var(--mt);text-transform:uppercase;letter-spacing:.1em;font-weight:600}
.hero-pnl .val{font-size:30px;font-weight:800;font-family:var(--mn);font-variant-numeric:tabular-nums;
  letter-spacing:-.03em;line-height:1.1;margin:4px 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  transition:color .4s ease}
.hero-pnl .val.pos{text-shadow:var(--glow-gn)}.hero-pnl .val.neg{text-shadow:var(--glow-rd)}
.hero-pnl .sub{font-size:10px;color:var(--mt);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hero-ring{width:80px;height:80px;position:relative;flex-shrink:0}
.hero-ring canvas{width:80px;height:80px;display:block}
.hero-ring .ring-txt{position:absolute;inset:0;display:flex;flex-direction:column;
  align-items:center;justify-content:center;font-family:var(--mn)}
.hero-ring .ring-pct{font-size:14px;font-weight:800;line-height:1}
.hero-ring .ring-sub{font-size:6px;color:var(--mt);text-transform:uppercase;letter-spacing:.06em;margin-top:2px}

/* Stat chips row — swipeable */
.chips{display:flex;gap:8px;padding:0 16px 12px;overflow-x:auto;scrollbar-width:none}
.chips::-webkit-scrollbar{display:none}
.chip{flex-shrink:0;background:var(--glass);border:1px solid var(--glass-bd);border-radius:12px;
  padding:10px 14px;min-width:100px;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
  transition:transform .2s,border-color .2s;position:relative;overflow:hidden}
.chip:active{transform:scale(.97)}
.chip::after{content:'';position:absolute;top:0;left:0;right:0;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.06),transparent)}
.chip .cl{font-size:9px;color:var(--mt);text-transform:uppercase;letter-spacing:.08em;font-weight:600}
.chip .cv{font-size:16px;font-weight:800;font-family:var(--mn);font-variant-numeric:tabular-nums;margin-top:2px}
.chip .cd{font-size:9px;color:var(--mt);margin-top:2px}

/* Sections */
.sec{padding:0 16px;margin-bottom:14px}
.sec-h{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;
  color:var(--mt);margin-bottom:8px;display:flex;align-items:center;gap:6px}
.badge{background:var(--bld);color:var(--ac);font-size:10px;padding:2px 8px;
  border-radius:8px;font-weight:700}

/* Chart */
.cw{background:var(--glass);border:1px solid var(--glass-bd);border-radius:14px;padding:10px;
  position:relative;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
  box-shadow:0 2px 16px rgba(0,0,0,.15)}
.cw canvas{width:100%;height:120px;display:block}
.cl-label{position:absolute;top:8px;right:10px;font-size:10px;color:var(--mt);font-family:var(--mn)}

/* Cards for open positions */
.pos-card{background:var(--glass);border:1px solid var(--glass-bd);border-radius:14px;
  padding:12px;margin-bottom:8px;backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
  transition:transform .2s,box-shadow .2s;position:relative;overflow:hidden}
.pos-card:active{transform:scale(.98)}
.pos-card::before{content:'';position:absolute;top:0;left:0;right:0;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.06),transparent)}
.pos-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.pos-sym{font-size:13px;font-weight:700;font-family:var(--mn)}
.pos-pnl{font-size:15px;font-weight:800;font-family:var(--mn);transition:color .3s}
.pos-row{display:flex;gap:8px;flex-wrap:wrap}
.pos-tag{font-size:10px;color:var(--mt);background:rgba(255,255,255,.04);border-radius:6px;padding:3px 8px;
  border:1px solid rgba(255,255,255,.04)}
.pos-tag b{color:var(--tx);font-weight:600}
.pos-close{width:100%;margin-top:8px;padding:8px;border:1px solid rgba(244,63,94,.3);border-radius:10px;
  background:rgba(244,63,94,.08);color:var(--rd);font-size:12px;font-weight:700;cursor:pointer;
  transition:all .2s}
.pos-close:active{transform:scale(.97);background:rgba(244,63,94,.15)}

/* Trade history cards */
.trade-card{background:var(--glass);border:1px solid var(--glass-bd);border-radius:12px;
  padding:10px 12px;margin-bottom:6px;cursor:pointer;transition:all .2s ease;
  backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);position:relative;overflow:hidden}
.trade-card:active{transform:scale(.98);border-color:rgba(99,102,241,.3)}
.tc-top{display:flex;align-items:center;gap:10px}
.tc-icon{width:32px;height:32px;border-radius:10px;display:flex;align-items:center;
  justify-content:center;font-size:14px;font-weight:800;flex-shrink:0}
.tc-icon.w{background:rgba(16,185,129,.15);color:var(--gn);box-shadow:0 0 12px rgba(16,185,129,.15)}
.tc-icon.l{background:rgba(244,63,94,.15);color:var(--rd);box-shadow:0 0 12px rgba(244,63,94,.15)}
.tc-body{flex:1;min-width:0}
.tc-sym{font-size:12px;font-weight:700;font-family:var(--mn);white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.tc-meta{font-size:10px;color:var(--mt)}
.tc-pnl{font-size:14px;font-weight:800;font-family:var(--mn);text-align:right;flex-shrink:0}
.tc-detail{display:none;margin-top:8px;padding-top:8px;border-top:1px solid var(--bd)}
.trade-card.expanded .tc-detail{display:block}
.tc-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px 12px}
.tc-item{font-size:11px;color:var(--mt)}
.tc-item b{color:var(--fg);font-weight:600;font-family:var(--mn)}
.tc-reason{display:inline-block;margin-top:6px;font-size:10px;font-weight:700;
  padding:2px 8px;border-radius:4px;text-transform:uppercase;letter-spacing:.5px}
.tc-reason.tgt{background:var(--gd);color:var(--gn)}
.tc-reason.sl{background:var(--rdd);color:var(--rd)}
.tc-reason.floor{background:#f0ad4e22;color:#f0ad4e}
.tc-reason.eod{background:var(--bd);color:var(--mt)}

/* Filter pills */
.fpills{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap}
.fpill{padding:5px 14px;border:1px solid var(--bd);border-radius:20px;
  background:var(--sf);color:var(--mt);font-size:11px;cursor:pointer;font-weight:600;
  transition:all .2s ease}
.fpill:active{transform:scale(.95)}
.fpill.a{background:rgba(99,102,241,.15);color:var(--ac);border-color:var(--ac);
  box-shadow:0 0 12px rgba(99,102,241,.15)}

/* Scanner panel */
.scan-panel{background:var(--glass);border:1px solid var(--glass-bd);border-radius:14px;padding:12px;margin-bottom:8px;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}
.scan-hdr{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.scan-hdr .scan-title{font-size:12px;font-weight:700;flex:1}
.scan-btn{padding:6px 14px;border:1px solid var(--cy);border-radius:8px;background:var(--cyd);
  color:var(--cy);font-size:11px;font-weight:700;cursor:pointer}
.scan-btn:active{opacity:.7}
.scan-card{background:var(--el);border-radius:8px;padding:10px;margin-bottom:6px}
.scan-card:last-child{margin-bottom:0}
.scan-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:4px}
.scan-sym{font-size:13px;font-weight:800;font-family:var(--mn)}
.scan-conf{font-size:11px;font-weight:700;font-family:var(--mn);padding:2px 8px;
  border-radius:6px}
.scan-conf.hi{background:var(--gd);color:var(--gn)}
.scan-conf.md{background:var(--amd);color:var(--am)}
.scan-conf.lo{background:var(--rdd);color:var(--rd)}
.scan-strat{font-size:10px;color:var(--cy);font-weight:600;margin-bottom:4px}
.scan-reasons{font-size:10px;color:var(--mt);line-height:1.4}

.pill{display:inline-block;padding:2px 8px;border-radius:6px;font-size:10px;font-weight:700}
.pill.op{background:var(--amd);color:var(--am)}
.pill.cl{background:var(--gd);color:var(--gn)}
.pill.sl{background:var(--rdd);color:var(--rd)}

.empty{padding:32px;text-align:center;color:var(--mt);font-size:12px;
  background:var(--glass);border-radius:14px;border:1px solid var(--glass-bd);
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}

/* Strategy cards */
.str-card{background:var(--glass);border:1px solid var(--glass-bd);border-radius:14px;padding:12px;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);transition:transform .2s,border-color .2s}
.str-card:active{transform:scale(.98)}
.str-card.best{border-color:var(--gn);box-shadow:0 0 20px rgba(16,185,129,.12)}
.str-name{font-size:12px;font-weight:800;font-family:var(--mn);margin-bottom:4px;display:flex;align-items:center;gap:6px}
.str-pnl{font-size:22px;font-weight:800;font-family:var(--mn);font-variant-numeric:tabular-nums}
.str-stats{display:flex;gap:8px;margin-top:6px;flex-wrap:wrap}
.str-stat{font-size:10px;color:var(--mt);background:var(--el);border-radius:6px;padding:2px 8px}
.str-stat b{color:var(--tx);font-weight:600}
.str-badge{font-size:9px;padding:2px 6px;border-radius:4px;font-weight:700}
.str-badge.a{background:var(--gd);color:var(--gn)}
.str-badge.b{background:var(--amd);color:var(--am)}
.str-badge.c{background:var(--rdd);color:var(--rd)}
.str-today-card{background:var(--sf);border:1px solid var(--bd);border-radius:10px;padding:10px 12px;margin-bottom:6px}
.str-idx-row{display:flex;justify-content:space-between;align-items:center}
.str-idx-name{font-size:12px;font-weight:700;font-family:var(--mn)}
.str-idx-pnl{font-size:14px;font-weight:800;font-family:var(--mn)}
.str-idx-meta{font-size:10px;color:var(--mt);margin-top:2px}

/* Trade detail cards */
.trd-group{margin-bottom:8px}
.trd-hdr{display:flex;justify-content:space-between;align-items:center;padding:10px 12px;
  background:var(--glass);border:1px solid var(--glass-bd);border-radius:12px;cursor:pointer;
  -webkit-tap-highlight-color:transparent;transition:all .2s;
  backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}
.trd-hdr.open{border-radius:12px 12px 0 0;border-bottom-color:transparent}
.trd-hdr:active{transform:scale(.99);background:var(--el)}
.trd-lbl{font-size:12px;font-weight:700;font-family:var(--mn);display:flex;align-items:center;gap:6px}
.trd-arrow{font-size:10px;transition:transform .2s;color:var(--mt)}
.trd-arrow.open{transform:rotate(90deg)}
.trd-rt{display:flex;align-items:center;gap:8px}
.trd-count{font-size:9px;color:var(--mt);background:var(--el);border-radius:4px;padding:1px 6px}
.trd-body{display:none;border:1px solid var(--bd);border-top:none;border-radius:0 0 10px 10px;
  background:var(--bg);overflow:hidden}
.trd-body.open{display:block}

.trd-card{padding:10px 12px;border-bottom:1px solid var(--bd)}
.trd-card:last-child{border-bottom:none}
.trd-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.trd-sym{font-size:12px;font-weight:700;font-family:var(--mn)}
.trd-tag{font-size:9px;padding:2px 7px;border-radius:4px;font-weight:700;text-transform:uppercase}
.trd-tag.bull{background:var(--gd);color:var(--gn)}
.trd-tag.bear{background:var(--rdd);color:var(--rd)}
.trd-tag.sl{background:var(--rdd);color:var(--rd)}
.trd-tag.tp{background:var(--gd);color:var(--gn)}
.trd-tag.time{background:var(--el);color:var(--mt)}
.trd-tag.dte{background:var(--amd);color:var(--am)}
.trd-tag.skip{background:var(--el);color:var(--mt)}
.trd-grid{display:grid;grid-template-columns:1fr 1fr;gap:4px 12px}
.trd-row{display:flex;justify-content:space-between;align-items:center}
.trd-k{font-size:10px;color:var(--mt)}
.trd-v{font-size:10px;font-weight:600;font-family:var(--mn);font-variant-numeric:tabular-nums}
.trd-sep{border-top:1px dashed var(--bd);margin:6px 0}
.trd-foot{display:flex;justify-content:space-between;align-items:center;margin-top:6px}
.trd-net{font-size:16px;font-weight:800;font-family:var(--mn)}
.trd-charges{font-size:9px;color:var(--mt)}

/* Day log rows */
.str-day-row{display:flex;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--bd);cursor:pointer;-webkit-tap-highlight-color:transparent}
.str-day-row:last-child{border-bottom:none}
.str-day-row:active{background:var(--el)}
.str-day-date{font-size:11px;font-family:var(--mn);width:70px;flex-shrink:0;color:var(--mt)}
.str-day-bar{flex:1;height:18px;border-radius:4px;position:relative;overflow:hidden}
.str-day-fill{height:100%;border-radius:4px;min-width:2px}
.str-day-val{font-size:11px;font-family:var(--mn);font-weight:700;width:65px;text-align:right;flex-shrink:0}
.str-day-detail{display:none;padding:0 12px 8px;background:var(--bg)}
.str-day-detail.open{display:block}

/* Live position cards */
.live-wrap{display:grid;gap:6px}
.live-card{background:var(--glass);border:1px solid var(--glass-bd);border-radius:12px;padding:10px 12px;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);transition:transform .2s}
.live-card:active{transform:scale(.98)}
.live-card.open{border-left:3px solid var(--ac);box-shadow:0 0 16px rgba(99,102,241,.1)}
.live-card.closed{border-left:3px solid var(--mt);opacity:.8}
.live-hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.live-strat{font-size:12px;font-weight:700;font-family:var(--mn)}
.live-status{font-size:9px;padding:2px 8px;border-radius:4px;font-weight:700;text-transform:uppercase}
.live-status.open{background:var(--bl);color:#fff;animation:pulse 2s infinite}
.live-status.closed{background:var(--el);color:var(--mt)}
.live-status.waiting{background:var(--amd);color:var(--am)}
.live-status.skipped{background:var(--el);color:var(--mt)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.6}}
.live-pnl{font-size:20px;font-weight:800;font-family:var(--mn);font-variant-numeric:tabular-nums}
.live-positions{display:grid;gap:4px;margin-top:6px}
.live-pos{display:flex;justify-content:space-between;align-items:center;padding:4px 8px;background:var(--el);border-radius:6px}
.live-idx{font-size:11px;font-weight:600;font-family:var(--mn);width:80px}
.live-premiums{font-size:9px;color:var(--mt);flex:1;text-align:center}
.live-pos-pnl{font-size:11px;font-weight:700;font-family:var(--mn);width:70px;text-align:right}
.live-meta{display:flex;gap:6px;margin-top:4px;flex-wrap:wrap}
.live-chip{font-size:9px;color:var(--mt);background:var(--el);border-radius:4px;padding:1px 6px}

.pos{color:var(--gn)}.neg{color:var(--rd)}

/* Skeleton loading */
@keyframes shimmer{0%{background-position:-200% 0}100%{background-position:200% 0}}
.skel{border-radius:6px;background:linear-gradient(90deg,var(--el) 25%,var(--sf) 50%,var(--el) 75%);background-size:200% 100%;animation:shimmer 1.5s infinite}

/* Bottom nav */
.bnav{position:fixed;bottom:0;left:0;right:0;background:var(--glass);
  border-top:1px solid var(--glass-bd);
  display:flex;z-index:100;padding-bottom:env(safe-area-inset-bottom);
  backdrop-filter:blur(20px) saturate(1.4);-webkit-backdrop-filter:blur(20px) saturate(1.4)}
.bnav button{flex:1;padding:8px 0 6px;border:none;background:none;color:var(--mt);
  font-size:9px;font-weight:600;cursor:pointer;display:flex;flex-direction:column;
  align-items:center;gap:2px;font-family:var(--sn);transition:color .2s;position:relative}
.bnav button:active{transform:scale(.92)}
.bnav button.active{color:var(--ac)}
.bnav button.active::before{content:'';position:absolute;top:-1px;left:25%;right:25%;height:2px;
  background:var(--ac);border-radius:0 0 2px 2px}
.bnav .nav-ico{font-size:18px}

/* Smooth scrollbar */
::-webkit-scrollbar{width:3px;height:3px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--bd);border-radius:4px}

.ch3-bar{display:none;margin:10px 16px;padding:10px 14px;border-radius:10px;align-items:center;justify-content:space-between;gap:10px}
.ch3-bar.on{background:#0a5;display:flex}
.ch3-bar.off{background:#c33;display:flex}
.ch3-bar .ch3-status{color:#fff;font-size:13px;font-weight:700;letter-spacing:.04em}
.ch3-bar .ch3-btn{background:rgba(255,255,255,.2);color:#fff;border:1px solid rgba(255,255,255,.4);border-radius:8px;padding:6px 18px;font-size:13px;font-weight:700;cursor:pointer;transition:background .2s}
.ch3-bar .ch3-btn:hover{background:rgba(255,255,255,.35)}
@media(min-width:600px){
  .wrap{max-width:520px}
  .hero-pnl .val{font-size:38px}
  .hero{margin:14px 16px}
}
/* Channel overview */
:root, :root:not([data-theme=dark]){
  --bg:#0b111b;--sf:#121c2a;--el:#1a2738;--bd:#263549;--tx:#f1f5fc;--mt:#a3b2c7;
  --ac:#64e2c3;--gn:#53ddb2;--rd:#ff8093;--glass:var(--sf);--glass-bd:var(--bd);
  --glow-gn:none;--glow-rd:none;--mn:ui-monospace,monospace;--sn:system-ui,sans-serif}
.hdr,.tabs,.bnav,#overview *{animation:none;backdrop-filter:none;-webkit-backdrop-filter:none;box-shadow:none}
.hdr{background:var(--bg);padding:15px max(16px,calc((100% - 1160px)/2))}
.hdr-top{gap:10px;padding-right:164px}
.hdr h1{background:none;-webkit-text-fill-color:var(--tx);white-space:nowrap;letter-spacing:-.6px}
.hdr-time{font:12px var(--sn)}
#feed-age:empty,#ltp-time:empty,.tab .ico,.hero:before,.chip:after{display:none}
.bnav{top:12px;bottom:auto;left:auto;right:max(16px,calc((100% - 1160px)/2));width:146px;
  padding:3px;border:1px solid var(--bd);border-radius:10px}
.bnav button{font-size:12px;padding:7px;border-radius:7px}
.bnav button.active{background:var(--el);color:var(--tx)}
.bnav button.active:before{display:none}
.tabs{margin:0 auto;max-width:1192px;padding:18px 16px 0;gap:8px;background:none;border:0}
.tab{flex:1 0 94px;text-align:left;border:1px solid var(--bd);border-radius:12px;padding:10px 13px;
  color:var(--tx);background:var(--sf);margin:0;transition:none;min-height:66px}
.tab:hover,.trade-card:hover{border-color:#526982}
.tab.active,.fpill.a{color:var(--ac);background:#12302f;border-color:#398876;box-shadow:none}
.ws-badge{display:block;margin:4px 0 0;font-size:13px;opacity:1}
#overview{max-width:1192px;padding:16px;display:grid;gap:14px;grid-template-columns:minmax(0,1fr)}
#overview>*{min-width:0;margin:0}
#overview .sec,.hero,.chip{border:1px solid var(--bd);background:var(--sf);border-radius:15px;padding:18px}
#overview .hero{background:linear-gradient(115deg,#16283a,var(--sf));padding:22px}
.hero-pnl .label,.chip .cl{font-size:11px}
.hero-pnl .val{font:700 clamp(28px,4vw,40px) var(--sn);letter-spacing:-1.5px}
.hero-pnl .sub,.chip .cd,.tc-meta{font-size:12px}
.hero-ring,.hero-ring canvas{width:92px;height:92px}
.hero-ring .ring-sub{font-size:8px}
#chips{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));padding:0;overflow:visible}
.chip{min-width:0;padding:12px}
.chip .cv{font:650 clamp(15px,2vw,20px) var(--sn);letter-spacing:-.5px;overflow-wrap:anywhere}
.sec-h{font-size:15px;text-transform:none;letter-spacing:-.2px;color:var(--tx);margin-bottom:14px}
#equity .cw{border:0;padding:0;background:none}
#cv{height:190px}
#cvl{top:-33px;right:0;font-size:11px}
#overview .empty{background:none;border:1px dashed var(--bd);padding:24px 8px;font-size:13px}
#overview .trade-card{border-radius:0;border-width:1px 0 0;padding:14px 0;margin:0;cursor:pointer}
.tc-icon.w,.tc-icon.l{box-shadow:none}
.tc-sym,.tc-pnl{font:650 14px var(--sn)}
.tc-item{font-size:12px}
.fpill,#more{font:600 12px var(--sn);padding:8px 13px;cursor:pointer}
#more{background:var(--el);color:var(--tx);width:100%;border:0;border-radius:8px}
.ch3-bar{grid-column:1/-1}
@media(min-width:850px){
  #overview{grid-template-columns:minmax(0,1fr) minmax(0,1.12fr);align-items:start}
  #overview .hero{grid-column:1;grid-row:1;align-self:stretch}
  #chips{grid-column:2;grid-row:1}
  #equity,#positions{grid-column:1}
  #overview{grid-template-rows:auto auto auto 1fr}
  #overview:has(.ch3-bar[style*="flex"]){grid-template-rows:auto auto auto auto 1fr}
  .ch3-bar{grid-row:2}
  #history{grid-column:2;grid-row:2/span 3}
  #overview:has(.ch3-bar[style*="flex"]) #history{grid-row:3/span 3}
}
@media(max-width:680px){
  .hdr{padding:12px 14px}.hdr-top{padding:0;gap:6px;flex-wrap:wrap}
  .hdr h1{font-size:16px}.hdr-time{font-size:11px}
  .bnav{top:auto;bottom:0;left:0;right:0;width:auto;border-radius:0;padding:6px 8px calc(6px + env(safe-area-inset-bottom))}
  .bnav button{padding:10px}
  #overview{padding:12px 12px 86px;gap:10px}
  .tabs{padding:12px 12px 0;gap:6px}.tab{flex-basis:85px;padding:9px}
  #overview .sec,#overview .hero{padding:14px}
  .chip{padding:10px 8px}.chip .cl,.chip .cd{font-size:10px}
  #cv{height:150px}.tc-sym{font-size:12px}
}
@media(max-width:420px){#chips{grid-template-columns:repeat(2,minmax(0,1fr))}}
#niftyPanel{max-width:1192px;margin:auto;padding:8px 12px 0}
#cepeSubtabs{display:flex;gap:6px;padding:8px 12px 0;max-width:1192px;margin:auto}
#cepeSubtabs[hidden]{display:none}
.subtab{border:1px solid var(--bd);background:var(--sf);color:var(--mt);border-radius:999px;padding:7px 14px;font-size:12px;cursor:pointer}
.subtab.active{background:var(--ac);border-color:var(--ac);color:#10212a;font-weight:700}
#niftyPanel .choices{display:flex;gap:6px;flex-wrap:wrap}
#niftyPanel .subtab{padding:8px 10px}
@media(max-width:520px){#niftyPanel .choices{display:grid;grid-template-columns:1fr 1fr}}
#niftyPanel label,#niftyPanel details,#niftyRule{color:var(--mt);font-size:12px;line-height:1.6}
#niftyPanel label:not([hidden]){display:block;margin-top:6px}
#niftyPanel summary{cursor:pointer}
#niftyRule{margin:5px 0}
</style></head><body>

<div class=hdr>
  <div class=hdr-top>
    <svg width="30" height="30" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="9" fill="#64e2c3"/><path d="M6 21l7-8 5 5 8-9m-7 0h7v7" fill="none" stroke="#10212a" stroke-width="2.6" stroke-linejoin="round"/></svg>
    <h1>Trading <span>Buddy</span></h1>
    <div class="live-dot off" id=sd></div>
    <span class=hdr-time id=ck role=status>Connecting…</span>
    <span id=feed-age class="feed-status"></span>
    <span id=ltp-time style="font-size:9px;color:var(--mt);margin-left:4px;font-family:var(--mn)"></span>
  </div>
</div>

<div class=tabs id=tabbar>
  <button class="tab active" onclick="switchCh('ch1')" id="tab-ch1"><span class=ico>DT</span> CH1</button>
  <button class="tab" onclick="switchCh('ch2')" id="tab-ch2"><span class=ico>SG</span> CH2</button>
  <button class="tab" onclick="switchCh('ch3')" id="tab-ch3"><span class=ico>BR</span> CH3</button>
  <button class="tab" onclick="switchCh('ch5')" id="tab-ch5"><span class=ico>PX</span> CH5</button>
  <button class="tab" onclick="switchCh('crude')" id="tab-crude"><span class=ico>🛢</span> CRUDE</button>
  <button class="tab" onclick="switchCh('paper')" id="tab-paper"><span class=ico>📝</span> PAPER</button>
  <button class="tab" onclick="switchCh('nifty')" id="tab-nifty">NIFTY 1m<span class="ws-badge">Paper</span></button>
  <button class="tab" onclick="switchCh('cepe')" id="tab-cepe">CEPE</button>
</div>
<div id="cepeSubtabs" class="subtabs" hidden aria-label="CEPE versions">
  <button class="subtab active" onclick="chooseCepe('original')" id="cepe-original">Original</button>
  <button class="subtab" onclick="chooseCepe('v3')" id="cepe-v3">V3</button>
</div>

<section id=niftyPanel hidden>
  <div class=choices role=group aria-label="NIFTY paper strategies">
    <button class="subtab active" id=nifty_all onclick="chooseNifty('nifty_all')">Original</button>
    <button class=subtab id=nifty_floor_1k onclick="chooseNifty('nifty_floor_1k')">₹1,000 Floor</button>
    <button class=subtab id=nifty_floor_2k onclick="chooseNifty('nifty_floor_2k')">2 lots · ₹2,000 Floor</button>
    <button class=subtab id=nifty_floor_4k_8lot onclick="chooseNifty('nifty_floor_4k_8lot')">8 lots · ₹4,000 Floor</button>
    <button class=subtab id=nifty_floor_2k_sl85 onclick="chooseNifty('nifty_floor_2k_sl85')">2 lots · ₹2,000 Floor · 85% SL</button>
  </div>
  <label id=niftyFilterLabel><input type=checkbox id=niftyFilter onchange="chooseNifty('nifty_all')"> Apply 0.35% opening range filter</label>
  <p id=niftyRule></p>
  <div id=niftyNotice role=status></div>
  <details><summary id=niftySummary>Opening range · IST</summary><div id=niftyRows></div></details>
</section>
<div class=wrap id=overview>

<!-- Hero P&L -->
<div class=hero>
  <div class=hero-pnl>
    <div class=label><span id=channelName>CH1</span> · Today’s P&amp;L</div>
    <div class="val" id=hv>-</div>
    <div class=sub id=hs></div>
  </div>
  <div class=hero-ring>
    <canvas id=ring width=128 height=128></canvas>
    <div class=ring-txt>
      <div class=ring-pct id=rp>-</div>
      <div class=ring-sub>Win Rate</div>
    </div>
  </div>
</div>

<!-- CH3 live toggle -->
<div class="ch3-bar" id="ch3-bar">
  <span class="ch3-status" id="ch3-label">CH3 LIVE</span>
  <button class="ch3-btn" id="ch3-btn" onclick="toggleCh3()">Pause</button>
</div>
<div class="ch3-bar" id="crude-bar">
  <span class="ch3-status" id="crude-label">CRUDE PAPER</span>
  <button class="ch3-btn" id="crude-btn" onclick="toggleCrude()">Pause</button>
</div>

<!-- Stat chips -->
<div class=chips id=chips></div>

<!-- Scanner signals (only visible on ch5 tab) -->
<div class=sec id=scanSec style="display:none">
  <div class=sec-h>Scanner Signals</div>
  <div id=scanList></div>
</div>

<!-- Equity curve -->
<div class=sec id=equity>
  <div class=sec-h>Equity curve</div>
  <div class=cw><canvas id=cv></canvas><div class="cl-label" id=cvl></div></div>
</div>

<!-- Open positions -->
<div class=sec id=positions>
  <div class=sec-h>Open positions <span class=badge id=oc>0</span></div>
  <div id=ow></div>
</div>

<!-- Trade history -->
<div class=sec id=history>
  <div class=sec-h>Recent trades <span class=badge id=hc>0</span></div>
  <div class=fpills id=fb></div>
  <div id=hw></div><button id=more hidden onclick="shown+=20;rH(AT)">Show more trades</button>
</div>

</div>

<!-- Strategy view (hidden by default) -->
<div class=wrap id=stratView style="display:none">

<!-- Live positions (shown during market hours) -->
<div class=sec id=liveSection>
  <div class=sec-h>Live positions <span class=live-dot id=liveDot></span> <span style="font-size:10px;color:var(--mt);font-weight:400" id=liveTime></span></div>
  <div id=livePositions></div>
</div>

<div class=sec>
  <div class=sec-h>Strategy comparison <span class=badge id=stratDays>-</span></div>
  <div class=fpills id=stratPills></div>
</div>

<!-- Strategy summary cards -->
<div style="padding:0 16px 12px">
  <div id=stratCards style="display:grid;grid-template-columns:1fr;gap:8px"></div>
</div>

<!-- Strategy equity curves -->
<div class=sec id=stratChartSec>
  <div class=sec-h>Equity curves</div>
  <div class=cw style="height:160px"><canvas id=stratChart></canvas></div>
</div>

<!-- Today's trades detail (interactive) -->
<div class=sec id=stratTodaySec>
  <div class=sec-h>Today's trades</div>
  <div id=stratToday></div>
</div>

<!-- Trade history (expandable per-day) -->
<div class=sec id=stratLogSec>
  <div class=sec-h>Daily log <span style="font-size:10px;color:var(--mt);font-weight:400">(tap to expand)</span></div>
  <div id=stratLog style="max-height:500px;overflow-y:auto;padding:0 2px"></div>
</div>

</div>

<!-- Stocks Strategy View -->
<div class=wrap id=stocksView style="display:none">

<!-- Strategy comparison -->
<div class=sec>
  <div class=sec-h>Stock Credit Spreads <span class=badge id=stockDays>-</span>
    <button onclick="refreshStockPositions()" style="float:right;font-size:9px;padding:2px 8px;border-radius:4px;border:1px solid var(--bd);background:var(--cd);color:var(--tx);cursor:pointer" id=stockRefreshBtn>Refresh Positions</button>
  </div>
  <div class=fpills id=stockPills></div>
</div>

<!-- Strategy cards -->
<div class=sec>
  <div id=stockCards style="display:grid;grid-template-columns:1fr;gap:8px"></div>
</div>

<!-- Equity curves -->
<div class=sec id=stockChartSec>
  <div class=sec-h>Equity Curves</div>
  <div class=cw style="height:160px"><canvas id=stockChart></canvas></div>
</div>

<!-- Active positions -->
<div class=sec id=stockActiveSec>
  <div class=sec-h>Active Positions <span class=badge id=stockActiveCount>0</span></div>
  <div id=stockActive></div>
</div>

<!-- Per-stock breakdown -->
<div class=sec id=stockBreakdownSec>
  <div class=sec-h>Stock Breakdown</div>
  <div id=stockBreakdown style="max-height:350px;overflow-y:auto"></div>
</div>

<!-- Daily P&L (by exit date) -->
<div class=sec id=stockDailySec>
  <div class=sec-h>Daily P&L <span style="font-size:10px;color:var(--mt);font-weight:400">(by exit date — tap to expand)</span></div>
  <div id=stockDaily style="max-height:600px;overflow-y:auto;padding:0 2px"></div>
</div>

</div>

<!-- Forex Paper Trading View — Multi-Strategy Portfolio v3 -->
<div class=wrap id=forexView style="display:none">

<!-- Forex hero -->
<div style="display:flex;justify-content:space-between;align-items:center;padding:20px 0 16px">
  <div>
    <div style="font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:var(--mt)">Net P&L</div>
    <div style="font-size:28px;font-weight:800;font-family:var(--mn)" id=fx-pnl>—</div>
    <div style="font-size:12px;color:var(--mt);margin-top:2px;font-family:var(--mn)" id=fx-sub></div>
  </div>
  <div style="position:relative;width:100px;height:100px;flex-shrink:0">
    <canvas id=fx-ring width=100 height=100 style="width:100px;height:100px"></canvas>
    <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);text-align:center">
      <div style="font-size:20px;font-weight:800;font-family:var(--mn)" id=fx-wr>—</div>
      <div style="font-size:9px;text-transform:uppercase;letter-spacing:.8px;color:var(--mt)">Win Rate</div>
    </div>
  </div>
</div>

<!-- Forex chips -->
<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:16px" id=fx-chips></div>

<!-- Open positions -->
<div class=sec>
  <div class=sec-h>Open Positions <span class=badge id=fx-opc>0</span></div>
  <div id=fx-openPos></div>
</div>

<!-- Strategy performance -->
<div class=sec>
  <div class=sec-h>Strategy Performance</div>
  <div id=fx-stratPerf></div>
</div>

<!-- Forex equity -->
<div class=sec>
  <div class=sec-h>Equity Curve</div>
  <div style="padding:8px 14px 14px"><canvas id=fx-cv style="width:100%;height:160px"></canvas></div>
</div>

<!-- Forex daily -->
<div class=sec>
  <div class=sec-h>Daily P&L <span class=badge id=fx-dc>0</span></div>
  <div id=fx-daily></div>
</div>

<!-- Forex all trades -->
<div class=sec>
  <div class=sec-h>Recent Trades <span class=badge id=fx-ac>0</span></div>
  <div id=fx-all></div>
</div>

</div>

<!-- Bottom nav -->
<div class=bnav>
  <button class=active id=nav-trades onclick="switchView('trades')">Trades</button>
  <button id=nav-forex onclick="switchView('forex')">Forex</button>
</div>

<script>
const $=id=>document.getElementById(id);
let AT=[],CF='all',LTP={},CH='ch1',VIEW='trades';
let shown=20,_abortCtrl=null,_scanCache=null,_scanCacheTs=0,_refreshTimer=null;
let _stratCache=null,_stratCacheTs=0,_stratFocus='kitchen_sink';
let _stocksCache=null,_stocksCacheTs=0,_stocksFocus='ema20_rsi50';
const REFRESH_MS=5000,SCAN_CACHE_MS=300000,STRAT_CACHE_MS=120000,STOCKS_CACHE_MS=120000;

function _updateCh3Bar(enabled){
  const bar=$('ch3-bar'),lbl=$('ch3-label'),btn=$('ch3-btn');
  if(!bar)return;
  bar.className='ch3-bar '+(enabled?'on':'off');
  lbl.textContent=enabled?'CH3 LIVE — Taking real trades':'CH3 PAUSED — Not taking trades';
  btn.textContent=enabled?'Pause':'Start';
  if(CH!=='ch3')bar.style.display='none';
}
async function loadCh3Status(){
  try{const r=await fetch('/api/ch3/status');const d=await r.json();_updateCh3Bar(d.enabled)}catch(e){}}
async function toggleCh3(){
  const btn=$('ch3-btn');if(btn)btn.textContent='…';
  try{const r=await fetch('/api/ch3/toggle',{method:'POST'});const d=await r.json();_updateCh3Bar(d.enabled)}catch(e){if(btn)btn.textContent='?'}}

function _updateCrudeBar(enabled){
  const bar=$('crude-bar'),lbl=$('crude-label'),btn=$('crude-btn');
  if(!bar)return;
  bar.className='ch3-bar '+(enabled?'on':'off');
  lbl.textContent=enabled?'CRUDE PAPER — Tracking signals':'CRUDE PAUSED — Not tracking';
  btn.textContent=enabled?'Pause':'Start';
  if(CH!=='crude')bar.style.display='none';
}
async function loadCrudeStatus(){
  try{const r=await fetch('/api/crude/status');const d=await r.json();_updateCrudeBar(d.enabled)}catch(e){}}
async function toggleCrude(){
  const btn=$('crude-btn');if(btn)btn.textContent='…';
  try{const r=await fetch('/api/crude/toggle',{method:'POST'});const d=await r.json();_updateCrudeBar(d.enabled)}catch(e){if(btn)btn.textContent='?'}}

// WebSocket — live push updates
let _ws=null,_wsRetry=1000,lastTick=0,lastLoad=0,lastPriceTick=0;
const snapshots=new Map();
function statusText(text,ok){
  $('ck').textContent=text;
  $('sd').className='live-dot'+(ok?'':' off');
}
function signature(s){
  return [s.total,s.open,s.closed,s.today_count,s.today_pnl,s.total_pnl,s.wins].join('/');
}
function wsConnect(){
  if(document.hidden||(_ws&&_ws.readyState<2))return;
  const proto=location.protocol==='https:'?'wss:':'ws:';
  _ws=new WebSocket(proto+'//'+location.host+'/ws');
  const socket=_ws;
  lastTick=Date.now();
  socket.onopen=()=>{
    _wsRetry=1000;
    // Show the real transport state immediately; the initial data request may
    // still be loading, especially while a listener is committing a trade.
    statusText('Live · loading',true);
  };
  socket.onmessage=e=>{
    if(socket!==_ws||document.hidden)return;
    try{
      const d=JSON.parse(e.data);
      if(d.type==='tick'){
        lastTick=Date.now();
        if(d.live_strategies&&CH==='strat')renderLive({summary:d.live_strategies,positions:[]});
        if(VIEW!=='trades')return;
        for(const [ch,s] of Object.entries(d.channels)){
          const tab=$('tab-'+ch);
          if(!tab)continue;
          let badge=tab.querySelector('.ws-badge');
          if(!badge){badge=document.createElement('span');tab.appendChild(badge)}
          const value=inr(s.today_pnl);
          if(badge.textContent!==value){
            badge.textContent=value;
            badge.className='ws-badge '+pc(s.today_pnl);
          }
        }
        const current=snapshots.get(CH),next=d.channels[CH];
        if(next&&(!current||signature(next)!==signature(current.stats)))load();
        else if(current&&lastLoad)statusText('Synced '+d.now.slice(11),true);
      }
      // Live LTP updates — 1/sec from Upstox WebSocket feed
      if(d.type==='tick_ltp'&&d.ltp){
        const lt=$('ltp-time');if(lt)lt.textContent=d.now;
        const fa=$('feed-age');if(fa){fa.textContent=d.feed_age<3?'LIVE':'⚠ '+d.feed_age.toFixed(0)+'s';fa.className='feed-status '+(d.feed_age<3?'live':'stale')}
        for(const[tid,info]of Object.entries(d.ltp)){
          lastPriceTick=Date.now();LTP[tid]=info.ltp;
          // Update open position cards in-place
          const card=document.querySelector('[data-tid="'+tid+'"]');
          if(card){
            const cmpEl=card.querySelector('.ltp-val');
            const pnlEl=card.querySelector('.pos-pnl');
            if(cmpEl){
              const prev=parseFloat(cmpEl.dataset.v||0);
              cmpEl.textContent=info.ltp.toFixed(2);cmpEl.dataset.v=info.ltp;
              if(prev&&info.ltp!==prev){cmpEl.classList.add('flash');setTimeout(()=>cmpEl.classList.remove('flash'),400)}
            }
            if(pnlEl){pnlEl.textContent=inr(info.upnl);pnlEl.className='pos-pnl '+(info.upnl>=0?'pos':'neg')}
          }
        }
      }
    }catch(err){}
  };
  socket.onclose=()=>{
    if(socket!==_ws)return;
    statusText('Reconnecting…',false);
    if(!document.hidden)setTimeout(wsConnect,Math.min(_wsRetry,10000));
    _wsRetry=Math.min(_wsRetry*2,10000);
  };
  socket.onerror=()=>socket.close();
}

function inr(v){if(v==null||isNaN(v))return'-';return(v<0?'-':'+')+'₹'+Math.abs(Math.round(v)).toLocaleString('en-IN')}
function inr0(v){if(v==null||isNaN(v))return'-';return'₹'+Math.abs(Math.round(v)).toLocaleString('en-IN')}
function pc(v){return v>0?'pos':v<0?'neg':''}
function tf(t){if(!t)return'-';const d=new Date(t),mm=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];return d.getDate()+' '+mm[d.getMonth()]+' '+String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0')}

async function cp(id,sym){if(!confirm('Close '+sym+' at market?'))return;await fetch('/api/close/'+id,{method:'POST'});load()}

function switchView(v){
  VIEW=v;
  $('niftyPanel').hidden=v!=='trades'||CH!=='nifty';
  document.querySelectorAll('.bnav button').forEach(b=>b.classList.remove('active'));
  $('nav-'+v).classList.add('active');
  if(v==='forex'){
    document.querySelector('.wrap:not(#stratView):not(#stocksView):not(#forexView)').style.display='none';
    document.querySelector('.hero').style.display='none';
    document.querySelector('.chips').style.display='none';
    document.querySelector('.tabs').style.display='none';
    $('stratView').style.display='none';
    $('stocksView').style.display='none';
    $('forexView').style.display='';
    loadForex();
    return;
  }
  $('forexView').style.display='none';
  document.querySelector('.tabs').style.display='';
  document.querySelector('.hero').style.display='';
  document.querySelector('.chips').style.display='';
  document.querySelector('.wrap:not(#stratView):not(#stocksView):not(#forexView)').style.display='';
  if(v==='scan'){switchCh('ch5')}
  else{load()}
}

function rHero(s){
  const v=s.today_pnl;
  $('hv').textContent=inr(v);
  $('hv').className='val '+(v>=0?'pos':'neg');
  $('hs').textContent=s.today_count+' trades today | Total: '+inr(s.total_pnl);
}

function rRing(s){
  const c=$('ring'),x=c.getContext('2d'),dp=devicePixelRatio||1;
  c.width=160*dp;c.height=160*dp;x.scale(dp,dp);
  const cs=getComputedStyle(document.documentElement);
  const gn=cs.getPropertyValue('--gn').trim(),rd=cs.getPropertyValue('--rd').trim();
  const bd=cs.getPropertyValue('--bd').trim();
  const wr=s.closed>0?s.wins/s.closed:0;
  const cx=80,cy=80,r=70,lw=10;
  x.beginPath();x.arc(cx,cy,r,0,Math.PI*2);x.strokeStyle=bd;x.lineWidth=lw;x.stroke();
  if(s.closed>0){
    const start=-Math.PI/2,wEnd=start+wr*Math.PI*2;
    x.beginPath();x.arc(cx,cy,r,start,wEnd);x.strokeStyle=gn;x.lineWidth=lw;x.lineCap='round';x.stroke();
    if(wr<1){x.beginPath();x.arc(cx,cy,r,wEnd,start+Math.PI*2);x.strokeStyle=rd;x.lineWidth=lw;x.lineCap='round';x.stroke()}
  }
  $('rp').textContent=s.closed>0?Math.round(s.win_rate)+'%':'--';
  $('rp').className='ring-pct '+(s.win_rate>=50?'pos':'neg');
}

function rChips(s){
  const items=[
    {l:'Total P&L',v:inr(s.total_pnl),c:pc(s.total_pnl),d:s.closed+' closed'},
    {l:'Open',v:String(s.open),c:'',d:inr0(s.utilized)+' used'},
    {l:'Best',v:inr(s.best_trade),c:'pos',d:'single trade'},
    {l:'Worst',v:inr(s.worst_trade),c:'neg',d:'single trade'},
    {l:'Avg P&L',v:inr(s.avg_pnl),c:pc(s.avg_pnl),d:'per trade'},
    {l:'Charges',v:inr0(s.total_charges),c:'neg',d:'today '+inr0(s.today_charges)},
  ];
  $('chips').innerHTML=items.map(i=>
    '<div class=chip><div class=cl>'+i.l+'</div><div class="cv '+i.c+'">'+i.v+'</div><div class=cd>'+i.d+'</div></div>'
  ).join('');
}

function rC(curve){
  const c=$('cv'),x=c.getContext('2d'),dp=devicePixelRatio||1,r=c.getBoundingClientRect();
  c.width=r.width*dp;c.height=r.height*dp;x.scale(dp,dp);
  const W=r.width,H=r.height;
  $('cvl').textContent='';
  if(!curve||!curve.length){x.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--mt');x.font='11px system-ui';x.textAlign='center';x.fillText('Waiting for closed trades',W/2,H/2);return}
  const V=[0,...curve];
  let mn=0,mx=0;
  for(const value of V){mn=Math.min(mn,value);mx=Math.max(mx,value)}
  const rg=mx-mn||1;
  const p={t:12,b:12,l:58,r:8},cw=W-p.l-p.r,ch=H-p.t-p.b;
  const X=i=>p.l+(i/(V.length-1))*cw,Y=v=>p.t+ch-(((v-mn)/rg)*ch);
  const cs=getComputedStyle(document.documentElement);
  const gn=cs.getPropertyValue('--gn').trim(),rd=cs.getPropertyValue('--rd').trim();
  const mt=cs.getPropertyValue('--mt').trim(),bd=cs.getPropertyValue('--bd').trim();
  const lv=V[V.length-1],lc=lv>=0?gn:rd;
  x.strokeStyle=bd;x.lineWidth=.5;
  for(let i=0;i<=3;i++){const yy=p.t+(ch/3)*i;x.beginPath();x.moveTo(p.l,yy);x.lineTo(W-p.r,yy);x.stroke();
    x.fillStyle=mt;x.font='11px monospace';x.textAlign='right';x.fillText(Math.round(mx-((mx-mn)/3)*i).toLocaleString('en-IN'),p.l-4,yy+3)}
  if(mn<0&&mx>0){x.strokeStyle=mt;x.lineWidth=.8;x.setLineDash([3,3]);x.beginPath();x.moveTo(p.l,Y(0));x.lineTo(W-p.r,Y(0));x.stroke();x.setLineDash([])}
  x.beginPath();x.moveTo(X(0),Y(0));for(let i=0;i<V.length;i++)x.lineTo(X(i),Y(V[i]));x.lineTo(X(V.length-1),Y(0));x.closePath();
  const g=x.createLinearGradient(0,p.t,0,H-p.b);g.addColorStop(0,lc+'40');g.addColorStop(1,lc+'05');x.fillStyle=g;x.fill();
  x.beginPath();x.moveTo(X(0),Y(V[0]));for(let i=1;i<V.length;i++)x.lineTo(X(i),Y(V[i]));x.strokeStyle=lc;x.lineWidth=2;x.lineJoin='round';x.stroke();
  const ex=X(V.length-1),ey=Y(lv);x.beginPath();x.arc(ex,ey,4,0,Math.PI*2);x.fillStyle=lc;x.fill();
  $('cvl').textContent='Cumulative: '+inr(lv);$('cvl').style.color=lc;
}

function rO(T){
  const O=T.filter(t=>t.status==='OPEN');$('oc').textContent=O.length;
  if(!O.length){$('ow').innerHTML='<div class=empty>No open positions</div>';return}
  $('ow').innerHTML=O.map(t=>{
    const cmp=t.nifty?t.mark:LTP[t.id];
    const cmpStr=cmp!=null?cmp.toFixed(2):'--';
    const upnl=t.nifty?t.pnl:cmp!=null?(cmp-t.price)*t.qty:null;
    const upnlStr=upnl!=null?inr(upnl):'--';
    const cls=upnl!=null?pc(upnl):'';
    return '<div class=pos-card data-tid="'+t.id+'">'+
      '<div class=pos-top><span class=pos-sym>'+t.symbol+'</span><span class="pos-pnl '+cls+'">'+upnlStr+'</span></div>'+
      '<div class=pos-row>'+
        '<span class=pos-tag>Entry <b>'+t.price+'</b></span>'+
        '<span class=pos-tag>CMP <b class="ltp-val" data-v="'+(cmp||0)+'">'+cmpStr+'</b></span>'+
        '<span class=pos-tag>'+(t.range85?'85% Index SL':t.nifty?'Index SL':'SL')+' <b>'+t.stop_price+'</b></span>'+
        (t.nifty?'<span class=pos-tag>Floor <b>'+t.floorLabel+'</b></span>':'<span class=pos-tag>TGT <b>'+(t.target_price||'-')+'</b></span>')+
        '<span class=pos-tag>Qty <b>'+t.qty+'</b></span>'+
      '</div>'+
      (t.nifty?'<div class=tc-meta>Paper · '+t.expiry+' · '+t.checked+' IST · Est. net · '+(t.source||'Legacy entry')+'</div>':
      '<button class=pos-close onclick="cp('+t.id+",\'"+t.symbol.replace(/'/g,'')+"\')"+'"">Close Position</button>')+
    '</div>'
  }).join('');
}

function exitLabel(s){
  if(!s)return{t:'closed',c:'eod'};
  const sl=s.toLowerCase();
  if(sl.includes('target'))return{t:'Target Hit',c:'tgt'};
  if(sl.includes('profit_floor')||sl.includes('floor'))return{t:'Profit Floor',c:'floor'};
  if(sl==='range_sl')return{t:'85% Range SL',c:'sl'};
  if(sl.includes('sl_hit')||sl.includes('stop'))return{t:'SL Hit',c:'sl'};
  if(sl.includes('max_loss'))return{t:'Max Loss',c:'sl'};
  if(sl.includes('eod')||sl.includes('square'))return{t:'EOD',c:'eod'};
  if(sl.includes('manual'))return{t:'Manual',c:'eod'};
  return{t:s.replace(/CLOSED_?/i,'').replace(/_/g,' ')||'Closed',c:'eod'};
}
function dur(entry,exit){
  if(!entry||!exit)return'-';
  const ms=new Date(exit)-new Date(entry);
  if(ms<0)return'-';
  const m=Math.floor(ms/60000),h=Math.floor(m/60),rm=m%60;
  return h>0?h+'h '+rm+'m':rm+'m';
}
function togCard(el){el.classList.toggle('expanded')}

function rH(T){
  const C=T.filter(t=>t.status!=='OPEN');
  let F=C;if(CF==='w')F=C.filter(t=>t.pnl>0);else if(CF==='l')F=C.filter(t=>t.pnl!==null&&t.pnl<=0);
  const w=C.filter(t=>t.pnl>0).length,l=C.filter(t=>t.pnl!==null&&t.pnl<=0).length;
  $('hc').textContent=C.length;
  $('fb').innerHTML=[
    {k:'all',t:'All '+C.length},{k:'w',t:'Wins '+w},{k:'l',t:'Losses '+l}
  ].map(f=>'<div class="fpill '+(CF===f.k?'a':'')+'" onclick="sF(\''+f.k+'\')">'+f.t+'</div>').join('');
  $('more').hidden=F.length<=shown;
  if(!F.length){$('hw').innerHTML='<div class=empty>No trades yet</div>';return}
  $('hw').innerHTML=F.slice(0,shown).map(t=>{
    const isW=t.pnl>0;
    const ex=exitLabel(t.status);
    const entryP=t.price!=null?t.price.toFixed(2):'-';
    const exitP=t.exit_price!=null?t.exit_price.toFixed(2):'-';
    const slP=t.stop_price!=null?t.stop_price.toFixed(2):'-';
    const tgtP=t.target_price!=null?t.target_price.toFixed(2):'-';
    const ch=t.charges!=null?'₹'+Math.abs(Math.round(t.charges)).toLocaleString('en-IN'):'-';
    const netPnl=t.nifty?t.pnl:t.pnl!=null&&t.charges!=null?t.pnl-t.charges:t.pnl;
    return '<div class=trade-card data-trade="'+t.id+'" tabindex=0 role=button onkeydown="if(event.key===&quot;Enter&quot;)togCard(this)" onclick="togCard(this)">'+
      '<div class=tc-top>'+
        '<div class="tc-icon '+(isW?'w':'l')+'">'+(isW?'W':'L')+'</div>'+
        '<div class=tc-body><div class=tc-sym>'+t.symbol+'</div>'+
          '<div class=tc-meta>'+tf(t.ts)+' | Qty '+t.qty+(t.confidence?' | <span class="scan-conf '+(t.confidence>=0.7?'hi':'md')+'" style="font-size:9px;padding:1px 5px">'+(t.confidence*100).toFixed(0)+'%</span>':'')+'</div></div>'+
        '<div class="tc-pnl '+pc(t.pnl)+'">'+inr(t.pnl)+'</div>'+
      '</div>'+
      '<div class=tc-detail>'+
        '<div class=tc-grid>'+
          '<div class=tc-item>Entry <b>'+entryP+'</b></div>'+
          '<div class=tc-item>Exit <b>'+exitP+'</b></div>'+
          '<div class=tc-item>Duration <b>'+dur(t.ts,t.exit_ts)+'</b></div>'+
          '<div class=tc-item>'+(t.range85?'85% Index SL':t.nifty?'Index SL':'SL')+' <b>'+slP+'</b></div>'+
          '<div class=tc-item>'+(t.nifty?'Floor <b>'+t.floorLabel:'TGT <b>'+tgtP)+'</b></div>'+
          '<div class=tc-item>Qty <b>'+t.qty+'</b></div>'+
          '<div class=tc-item>Charges <b>'+ch+'</b></div>'+
          '<div class=tc-item>Net P&L <b class="'+pc(netPnl)+'">'+inr(netPnl)+'</b></div>'+
          (t.nifty?'<div class=tc-item>Expiry <b>'+t.expiry+'</b></div>':'<div class=tc-item>Broker <b style="font-size:9px;word-break:break-all">'+(t.broker_key||'-')+'</b></div>')+
        '</div>'+
        '<div class="tc-reason '+ex.c+'">'+ex.t+(t.nifty?' · '+(t.source||'Legacy entry')+' · '+t.entry+' → '+t.exit+' IST'+(t.exit_index!=null?' · NIFTY '+t.exit_index:''):'')+'</div>'+
      '</div>'+
    '</div>'
  }).join('');
}

function sF(f){shown=20;CF=f;rH(AT)}

let niftyMode='nifty_all',niftyData=null;
let cepeVariant='original';
const cepeVariantNames={original:'Original',v3:'V3'};
function chooseCepe(version){
  cepeVariant=version;
  for(const key of Object.keys(cepeVariantNames)){
    const el=$('cepe-'+key); if(el)el.classList.toggle('active',version===key);
  }
  if(CH==='cepe'){
    $('channelName').textContent='CEPE · '+cepeVariantNames[version];
    load();
  }
}
function niftySnapshot(days,series,today){
  const trades=[],curve=[];
  let total=0;
  for(const d of [...days].reverse()){
    d[series].forEach((t,i)=>{
      const open=t.status==='OPEN';
      trades.push({...t,nifty:true,id:'nifty-'+series+'-'+d.day+'-'+i,
        ts:d.day+'T'+t.entry,exit_ts:t.exit?d.day+'T'+t.exit:null,
        price:t.buy,exit_price:open?null:t.mark,stop_price:t.stop,
        status:t.status==='SL'?'SL_HIT':t.status,
        floorLabel:t.floor?inr0(t.floor):series.startsWith('nifty_floor')?'Inactive':'Off',
        checked:t.checked||d.asof,pnl:t.net,charges:t.gross-t.net});
      if(!open){total+=t.net;curve.push(total)}
    });
  }
  const closed=trades.filter(t=>t.status!=='OPEN'),open=trades.filter(t=>t.status==='OPEN');
  const daily=trades.filter(t=>t.ts.startsWith(today));
  const wins=closed.filter(t=>t.pnl>0).length,values=closed.map(t=>t.pnl);
  const sum=(rows,key)=>rows.reduce((v,t)=>v+t[key],0);
  return {series,today,trades:trades.reverse(),stats:{
    today_count:daily.length,today_pnl:sum(daily,'pnl'),today_charges:sum(daily,'charges'),
    total_pnl:total,closed:closed.length,open:open.length,wins,
    win_rate:closed.length?100*wins/closed.length:0,
    utilized:open.reduce((v,t)=>v+t.price*t.qty,0),
    best_trade:values.length?Math.max(...values):null,worst_trade:values.length?Math.min(...values):null,
    avg_pnl:closed.length?total/closed.length:null,total_charges:sum(closed,'charges'),pnl_curve:curve
  }};
}
function chooseNifty(mode){
  niftyMode=mode;
  const original=mode==='nifty_all';
  $('niftyPanel').hidden=VIEW!=='trades'||CH!=='nifty';
  $('niftyFilterLabel').hidden=!original;
  const series=original&&$('niftyFilter').checked?'nifty035':mode;
  const names={nifty_all:'Original',nifty035:'Original · 0.35%',nifty_floor_1k:'₹1,000 Floor',nifty_floor_2k:'2 lots · ₹2,000 Floor',nifty_floor_4k_8lot:'8 lots · ₹4,000 Floor',nifty_floor_2k_sl85:'2 lots · ₹2,000 Floor · 85% SL'};
  $('channelName').textContent='NIFTY 1m · '+names[series];
  $('niftyRule').textContent='Paper · Estimated net P&L · Today includes open trades · Totals use closed trades'+
    (original?'':' · No range filter · '+(series==='nifty_floor_4k_8lot'?'₹4,000':'₹1,000')+' steps · Floor resets each trade · Fresh breakout and retest required');
  if(series==='nifty_floor_2k_sl85'){
    $('niftyRule').textContent+=' · Exit at 85% of the opening range on sampled 5s closes. Reversal requires a 1m close beyond the full range and a retest.';
  }
  for(const key of ['nifty_all','nifty_floor_1k','nifty_floor_2k','nifty_floor_4k_8lot','nifty_floor_2k_sl85']){
    $(key).classList.toggle('active',mode===key);
    $(key).setAttribute('aria-pressed',String(mode===key));
  }
  const old=snapshots.get('nifty');
  if(old?.series!==series){CF='all';shown=20}
  const days=(niftyData?.days||[]).filter(d=>Array.isArray(d[series]));
  const today=niftyData?.today,latest=days[0];
  const range=d=>d.day+' · '+d.asof+' IST · High '+d.high+' · Low '+d.low+' · '+d.pct.toFixed(4)+'%'+
    (series==='nifty035'&&d.filtered?' · Skipped by filter':!d[series].length?' · No entry':
      ' · '+d[series].length+' trades · Net '+inr(d[series].reduce((sum,t)=>sum+t.net,0)));
  $('niftySummary').textContent=latest?'Opening range · '+range(latest):'Opening range unavailable';
  $('niftyRows').replaceChildren(...days.slice(1).map(d=>{
    const line=document.createElement('div');line.textContent=range(d);return line;
  }));
  $('niftyNotice').textContent=!niftyData?'Loading…':niftyData.stale?'Delayed data · Check the NIFTY worker and Upstox login.':
    latest?.day!==today?'No paper data for this version today.':'';
  const data=niftySnapshot(days,series,today);
  if(old?.series===series&&AT===old.trades&&JSON.stringify(old.trades)===JSON.stringify(data.trades)&&old.today===today)return;
  snapshots.set('nifty',data);
  paint(data);
}
function switchCh(ch){
  if(ch===CH)return;
  _abortCtrl?.abort();_abortCtrl=null;
  $('channelName').textContent=ch.toUpperCase();
  $('fb').replaceChildren();$('more').hidden=true;shown=20;
  $('ring').getContext('2d').clearRect(0,0,500,500);
  if(ch==='ch3')loadCh3Status();
  if(ch==='crude')loadCrudeStatus();
  CH=ch;CF='all';LTP={};AT=[];
  $('niftyPanel').hidden=ch!=='nifty';
  $('cepeSubtabs').hidden=ch!=='cepe';
  if(ch==='cepe')chooseCepe(cepeVariant);
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  $('tab-'+ch).classList.add('active');

  const isStrat=ch==='strat',isStocks=ch==='stocks';
  const isSpecial=isStrat||isStocks;
  document.querySelector('.wrap:not(#stratView):not(#stocksView):not(#forexView)').style.display=isSpecial?'none':'';
  document.querySelector('.hero').style.display=isSpecial?'none':'';
  document.querySelector('.chips').style.display=isSpecial?'none':'';
  $('stratView').style.display=isStrat?'':'none';
  $('stocksView').style.display=isStocks?'':'none';
  $('forexView').style.display='none';
  const ch3b=$('ch3-bar');if(ch3b){ch3b.style.display=ch==='ch3'?'flex':'none';}
  const crb=$('crude-bar');if(crb){crb.style.display=ch==='crude'?'flex':'none';}

  if(ch==='nifty'){chooseNifty(niftyMode);load();return}
  if(isStrat){loadStrat();return}
  if(isStocks){loadStocks();return}
  $('hv').textContent='...';$('hv').className='val';
  $('hs').textContent='loading...';
  $('rp').textContent='--';$('rp').className='ring-pct';
  $('chips').innerHTML='';$('ow').innerHTML='';$('hw').innerHTML='';
  $('oc').textContent='0';$('hc').textContent='0';
  const cached=snapshots.get(ch);
  if(cached)paint(cached);
  else rC([]);
  statusText(cached?'Updating…':'Loading…',false);
  load();
}

async function loadScan(){
  if(_scanCache&&Date.now()-_scanCacheTs<SCAN_CACHE_MS){
    renderScan(_scanCache);return;
  }
  $('scanList').innerHTML='<div class=empty>Loading scanner...</div>';
  try{
    const data=await fetch('/api/scan').then(r=>r.json());
    if(Array.isArray(data)){_scanCache=data;_scanCacheTs=Date.now();renderScan(data)}
    else{$('scanList').innerHTML='<div class=empty>No scanner signals right now</div>'}
  }catch(e){$('scanList').innerHTML='<div class=empty>Scanner unavailable</div>'}
}

function renderScan(data){
  if(!data||!data.length){$('scanList').innerHTML='<div class=empty>No scanner signals right now</div>';return}
  $('scanList').innerHTML=data.map(s=>{
    const cc=s.confidence>=70?'hi':s.confidence>=50?'md':'lo';
    return '<div class=scan-card>'+
      '<div class=scan-top><span class=scan-sym>'+s.symbol+' '+s.option_type+'</span>'+
        '<span class="scan-conf '+cc+'">'+s.confidence+'/100</span></div>'+
      '<div class=scan-strat>'+s.strategy+' | '+s.entry_window+'</div>'+
      '<div class=scan-reasons>'+s.reasons.slice(0,3).join(' | ')+'</div>'+
    '</div>'
  }).join('');
}

// ── Live positions ──
let _liveTimer=null;
async function loadLive(){
  try{
    const resp=await fetch('/api/strategy/live');
    const data=await resp.json();
    renderLive(data);
  }catch(e){$('livePositions').innerHTML=''}
}

function renderLive(data){
  const sum=data.summary||{};
  const pos=data.positions||[];
  if(!Object.keys(sum).length&&!pos.length){$('liveSection').style.display='none';return}
  $('liveSection').style.display='';

  const hasOpen=pos.length?pos.some(p=>p.status==='OPEN'):Object.values(sum).some(s=>s.status==='LIVE');
  $('liveDot').className=hasOpen?'live-dot':'live-dot off';
  const lastUpdate=pos.reduce((a,p)=>p.updated_at>a?p.updated_at:a,'');
  $('liveTime').textContent=lastUpdate?lastUpdate.slice(11,16):'';

  const order=['kitchen_sink','vf_920_sl30','entry_945_sl30'];
  // Build per-strategy position lists: from full positions array, or from summary.positions
  const posByStrat={};
  if(pos.length){pos.forEach(p=>{if(!posByStrat[p.strategy])posByStrat[p.strategy]=[];posByStrat[p.strategy].push(p)})}
  let html='<div class=live-wrap>';
  order.forEach(s=>{
    const sd=sum[s];
    if(!sd)return;
    const sPos=posByStrat[s]||sd.positions||[];
    const statusCls=sd.status.toLowerCase();
    const pnlVal=sd.status==='LIVE'?sd.unrealized_pnl:sd.combined_pnl;
    const pnlCls=pnlVal>0?'pos':pnlVal<0?'neg':'';

    html+='<div class="live-card '+statusCls+'">'+
      '<div class=live-hdr>'+
        '<span class=live-strat>'+s.replace(/_/g,' ')+'</span>'+
        '<span class="live-status '+statusCls+'">'+sd.status+'</span>'+
      '</div>'+
      '<div class="live-pnl '+pnlCls+'">'+inr(pnlVal)+'</div>'+
      '<div class=live-positions>';

    sPos.forEach(p=>{
      if(p.skipped){
        html+='<div class=live-pos><span class=live-idx>'+p.idx+'</span><span class=live-premiums>SKIPPED: '+(p.skip_reason||'')+'</span><span class=live-pos-pnl>-</span></div>';
        return;
      }
      const pPnl=p.status==='OPEN'?(p.unrealized_pnl||0):(p.net_pnl||0);
      const pc=pPnl>=0?'pos':'neg';
      const ceNow=p.ce_current||p.ce_exit||p.ce_entry;
      const peNow=p.pe_current||p.pe_exit||p.pe_entry;
      const srcTag=p.premium_source==='real'?'<span style="font-size:7px;padding:0 3px;border-radius:2px;background:#22c55e22;color:#22c55e;font-weight:600">R</span>':'<span style="font-size:7px;padding:0 3px;border-radius:2px;background:#f59e0b22;color:#f59e0b;font-weight:600">S</span>';
      html+='<div class=live-pos>'+
        '<span class=live-idx>'+p.idx+' <span style="font-size:8px;color:var(--mt)">DTE'+p.dte+'</span> '+srcTag+'</span>'+
        '<span class=live-premiums>CE:'+p.ce_entry?.toFixed(1)+'→'+(ceNow||0).toFixed(1)+' PE:'+p.pe_entry?.toFixed(1)+'→'+(peNow||0).toFixed(1)+'</span>'+
        '<span class="live-pos-pnl '+pc+'">'+inr(pPnl)+'</span>'+
      '</div>';
    });

    html+='</div>';
    if(sd.status==='CLOSED'){
      html+='<div class=live-meta>';
      sPos.filter(p=>!p.skipped).forEach(p=>{
        html+='<span class=live-chip>'+p.idx+': '+(p.exit_reason||'?')+' @ '+(p.exit_time||'?')+'</span>';
      });
      html+='</div>';
    }
    html+='</div>';
  });
  html+='</div>';
  $('livePositions').innerHTML=html;

  // Auto-refresh live positions every 15s if any are OPEN
  clearInterval(_liveTimer);
  if(hasOpen){_liveTimer=setInterval(loadLive,15000)}
}

// ── Strategy tab rendering ──
async function loadStrat(){
  if(_stratCache&&Date.now()-_stratCacheTs<STRAT_CACHE_MS){renderStrat(_stratCache);return}
  $('stratCards').innerHTML='<div class="skel" style="height:90px"></div><div class="skel" style="height:90px;margin-top:8px"></div><div class="skel" style="height:90px;margin-top:8px"></div>';
  $('stratToday').innerHTML='<div class="skel" style="height:60px"></div>';
  $('stratLog').innerHTML='<div class="skel" style="height:200px"></div>';
  $('livePositions').innerHTML='<div class="skel" style="height:80px"></div>';
  try{
    const [sumResp,todayResp,liveResp]=await Promise.all([
      fetch('/api/strategy/summary?days=45'),
      fetch('/api/strategy/today'),
      fetch('/api/strategy/live')
    ]);
    const sum=await sumResp.json(),today=await todayResp.json(),live=await liveResp.json();
    _stratCache={sum,today};_stratCacheTs=Date.now();
    renderStrat(_stratCache);
    renderLive(live);
  }catch(e){$('stratCards').innerHTML='<div class=empty>'+e+'</div>'}
  finally{['stratToday','stratLog','livePositions'].forEach(id=>{const el=$(id);if(el&&el.querySelector('.skel'))el.innerHTML=''})}
}

function _stratSections(show){['stratChartSec','stratTodaySec','stratLogSec','liveSection'].forEach(id=>{const e=$(id);if(e)e.style.display=show?'':'none'})}
function renderStrat(data){
  const {sum,today}=data;
  if(!sum||sum.error){$('stratCards').innerHTML='<div class=empty>No strategy data yet.</div>';_stratSections(false);return}
  const order=['kitchen_sink','vf_920_sl30','entry_945_sl30'];
  const strats=order.filter(s=>sum[s]);
  if(!strats.length){$('stratCards').innerHTML='<div class=empty>No strategy data</div>';_stratSections(false);return}
  _stratSections(true);

  // Strategy pills
  $('stratPills').innerHTML=strats.map(s=>'<div class="fpill '+(_stratFocus===s?'a':'')+'" onclick="focusStrat(\''+s+'\')">'+s.replace(/_/g,' ')+'</div>').join('');

  // Summary cards
  let maxTotal=-Infinity;strats.forEach(s=>{if(sum[s].total>maxTotal)maxTotal=sum[s].total});
  $('stratDays').textContent=sum[strats[0]].traded+' days';
  $('stratCards').innerHTML=strats.map(s=>{
    const d=sum[s];
    const wr=d.win_rate;
    const grade=wr>=90?'A+':wr>=80?'A':wr>=70?'B':wr>=60?'C':'F';
    const gc=grade.startsWith('A')?'a':grade==='B'?'b':'c';
    const isBest=d.total===maxTotal;
    return '<div class="str-card '+(isBest?'best':'')+'">'+
      '<div class=str-name>'+s.replace(/_/g,' ')+' <span class="str-badge '+gc+'">'+grade+'</span>'+(isBest?' <span class="str-badge a">BEST</span>':'')+'</div>'+
      '<div class="str-pnl '+(d.total>=0?'pos':'neg')+'">'+inr(d.total)+'</div>'+
      '<div class=str-stats>'+
        '<span class=str-stat>Win <b>'+d.green+'/'+d.traded+'</b> ('+wr+'%)</span>'+
        '<span class=str-stat>Avg <b>'+inr(d.avg_day)+'</b>/day</span>'+
        '<span class=str-stat>Best <b>'+inr(d.max_day)+'</b></span>'+
        '<span class=str-stat>Worst <b class=neg>'+inr(d.min_day)+'</b></span>'+
        '<span class=str-stat>3 lots <b>'+inr(d.avg_day*3)+'</b>/day</span>'+
      '</div></div>'
  }).join('');

  // Equity curves (all 3 on one chart)
  renderStratChart(sum,strats);

  // Today's detail
  renderStratToday(today,strats);

  // Daily log for focused strategy
  renderStratLog(sum[_stratFocus],_stratFocus);
}

function renderStratChart(sum,strats){
  const c=$('stratChart'),x=c.getContext('2d'),dp=devicePixelRatio||1,r=c.getBoundingClientRect();
  c.width=r.width*dp;c.height=r.height*dp;x.scale(dp,dp);
  const W=r.width,H=r.height,p={t:14,b:24,l:44,r:8};
  const cs=getComputedStyle(document.documentElement);
  const mt=cs.getPropertyValue('--mt').trim(),bd=cs.getPropertyValue('--bd').trim();
  const colors=['#22c55e','#3b82f6','#f59e0b'];

  let allV=[];strats.forEach(s=>{const cum=sum[s].cumulative;cum.forEach(c=>allV.push(c.cumulative))});
  if(!allV.length)return;
  const mn=Math.min(0,...allV),mx=Math.max(0,...allV),rg=mx-mn||1;
  const cw=W-p.l-p.r,ch=H-p.t-p.b;
  const Y=v=>p.t+ch-(((v-mn)/rg)*ch);

  // Grid
  x.strokeStyle=bd;x.lineWidth=.5;
  for(let i=0;i<=3;i++){const yy=p.t+(ch/3)*i;x.beginPath();x.moveTo(p.l,yy);x.lineTo(W-p.r,yy);x.stroke();
    x.fillStyle=mt;x.font='9px system-ui';x.textAlign='right';x.fillText(Math.round(mx-((mx-mn)/3)*i).toLocaleString('en-IN'),p.l-4,yy+3)}

  // Zero line
  if(mn<0&&mx>0){x.strokeStyle=mt;x.lineWidth=.8;x.setLineDash([3,3]);x.beginPath();x.moveTo(p.l,Y(0));x.lineTo(W-p.r,Y(0));x.stroke();x.setLineDash([])}

  // Lines
  strats.forEach((s,si)=>{
    const cum=sum[s].cumulative;if(!cum.length)return;
    const X=i=>p.l+(i/(cum.length-1))*cw;
    x.beginPath();x.moveTo(X(0),Y(cum[0].cumulative));
    for(let i=1;i<cum.length;i++)x.lineTo(X(i),Y(cum[i].cumulative));
    x.strokeStyle=colors[si];x.lineWidth=s===_stratFocus?2.5:1.2;x.lineJoin='round';x.stroke();
    // End dot
    const lv=cum[cum.length-1].cumulative;
    x.beginPath();x.arc(X(cum.length-1),Y(lv),3,0,Math.PI*2);x.fillStyle=colors[si];x.fill();
  });

  // Legend at bottom
  const lx=p.l;
  strats.forEach((s,si)=>{
    const xp=lx+si*120;
    x.fillStyle=colors[si];x.fillRect(xp,H-10,8,8);
    x.fillStyle=mt;x.font='9px system-ui';x.textAlign='left';
    x.fillText(s.replace(/_/g,' ').slice(0,14),xp+12,H-3);
  });
}

function _exitTag(reason){
  if(!reason)return '<span class="trd-tag time">TIME</span>';
  const r=reason.toLowerCase();
  if(r.includes('sl')||r.includes('stop'))return '<span class="trd-tag sl">SL</span>';
  if(r.includes('trail'))return '<span class="trd-tag tp">TRAIL</span>';
  if(r.includes('profit')||r.includes('tp'))return '<span class="trd-tag tp">TP</span>';
  if(r.includes('dte'))return '<span class="trd-tag dte">DTE</span>';
  if(r.includes('skip'))return '<span class="trd-tag skip">SKIP</span>';
  return '<span class="trd-tag time">'+reason.slice(0,10).toUpperCase()+'</span>';
}

function _srcBadge(s){return s==='real'?'<span style="font-size:8px;padding:1px 4px;border-radius:3px;background:#22c55e22;color:#22c55e;font-weight:600;margin-left:4px">REAL</span>':'<span style="font-size:8px;padding:1px 4px;border-radius:3px;background:#f59e0b22;color:#f59e0b;font-weight:600;margin-left:4px">B-S</span>'}
function _stratTradeCard(r){
  if(r.skipped)return '<div class=trd-card><div class=trd-top><span class=trd-sym>'+r.idx+'</span><span class="trd-tag skip">SKIPPED</span></div><div class=trd-k>'+(r.skip_reason||'no data')+'</div></div>';
  const pnlCls=(r.net_pnl||0)>=0?'pos':'neg';
  const entryP=(r.ce_entry||0)+(r.pe_entry||0);
  const exitP=(r.ce_exit||0)+(r.pe_exit||0);
  return '<div class=trd-card>'+
    '<div class=trd-top><span class=trd-sym>'+r.idx+' <span style="font-weight:400;font-size:10px;color:var(--mt)">ATM '+Math.round(r.atm_strike||0)+'</span>'+_srcBadge(r.premium_source)+'</span>'+_exitTag(r.exit_reason)+'</div>'+
    '<div class=trd-grid>'+
      '<div class=trd-row><span class=trd-k>Entry</span><span class=trd-v>'+(r.entry_time||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Exit</span><span class=trd-v>'+(r.exit_time||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>CE entry</span><span class=trd-v>'+((r.ce_entry||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>CE exit</span><span class=trd-v>'+((r.ce_exit||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>PE entry</span><span class=trd-v>'+((r.pe_entry||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>PE exit</span><span class=trd-v>'+((r.pe_exit||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Total entry</span><span class=trd-v>'+entryP.toFixed(1)+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Total exit</span><span class=trd-v>'+exitP.toFixed(1)+'</span></div>'+
    '</div>'+
    '<div class=trd-sep></div>'+
    '<div class=trd-grid>'+
      '<div class=trd-row><span class=trd-k>Lots</span><span class=trd-v>'+(r.lots||1)+'</span></div>'+
      '<div class=trd-row><span class=trd-k>DTE</span><span class=trd-v>'+(r.dte||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>CE P&L</span><span class="trd-v '+((r.ce_pnl||0)>=0?'pos':'neg')+'">'+inr(r.ce_pnl||0)+'</span></div>'+
      '<div class=trd-row><span class=trd-k>PE P&L</span><span class="trd-v '+((r.pe_pnl||0)>=0?'pos':'neg')+'">'+inr(r.pe_pnl||0)+'</span></div>'+
    '</div>'+
    '<div class=trd-foot>'+
      '<div><span class="trd-net '+pnlCls+'">'+inr(r.net_pnl||0)+'</span></div>'+
      '<span class=trd-charges>Charges: '+inr(r.charges||0)+'</span>'+
    '</div>'+
  '</div>';
}

function renderStratToday(today,strats){
  if(!today||!Object.keys(today).length){
    $('stratToday').innerHTML='<div class=empty>No trades today yet</div>';return}
  const idxOrder=['NIFTY','BANKNIFTY','SENSEX'];
  let html='';
  strats.forEach(s=>{
    const sd=today[s];if(!sd)return;
    const pnlCls=sd.day_pnl>0?'pos':sd.day_pnl<0?'neg':'';
    const id='st_'+s;
    const trades=idxOrder.map(idx=>sd.indexes[idx]).filter(Boolean);
    html+='<div class=trd-group>'+
      '<div class=trd-hdr onclick="togTrd(\''+id+'\')">'+
        '<span class=trd-lbl><span class="trd-arrow" id="'+id+'_a">&#9654;</span>'+s.replace(/_/g,' ')+'</span>'+
        '<div class=trd-rt><span class=trd-count>'+trades.length+' idx</span><span class="str-idx-pnl '+pnlCls+'">'+inr(sd.day_pnl)+'</span></div>'+
      '</div>'+
      '<div class=trd-body id="'+id+'">'+trades.map(r=>_stratTradeCard(r)).join('')+'</div>'+
    '</div>';
  });
  $('stratToday').innerHTML=html||'<div class=empty>No trades today</div>';
}

function togTrd(id){
  const b=$(id),a=$(id+'_a'),h=b.previousElementSibling;
  const open=b.classList.toggle('open');
  a.classList.toggle('open',open);
  h.classList.toggle('open',open);
}

async function loadStratDayDetail(dt,container){
  if(container.dataset.loaded){container.classList.toggle('open');return}
  container.innerHTML='<div class="skel" style="height:60px;margin:8px"></div>';
  container.classList.add('open');
  try{
    const resp=await fetch('/api/strategy/trades?date='+dt+'&strategy='+_stratFocus);
    const rows=await resp.json();
    if(!rows.length){container.innerHTML='<div style="padding:8px;font-size:10px;color:var(--mt)">No data</div>';container.dataset.loaded='1';return}
    container.innerHTML=rows.map(r=>_stratTradeCard(r)).join('');
    container.dataset.loaded='1';
  }catch(e){container.innerHTML='<div style="padding:8px;color:var(--rd)">'+e+'</div>'}
}

function renderStratLog(data,sname){
  if(!data||!data.dates||!data.dates.length){$('stratLog').innerHTML='<div class=empty>No history</div>';return}
  const mx=Math.max(...data.pnls.map(Math.abs))||1;
  $('stratLog').innerHTML=data.dates.map((d,i)=>{
    const p=data.pnls[i];const isGreen=p>0;
    const pct=Math.abs(p)/mx*100;
    const col=isGreen?'var(--gn)':'var(--rd)';
    const bg=isGreen?'var(--gd)':'var(--rdd)';
    const wd=d.split('-');const short=wd[1]+'-'+wd[2];
    const detId='sld_'+d.replace(/-/g,'');
    return '<div class=str-day-row onclick="loadStratDayDetail(\''+d+'\',$( \''+detId+'\'))">'+
      '<span class=str-day-date>'+short+'</span>'+
      '<div class=str-day-bar style="background:'+bg+'"><div class=str-day-fill style="width:'+pct+'%;background:'+col+'"></div></div>'+
      '<span class="str-day-val '+(isGreen?'pos':'neg')+'">'+inr(p)+'</span></div>'+
      '<div class=str-day-detail id="'+detId+'"></div>'
  }).join('');
}

function focusStrat(s){_stratFocus=s;if(_stratCache)renderStrat(_stratCache)}

// ── Stocks tab rendering ──
async function loadStocks(){
  if(_stocksCache&&Date.now()-_stocksCacheTs<STOCKS_CACHE_MS){renderStocks(_stocksCache);return}
  $('stockCards').innerHTML='<div class="skel" style="height:90px"></div><div class="skel" style="height:90px;margin-top:8px"></div>';
  $('stockDaily').innerHTML='<div class="skel" style="height:200px"></div>';
  $('stockBreakdown').innerHTML='<div class="skel" style="height:150px"></div>';
  $('stockActive').innerHTML='<div class="skel" style="height:60px"></div>';
  try{
    const [sumResp,stocksResp,activeResp,dailyResp]=await Promise.all([
      fetch('/api/stock-strategy/summary?days=120'),
      fetch('/api/stock-strategy/stocks?days=120'),
      fetch('/api/stock-strategy/active'),
      fetch('/api/stock-strategy/daily-pnl?days=120&strategy='+_stocksFocus)
    ]);
    const sum=await sumResp.json(),stocks=await stocksResp.json(),active=await activeResp.json(),daily=await dailyResp.json();
    _stocksCache={sum,stocks,active,daily};_stocksCacheTs=Date.now();
    renderStocks(_stocksCache);
  }catch(e){$('stockCards').innerHTML='<div class=empty>'+e+'</div>'}
  finally{['stockDaily','stockBreakdown','stockActive'].forEach(id=>{const el=$(id);if(el&&el.querySelector('.skel'))el.innerHTML=''})}
}

async function refreshStockPositions(){
  const btn=$('stockRefreshBtn');btn.textContent='Refreshing...';btn.disabled=true;
  try{
    const resp=await fetch('/api/stock-strategy/refresh',{method:'POST'});
    const data=await resp.json();
    btn.textContent=data.count?data.count+' updated':'No changes';
    _stocksCacheTs=0;setTimeout(()=>{loadStocks();btn.textContent='Refresh Positions';btn.disabled=false},1500);
  }catch(e){btn.textContent='Error';setTimeout(()=>{btn.textContent='Refresh Positions';btn.disabled=false},2000)}
}

function _stockSections(show){['stockChartSec','stockBreakdownSec','stockActiveSec','stockDailySec'].forEach(id=>{const e=$(id);if(e)e.style.display=show?'':'none'})}
function renderStocks(data){
  const {sum,stocks,active,daily}=data;
  if(!sum||sum.error||!Object.keys(sum).length){$('stockCards').innerHTML='<div class=empty>No stock strategy data yet.</div>';_stockSections(false);return}
  const order=['ema20_rsi50','ema20_rsi60','ema20_rsi50_tight','ema20_rsi50_wide'];
  const strats=order.filter(s=>sum[s]);
  if(!strats.length){$('stockCards').innerHTML='<div class=empty>No data</div>';_stockSections(false);return}
  _stockSections(true);

  $('stockPills').innerHTML=strats.map(s=>'<div class="fpill '+(_stocksFocus===s?'a':'')+'" onclick="focusStock(\''+s+'\')">'+s.replace(/_/g,' ')+'</div>').join('');

  let maxTotal=-Infinity;strats.forEach(s=>{if(sum[s].total>maxTotal)maxTotal=sum[s].total});
  $('stockDays').textContent=(sum[strats[0]]||{}).traded+' entry days';
  $('stockCards').innerHTML=strats.map(s=>{
    const d=sum[s];
    const wr=d.win_rate;
    const grade=wr>=80?'A+':wr>=70?'A':wr>=60?'B':wr>=50?'C':'F';
    const gc=grade.startsWith('A')?'a':grade==='B'?'b':'c';
    const isBest=d.total===maxTotal;
    return '<div class="str-card '+(isBest?'best':'')+'">'+
      '<div class=str-name>'+s.replace(/_/g,' ')+' <span class="str-badge '+gc+'">'+grade+'</span>'+(isBest?' <span class="str-badge a">BEST</span>':'')+'</div>'+
      '<div class="str-pnl '+(d.total>=0?'pos':'neg')+'">'+inr(d.total)+'</div>'+
      '<div class=str-stats>'+
        '<span class=str-stat>Days <b>'+d.traded+'</b></span>'+
        '<span class=str-stat>WR <b>'+wr+'%</b> ('+d.green+'/'+d.traded+')</span>'+
        '<span class=str-stat>Avg <b>'+inr(d.avg_day)+'</b>/day</span>'+
        '<span class=str-stat>Best <b>'+inr(d.max_day)+'</b></span>'+
        '<span class=str-stat>Worst <b class=neg>'+inr(d.min_day)+'</b></span>'+
      '</div></div>'
  }).join('');

  renderStockChart(sum,strats);
  renderStockActive(active);
  renderStockBreakdown(stocks);
  renderStockDaily(daily);
}

function renderStockChart(sum,strats){
  const c=$('stockChart'),x=c.getContext('2d'),dp=devicePixelRatio||1,r=c.getBoundingClientRect();
  c.width=r.width*dp;c.height=r.height*dp;x.scale(dp,dp);
  const W=r.width,H=r.height,p={t:14,b:24,l:50,r:8};
  const cs=getComputedStyle(document.documentElement);
  const mt=cs.getPropertyValue('--mt').trim(),bd=cs.getPropertyValue('--bd').trim();
  const colors=['#22c55e','#3b82f6','#f59e0b','#ec4899'];
  let allV=[];strats.forEach(s=>{const cum=sum[s].cumulative;cum.forEach(c=>allV.push(c.cumulative))});
  if(!allV.length)return;
  const mn=Math.min(0,...allV),mx=Math.max(0,...allV),rg=mx-mn||1;
  const cw=W-p.l-p.r,ch=H-p.t-p.b;
  const Y=v=>p.t+ch-(((v-mn)/rg)*ch);

  x.strokeStyle=bd;x.lineWidth=.5;
  for(let i=0;i<=3;i++){const yy=p.t+(ch/3)*i;x.beginPath();x.moveTo(p.l,yy);x.lineTo(W-p.r,yy);x.stroke();
    x.fillStyle=mt;x.font='9px system-ui';x.textAlign='right';x.fillText(Math.round(mx-((mx-mn)/3)*i).toLocaleString('en-IN'),p.l-4,yy+3)}
  if(mn<0&&mx>0){x.strokeStyle=mt;x.lineWidth=.8;x.setLineDash([3,3]);x.beginPath();x.moveTo(p.l,Y(0));x.lineTo(W-p.r,Y(0));x.stroke();x.setLineDash([])}

  strats.forEach((s,si)=>{
    const cum=sum[s].cumulative;if(!cum.length)return;
    const X=i=>p.l+(i/(cum.length-1))*cw;
    x.beginPath();x.moveTo(X(0),Y(cum[0].cumulative));
    for(let i=1;i<cum.length;i++)x.lineTo(X(i),Y(cum[i].cumulative));
    x.strokeStyle=colors[si];x.lineWidth=s===_stocksFocus?2.5:1.2;x.lineJoin='round';x.stroke();
    const lv=cum[cum.length-1].cumulative;
    x.beginPath();x.arc(X(cum.length-1),Y(lv),3,0,Math.PI*2);x.fillStyle=colors[si];x.fill();
  });
  const lx=p.l;
  strats.forEach((s,si)=>{
    const xp=lx+si*110;
    x.fillStyle=colors[si];x.fillRect(xp,H-10,8,8);
    x.fillStyle=mt;x.font='8px system-ui';x.textAlign='left';
    x.fillText(s.replace(/_/g,' ').slice(0,12),xp+12,H-3);
  });
}

function renderStockBreakdown(stocks){
  if(!stocks||!stocks.length){$('stockBreakdown').innerHTML='<div class=empty>No data</div>';return}
  const focused=stocks.filter(s=>s.strategy===_stocksFocus);
  focused.sort((a,b)=>b.total_pnl-a.total_pnl);
  $('stockBreakdown').innerHTML=focused.map(s=>{
    const tag=s.total_pnl>0?'pos':s.total_pnl<0?'neg':'';
    return '<div class=str-today-card>'+
      '<div class=str-idx-row><span class=str-idx-name>'+s.stock+'</span>'+
      '<span class="str-idx-pnl '+tag+'">'+inr(s.total_pnl)+'</span></div>'+
      '<div class=str-idx-meta>'+s.trades+' trades | WR: '+s.win_rate+'% ('+s.wins+'/'+s.trades+')</div>'+
    '</div>'
  }).join('');
}

function _stockTradeCard(r){
  const pnlCls=(r.net_pnl||0)>=0?'pos':'neg';
  const dirTag=r.direction==='bullish'?'<span class="trd-tag bull">BULL PUT</span>':'<span class="trd-tag bear">BEAR CALL</span>';
  const srcTag=r.premium_source==='real'?'<span class="trd-tag" style="background:#22c55e;color:#fff;font-size:8px">REAL</span>':'<span class="trd-tag" style="background:#ef4444;color:#fff;font-size:8px">BS</span>';
  return '<div class=trd-card>'+
    '<div class=trd-top><span class=trd-sym>'+r.stock+'</span><div style="display:flex;gap:4px">'+srcTag+dirTag+_exitTag(r.exit_reason)+'</div></div>'+
    '<div class=trd-grid>'+
      '<div class=trd-row><span class=trd-k>Entry</span><span class=trd-v>'+(r.entry_date||r.date||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Exit</span><span class=trd-v>'+(r.exit_date||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Spot</span><span class=trd-v>'+((r.spot_entry||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>DTE</span><span class=trd-v>'+(r.dte_at_entry||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Sell strike</span><span class=trd-v>'+(r.sell_strike||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Buy strike</span><span class=trd-v>'+(r.buy_strike||'-')+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Net credit</span><span class=trd-v>'+((r.net_credit||0).toFixed(2))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Exit spread</span><span class=trd-v>'+((r.exit_spread_val||0).toFixed(2))+'</span></div>'+
    '</div>'+
    '<div class=trd-sep></div>'+
    '<div class=trd-grid>'+
      '<div class=trd-row><span class=trd-k>RSI</span><span class=trd-v>'+((r.rsi||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>EMA20</span><span class=trd-v>'+((r.ema||0).toFixed(1))+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Lots</span><span class=trd-v>'+(r.lots||1)+'</span></div>'+
      '<div class=trd-row><span class=trd-k>Expiry</span><span class=trd-v>'+(r.expiry_date||'-')+'</span></div>'+
    '</div>'+
    '<div class=trd-foot>'+
      '<div><span class="trd-net '+pnlCls+'">'+inr(r.net_pnl||0)+'</span></div>'+
      '<span class=trd-charges>Charges: '+inr(r.charges||0)+'</span>'+
    '</div>'+
  '</div>';
}

function renderStockActive(active){
  if(!active||!Object.keys(active).length){
    $('stockActive').innerHTML='<div class=empty>No active positions</div>';
    $('stockActiveCount').textContent='0';return}
  let count=0,html='';
  for(const s of Object.keys(active)){
    const trades=Object.values(active[s].stocks||{});
    if(!trades.length)continue;
    count+=trades.length;
    const pnl=active[s].day_pnl||0;
    const pnlCls=pnl>0?'pos':pnl<0?'neg':'';
    const id='ska_'+s;
    html+='<div class=trd-group>'+
      '<div class=trd-hdr onclick="togTrd(\''+id+'\')">'+
        '<span class=trd-lbl><span class="trd-arrow" id="'+id+'_a">&#9654;</span>'+s.replace(/_/g,' ')+'</span>'+
        '<div class=trd-rt><span class=trd-count>'+trades.length+' active</span><span class="str-idx-pnl '+pnlCls+'">'+inr(pnl)+'</span></div>'+
      '</div>'+
      '<div class=trd-body id="'+id+'">'+trades.map(r=>_stockTradeCard(r)).join('')+'</div>'+
    '</div>';
  }
  $('stockActiveCount').textContent=count;
  $('stockActive').innerHTML=html||'<div class=empty>No active positions</div>';
}

function renderStockDaily(daily){
  if(!daily||!daily.length){$('stockDaily').innerHTML='<div class=empty>No exit data</div>';return}
  const mx=Math.max(...daily.map(d=>Math.abs(d.pnl)))||1;
  let cumPnl=0;
  const sorted=[...daily].reverse();
  const cumMap={};
  sorted.forEach(d=>{cumPnl+=d.pnl;cumMap[d.date]=cumPnl});
  $('stockDaily').innerHTML=daily.map(d=>{
    const p=d.pnl;const isGreen=p>0;
    const pct=Math.abs(p)/mx*100;
    const col=isGreen?'var(--gn)':'var(--rd)';
    const bg=isGreen?'var(--gd)':'var(--rdd)';
    const wd=d.date.split('-');const short=wd[1]+'-'+wd[2];
    const wr=d.count?Math.round(d.wins/d.count*100):0;
    const detId='skdl_'+d.date.replace(/-/g,'');
    const cum=cumMap[d.date]||0;
    const cumCls=cum>=0?'pos':'neg';
    return '<div class=str-day-row onclick="togStockDay(\''+detId+'\')">'+
      '<span class=str-day-date>'+short+'</span>'+
      '<div class=str-day-bar style="background:'+bg+'"><div class=str-day-fill style="width:'+pct+'%;background:'+col+'"></div></div>'+
      '<span class="str-day-val '+(isGreen?'pos':'neg')+'">'+inr(p)+'</span>'+
      '<span style="font-size:9px;color:var(--mt);width:50px;text-align:center">'+d.count+'t '+wr+'%</span>'+
    '</div>'+
    '<div class=str-day-detail id="'+detId+'" style="display:none">'+
      '<div style="padding:4px 8px;font-size:10px;color:var(--mt);display:flex;justify-content:space-between">'+
        '<span>Cumulative: <b class="'+cumCls+'">'+inr(cum)+'</b></span>'+
        '<span>'+d.wins+'/'+d.count+' wins</span>'+
      '</div>'+
      d.trades.map(r=>_stockTradeCard(r)).join('')+
    '</div>'
  }).join('');
}

function togStockDay(id){
  const el=$(id);if(!el)return;
  el.style.display=el.style.display==='none'?'block':'none';
}

async function focusStock(s){
  _stocksFocus=s;
  if(_stocksCache){
    renderStocks(_stocksCache);
    try{
      const resp=await fetch('/api/stock-strategy/daily-pnl?days=120&strategy='+s);
      const daily=await resp.json();
      _stocksCache.daily=daily;
      renderStockDaily(daily);
    }catch(e){}
  }
}

function paint(data){
  const s=data.stats;
  const expanded=new Set([...document.querySelectorAll('#hw .expanded')].map(el=>el.dataset.trade));
  AT=data.trades;
  rHero(s);rRing(s);rChips(s);rC(s.pnl_curve);rH(AT);rO(AT);
  for(const el of $('hw').querySelectorAll('[data-trade]')){
    if(expanded.has(el.dataset.trade))el.classList.add('expanded');
  }
}
new ResizeObserver(()=>{
  if(VIEW==='trades')rC(snapshots.get(CH)?.stats.pnl_curve);
}).observe($('cv'));

async function load(){
  if(document.hidden||VIEW!=='trades'||_abortCtrl)return;
  if(CH==='strat'){loadStrat();return}
  if(CH==='stocks'){loadStocks();return}
  const ch=CH,ctrl=new AbortController();
  _abortCtrl=ctrl;
  const timer=setTimeout(()=>ctrl.abort(),8000);
  try{
    const apiChannel=ch==='cepe'&&cepeVariant==='v3'?'cepe_v3':ch;
    const response=await fetch(ch==='nifty'?'/api/nifty-open':'/api/all?compact=true&channel='+apiChannel,{signal:ctrl.signal});
    if(!response.ok)throw Error(response.status);
    const data=await response.json();
    if(_abortCtrl!==ctrl||ch!==CH)return;
    if(ch==='nifty'){
      niftyData=data;lastLoad=Date.now();chooseNifty(niftyMode);
      statusText(data.stale?'Paper · delayed':'Paper · updated',!data.stale);return;
    }
    const old=snapshots.get(ch);
    snapshots.set(ch,data);
    lastLoad=Date.now();
    statusText('Updated '+data.stats.now.slice(11),true);
    if(!old||signature(old.stats)!==signature(data.stats)||
       old.stats.total_charges!==data.stats.total_charges||
       JSON.stringify(old.trades)!==JSON.stringify(data.trades)){
      paint(data);
    }
    if(data.stats.open&&(!lastPriceTick||Date.now()-lastPriceTick>4000||AT.some(t=>t.status==='OPEN'&&LTP[t.id]==null))){
      fetch('/api/ltp?channel='+ch,{signal:AbortSignal.timeout(8000)})
        .then(r=>r.json()).then(prices=>{
          if(!prices.error&&snapshots.get(ch)===data&&ch===CH){
            Object.assign(LTP,prices);rO(AT);
          }
        }).catch(()=>{});
    }
  }catch(error){
    if(_abortCtrl!==ctrl)return;
    lastLoad=0;
    statusText('Offline · retrying',false);
    if(!snapshots.has(ch))$('hs').textContent='Could not load trades. Retrying…';
  }finally{
    clearTimeout(timer);
    if(_abortCtrl===ctrl)_abortCtrl=null;
  }
}

function resume(){
  clearInterval(_refreshTimer);
  if(document.hidden){
    _abortCtrl?.abort();_abortCtrl=null;
    _ws?.close();_ws=null;
    return;
  }
  load();wsConnect();
  _refreshTimer=setInterval(()=>{
    const stale=Date.now()-lastTick>12000;
    if(stale){_ws?.close();_ws=null;wsConnect()}
    if(stale||_ws?.readyState!==1||Date.now()-lastLoad>=(CH==='nifty'||AT.some(t=>t.status==='OPEN')?5000:30000))load();
  },REFRESH_MS);
}
document.addEventListener('visibilitychange',resume);
if(CH==='nifty')chooseNifty(niftyMode);
resume();

// ── Forex Paper Trading ──────────────────────────────────────────────
let _fxTimer=null;
const fxInr=v=>{if(v==null)return'—';return(v>=0?'+':'')+'₹'+Math.round(v).toLocaleString('en-IN')};
const fxCap=v=>'₹'+Math.round(v).toLocaleString('en-IN');

function fxRing(wr){
  const c=$('fx-ring'),ctx=c.getContext('2d'),dp=devicePixelRatio||1;
  c.width=100*dp;c.height=100*dp;ctx.scale(dp,dp);
  const cs=getComputedStyle(document.documentElement);
  const gn=cs.getPropertyValue('--gn').trim(),rd=cs.getPropertyValue('--rd').trim(),bd=cs.getPropertyValue('--bd').trim();
  const cx=50,cy=50,r=40,lw=8;
  ctx.beginPath();ctx.arc(cx,cy,r,0,Math.PI*2);ctx.strokeStyle=bd;ctx.lineWidth=lw;ctx.stroke();
  if(wr>0){ctx.beginPath();ctx.arc(cx,cy,r,-Math.PI/2,-Math.PI/2+Math.PI*2*wr/100);
    ctx.strokeStyle=wr>=50?gn:rd;ctx.lineWidth=lw;ctx.lineCap='round';ctx.stroke()}
}

function fxEquity(data){
  const c=$('fx-cv'),ctx=c.getContext('2d'),dp=devicePixelRatio||1;
  c.width=c.offsetWidth*dp;c.height=160*dp;ctx.scale(dp,dp);
  const W=c.offsetWidth,H=160;
  if(!data.length){ctx.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--mt');
    ctx.font='12px sans-serif';ctx.fillText('No data yet',W/2-30,H/2);return}
  const vals=data.map(d=>d.capital);
  const mn=Math.min(...vals)*0.998,mx=Math.max(...vals)*1.002;
  const x=i=>i/(data.length-1)*W,y=v=>(1-(v-mn)/(mx-mn||1))*(H-30)+15;
  const cs=getComputedStyle(document.documentElement);
  ctx.strokeStyle=cs.getPropertyValue('--bd');ctx.lineWidth=.5;
  for(let g=0;g<4;g++){const gy=15+(H-30)/3*g;ctx.beginPath();ctx.moveTo(0,gy);ctx.lineTo(W,gy);ctx.stroke()}
  const last=vals[vals.length-1],start=150000;
  ctx.beginPath();data.forEach((d,i)=>{i?ctx.lineTo(x(i),y(d.capital)):ctx.moveTo(x(i),y(d.capital))});
  ctx.strokeStyle=last>=start?cs.getPropertyValue('--gn'):cs.getPropertyValue('--rd');ctx.lineWidth=2;ctx.stroke();
  ctx.lineTo(x(data.length-1),H);ctx.lineTo(0,H);ctx.closePath();
  ctx.fillStyle=last>=start?'rgba(34,197,94,.08)':'rgba(239,68,68,.08)';ctx.fill();
  ctx.beginPath();ctx.arc(x(data.length-1),y(last),4,0,Math.PI*2);
  ctx.fillStyle=last>=start?cs.getPropertyValue('--gn'):cs.getPropertyValue('--rd');ctx.fill();
  ctx.fillStyle=cs.getPropertyValue('--mt');ctx.font='10px '+cs.getPropertyValue('--mn');
  if(data.length>1){ctx.fillText(data[0].day,2,H-2);ctx.textAlign='right';ctx.fillText(data[data.length-1].day,W-2,H-2);ctx.textAlign='left'}
  ctx.fillText(fxCap(mx),2,12);
}

function fxTrades(trades,el){
  if(!trades.length){el.innerHTML='<div style="color:var(--mt);font-size:13px;padding:16px 14px;text-align:center">No trades yet</div>';return}
  el.innerHTML=trades.map(t=>{
    const dc=t.direction==='CALL'?'background:var(--gd);color:var(--gn)':'background:var(--rdd);color:var(--rd)';
    const rc=t.result==='WIN'?'color:var(--gn)':t.result==='LOSS'?'color:var(--rd)':'color:var(--mt)';
    const rv=t.result==='WIN'?'+₹'+Math.abs(t.pnl).toLocaleString('en-IN'):t.result==='LOSS'?'-₹'+Math.abs(t.pnl).toLocaleString('en-IN'):'DRAW';
    return '<div style="display:flex;align-items:center;gap:10px;padding:10px 14px;border-bottom:1px solid var(--bd)">'+
      '<span style="font-size:10px;font-weight:700;padding:3px 8px;border-radius:6px;letter-spacing:.3px;'+dc+'">'+t.direction+'</span>'+
      '<div style="flex:1;min-width:0"><div style="font-size:12px;font-weight:600">'+t.strategy+'</div>'+
      '<div style="font-size:10px;color:var(--mt);font-family:var(--mn)">'+t.ts+' · '+t.entry+' → '+t.expiry+' · '+(t.pips||0)+'p · '+(t.reason||'')+' · '+(t.candles_held||0)+'c</div></div>'+
      '<div style="font-size:13px;font-weight:700;font-family:var(--mn);'+rc+'">'+rv+'</div></div>'
  }).join('');
}

function fxDaily(days){
  if(!days.length){$('fx-daily').innerHTML='<div style="color:var(--mt);font-size:13px;padding:16px 14px;text-align:center">No data</div>';return}
  const mx=Math.max(...days.map(d=>Math.abs(d.pnl)),1);
  $('fx-daily').innerHTML=days.map(d=>{
    const pct=Math.min(Math.abs(d.pnl)/mx*100,100);
    const clr=d.pnl>=0?'var(--gn)':'var(--rd)';
    return '<div style="display:flex;align-items:center;padding:8px 14px;border-bottom:1px solid var(--bd);font-size:12px">'+
      '<span style="width:70px;font-weight:600;font-family:var(--mn)">'+d.day.slice(5)+'</span>'+
      '<span style="flex:1;height:6px;border-radius:3px;background:var(--el);overflow:hidden;margin:0 10px">'+
      '<span style="display:block;height:100%;border-radius:3px;width:'+pct+'%;background:'+clr+'"></span></span>'+
      '<span style="width:80px;text-align:right;font-weight:700;font-family:var(--mn);'+(d.pnl>=0?'color:var(--gn)':'color:var(--rd)')+'">'+fxInr(d.pnl)+'</span>'+
      '<span style="width:40px;text-align:right;color:var(--mt);font-family:var(--mn)">'+d.win_rate+'%</span></div>'
  }).join('');
}

function fxOpenPositions(positions){
  if(!positions||!positions.length){$('fx-openPos').innerHTML='<div style="color:var(--mt);font-size:13px;padding:16px 14px;text-align:center">No open positions</div>';return}
  $('fx-openPos').innerHTML=positions.map(p=>{
    const dc=p.direction==='CALL'?'background:var(--gd);color:var(--gn)':'background:var(--rdd);color:var(--rd)';
    return '<div style="padding:8px 14px;border-bottom:1px solid var(--bd);font-size:12px;font-family:var(--mn)">'+
      '<span style="font-weight:700;color:var(--cy)">'+p.pair+'</span>'+
      '<span style="font-size:10px;font-weight:700;padding:2px 6px;border-radius:4px;margin-left:6px;'+dc+'">'+p.direction+'</span>'+
      '<span style="margin-left:6px;font-weight:600">'+p.strat+' '+p.tf+'</span>'+
      '<div style="color:var(--mt);margin-top:2px;font-size:10px">Entry '+(p.entry_price?.toFixed(5)||'-')+' · SL '+(p.sl_price?.toFixed(5)||'-')+' · TP '+(p.tp_price?.toFixed(5)||'-')+' · '+(p.candles_held||0)+' candles held</div></div>'
  }).join('');
}

function fxStratPerf(perf){
  if(!perf||!Object.keys(perf).length){$('fx-stratPerf').innerHTML='<div style="color:var(--mt);font-size:13px;padding:16px 14px;text-align:center">No data yet</div>';return}
  const entries=Object.entries(perf).sort((a,b)=>b[1].pnl-a[1].pnl);
  $('fx-stratPerf').innerHTML=entries.map(([name,s])=>{
    const wr=s.trades?Math.round(s.wins/s.trades*100):0;
    const cls=s.pnl>=0?'color:var(--gn)':'color:var(--rd)';
    return '<div style="display:flex;align-items:center;padding:8px 14px;border-bottom:1px solid var(--bd);font-size:11px;font-family:var(--mn)">'+
      '<span style="flex:1;font-weight:600;font-size:12px">'+name+'</span>'+
      '<span style="width:30px;text-align:right;color:var(--mt)">'+s.trades+'</span>'+
      '<span style="width:40px;text-align:right;color:var(--mt)">'+wr+'%</span>'+
      '<span style="width:50px;text-align:right;color:var(--mt)">'+(s.pips?.toFixed(1)||0)+'p</span>'+
      '<span style="width:80px;text-align:right;font-weight:700;'+cls+'">'+fxInr(s.pnl)+'</span></div>'
  }).join('');
}

async function fxCtl(action){await fetch('/api/forex/'+action,{method:'POST'});loadForex()}

async function loadForex(){
  try{
    const [s,trades,daily,equity]=await Promise.all([
      fetch('/api/forex/status').then(r=>r.json()),
      fetch('/api/forex/trades?limit=50').then(r=>r.json()),
      fetch('/api/forex/daily').then(r=>r.json()),
      fetch('/api/forex/equity').then(r=>r.json()),
    ]);
    const net=s.net_pnl;
    $('fx-pnl').textContent=fxInr(net);
    $('fx-pnl').style.color=net>=0?'var(--gn)':'var(--rd)';
    $('fx-sub').textContent=fxCap(s.capital)+' capital · '+s.net_pct+'% · '+(s.total_pips||0)+'p total';
    $('fx-wr').textContent=s.win_rate+'%';
    $('fx-wr').style.color=s.win_rate>=50?'var(--gn)':'var(--rd)';
    fxRing(s.win_rate);
    $('fx-chips').innerHTML=[
      ['Today P&L',fxInr(s.today_pnl),s.today_pnl>=0?'var(--gn)':'var(--rd)'],
      ['Trades',''+s.total_trades,'var(--tx)'],
      ['Today',''+s.today_trades,'var(--tx)'],
      ['Green Days',s.green_days+'/'+s.total_days,'var(--gn)'],
      ['Max DD',fxCap(s.max_drawdown),'var(--rd)'],
      ['Streaks',s.max_win_streak+'W / '+s.max_loss_streak+'L','var(--tx)'],
    ].map(([l,v,c])=>'<div style="background:var(--sf);border:1px solid var(--bd);border-radius:10px;padding:10px;text-align:center">'+
      '<div style="font-size:16px;font-weight:700;font-family:var(--mn);color:'+c+'">'+v+'</div>'+
      '<div style="font-size:9px;text-transform:uppercase;letter-spacing:.6px;color:var(--mt);margin-top:2px">'+l+'</div></div>').join('');
    $('fx-opc').textContent=s.open_positions?.length||0;
    fxOpenPositions(s.open_positions);
    fxStratPerf(s.strategy_perf);
    $('fx-dc').textContent=daily.length;
    fxDaily(daily);
    fxEquity(equity);
    $('fx-ac').textContent=s.total_trades;
    fxTrades(trades,$('fx-all'));
  }catch(e){console.error('forex load',e)}
}

</script></body></html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
