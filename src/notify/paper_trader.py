"""Paper trading bot for the free Telegram channel.

Listens to "Banknifty and nifty premium calls" (same as CH6),
simulates trades using live LTP data (no real orders),
and serves a lightweight dashboard on port 8085.

Run:  python -m src.notify.paper_trader
Env:  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL6_ID
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time as _time
from dataclasses import dataclass, asdict
from datetime import datetime, date
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

import config
from src.utils.logging import get_logger

log = get_logger("paper_trader")

IST = ZoneInfo(config.TIMEZONE)
DASHBOARD_PORT = 8085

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

    sl_m = re.search(r'(?:STOP\s*LOSS|SL)\s*[:\s]*(\d+)', upper)
    sl = int(sl_m.group(1)) if sl_m else round(trigger * 0.70, 2)

    if symbol_raw == "SENSEX":
        targets = [round(trigger + 40), round(trigger + 80)]
    else:
        targets = [round(trigger + 30), round(trigger + 60)]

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
# SQLite for paper trades
# ---------------------------------------------------------------------------
_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", "paper_trades.db")

def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        strike REAL,
        option_type TEXT,
        entry_price REAL,
        exit_price REAL,
        qty INTEGER DEFAULT 1,
        lot_size INTEGER DEFAULT 1,
        stop_loss REAL,
        target_price REAL,
        targets_remaining TEXT,
        status TEXT DEFAULT 'OPEN',
        exit_reason TEXT,
        pnl REAL,
        charges REAL,
        net_pnl REAL,
        broker_key TEXT,
        signal_text TEXT,
        ts TEXT,
        exit_ts TEXT,
        ltp REAL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS signal_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        text TEXT,
        parsed INTEGER DEFAULT 0,
        signal_data TEXT
    )""")
    conn.commit()
    return conn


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
# Paper trade execution
# ---------------------------------------------------------------------------
_execute_lock = threading.Lock()
_msg_id_to_symbol: dict[int, str] = {}

MAX_DAILY_LOSS = 4000
MAX_DAILY_PROFIT = 3000

def _todays_pnl(conn) -> float:
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COALESCE(SUM(net_pnl), 0) as total FROM paper_trades WHERE ts LIKE ? AND status != 'OPEN'",
        (today_str + "%",)
    ).fetchone()
    return row["total"]


def _execute_signal(sig: ParsedSignal, msg_text: str) -> dict:
    with _execute_lock:
        conn = _get_db()

        pnl = _todays_pnl(conn)
        if pnl >= MAX_DAILY_PROFIT:
            log.info("DAILY PROFIT TARGET: ₹%.0f >= ₹%d", pnl, MAX_DAILY_PROFIT)
            conn.close()
            return {"placed": False, "reason": f"Daily profit target reached: ₹{pnl:+,.0f}"}

        if pnl <= -MAX_DAILY_LOSS:
            log.info("DAILY LOSS CAP: ₹%.0f <= -₹%d", pnl, MAX_DAILY_LOSS)
            conn.close()
            return {"placed": False, "reason": f"Daily loss cap hit: ₹{pnl:+,.0f}"}

        inst, lot_size = _resolve_option(sig.symbol, sig.strike, sig.option_type)
        if not inst:
            conn.close()
            return {"placed": False, "reason": "Instrument not found"}

        ikey = inst.get("instrument_key", "")

        # Get LTP for simulated fill
        try:
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": ikey}).get("data", {})
            ltp = None
            for item in ltp_data.values():
                ltp = item.get("last_price")
                break
        except Exception as e:
            log.warning("LTP fetch failed: %s", e)
            conn.close()
            return {"placed": False, "reason": f"LTP fetch failed: {e}"}

        if not ltp:
            conn.close()
            return {"placed": False, "reason": "No LTP available"}

        # Check if LTP is within entry range (with 5% tolerance)
        tolerance = sig.entry_high * 0.05
        if ltp > sig.entry_high + tolerance:
            log.info("LTP %.2f above entry range %.0f-%.0f", ltp, sig.entry_low, sig.entry_high)
            conn.close()
            return {"placed": False, "reason": f"LTP {ltp:.2f} above entry range {sig.entry_low:.0f}-{sig.entry_high:.0f}"}

        entry_price = ltp
        qty = lot_size
        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

        targets_remaining = ",".join(str(t) for t in sig.targets[1:]) if len(sig.targets) > 1 else None

        conn.execute(
            """INSERT INTO paper_trades
            (symbol, strike, option_type, entry_price, qty, lot_size, stop_loss,
             target_price, targets_remaining, status, broker_key, signal_text, ts, ltp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)""",
            (sig.symbol, sig.strike, sig.option_type, entry_price, qty, lot_size,
             sig.stop_loss, sig.targets[0], targets_remaining, ikey, msg_text, now_str, ltp)
        )
        conn.commit()
        tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.close()

        sym_display = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"
        log.info("PAPER TRADE #%d: %s entry=%.2f SL=%.0f TGT=%.0f qty=%d",
                 tid, sym_display, entry_price, sig.stop_loss, sig.targets[0], qty)

        return {"placed": True, "trade_id": tid, "entry": entry_price, "qty": qty}


