"""SQLite storage layer for Trading Buddy.

Schema (see build spec §7):
  news_items, signals, trades, daily_state, app_log

Use ``init_db()`` once at startup to create tables. All helpers open a
short-lived connection; SQLite handles this fine for our low write volume.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS news_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    source      TEXT,
    headline    TEXT NOT NULL,
    url         TEXT,
    symbol      TEXT,
    sentiment   TEXT,
    confidence  TEXT,
    raw_summary TEXT,
    UNIQUE(headline, url)
);

CREATE TABLE IF NOT EXISTS signals (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    symbol    TEXT NOT NULL,
    direction TEXT NOT NULL,
    entry     REAL,
    stop      REAL,
    target    REAL,
    qty       INTEGER,
    max_risk  REAL,
    rationale TEXT,
    status    TEXT DEFAULT 'new'
);

CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id  INTEGER,
    ts         TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    side       TEXT NOT NULL,
    qty        INTEGER,
    price      REAL,
    order_id   TEXT,
    mode       TEXT,
    status     TEXT,
    exit_price REAL,
    pnl        REAL,
    FOREIGN KEY (signal_id) REFERENCES signals(id)
);

CREATE TABLE IF NOT EXISTS daily_state (
    date                TEXT PRIMARY KEY,
    trades_count        INTEGER DEFAULT 0,
    realised_pnl        REAL DEFAULT 0,
    kill_switch_tripped INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS skipped_signals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    trigger_price REAL,
    stop_loss   REAL,
    targets     TEXT,
    entry_price REAL,
    qty         INTEGER,
    premium_cost REAL,
    available_capital REAL,
    reason      TEXT,
    channel     TEXT
);

CREATE TABLE IF NOT EXISTS app_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    level   TEXT,
    message TEXT
);
"""


def _connect() -> sqlite3.Connection:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    # Multiple paper listeners and the dashboard share this WAL database.
    # Wait briefly for a writer instead of surfacing transient lock errors.
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    # WAL: lets readers (dashboard) and writers (scheduler/news job) work
    # concurrently without "database is locked" errors.
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def get_read_conn() -> Iterator[sqlite3.Connection]:
    """Open a short-lived read-only connection for dashboards and reports.

    Dashboard reads must not wait behind a paper-trader write transaction.  A
    read-only WAL connection sees the latest committed snapshot without
    changing journal state, and fails quickly if the database is unavailable.
    Writers continue to use :func:`get_conn` with its longer retry window.
    """
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(
        f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=0.5
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 500;")
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """Context-managed connection that commits on success, rolls back on error."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create all tables if they do not already exist, and run light migrations."""
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        # Migration: option-premium stop/target + broker instrument key on the row.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(trades)")}
        for col in ("stop_price", "target_price"):
            if col not in cols:
                conn.execute(f"ALTER TABLE trades ADD COLUMN {col} REAL")
        if "broker_key" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN broker_key TEXT")
        # Chandelier trailing stop: highest option premium seen since entry.
        if "peak_price" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN peak_price REAL")
        # Hedge-recovery flow: marks counter-trades so they are never re-hedged.
        if "is_hedge" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN is_hedge INTEGER DEFAULT 0")
        # Positional options: contract expiry (ISO date) so positions can be held
        # overnight but are squared off on their own expiry day.
        if "expiry" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN expiry TEXT")
        # Index (spot) level at entry — shown in reports as the trade's entry point.
        if "index_entry" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN index_entry REAL")
        if "charges" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN charges REAL")
        if "channel" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN channel TEXT DEFAULT 'ch1'")
        if "filter_score" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN filter_score INTEGER")
        if "targets_remaining" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN targets_remaining TEXT")
        if "exit_reason" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN exit_reason TEXT")
        if "gtt_order_id" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN gtt_order_id TEXT")
        # Trade-journal context (JSON) on the signal: the conditions at decision time.
        sig_cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
        if "context" not in sig_cols:
            conn.execute("ALTER TABLE signals ADD COLUMN context TEXT")


def table_names() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;"
        ).fetchall()
    return [r["name"] for r in rows]


# --- Lightweight insert helpers (extended in later phases) -----------------

def insert_app_log(ts: str, level: str, message: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_log (ts, level, message) VALUES (?, ?, ?)",
            (ts, level, message),
        )


def news_exists(headline: str, url: str | None) -> bool:
    """True if a news item with this (headline, url) is already stored."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM news_items WHERE headline = ? AND IFNULL(url,'') = IFNULL(?,'') LIMIT 1",
            (headline, url),
        ).fetchone() is not None


def insert_news_item(item: dict[str, Any]) -> int | None:
    """Insert a news item; returns row id, or None if a duplicate."""
    with get_conn() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO news_items
                   (ts, source, headline, url, symbol, sentiment, confidence, raw_summary)
                   VALUES (:ts, :source, :headline, :url, :symbol, :sentiment,
                           :confidence, :raw_summary)""",
                {k: item.get(k) for k in
                 ("ts", "source", "headline", "url", "symbol",
                  "sentiment", "confidence", "raw_summary")},
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # duplicate headline/url


def insert_signal(signal: dict[str, Any]) -> int:
    """Insert a signal row; returns its id."""
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO signals
               (ts, symbol, direction, entry, stop, target, qty, max_risk, rationale,
                status, context)
               VALUES (:ts, :symbol, :direction, :entry, :stop, :target,
                       :qty, :max_risk, :rationale, :status, :context)""",
            {**{k: signal.get(k) for k in
                ("ts", "symbol", "direction", "entry", "stop", "target",
                 "qty", "max_risk", "rationale", "status")},
             "context": signal.get("context")},
        )
        return cur.lastrowid


def closed_trades_with_context(limit: int = 200) -> list[sqlite3.Row]:
    """Closed trades joined with the signal context (the trade journal)."""
    with get_conn() as conn:
        return conn.execute(
            """SELECT t.ts, t.symbol, t.qty, t.price AS entry_premium,
                      t.exit_price, t.pnl, t.status,
                      s.direction, s.entry, s.stop, s.target, s.context
               FROM trades t LEFT JOIN signals s ON t.signal_id = s.id
               WHERE t.status LIKE 'CLOSED%' AND t.pnl IS NOT NULL
               ORDER BY t.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()