# ---------------------------------------------------------------------------
# Position monitor via LTP polling
# ---------------------------------------------------------------------------
async def _monitor_positions():
    await asyncio.sleep(1)
    while True:
        await asyncio.sleep(2)
        try:
            conn = _get_db()
            rows = conn.execute(
                "SELECT * FROM paper_trades WHERE status = 'OPEN' AND broker_key IS NOT NULL"
            ).fetchall()
            conn.close()

            if not rows:
                continue

            keys = {r["broker_key"]: dict(r) for r in rows}
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": ",".join(keys)}).get("data", {})

            if not ltp_data:
                continue

            conn = _get_db()
            for item in ltp_data.values():
                ikey = item.get("instrument_token", "")
                ltp = item.get("last_price")
                if not ltp or ikey not in keys:
                    continue
                trade = keys[ikey]
                tid = trade["id"]

                # Update LTP
                conn.execute("UPDATE paper_trades SET ltp = ? WHERE id = ?", (ltp, tid))

                entry = trade["entry_price"]
                qty = trade["qty"]

                # Check SL
                if ltp <= trade["stop_loss"]:
                    _close_paper_trade(conn, tid, trade["stop_loss"], "sl_hit", entry, qty)
                    log.info("SL HIT #%d %s at %.2f", tid, trade["symbol"], trade["stop_loss"])
                    continue

                # Check target
                if trade["target_price"] and ltp >= trade["target_price"]:
                    remaining = trade["targets_remaining"] or ""
                    if remaining:
                        next_tgts = [float(t) for t in remaining.split(",") if t.strip()]
                        new_sl = trade["target_price"]
                        if next_tgts:
                            new_tgt = next_tgts.pop(0)
                            new_remaining = ",".join(str(t) for t in next_tgts) if next_tgts else None
                            conn.execute(
                                "UPDATE paper_trades SET stop_loss=?, target_price=?, targets_remaining=? WHERE id=?",
                                (new_sl, new_tgt, new_remaining, tid))
                            log.info("TGT TRAIL #%d %s: SL->%.0f TGT->%.0f", tid, trade["symbol"], new_sl, new_tgt)
                        else:
                            _close_paper_trade(conn, tid, ltp, "all_tgt_hit", entry, qty)
                            log.info("ALL TGT HIT #%d %s at %.2f", tid, trade["symbol"], ltp)
                    else:
                        _close_paper_trade(conn, tid, ltp, "tgt_hit", entry, qty)

            conn.commit()
            conn.close()

        except Exception as e:
            log.warning("Monitor error: %s", e, exc_info=True)


def _close_paper_trade(conn, tid, exit_price, reason, entry_price, qty):
    gross = (exit_price - entry_price) * qty
    charges = _calc_charges(entry_price, exit_price, qty)
    net = round(gross - charges, 2)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """UPDATE paper_trades SET exit_price=?, status='CLOSED', exit_reason=?,
           pnl=?, charges=?, net_pnl=?, exit_ts=?, ltp=? WHERE id=?""",
        (exit_price, reason, round(gross, 2), charges, net, now_str, exit_price, tid)
    )


# ---------------------------------------------------------------------------
# EOD squareoff
# ---------------------------------------------------------------------------
async def _eod_squareoff():
    while True:
        now = datetime.now(IST)
        # Squareoff at 15:20
        target = now.replace(hour=15, minute=20, second=0, microsecond=0)
        if now >= target:
            target = target.replace(day=now.day + 1)
        wait = (target - now).total_seconds()
        await asyncio.sleep(max(wait, 60))

        now = datetime.now(IST)
        if now.hour == 15 and 20 <= now.minute <= 25:
            conn = _get_db()
            rows = conn.execute(
                "SELECT * FROM paper_trades WHERE status = 'OPEN'"
            ).fetchall()
            for r in rows:
                _close_paper_trade(conn, r["id"], r["ltp"] or r["entry_price"], "eod_squareoff",
                                   r["entry_price"], r["qty"])
                log.info("EOD squareoff #%d %s", r["id"], r["symbol"])
            conn.commit()
            conn.close()


# ---------------------------------------------------------------------------
# Dashboard HTTP server
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Paper Trading Dashboard</title>
<style>
:root { --bg: #0d1117; --fg: #c9d1d9; --card: #161b22; --border: #30363d;
        --green: #3fb950; --red: #f85149; --accent: #58a6ff; --muted: #8b949e; }
* { margin: 0; padding: 0; box-sizing: border-box; }
body { background: var(--bg); color: var(--fg); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; padding: 16px; }
h1 { font-size: 1.4em; margin-bottom: 12px; color: var(--accent); }
h2 { font-size: 1.1em; margin: 16px 0 8px; color: var(--muted); }
.stats { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.stat { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; min-width: 120px; }
.stat .label { font-size: 0.75em; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
.stat .value { font-size: 1.5em; font-weight: 700; margin-top: 4px; }
.profit { color: var(--green); }
.loss { color: var(--red); }
table { width: 100%; border-collapse: collapse; background: var(--card); border-radius: 8px; overflow: hidden; }
th, td { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); font-size: 0.85em; }
th { background: var(--border); color: var(--muted); font-weight: 600; text-transform: uppercase; font-size: 0.7em; letter-spacing: 0.05em; }
tr:last-child td { border-bottom: none; }
.badge { display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 0.75em; font-weight: 600; }
.badge-open { background: rgba(88,166,255,0.15); color: var(--accent); }
.badge-closed { background: rgba(63,185,80,0.15); color: var(--green); }
.badge-sl { background: rgba(248,81,73,0.15); color: var(--red); }
.refresh { color: var(--muted); font-size: 0.8em; margin-top: 12px; }
@media(max-width:600px) { .stats { flex-direction: column; } }
</style>
</head>
<body>
<h1>📊 Paper Trading Dashboard — Free Channel</h1>
<div id="app">Loading...</div>
<script>
async function load() {
    const r = await fetch('/api/trades');
    const d = await r.json();
    const app = document.getElementById('app');

    const today_pnl = d.closed.filter(t => t.ts && t.ts.startsWith(d.today))
        .reduce((s,t) => s + (t.net_pnl||0), 0);
    const open_upnl = d.open.reduce((s,t) => {
        if(t.ltp && t.entry_price) return s + (t.ltp - t.entry_price) * t.qty;
        return s;
    }, 0);
    const total_pnl = d.closed.reduce((s,t) => s + (t.net_pnl||0), 0);
    const wins = d.closed.filter(t => (t.net_pnl||0) > 0).length;
    const losses = d.closed.filter(t => (t.net_pnl||0) <= 0).length;
    const wr = (wins+losses) > 0 ? (wins/(wins+losses)*100).toFixed(0) : '-';

    let html = '<div class="stats">';
    html += stat("Today's P&L", fmt(today_pnl), today_pnl);
    html += stat("Open Unrealised", fmt(open_upnl), open_upnl);
    html += stat("Total P&L", fmt(total_pnl), total_pnl);
    html += stat("Win Rate", wr + '%');
    html += stat("Trades", d.closed.length);
    html += stat("Open", d.open.length);
    html += '</div>';

    if(d.open.length) {
        html += '<h2>Open Positions</h2>';
        html += '<table><tr><th>ID</th><th>Symbol</th><th>Entry</th><th>LTP</th><th>SL</th><th>TGT</th><th>Unrealised</th><th>Time</th></tr>';
        for(const t of d.open) {
            const upnl = t.ltp ? (t.ltp - t.entry_price) * t.qty : 0;
            html += '<tr><td>#'+t.id+'</td><td>'+sym(t)+'</td><td>'+t.entry_price.toFixed(1)+'</td>';
            html += '<td>'+(t.ltp||'-')+'</td><td>'+t.stop_loss+'</td><td>'+(t.target_price||'-')+'</td>';
            html += '<td class="'+(upnl>=0?'profit':'loss')+'">'+fmt(upnl)+'</td>';
            html += '<td>'+time(t.ts)+'</td></tr>';
        }
        html += '</table>';
    }

    html += '<h2>Closed Trades (Recent)</h2>';
    const recent = d.closed.slice(-30).reverse();
    html += '<table><tr><th>ID</th><th>Symbol</th><th>Entry</th><th>Exit</th><th>Reason</th><th>Net P&L</th><th>Time</th></tr>';
    for(const t of recent) {
        const cls = (t.net_pnl||0) >= 0 ? 'profit' : 'loss';
        const reason_cls = t.exit_reason && t.exit_reason.includes('sl') ? 'badge-sl' : 'badge-closed';
        html += '<tr><td>#'+t.id+'</td><td>'+sym(t)+'</td><td>'+t.entry_price.toFixed(1)+'</td>';
        html += '<td>'+(t.exit_price||'-')+'</td>';
        html += '<td><span class="badge '+reason_cls+'">'+(t.exit_reason||'-')+'</span></td>';
        html += '<td class="'+cls+'">'+fmt(t.net_pnl||0)+'</td>';
        html += '<td>'+time(t.ts)+'</td></tr>';
    }
    html += '</table>';

    html += '<h2>Daily Summary</h2>';
    html += '<table><tr><th>Date</th><th>Trades</th><th>Wins</th><th>Losses</th><th>Net P&L</th></tr>';
    for(const ds of d.daily.reverse()) {
        const cls = ds.net >= 0 ? 'profit' : 'loss';
        html += '<tr><td>'+ds.date+'</td><td>'+ds.count+'</td><td>'+ds.wins+'</td><td>'+ds.losses+'</td>';
        html += '<td class="'+cls+'">'+fmt(ds.net)+'</td></tr>';
    }
    html += '</table>';

    html += '<p class="refresh">Auto-refreshes every 5s</p>';
    app.innerHTML = html;
}

function stat(label, value, pnl) {
    let cls = '';
    if(typeof pnl === 'number') cls = pnl >= 0 ? 'profit' : 'loss';
    return '<div class="stat"><div class="label">'+label+'</div><div class="value '+cls+'">'+value+'</div></div>';
}
function fmt(v) { return (v>=0?'+':'')+Math.round(v).toLocaleString('en-IN'); }
function sym(t) { return t.symbol+' '+Math.round(t.strike)+' '+t.option_type; }
function time(ts) { return ts ? ts.substring(11,16) : '-'; }

load();
setInterval(load, 5000);
</script>
</body>
</html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/" or self.path == "/dashboard":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(DASHBOARD_HTML.encode())
        elif self.path == "/api/trades":
            self._api_trades()
        else:
            self.send_error(404)

    def _api_trades(self):
        conn = _get_db()
        today_str = datetime.now(IST).strftime("%Y-%m-%d")

        open_rows = conn.execute(
            "SELECT * FROM paper_trades WHERE status = 'OPEN' ORDER BY id DESC"
        ).fetchall()
        closed_rows = conn.execute(
            "SELECT * FROM paper_trades WHERE status != 'OPEN' ORDER BY id"
        ).fetchall()

        daily = conn.execute("""
            SELECT substr(ts, 1, 10) as dt,
                   COUNT(*) as cnt,
                   SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN net_pnl <= 0 THEN 1 ELSE 0 END) as losses,
                   COALESCE(SUM(net_pnl), 0) as net
            FROM paper_trades WHERE status != 'OPEN'
            GROUP BY substr(ts, 1, 10) ORDER BY dt
        """).fetchall()
        conn.close()

        data = {
            "today": today_str,
            "open": [dict(r) for r in open_rows],
            "closed": [dict(r) for r in closed_rows],
            "daily": [{"date": r["dt"], "count": r["cnt"], "wins": r["wins"],
                       "losses": r["losses"], "net": r["net"]} for r in daily],
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


def _start_dashboard():
    server = HTTPServer(("0.0.0.0", DASHBOARD_PORT), DashboardHandler)
    log.info("Dashboard running on http://0.0.0.0:%d", DASHBOARD_PORT)
    server.serve_forever()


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

        conn = _get_db()
        sig = parse_signal(text)
        conn.execute("INSERT INTO signal_log (ts, text, parsed, signal_data) VALUES (?, ?, ?, ?)",
                     (datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"), text[:500],
                      1 if sig else 0, json.dumps(asdict(sig)) if sig else None))
        conn.commit()
        conn.close()

        if sig:
            sym_display = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"
            log.info("Signal parsed: %s entry=%.0f-%.0f SL=%.0f TGT=%s",
                     sym_display, sig.entry_low, sig.entry_high, sig.stop_loss, sig.targets)
            result = _execute_signal(sig, text[:300])
            log.info("Execution result: %s", result)

    # Polling fallback
    _last_msg_id = 0

    async def _poll():
        nonlocal _last_msg_id
        while True:
            await asyncio.sleep(10)
            try:
                msgs = await client.get_messages(entity, limit=5)
                for m in reversed(msgs):
                    if m.id <= _last_msg_id or not m.text:
                        continue
                    _last_msg_id = m.id
                    # Let the event handler process it
            except Exception:
                pass

    asyncio.create_task(_poll())
    asyncio.create_task(_monitor_positions())
    asyncio.create_task(_eod_squareoff())

    log.info("Paper trader running. Dashboard at http://0.0.0.0:%d", DASHBOARD_PORT)
    await client.run_until_disconnected()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    _get_db()  # ensure tables
    threading.Thread(target=_start_dashboard, daemon=True).start()
    asyncio.run(_telegram_loop())


if __name__ == "__main__":
    main()