def recent_news_for_keyword(keyword: str, since_iso: str) -> list[sqlite3.Row]:
    """News items whose symbol matches ``keyword`` (or 'macro') since ``since_iso``."""
    like = f"%{keyword}%"
    with get_conn() as conn:
        return conn.execute(
            """SELECT * FROM news_items
               WHERE ts >= ? AND (symbol LIKE ? OR symbol = 'macro')
               ORDER BY ts DESC""",
            (since_iso, like),
        ).fetchall()


def insert_trade(trade: dict[str, Any]) -> int:
    """Insert a trade row (entry or stop leg); returns its id."""
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO trades
               (signal_id, ts, symbol, side, qty, price, order_id, mode, status,
                exit_price, pnl, stop_price, target_price, broker_key, is_hedge,
                expiry, index_entry, channel, filter_score, targets_remaining)
               VALUES (:signal_id, :ts, :symbol, :side, :qty, :price, :order_id,
                       :mode, :status, :exit_price, :pnl, :stop_price, :target_price,
                       :broker_key, :is_hedge, :expiry, :index_entry, :channel,
                       :filter_score, :targets_remaining)""",
            {**{k: trade.get(k) for k in
                ("signal_id", "ts", "symbol", "side", "qty", "price", "order_id",
                 "mode", "status", "exit_price", "pnl", "stop_price", "target_price",
                 "broker_key")},
             "is_hedge": trade.get("is_hedge", 0),
             "expiry": trade.get("expiry"),
             "index_entry": trade.get("index_entry"),
             "channel": trade.get("channel", "ch1"),
             "filter_score": trade.get("filter_score"),
             "targets_remaining": trade.get("targets_remaining")},
        )
        return cur.lastrowid


def get_open_positions(mode: str = "PAPER") -> list[sqlite3.Row]:
    """Open long-option positions for a mode (entry BUY rows with a stop set)."""
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM trades WHERE mode=? AND side='BUY' "
            "AND status='OPEN' AND stop_price IS NOT NULL ORDER BY id",
            (mode,),
        ).fetchall()


def get_open_paper_positions() -> list[sqlite3.Row]:
    """Open PAPER long-option positions (entry BUY rows with a stop set)."""
    return get_open_positions("PAPER")


def close_position(trade_id: int, exit_price: float, pnl: float, status: str) -> None:
    """Close a position row: record exit price, P&L, and final status."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE trades SET exit_price=?, pnl=?, status=? WHERE id=?",
            (exit_price, pnl, status, trade_id),
        )
        # Mark any sibling protective-stop legs for the same signal as cancelled.
        row = conn.execute("SELECT signal_id FROM trades WHERE id=?", (trade_id,)).fetchone()
        if row and row["signal_id"] is not None:
            conn.execute(
                "UPDATE trades SET status='CANCELLED' WHERE signal_id=? AND side='SELL' "
                "AND status='TRIGGER_PENDING'", (row["signal_id"],))


def update_peak_price(trade_id: int, peak: float) -> None:
    """Record the highest option premium seen since entry (for the trailing stop)."""
    with get_conn() as conn:
        conn.execute("UPDATE trades SET peak_price=? WHERE id=?", (peak, trade_id))


def has_open_position_for(index_symbol: str) -> bool:
    """True if any OPEN option position exists for this underlying index.

    The trade row stores the OPTION tradingsymbol (e.g. NIFTY2670723900PE); match
    on the F&O underlying name (NIFTY/SENSEX/BANKNIFTY) from OPTION_SPECS.
    """
    name = (config.OPTION_SPECS.get(index_symbol, {}) or {}).get("name", "")
    if not name:
        name = index_symbol.split(":")[-1].replace(" ", "")
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM trades WHERE side='BUY' AND status='OPEN' "
            "AND symbol LIKE ? LIMIT 1", (f"{name}%",),
        ).fetchone() is not None


def symbol_trades_today(index_symbol: str, date_iso: str) -> int:
    """Count today's entry trades for this underlying (for the per-symbol cap)."""
    name = (config.OPTION_SPECS.get(index_symbol, {}) or {}).get("name", "")
    if not name:
        name = index_symbol.split(":")[-1].replace(" ", "")
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM trades WHERE side='BUY' AND symbol LIKE ? "
            "AND ts LIKE ?", (f"{name}%", f"{date_iso}%"),
        ).fetchone()[0]


def bump_trades_count(date_iso: str, by: int = 1) -> None:
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO daily_state (date) VALUES (?)", (date_iso,))
        conn.execute(
            "UPDATE daily_state SET trades_count = trades_count + ? WHERE date = ?",
            (by, date_iso),
        )


def add_realised_pnl(date_iso: str, amount: float) -> None:
    with get_conn() as conn:
        conn.execute("INSERT OR IGNORE INTO daily_state (date) VALUES (?)", (date_iso,))
        conn.execute(
            "UPDATE daily_state SET realised_pnl = realised_pnl + ? WHERE date = ?",
            (amount, date_iso),
        )


def get_or_create_daily_state(date_iso: str) -> sqlite3.Row:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO daily_state (date) VALUES (?)", (date_iso,)
        )
        return conn.execute(
            "SELECT * FROM daily_state WHERE date = ?", (date_iso,)
        ).fetchone()
