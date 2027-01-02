"""Telegram channel signal listener — auto-executes option trades from signals.

Listens to a private Telegram channel using Telethon (user account API).
Flow:
  1. BUY signal posted → execute immediately (trigger price in SL order)
  2. "BOOK / TRAIL / CLOSE NEAR COST" → closes the most recent open trade
  3. "SL" (alone) → marks most recent trade as stopped out
  4. Other messages (WAIT, greetings, etc.) → ignored

Run:  python -m src.notify.channel_listener
Env:  TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL_ID
"""
from __future__ import annotations

import asyncio
import os
import re
import time as _time
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv

load_dotenv()

import config
from src.utils import market_calendar as mc
from src.utils.logging import get_logger

log = get_logger("channel_listener")


# ---------------------------------------------------------------------------
# Brokerage & charges calculator (Upstox options, per round-trip)
# ---------------------------------------------------------------------------
def calc_charges(entry_price: float, exit_price: float, qty: int) -> dict[str, float]:
    """Calculate all trading charges for an options round-trip on Upstox.

    Returns a dict with individual components and the total.
    Rates as of 2025 for equity F&O options.
    """
    buy_turnover = entry_price * qty
    sell_turnover = exit_price * qty
    total_turnover = buy_turnover + sell_turnover

    brokerage_per_leg = 20.0
    brokerage = brokerage_per_leg * 2  # buy + sell

    stt = sell_turnover * 0.001  # 0.1% on sell side (options)
    exchange_txn = total_turnover * 0.000495  # NSE ~0.0495%
    sebi = total_turnover * 0.000001  # ₹10 per crore
    stamp_duty = buy_turnover * 0.00003  # 0.003% on buy side

    gst = (brokerage + exchange_txn) * 0.18  # 18% GST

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

@dataclass
class ParsedSignal:
    action: str          # BUY / SELL
    symbol: str          # e.g. "JSW ENERGY"
    strike: float        # e.g. 550
    option_type: str     # CE / PE
    trigger_price: float # premium must cross this to enter
    stop_loss: float
    targets: list[float]


# ---------------------------------------------------------------------------
# Config: profit target per trade
# ---------------------------------------------------------------------------
PROFIT_TARGET = 1500  # ₹1,500 net profit per trade → auto-close
MAX_LOSS_PER_TRADE = 8000  # ₹8,000 hard cap — no trade can lose more than this
LIVE_CHANNELS: set[str] = {"ch3"}  # channels that place real orders even when UPSTOX_SIMULATE_ORDERS=True
_CH3_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "data", ".ch3_enabled")

def _ch3_is_enabled() -> bool:
    try:
        return open(_CH3_FLAG_FILE).read().strip() != "0"
    except FileNotFoundError:
        return True

def _ch3_set_enabled(val: bool):
    os.makedirs(os.path.dirname(_CH3_FLAG_FILE), exist_ok=True)
    with open(_CH3_FLAG_FILE, "w") as f:
        f.write("1" if val else "0")

CH3_ENABLED: bool = _ch3_is_enabled()
CH2_MAX_LOSS = 1500  # ₹1,500 hard cap for CH2 trades
CH2_FLOOR_LEVELS = [1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000]
CH1_FLOOR_LEVELS = [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000]
MAX_DAILY_LOSS = 25000  # ₹25,000 global daily loss limit (for ch1/ch2 only)
MAX_DAILY_LOSS_PER_STRATEGY = {
    "nifty035": 25000,
    "nifty_all": 25000,
    "nifty_floor_1k": 25000,
    "nifty_floor_2k": 25000,
    "nifty_floor_2k_sl85": 25000,
    "nifty_floor_4k_8lot": 25000,
    "cepe": 25000,
    "ch1": 25000,
    "ch1b": 25000,
    "ch2": 25000,
    "oeh": 25000,
    "oel": 25000,
    "orb": 25000,
    "orb_ce": 25000,
    "orb_pe": 25000,
    "ch3": 25000,
    "bsq": 20000,
    "bsq_ce": 10000,
    "bsq_pe": 10000,
    "pdhl": 25000,
    "orf": 25000,
    "aft": 25000,
    "idx": 25000,
    "ch6": 4000,
}
CH2_INDEX_ONLY = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}

# CH2F (filtered) — optimized params from backtest
CH2F_ENABLED = False
CH2F_MAX_LOSS = 6000   # ₹6,000 SL cap (wider than ch2's ₹4K)
CH2F_PROFIT_FLOOR = 2000  # ₹2,000 floor (higher than ch2's ₹1.5K)
CH2F_PE_ONLY = False    # replaced by regime-based filter (FLAT allows both)
CH2F_SKIP_HOURS = {12, 13}  # skip 12:xx and 13:xx signals

# ---------------------------------------------------------------------------
# Scanner (ch5) — auto-execute config
# ---------------------------------------------------------------------------
SCANNER_ENABLED = False
SCANNER_RUN_TIME = "09:24"       # IST — staggered from OEH/PDHL to avoid API rate limit
SCANNER_MIN_CONFIDENCE = 65      # only execute signals scoring >= this
SCANNER_MAX_TRADES = 3           # max trades per scanner run
SCANNER_SL_PCT = 0.30            # 30% of premium as stop-loss
SCANNER_TARGET_MULT = 2.0        # target = 2x entry premium

# ---------------------------------------------------------------------------
# Realistic paper trading — slippage + liquidity filter
# ---------------------------------------------------------------------------
SLIPPAGE_PCT = 0.005             # 0.5% — entry bumped up, exit bumped down
MIN_OPTION_PREMIUM = 2.0         # skip options below ₹2 (illiquid, wide spreads)

# ---------------------------------------------------------------------------
# OEH Scanner (Open=High) — auto-execute config
# ---------------------------------------------------------------------------
OEH_ENABLED = True
OEH_RUN_TIME = "09:16"          # IST — scan on first 1-min candle close
OEH_LIST_TIME = "09:16"         # IST — early list using 1-min candle
OEH_CAPITAL = 300000            # ₹3 lakh capital pool — no trade limit, capital-gated
OEH_SL_PCT = 0.30               # 30% of premium as stop-loss
OEH_MAX_SL = 5000               # cap max SL at ₹5000
OEH_FLOOR_STEP = 1500           # legacy — used as fallback; live uses OEH_FLOOR_LEVELS
OEH_FLOOR_LEVELS = [2000, 3500, 5000, 6500, 8000, 9500, 11000, 12500]  # ₹2000 start, ₹1500 step — let winners run
OEH_TOLERANCE = 0.05            # ₹0.05 tolerance for high <= open check
OEH_MIN_DROP_PCT = 1.0          # skip candidates with <1% drop (weak signal)
OEH_BLOCKLIST = {"GODREJCP", "GRASIM"}  # repeat losers — skip these
OEH_LOSS_CAP = 999999
OEH_PROFIT_CAP = 999999
OEH_MAX_ENTRIES_PER_SYM = 3     # guardrail: max entries per stock per day
OEH_TIME_CUTOFF = "13:00"       # guardrail: no new entries after this time
OEH_SL_COOLDOWN = True          # guardrail: block stock for rest of day after SL hit

# ---------------------------------------------------------------------------
# OEL Scanner (Open=Low) — bullish counterpart to OEH
# ---------------------------------------------------------------------------
OEL_ENABLED = False
OEL_RUN_TIME = "09:17"          # IST — 1 min after OEH
OEL_LIST_TIME = "09:16"         # IST — early list using 1-min candle
OEL_CAPITAL = 300000            # ₹3 lakh capital pool — no trade limit, capital-gated
OEL_SL_PCT = 0.30               # 30% of premium as stop-loss
OEL_MAX_SL = 5000               # cap max SL at ₹5000
OEL_FLOOR_STEP = 1500           # legacy — used as fallback; live uses OEL_FLOOR_LEVELS
OEL_FLOOR_LEVELS = [2000, 3500, 5000, 6500, 8000, 9500, 11000, 12500]  # ₹2000 start, ₹1500 step — let winners run
OEL_TOLERANCE = 0.05            # ₹0.05 tolerance for low >= open check
OEL_MIN_RISE_PCT = 0.3          # skip candidates with <0.3% rise (weak signal)
OEL_BLOCKLIST = {"GODREJCP", "GRASIM"}  # same as OEH
OEL_LOSS_CAP = 999999
OEL_PROFIT_CAP = 999999
OEL_MAX_ENTRIES_PER_SYM = 1     # guardrail: no re-entries for OEL (they hurt)
OEL_TIME_CUTOFF = "14:00"       # guardrail: no new entries after this time
OEL_SL_COOLDOWN = True          # guardrail: block stock for rest of day after SL hit

# ---------------------------------------------------------------------------
# ORB (Opening Range Breakout) scanner
# ---------------------------------------------------------------------------
ORB_ENABLED = True
ORB_RUN_TIME = "09:25"          # IST — 5 min after first candle closes (9:20)
ORB_CAPITAL = 300000             # ₹3 lakh capital pool — no trade limit, capital-gated
ORB_SL_PCT = 0.15
ORB_MAX_SL_RS = 2500
ORB_FLOOR_LEVELS = [2000, 3500, 5000, 6500, 8000, 9500, 11000, 12500]
ORB_MIN_RANGE_PCT = 0.3         # opening range must be >= 0.3% of open
ORB_MAX_RANGE_PCT = 3.0         # skip if range is too wide
ORB_BLOCKLIST = {"GODREJCP", "GRASIM"}
ORB_LOSS_CAP = 20000
ORB_PROFIT_CAP = 25000
ORB_MAX_ENTRIES_PER_SYM = 3     # guardrail: max entries per stock per day
ORB_TIME_CUTOFF = "13:00"       # guardrail: no new entries after this time
ORB_SL_COOLDOWN = True          # guardrail: block stock for rest of day after SL hit
ORB_MAX_HOLD_MINS = 30          # exit if no floor hit within 30 minutes
ORB_MAX_TRADES_PER_DAY = 15     # cap total ORB trades per day
ORB_SKIP_FIRST_SCAN = True      # skip 09:25 scan, start from rescan (09:45)


# ---------------------------------------------------------------------------
# BSQ (Bollinger Squeeze Breakout) scanner
# ---------------------------------------------------------------------------
BSQ_ENABLED = True
BSQ_RUN_TIME = "09:45"          # IST — need 20+ 5-min candles for BB(20)
BSQ_CAPITAL = 300000            # ₹3 lakh capital pool
BSQ_SL_PCT = 0.30               # 30% of premium as stop-loss
BSQ_MAX_SL = 5000               # cap max SL at ₹5000
BSQ_FLOOR_LEVELS = [2000, 3500, 5000, 6500, 8000, 9500, 11000, 12500]
BSQ_BB_PERIOD = 14              # Bollinger Band SMA period (was 20 — fires earlier intraday)
BSQ_BB_STD = 2.0                # Bollinger Band std deviation multiplier
BSQ_SQUEEZE_PCTILE = 35         # bandwidth percentile threshold for squeeze (was 20 — less strict)
BSQ_BLOCKLIST = {"GODREJCP", "GRASIM"}
BSQ_LOSS_CAP = 20000
BSQ_PROFIT_CAP = 30000
BSQ_MAX_ENTRIES_PER_SYM = 2
BSQ_TIME_CUTOFF = "13:00"
BSQ_SL_COOLDOWN = True
BSQ_RESCAN_INTERVAL = 300       # rescan every 5 min
BSQ_MAX_TRADES_PER_DAY = 30

# PDH/PDL Breakout config
PDHL_ENABLED = False
PDHL_RUN_TIME = "09:22"          # IST — staggered from OEH (09:20) to avoid API rate limit
PDHL_CAPITAL = 150000
PDHL_SL_PCT = 0.30
PDHL_MAX_SL_RS = 5000
PDHL_FLOOR_LEVELS = [500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000]
PDHL_BLOCKLIST = {"GODREJCP", "GRASIM"}
PDHL_LOSS_CAP = 10000
PDHL_PROFIT_CAP = 25000

# ---------------------------------------------------------------------------
# ORF (Opening Range Fade) — failed ORB breakouts that snap back
# ---------------------------------------------------------------------------
ORF_ENABLED = False
ORF_RUN_TIME = "09:30"           # IST — needs 10+ candles post-open
ORF_CAPITAL = 150000
ORF_SL_PCT = 0.30
ORF_MAX_SL_RS = 5000
ORF_FLOOR_LEVELS = [500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000]
ORF_MIN_RANGE_PCT = 0.3
ORF_MAX_RANGE_PCT = 3.0
ORF_BREAKOUT_MIN_PCT = 0.3       # minimum breakout beyond range to qualify
ORF_FADE_WINDOW = 10             # 1-min candles to detect failed breakout
ORF_TIME_EXIT = "11:30"          # hard exit time
ORF_LOSS_CAP = 10000
ORF_PROFIT_CAP = 25000
ORF_BLOCKLIST = {"GODREJCP", "GRASIM"}

# ---------------------------------------------------------------------------
# AFT (Afternoon Momentum) — lunchtime range breakout with volume
# ---------------------------------------------------------------------------
AFT_ENABLED = False
AFT_RUN_TIME = "13:35"           # IST — just after lunch range ends
AFT_CAPITAL = 150000
AFT_SL_PCT = 0.30
AFT_MAX_SL_RS = 5000
AFT_FLOOR_LEVELS = [500, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000, 5500, 6000]
AFT_RANGE_START = "11:30"
AFT_RANGE_END = "13:30"
AFT_VOL_MULT = 2.0
AFT_HARD_EXIT = "15:10"
AFT_MIN_RANGE_PCT = 0.3
AFT_LOSS_CAP = 10000
AFT_PROFIT_CAP = 25000
AFT_BLOCKLIST = {"GODREJCP", "GRASIM"}

_peak_net: dict[int, float] = {}

# ---------------------------------------------------------------------------
# NIFTY Regime Detection — bearish/bullish based on first 15-min candle
# ---------------------------------------------------------------------------
_nifty_regime: str = ""          # "BEARISH" / "BULLISH" / "FLAT" / "" (unknown)
_nifty_regime_date: str = ""     # date string for cache

REGIME_THRESHOLD_PCT = 0.3  # require 0.3%+ move to call directional regime

async def _detect_nifty_regime() -> str:
    """Check NIFTY first 15-min candle to determine today's regime.
    Returns 'BEARISH', 'BULLISH', 'FLAT', or '' if unknown.
    FLAT = move < REGIME_THRESHOLD_PCT — both CE and PE allowed.
    Caches result per day — only fetches once."""
    global _nifty_regime, _nifty_regime_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    IST = ZoneInfo(config.TIMEZONE)
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if _nifty_regime_date == today and _nifty_regime:
        return _nifty_regime

    from src.broker.upstox_data import UpstoxData, load_cached_token
    token = load_cached_token()
    if not token:
        return ""
    ud = UpstoxData(access_token=token)
    nifty_key = config.UPSTOX_INDEX_KEYS.get("NSE:NIFTY 50")
    if not nifty_key:
        return ""

    try:
        today_dt = datetime.now(IST).date()
        from_dt = datetime.combine(today_dt, datetime.min.time()).replace(hour=9, minute=15)
        to_dt = datetime.combine(today_dt, datetime.min.time()).replace(hour=9, minute=31)
        candles = ud.historical_data(nifty_key, from_dt, to_dt, "1minute")
        if candles and len(candles) >= 3:
            nifty_open = candles[0]["open"]
            nifty_close = candles[-1]["close"]
            move_pct = (nifty_close - nifty_open) / nifty_open * 100
            if move_pct >= REGIME_THRESHOLD_PCT:
                _nifty_regime = "BULLISH"
            elif move_pct <= -REGIME_THRESHOLD_PCT:
                _nifty_regime = "BEARISH"
            else:
                _nifty_regime = "FLAT"
            _nifty_regime_date = today
            log.info("[REGIME] NIFTY first 15-min: open=%.1f close=%.1f move=%+.2f%% → %s",
                     nifty_open, nifty_close, move_pct, _nifty_regime)
            _notify(f"*[REGIME] NIFTY {_nifty_regime}* "
                    f"(open={nifty_open:.1f} → close={nifty_close:.1f}, {move_pct:+.2f}%)")
            return _nifty_regime
    except Exception as exc:
        log.warning("[REGIME] Could not fetch NIFTY data: %s", exc)
    return ""


# OEH capital tracking — in-memory, resets on restart
_oeh_capital_avail: float = OEH_CAPITAL
_oeh_capital_locked: dict[int, float] = {}

def _oeh_init_capital():
    global _oeh_capital_avail
    _oeh_capital_avail = OEH_CAPITAL
    _oeh_capital_locked.clear()

def _oeh_allocate(trade_id: int, amount: float) -> bool:
    global _oeh_capital_avail
    if amount > _oeh_capital_avail:
        return False
    _oeh_capital_avail -= amount
    _oeh_capital_locked[trade_id] = amount
    return True

def _oeh_free(trade_id: int, pnl: float):
    global _oeh_capital_avail
    locked = _oeh_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _oeh_capital_avail += locked + pnl
        log.info("[OEH-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _oeh_capital_avail, len(_oeh_capital_locked))

_oeh_daily_pnl: float = 0.0
_oeh_daily_date: str = ""
_oeh_sym_entry_count: dict[str, int] = {}   # guardrail: per-stock entry count
_oeh_sl_blocked: set[str] = set()            # guardrail: SL cooldown

def _oeh_record_pnl(pnl: float):
    global _oeh_daily_pnl, _oeh_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _oeh_daily_date != today:
        _oeh_daily_pnl = 0.0
        _oeh_daily_date = today
    _oeh_daily_pnl += pnl

def _oeh_daily_cap_hit() -> bool:
    global _oeh_daily_pnl, _oeh_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _oeh_daily_date != today:
        _oeh_daily_pnl = 0.0
        _oeh_daily_date = today
        return False
    if _oeh_daily_pnl >= OEH_PROFIT_CAP:
        return True
    if _oeh_daily_pnl <= -OEH_LOSS_CAP:
        return True
    return False

# OEL capital tracking — in-memory, resets on restart (mirrors OEH)
_oel_capital_avail: float = OEL_CAPITAL
_oel_capital_locked: dict[int, float] = {}

def _oel_init_capital():
    global _oel_capital_avail
    _oel_capital_avail = OEL_CAPITAL
    _oel_capital_locked.clear()

def _oel_allocate(trade_id: int, amount: float) -> bool:
    global _oel_capital_avail
    if amount > _oel_capital_avail:
        return False
    _oel_capital_avail -= amount
    _oel_capital_locked[trade_id] = amount
    return True

def _oel_free(trade_id: int, pnl: float):
    global _oel_capital_avail
    locked = _oel_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _oel_capital_avail += locked + pnl
        log.info("[OEL-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _oel_capital_avail, len(_oel_capital_locked))

_oel_daily_pnl: float = 0.0
_oel_daily_date: str = ""
_oel_sym_entry_count: dict[str, int] = {}
_oel_sl_blocked: set[str] = set()

def _oel_record_pnl(pnl: float):
    global _oel_daily_pnl, _oel_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _oel_daily_date != today:
        _oel_daily_pnl = 0.0
        _oel_daily_date = today
    _oel_daily_pnl += pnl

def _oel_daily_cap_hit() -> bool:
    global _oel_daily_pnl, _oel_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _oel_daily_date != today:
        _oel_daily_pnl = 0.0
        _oel_daily_date = today
        return False
    if _oel_daily_pnl >= OEL_PROFIT_CAP:
        return True
    if _oel_daily_pnl <= -OEL_LOSS_CAP:
        return True
    return False

# ORB capital tracking — in-memory, resets on restart
_orb_capital_avail: float = ORB_CAPITAL
_orb_capital_locked: dict[int, float] = {}

def _orb_init_capital():
    global _orb_capital_avail
    _orb_capital_avail = ORB_CAPITAL
    _orb_capital_locked.clear()

def _orb_allocate(trade_id: int, amount: float) -> bool:
    global _orb_capital_avail
    if amount > _orb_capital_avail:
        return False
    _orb_capital_avail -= amount
    _orb_capital_locked[trade_id] = amount
    return True

def _orb_free(trade_id: int, pnl: float):
    global _orb_capital_avail
    locked = _orb_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _orb_capital_avail += locked + pnl
        log.info("[ORB-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _orb_capital_avail, len(_orb_capital_locked))

_orb_daily_pnl: float = 0.0
_orb_daily_date: str = ""
_orb_sym_entry_count: dict[str, int] = {}
_orb_daily_trade_count: int = 0
_orb_sl_blocked: set[str] = set()

def _orb_record_pnl(pnl: float):
    global _orb_daily_pnl, _orb_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _orb_daily_date != today:
        _orb_daily_pnl = 0.0
        _orb_daily_date = today
    _orb_daily_pnl += pnl

def _orb_daily_cap_hit() -> bool:
    global _orb_daily_pnl, _orb_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _orb_daily_date != today:
        _orb_daily_pnl = 0.0
        _orb_daily_date = today
        global _orb_daily_trade_count
        _orb_daily_trade_count = 0
        _orb_sym_entry_count.clear()
        _orb_sl_blocked.clear()
        return False
    if _orb_daily_pnl >= ORB_PROFIT_CAP:
        return True
    if _orb_daily_pnl <= -ORB_LOSS_CAP:
        return True
    return False


# BSQ capital tracking — in-memory, resets on restart
_bsq_capital_avail: float = BSQ_CAPITAL
_bsq_capital_locked: dict[int, float] = {}

def _bsq_init_capital():
    global _bsq_capital_avail
    _bsq_capital_avail = BSQ_CAPITAL
    _bsq_capital_locked.clear()

def _bsq_allocate(trade_id: int, amount: float) -> bool:
    global _bsq_capital_avail
    if amount > _bsq_capital_avail:
        return False
    _bsq_capital_avail -= amount
    _bsq_capital_locked[trade_id] = amount
    return True

def _bsq_free(trade_id: int, pnl: float):
    global _bsq_capital_avail
    locked = _bsq_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _bsq_capital_avail += locked + pnl
        log.info("[BSQ-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _bsq_capital_avail, len(_bsq_capital_locked))

_bsq_daily_pnl: float = 0.0
_bsq_daily_date: str = ""
_bsq_daily_trade_count: int = 0
_bsq_sym_entry_count: dict[str, int] = {}
_bsq_sl_blocked: set[str] = set()
_bsq_processed_candles: set[str] = set()

def _bsq_record_pnl(pnl: float):
    global _bsq_daily_pnl, _bsq_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _bsq_daily_date != today:
        _bsq_daily_pnl = 0.0
        _bsq_daily_date = today
    _bsq_daily_pnl += pnl

def _bsq_daily_cap_hit() -> bool:
    global _bsq_daily_pnl, _bsq_daily_date, _bsq_daily_trade_count
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _bsq_daily_date != today:
        _bsq_daily_pnl = 0.0
        _bsq_daily_trade_count = 0
        _bsq_daily_date = today
        _bsq_sym_entry_count.clear()
        _bsq_sl_blocked.clear()
        _bsq_processed_candles.clear()
        return False
    if _bsq_daily_pnl >= BSQ_PROFIT_CAP:
        return True
    if _bsq_daily_pnl <= -BSQ_LOSS_CAP:
        return True
    if _bsq_daily_trade_count >= BSQ_MAX_TRADES_PER_DAY:
        return True
    return False

# PDHL capital tracking — in-memory, resets on restart
_pdhl_capital_avail: float = 0.0
_pdhl_capital_locked: dict[int, float] = {}

def _pdhl_init_capital():
    global _pdhl_capital_avail
    _pdhl_capital_avail = PDHL_CAPITAL
    _pdhl_capital_locked.clear()

def _pdhl_allocate(trade_id: int, amount: float) -> bool:
    global _pdhl_capital_avail
    if amount > _pdhl_capital_avail:
        return False
    _pdhl_capital_avail -= amount
    _pdhl_capital_locked[trade_id] = amount
    return True

def _pdhl_free(trade_id: int, pnl: float):
    global _pdhl_capital_avail
    locked = _pdhl_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _pdhl_capital_avail += locked + pnl
        log.info("[PDHL-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _pdhl_capital_avail, len(_pdhl_capital_locked))

_pdhl_daily_pnl: float = 0.0
_pdhl_daily_date: str = ""

def _pdhl_record_pnl(pnl: float):
    global _pdhl_daily_pnl, _pdhl_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _pdhl_daily_date != today:
        _pdhl_daily_pnl = 0.0
        _pdhl_daily_date = today
    _pdhl_daily_pnl += pnl

def _pdhl_daily_cap_hit() -> bool:
    global _pdhl_daily_pnl, _pdhl_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _pdhl_daily_date != today:
        _pdhl_daily_pnl = 0.0
        _pdhl_daily_date = today
        return False
    if _pdhl_daily_pnl >= PDHL_PROFIT_CAP:
        return True
    if _pdhl_daily_pnl <= -PDHL_LOSS_CAP:
        return True
    return False

# ORF capital tracking
_orf_capital_avail: float = 0.0
_orf_capital_locked: dict[int, float] = {}

def _orf_init_capital():
    global _orf_capital_avail
    _orf_capital_avail = ORF_CAPITAL
    _orf_capital_locked.clear()

def _orf_allocate(trade_id: int, amount: float) -> bool:
    global _orf_capital_avail
    if amount > _orf_capital_avail:
        return False
    _orf_capital_avail -= amount
    _orf_capital_locked[trade_id] = amount
    return True

def _orf_free(trade_id: int, pnl: float):
    global _orf_capital_avail
    locked = _orf_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _orf_capital_avail += locked + pnl
        log.info("[ORF-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _orf_capital_avail, len(_orf_capital_locked))

_orf_daily_pnl: float = 0.0
_orf_daily_date: str = ""

def _orf_record_pnl(pnl: float):
    global _orf_daily_pnl, _orf_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _orf_daily_date != today:
        _orf_daily_pnl = 0.0
        _orf_daily_date = today
    _orf_daily_pnl += pnl

def _orf_daily_cap_hit() -> bool:
    global _orf_daily_pnl, _orf_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _orf_daily_date != today:
        _orf_daily_pnl = 0.0
        _orf_daily_date = today
        return False
    if _orf_daily_pnl >= ORF_PROFIT_CAP:
        return True
    if _orf_daily_pnl <= -ORF_LOSS_CAP:
        return True
    return False

# AFT capital tracking
_aft_capital_avail: float = 0.0
_aft_capital_locked: dict[int, float] = {}

def _aft_init_capital():
    global _aft_capital_avail
    _aft_capital_avail = AFT_CAPITAL
    _aft_capital_locked.clear()

def _aft_allocate(trade_id: int, amount: float) -> bool:
    global _aft_capital_avail
    if amount > _aft_capital_avail:
        return False
    _aft_capital_avail -= amount
    _aft_capital_locked[trade_id] = amount
    return True

def _aft_free(trade_id: int, pnl: float):
    global _aft_capital_avail
    locked = _aft_capital_locked.pop(trade_id, 0)
    if locked > 0:
        _aft_capital_avail += locked + pnl
        log.info("[AFT-CAP] Freed ₹%.0f + PnL ₹%.0f = avail ₹%.0f (locked: %d)",
                 locked, pnl, _aft_capital_avail, len(_aft_capital_locked))

_aft_daily_pnl: float = 0.0
_aft_daily_date: str = ""

def _aft_record_pnl(pnl: float):
    global _aft_daily_pnl, _aft_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _aft_daily_date != today:
        _aft_daily_pnl = 0.0
        _aft_daily_date = today
    _aft_daily_pnl += pnl

def _aft_daily_cap_hit() -> bool:
    global _aft_daily_pnl, _aft_daily_date
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d")
    if _aft_daily_date != today:
        _aft_daily_pnl = 0.0
        _aft_daily_date = today
        return False
    if _aft_daily_pnl >= AFT_PROFIT_CAP:
        return True
    if _aft_daily_pnl <= -AFT_LOSS_CAP:
        return True
    return False


def _recover_capital_from_db():
    """On startup, read OPEN trades from DB and pre-lock capital so restarts don't double-allocate."""
    global _oeh_capital_avail, _oel_capital_avail, _orb_capital_avail, _bsq_capital_avail
    from src.storage.db import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, channel, price, qty FROM trades WHERE status='OPEN'"
        ).fetchall()
    if not rows:
        log.info("[CAPITAL] No open trades in DB — full capital available")
        return
    for r in rows:
        tid, ch, price, qty = r["id"], (r["channel"] or ""), r["price"] or 0, r["qty"] or 0
        cap = price * qty
        if cap <= 0:
            continue
        if ch == "oeh":
            _oeh_capital_avail -= cap
            _oeh_capital_locked[tid] = cap
        elif ch == "oel":
            _oel_capital_avail -= cap
            _oel_capital_locked[tid] = cap
        elif ch in ("orb", "orb_ce", "orb_pe"):
            _orb_capital_avail -= cap
            _orb_capital_locked[tid] = cap
        elif ch in ("bsq", "bsq_ce", "bsq_pe"):
            _bsq_capital_avail -= cap
            _bsq_capital_locked[tid] = cap
    log.info("[CAPITAL] Recovered from DB: OEH=%d trades (avail=%.0f), OEL=%d (avail=%.0f), "
             "ORB=%d (avail=%.0f), BSQ=%d (avail=%.0f)",
             len(_oeh_capital_locked), _oeh_capital_avail,
             len(_oel_capital_locked), _oel_capital_avail,
             len(_orb_capital_locked), _orb_capital_avail,
             len(_bsq_capital_locked), _bsq_capital_avail)


# ---------------------------------------------------------------------------
# EOD Report — sent to Telegram at market close
# ---------------------------------------------------------------------------
EOD_REPORT_TIME = "15:35"  # IST — 5 min after market close
OEH_UNIVERSE: list[str] = []  # populated at scan time from F&O master
OEL_UNIVERSE: list[str] = []
ORB_UNIVERSE: list[str] = []
PDHL_UNIVERSE: list[str] = []
ORF_UNIVERSE: list[str] = []
AFT_UNIVERSE: list[str] = []

# ---------------------------------------------------------------------------
# Cached master + precomputed lookups — loaded ONCE, shared by all strategies
# ---------------------------------------------------------------------------
_cached_master: list[dict] | None = None
_cached_master_date: str | None = None
_cached_eq_keys: dict[str, str] = {}
_cached_lot_sizes: dict[str, int] = {}
_cached_option_keys: dict[str, dict] = {}  # {sym: {strike: {CE/PE: {key, expiry}}}}
_cached_strike_steps: dict[str, float] = {}
_master_load_lock: asyncio.Lock | None = None


async def _ensure_master_loaded() -> list[dict]:
    """Load instrument master in a thread (non-blocking) and cache lookups.

    Returns the master list. Safe to call multiple times — only downloads once per day.
    Uses asyncio.Lock to prevent duplicate concurrent downloads.
    """
    import re as _re
    from collections import defaultdict
    from src.broker.upstox_data import UpstoxData, load_cached_token

    global _cached_master, _cached_master_date
    global _cached_eq_keys, _cached_lot_sizes, _cached_option_keys, _cached_strike_steps
    global OEH_UNIVERSE, OEL_UNIVERSE, ORB_UNIVERSE, PDHL_UNIVERSE, ORF_UNIVERSE, AFT_UNIVERSE

    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()

    # Fast path: already cached for today (no lock needed)
    if _cached_master is not None and _cached_master_date == today:
        return _cached_master

    global _master_load_lock
    if _master_load_lock is None:
        _master_load_lock = asyncio.Lock()

    async with _master_load_lock:
        # Re-check after acquiring lock (another coroutine may have loaded it)
        if _cached_master is not None and _cached_master_date == today:
            log.info("[MASTER] Cache hit after lock (another coroutine loaded it)")
            return _cached_master

        token = load_cached_token()
        if not token:
            raise RuntimeError("No Upstox token for today")

        ud = UpstoxData(access_token=token)
        master = await asyncio.to_thread(ud._load_master)

        eq_keys: dict[str, str] = {}
        lot_sizes: dict[str, int] = {}
        option_keys: dict[str, dict] = defaultdict(lambda: defaultdict(dict))
        sym_strikes: dict[str, set] = defaultdict(set)

        for inst in master:
            seg = inst.get("segment")
            if seg == "NSE_EQ":
                tsym = (inst.get("trading_symbol") or "").upper()
                if tsym:
                    eq_keys[tsym] = inst.get("instrument_key")
            elif seg == "NSE_FO":
                _base = _re.match(r'^([A-Z&]+)', (inst.get("trading_symbol") or "").upper())
                if _base:
                    _ls = int(inst.get("lot_size") or 0)
                    if _ls > 0:
                        lot_sizes[_base.group(1)] = _ls
                ot = inst.get("instrument_type", "").upper()
                if ot in ("CE", "PE"):
                    strike = float(inst.get("strike_price") or 0)
                    if strike <= 0:
                        continue
                    asset = (inst.get("asset_symbol") or inst.get("name") or "").upper()
                    if not asset and _base:
                        asset = _base.group(1)
                    if not asset:
                        continue
                    ikey = inst.get("instrument_key")
                    expiry = inst.get("expiry")
                    sym_strikes[asset].add(strike)
                    ex = option_keys[asset][strike].get(ot)
                    if ex is None or (expiry and ex.get("expiry") and expiry < ex["expiry"]):
                        option_keys[asset][strike][ot] = {"key": ikey, "expiry": expiry}

        strike_steps: dict[str, float] = {}
        for sym, strikes in sym_strikes.items():
            ss = sorted(strikes)
            if len(ss) >= 2:
                strike_steps[sym] = min(ss[j+1] - ss[j] for j in range(min(10, len(ss)-1)))
            else:
                strike_steps[sym] = 50

        _cached_master = master
        _cached_master_date = today
        _cached_eq_keys = eq_keys
        _cached_lot_sizes = lot_sizes
        _cached_option_keys = dict(option_keys)
        _cached_strike_steps = strike_steps

        universe = _build_fno_universe(master)
        OEH_UNIVERSE = OEL_UNIVERSE = ORB_UNIVERSE = universe
        PDHL_UNIVERSE = ORF_UNIVERSE = AFT_UNIVERSE = universe
        log.info("[MASTER] Loaded %d instruments, %d F&O stocks, %d eq keys, precomputed in thread",
                 len(master), len(universe), len(eq_keys))
        return master


def _build_fno_universe(master: list[dict]) -> list[str]:
    """Extract all unique stock symbols that have NSE_FO options listed."""
    import re
    fno_syms: set[str] = set()
    index_names = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}
    for inst in master:
        if inst.get("segment") != "NSE_FO":
            continue
        itype = (inst.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        tsym = (inst.get("trading_symbol") or "").upper()
        base = re.match(r'^([A-Z&]+)', tsym)
        if base:
            name = base.group(1)
            if name and name not in index_names and len(name) >= 2:
                fno_syms.add(name)
    return sorted(fno_syms)

# ---------------------------------------------------------------------------
# Follow-up / exit message classification
# ---------------------------------------------------------------------------
_RE_CLOSE_NEAR_COST = re.compile(r'(?:CLOSE|CUT|EXIT)\s+(?:NEAR|AT)\s+COST|COST\s+TO\s+COST', re.I)
_RE_BOOK_OR_TRAIL = re.compile(r'BOOK\s+(?:OR\s+TRAIL|PROFIT|PARTIAL)', re.I)
_RE_BARE_SL = re.compile(r'^\s*SL\s*$', re.I)
_RE_BARE_CUT = re.compile(r'^\s*(?:CUT|EXIT|CLOSE|BOOK)\s*$', re.I)


def _classify_followup(text: str) -> tuple[str, float | None]:
    """Classify exit/follow-up messages.

    Only acts on 'close near cost' type instructions.
    Returns (action, exit_price | None).
    Actions: "book" (close near cost), "unknown"
    """
    text = text.strip()
    if _RE_CLOSE_NEAR_COST.search(text):
        return "book", None
    if _RE_BOOK_OR_TRAIL.search(text):
        return "book", None
    if _RE_BARE_SL.search(text):
        return "book", None
    if _RE_BARE_CUT.search(text):
        return "book", None
    return "unknown", None


# ---------------------------------------------------------------------------
# Gemini Flash — unified CH1 message classifier
# ---------------------------------------------------------------------------
_GEMINI_CH1_SYSTEM = """\
You classify Telegram trading channel messages. Given a message and a list of \
currently open trades, return a JSON object with ONE of these types:

1. NEW_SIGNAL — a new BUY/SELL signal with stock name, strike, CE/PE, entry price, SL, targets.
   {"type":"NEW_SIGNAL","symbol":"MCX","strike":3400,"option_type":"PE",\
"trigger_price":200,"stop_loss":185,"targets":[220,250],"is_above":true}
   - is_above = true when entry says "ABOVE" (wait for price to reach trigger before entering)
   - is_above = false when entry says "NEAR" or "CMP" or just a price (enter immediately)
   - trigger_price = the premium/price to enter at (number after ABOVE/NEAR/CMP/BUY@)
   - If no trigger price, set trigger_price to 0

2. BOOK_PROFIT — close/exit/book a trade. Examples: "15.3 BOOK OR TRAIL", "BOOK SMALL", \
"BOOK PROFIT", "EXIT", "CLOSE", "CUT".
   {"type":"BOOK_PROFIT","symbol":"PETRONET 300 CE","price":15.3}
   - symbol: the full trade name if identifiable from context/open trades, else null
   - price: the price mentioned, else null

3. MOVE_SL — move stop loss to a new level. Examples: "103.35 SL COST" (move SL to entry/cost), \
"TRAIL SL TO 180", "SL 95".
   {"type":"MOVE_SL","symbol":"ADANIENT 2650 CE","new_sl":98.59,"to_cost":true}
   - to_cost: true if "SL COST" or "COST TO COST" (move SL to entry price)
   - new_sl: explicit SL price if given, else null

4. CANCEL — cancel/invalidate the last signal. Examples: "NOT ACTIVATED IGNORE", \
"IGNORE ABOVE CALL", "CANCEL", "NOT ACTIVE AVOID".
   {"type":"CANCEL","reason":"NOT ACTIVATED IGNORE"}

5. WAIT — hold off, don't enter yet. Examples: "WAIT TO ACTIVATE", "WAIT FOR TRIGGER", \
"HOLD", "DON'T ENTER YET".
   {"type":"WAIT","reason":"WAIT TO ACTIVATE"}

6. IGNORE — not a trading instruction at all. Greetings, promos, payment links, \
market commentary, performance summaries, disclaimer, watchlist.
   {"type":"IGNORE"}

Rules:
- A message with JUST a number like "15.3" or "103.35" followed by a trading action word \
is BOOK_PROFIT or MOVE_SL depending on context.
- "SL COST" means MOVE_SL with to_cost=true, NOT a stop loss hit.
- "BOOK OR TRAIL" = MOVE_SL (trail SL to the given price, do NOT close the trade). \
Set new_sl to the number before "BOOK OR TRAIL", to_cost=false.
- "BOOK SMALL" = BOOK_PROFIT
- Messages like "GOOD MORNING", "CLICK ON NOTIFICATION", payment links = IGNORE
- If a message has BOTH a signal AND "WAIT TO ACTIVATE", classify as NEW_SIGNAL \
(the WAIT will come as a separate message)
- Use the open trades list to resolve which trade a BOOK/MOVE_SL refers to.
"""

_gemini_client_singleton = None


def _get_gemini_client():
    global _gemini_client_singleton
    if _gemini_client_singleton is None:
        try:
            from src.llm.client import GeminiClient
            _gemini_client_singleton = GeminiClient()
        except Exception as exc:
            log.warning("Gemini client init failed: %s", exc)
            return None
    return _gemini_client_singleton


def _get_open_trades_context(channel: str) -> str:
    """Build a string listing open trades for context."""
    from src.storage import db
    db.init_db()
    with db.get_conn() as conn:
        ch_filter = "(channel IS NULL OR channel = 'ch1')" if channel == "ch1" else f"channel = '{channel}'"
        rows = conn.execute(
            f"SELECT symbol, price, stop_price FROM trades "
            f"WHERE status = 'OPEN' AND ({ch_filter}) ORDER BY id DESC"
        ).fetchall()
    if not rows:
        return "No open trades."
    parts = []
    for r in rows:
        parts.append(f"- {r['symbol']} (entry={r['price']}, SL={r['stop_price']})")
    return "Open trades:\n" + "\n".join(parts)


def classify_ch1_message(text: str, channel: str = "ch1") -> dict | None:
    """Classify a CH1 message using Gemini Flash. Returns dict or None on failure."""
    gc = _get_gemini_client()
    if gc is None:
        return None

    open_ctx = _get_open_trades_context(channel)
    user_msg = f"Open trades context:\n{open_ctx}\n\nMessage to classify:\n{text}"

    try:
        result = gc.classify_json(
            system=_GEMINI_CH1_SYSTEM,
            user=user_msg,
        )
        msg_type = result.get("type", "IGNORE")
        log.info("[GEMINI] Classified '%s' → %s", text[:80], msg_type)
        return result
    except Exception as exc:
        log.warning("[GEMINI] Classification failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# LLM + regex signal parsing (Anthropic fallback)
# ---------------------------------------------------------------------------
_PARSE_SYSTEM = """You extract trading signals from Telegram messages.
Return a JSON object with these fields (or null if the message is NOT a trading signal):
{
  "action": "BUY" or "SELL",
  "symbol": stock ticker EXACTLY as written in the message (e.g. "COFORGE", "JSW ENERGY", "GODFRYPHLP") — do NOT correct spelling or substitute similar names,
  "strike": strike price as number,
  "option_type": "CE" or "PE",
  "trigger_price": entry price / premium to enter above/below,
  "stop_loss": stop loss price,
  "targets": [target1, target2, ...]
}
If the message is not a trading signal (e.g. greetings, updates, market commentary,
exit calls, "book profit" messages), return null.
Only extract if you can identify action, symbol, strike, option_type, and at least
a stop_loss. Trigger price defaults to 0 if not specified (market order)."""

_PARSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "signal": {
            "anyOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "action": {"type": "string", "enum": ["BUY", "SELL"]},
                        "symbol": {"type": "string"},
                        "strike": {"type": "number"},
                        "option_type": {"type": "string", "enum": ["CE", "PE"]},
                        "trigger_price": {"type": "number"},
                        "stop_loss": {"type": "number"},
                        "targets": {"type": "array", "items": {"type": "number"}},
                    },
                    "required": ["action", "symbol", "strike", "option_type", "stop_loss", "targets"],
                },
                {"type": "null"},
            ]
        }
    },
    "required": ["signal"],
}


def parse_signal(text: str) -> ParsedSignal | None:
    """Parse a channel signal message using LLM to handle any format."""
    text = text.strip()
    if len(text) < 5:
        return None

    try:
        from src.llm.client import LLMClient
        llm = LLMClient()
        result = llm.complete_json(
            system=_PARSE_SYSTEM,
            user=text,
            schema=_PARSE_SCHEMA,
            model=config.LLM_FAST_MODEL,
            max_tokens=300,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("LLM parse failed: %s", exc)
        return _parse_signal_regex(text)

    sig = result.get("signal")
    if sig is None:
        return None

    targets = sig.get("targets") or []
    stop_loss = sig.get("stop_loss", 0)
    if not targets or stop_loss <= 0:
        return None

    return ParsedSignal(
        action=sig["action"],
        symbol=sig["symbol"],
        strike=float(sig["strike"]),
        option_type=sig["option_type"],
        trigger_price=float(sig.get("trigger_price", 0)),
        stop_loss=float(stop_loss),
        targets=[float(t) for t in targets],
    )


def _parse_signal_regex(text: str) -> ParsedSignal | None:
    """Pure regex signal parser — no LLM needed."""
    text = text.strip().upper()
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return None

    joined = " ".join(lines)

    # Pattern: BUY SYMBOL STRIKE CE/PE [ABOVE/BELOW/NEAR/@] PRICE
    m = re.match(
        r'(BUY|SELL)\s+(.+?)\s+(\d+(?:\.\d+)?)\s+(CE|PE)\s+(?:ABOVE|BELOW|NEAR|@|AT)\s+(\d+(?:\.\d+)?)',
        joined,
    )
    if not m:
        # Also try without trigger keyword: BUY SYMBOL STRIKE CE/PE (market order)
        m2 = re.match(
            r'(BUY|SELL)\s+(.+?)\s+(\d+(?:\.\d+)?)\s+(CE|PE)\b',
            joined,
        )
        if m2:
            rest = joined[m2.end():]
            sl_m = re.search(r'SL\s+(\d+(?:\.\d+)?)', rest)
            stop_loss = float(sl_m.group(1)) if sl_m else 0.0
            targets = _extract_targets(rest)
            if targets and stop_loss > 0:
                return ParsedSignal(
                    action=m2.group(1),
                    symbol=m2.group(2).strip(),
                    strike=float(m2.group(3)),
                    option_type=m2.group(4),
                    trigger_price=0.0,
                    stop_loss=stop_loss,
                    targets=targets,
                )
        return None

    rest = joined[m.end():]
    sl_m = re.search(r'SL\s+(\d+(?:\.\d+)?)', rest)
    stop_loss = float(sl_m.group(1)) if sl_m else 0.0

    targets = _extract_targets(rest)

    if not targets or stop_loss <= 0:
        return None

    return ParsedSignal(
        action=m.group(1),
        symbol=m.group(2).strip(),
        strike=float(m.group(3)),
        option_type=m.group(4),
        trigger_price=float(m.group(5)),
        stop_loss=stop_loss,
        targets=targets,
    )


def _extract_targets(text: str) -> list[float]:
    """Extract target prices from text like 'TGT 42/48' or 'TARGET 29 32'."""
    tgt_m = re.search(r'(?:TARGET|TGT|T)\s+([\d./\s]+)', text)
    if not tgt_m:
        return []
    raw = tgt_m.group(1).replace('/', ' ')
    return [float(x) for x in raw.split() if re.match(r'\d+\.?\d*$', x)]


def _notify(msg: str) -> None:
    """Push a message to the user's Telegram bot (best-effort, non-blocking)."""
    import threading

    def _send():
        try:
            from src.notify.telegram_bot import TelegramNotifier
            TelegramNotifier().send_message(msg)
        except Exception:  # noqa: BLE001
            log.warning("Could not send Telegram notification: %s", msg)

    threading.Thread(target=_send, daemon=True).start()


# ---------------------------------------------------------------------------
# Instrument resolution (searches Upstox master for ANY F&O stock)
# ---------------------------------------------------------------------------
def _resolve_channel_option(
    uc: Any, symbol: str, strike: float, option_type: str,
    *, monthly: bool = False,
) -> tuple[dict[str, Any] | None, int]:
    """Search the Upstox instrument master for a specific option contract.

    Returns (instrument_dict, lot_size).  Searches NSE_FO and BSE_FO segments.
    When monthly=True, picks the nearest month-end expiry (for stock options
    where the channel sends monthly/September signals).
    Otherwise picks the nearest expiry >= today.
    """
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_client import _expiry_to_date
    import calendar

    IST = ZoneInfo(config.TIMEZONE)
    today = datetime.now(IST).date()

    sym = symbol.replace(" ", "").upper()
    instruments = uc.load_instruments()

    _SYMBOL_ALIASES: dict[str, str] = {
        "KALYANJIL": "KALYANKJIL",
        "LIC": "LICI",
        "BAJAJAUTO": "BAJAJ-AUTO",
        "BAJAJ AUTO": "BAJAJ-AUTO",
        "M&M": "M_M",
        "M&MFIN": "M_MFIN",
    }
    sym = _SYMBOL_ALIASES.get(sym, sym)

    candidates: list[tuple[date, dict[str, Any]]] = []
    for inst in instruments:
        seg = inst.get("segment", "")
        if seg not in ("NSE_FO", "BSE_FO", "MCX_FO"):
            continue
        if inst.get("asset_symbol", "").upper() != sym:
            continue
        if inst.get("instrument_type") != option_type:
            continue
        if abs(float(inst.get("strike_price", -1)) - strike) > 0.01:
            continue
        exp = _expiry_to_date(inst.get("expiry"))
        if exp is None or exp < today:
            continue
        candidates.append((exp, inst))

    if not candidates and strike >= 10000:
        alt_strike = strike / 10
        for inst in instruments:
            seg = inst.get("segment", "")
            if seg not in ("NSE_FO", "BSE_FO", "MCX_FO"):
                continue
            if inst.get("asset_symbol", "").upper() != sym:
                continue
            if inst.get("instrument_type") != option_type:
                continue
            if abs(float(inst.get("strike_price", -1)) - alt_strike) > 0.01:
                continue
            exp = _expiry_to_date(inst.get("expiry"))
            if exp is None or exp < today:
                continue
            candidates.append((exp, inst))
        if candidates:
            log.info("Strike fix: %s %s → %s (operator extra zero)", symbol, int(strike), int(alt_strike))

    # Nearest-strike fallback: snap to closest available strike (within 2%)
    if not candidates:
        search_strike = strike / 10 if strike >= 10000 else strike
        nearest = None
        nearest_dist = float("inf")
        for inst in instruments:
            seg = inst.get("segment", "")
            if seg not in ("NSE_FO", "BSE_FO", "MCX_FO"):
                continue
            if inst.get("asset_symbol", "").upper() != sym:
                continue
            if inst.get("instrument_type") != option_type:
                continue
            exp = _expiry_to_date(inst.get("expiry"))
            if exp is None or exp < today:
                continue
            inst_strike = float(inst.get("strike_price", -1))
            dist = abs(inst_strike - search_strike)
            if dist < nearest_dist:
                nearest_dist = dist
                nearest = (exp, inst, inst_strike)
        if nearest and nearest_dist <= search_strike * 0.02:
            candidates.append((nearest[0], nearest[1]))
            log.info("Strike snap: %s %s → %s (nearest, delta=%.0f)",
                     symbol, int(strike), int(nearest[2]), nearest_dist)

    if not candidates:
        fuzzy: list[tuple[date, dict[str, Any]]] = []
        for inst in instruments:
            seg = inst.get("segment", "")
            if seg not in ("NSE_FO", "BSE_FO", "MCX_FO"):
                continue
            asym = inst.get("asset_symbol", "").upper()
            if not (asym.startswith(sym) or sym.startswith(asym)):
                continue
            if inst.get("instrument_type") != option_type:
                continue
            if abs(float(inst.get("strike_price", -1)) - strike) > 0.01:
                continue
            exp = _expiry_to_date(inst.get("expiry"))
            if exp is None or exp < today:
                continue
            fuzzy.append((exp, inst))
        if fuzzy:
            fuzzy.sort(key=lambda x: x[0])
            chosen = fuzzy[0][1]
            actual_sym = chosen.get("asset_symbol", "")
            log.info("Fuzzy match: %s → %s (asset_symbol=%s)", symbol, actual_sym, actual_sym)
            lot_size = int(chosen.get("lot_size", 1)) or 1
            return chosen, lot_size
        return None, 1

    if monthly and len(candidates) > 1:
        from datetime import timedelta
        min_expiry = today + timedelta(days=7)
        monthly_cands = [(e, i) for e, i in candidates if e >= min_expiry]
        if monthly_cands:
            monthly_cands.sort(key=lambda x: x[0])
            chosen = monthly_cands[0][1]
            exp_chosen = monthly_cands[0][0]
            log.info("Monthly expiry selected for %s %s %s: %s (skipped weeklies before %s)",
                     sym, strike, option_type, exp_chosen, min_expiry)
            lot_size = int(chosen.get("lot_size", 1)) or 1
            return chosen, lot_size

    candidates.sort(key=lambda x: x[0])
    chosen = candidates[0][1]
    lot_size = int(chosen.get("lot_size", 1)) or 1
    return chosen, lot_size


# ---------------------------------------------------------------------------
# Trade execution
# ---------------------------------------------------------------------------
def _todays_realised_pnl(channel: str | None = None) -> float:
    """Sum of P&L from closed trades today, optionally filtered by channel."""
    from src.storage import db
    today = __import__("src.utils.market_calendar", fromlist=["now_ist"]).now_ist().strftime("%Y-%m-%d")
    with db.get_conn() as conn:
        if channel:
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) as total FROM trades "
                "WHERE status LIKE 'CLOSED%' AND pnl IS NOT NULL AND ts LIKE ? AND channel=?",
                (f"{today}%", channel),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) as total FROM trades "
                "WHERE status LIKE 'CLOSED%' AND pnl IS NOT NULL AND ts LIKE ?",
                (f"{today}%",),
            ).fetchone()
    return row["total"] if row else 0


def execute_signal(sig: ParsedSignal, *, channel: str = "ch1", max_lots: int | None = None, filter_score: int | None = None, override_entry_price: float | None = None) -> dict[str, Any]:
    """Place an option order through the Upstox broker (paper/sandbox)."""
    from src.broker.upstox_client import UpstoxClient
    from src.storage import db

    db.init_db()

    # Per-strategy daily loss limit
    strategy_limit = MAX_DAILY_LOSS_PER_STRATEGY.get(channel)
    if strategy_limit:
        ch_pnl = _todays_realised_pnl(channel=channel)
        if ch_pnl <= -strategy_limit:
            log.warning("DAILY LOSS LIMIT [%s]: P&L ₹%.0f (limit -₹%d). Skipping.",
                        channel.upper(), ch_pnl, strategy_limit)
            _notify(
                f"⛔ *DAILY LOSS LIMIT [{channel.upper()}]*\n"
                f"Strategy P&L: ₹{ch_pnl:+,.0f} (limit: -₹{strategy_limit:,})\n"
                f"Skipping: {sig.symbol} {int(sig.strike)} {sig.option_type}"
            )
            return {"placed": False, "reason": f"Daily loss limit [{channel}]: ₹{ch_pnl:+,.0f}"}
    else:
        # Global limit for channel trades (ch1/ch2/etc)
        day_pnl = _todays_realised_pnl()
        if day_pnl <= -MAX_DAILY_LOSS:
            log.warning("DAILY LOSS LIMIT: today's P&L is ₹%.0f (limit -₹%d). Skipping new trade.",
                        day_pnl, MAX_DAILY_LOSS)
            _notify(
                f"⛔ *DAILY LOSS LIMIT HIT*\n"
                f"Today's P&L: ₹{day_pnl:+,.0f} (limit: -₹{MAX_DAILY_LOSS:,})\n"
                f"Skipping: {sig.symbol} {int(sig.strike)} {sig.option_type}\n"
                f"No more trades today — protecting capital."
            )
            return {"placed": False, "reason": f"Daily loss limit hit: ₹{day_pnl:+,.0f}"}

    # Dedup: skip if an OPEN trade with the same symbol already exists
    trade_symbol = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"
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

    try:
        uc = UpstoxClient()
        use_monthly = channel in ("ch1", "ch1b")
        opt, master_lot_size = _resolve_channel_option(
            uc, sig.symbol, sig.strike, sig.option_type,
            monthly=use_monthly,
        )
    except Exception as exc:  # noqa: BLE001
        return {"placed": False, "reason": f"Option resolution failed: {exc}"}

    if opt is None:
        return {"placed": False, "reason": f"Could not resolve {sig.symbol} {sig.strike} {sig.option_type}"}

    lot_key = sig.symbol.replace(" ", "").upper()
    lot_size = config.LOT_SIZES.get(lot_key, master_lot_size)

    is_index = lot_key in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY")
    scanner_channels = ("oeh", "oel", "orb", "orb_ce", "orb_pe", "pdhl", "orf", "aft")
    if channel in scanner_channels and max_lots is not None:
        lots = max_lots
    elif channel == "ch3":
        lots = 1
    elif channel in ("ch2", "ch2f"):
        lots = 2
    elif channel in ("ch1", "ch1b"):
        lots = 1
    else:
        lots = 1
    if max_lots is not None and channel not in scanner_channels:
        lots = min(lots, max_lots)
    qty = lots * lot_size

    instrument_token = opt.get("instrument_key") or opt.get("instrument_token", "")

    # Use override price (from ABOVE activation LTP) or fetch live LTP
    entry_price = sig.trigger_price
    if override_entry_price is not None and override_entry_price > 0:
        entry_price = override_entry_price
        log.info("Using override entry price %.2f (signal trigger: %.2f)",
                 entry_price, sig.trigger_price)
    else:
        try:
            from src.broker.upstox_data import UpstoxData
            ud = UpstoxData()
            ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": instrument_token}).get("data", {})
            for item in ltp_data.values():
                lp = item.get("last_price")
                if lp and lp > 0:
                    entry_price = float(lp)
                    log.info("Live LTP for %s: %.2f (signal price: %.2f)",
                             instrument_token, entry_price, sig.trigger_price)
                    break
        except Exception as exc:  # noqa: BLE001
            log.warning("LTP fetch failed, using signal price: %s", exc)

    # Liquidity filter: skip very cheap options (wide spreads in live)
    if entry_price < MIN_OPTION_PREMIUM and channel in ("oeh", "oel", "orb", "orb_ce", "orb_pe"):
        return {"placed": False, "reason": f"Premium ₹{entry_price:.2f} < min ₹{MIN_OPTION_PREMIUM}"}

    # Slippage: simulate buying at ask (slightly above LTP)
    entry_price = round(entry_price * (1 + SLIPPAGE_PCT), 2)

    # Guard: reject if entry price is at or below SL (guaranteed loss)
    if sig.stop_loss > 0 and entry_price <= sig.stop_loss:
        log.warning("ENTRY REJECTED: entry %.2f <= SL %.2f — guaranteed loss. %s %s %s",
                    entry_price, sig.stop_loss, sig.symbol, int(sig.strike), sig.option_type)
        _notify(f"⚠️ *Entry rejected* — {sig.symbol} {int(sig.strike)} {sig.option_type}\n"
                f"Entry {entry_price:.1f} <= SL {sig.stop_loss:.1f} — would be instant SL hit")
        return {"placed": False, "reason": f"Entry {entry_price} <= SL {sig.stop_loss}"}

    # Sanity check: reject if LTP is wildly different from signal price
    if sig.trigger_price > 0:
        ratio = entry_price / sig.trigger_price
        if ratio > 3.0 or ratio < 0.25:
            log.warning("ENTRY REJECTED: LTP %.2f is %.1fx signal price %.2f — "
                        "likely wrong instrument. %s %s %s",
                        entry_price, ratio, sig.trigger_price,
                        sig.symbol, int(sig.strike), sig.option_type)
            _notify(f"⚠️ *Entry rejected* — {sig.symbol} {int(sig.strike)} {sig.option_type}\n"
                    f"LTP {entry_price:.1f} vs signal {sig.trigger_price:.1f} "
                    f"({ratio:.1f}x) — wrong instrument?")
            return {"placed": False, "reason": f"LTP {entry_price} too far from signal {sig.trigger_price}"}

    # Capital check: ensure we have enough to cover this trade's premium
    if channel in ("ch1", "ch1b"):
        premium_cost = qty * entry_price
        # Sum premium locked in open CH1 trades
        with db.get_conn() as conn:
            open_locked = conn.execute(
                "SELECT COALESCE(SUM(price * qty), 0) as locked "
                "FROM trades WHERE status = 'OPEN' AND channel IN ('ch1', 'ch1b')"
            ).fetchone()["locked"]
        available = config.CH1_CAPITAL - open_locked
        if premium_cost > available:
            from src.utils.market_calendar import now_ist
            skip_ts = now_ist().isoformat(timespec="seconds")
            skip_sym = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"
            log.warning("CAPITAL SKIP [%s]: premium ₹%.0f > available ₹%.0f (locked ₹%.0f). %s",
                        channel, premium_cost, available, open_locked, skip_sym)
            _notify(f"💰 *Capital insufficient* — {skip_sym}\n"
                    f"Premium: ₹{premium_cost:,.0f} | Available: ₹{available:,.0f}\n"
                    f"Locked in open: ₹{open_locked:,.0f} / ₹{config.CH1_CAPITAL:,}\n"
                    f"Signal saved for analysis.")
            with db.get_conn() as conn:
                conn.execute(
                    "INSERT INTO skipped_signals (ts, symbol, side, trigger_price, stop_loss, "
                    "targets, entry_price, qty, premium_cost, available_capital, reason, channel) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (skip_ts, skip_sym, sig.action, sig.trigger_price, sig.stop_loss,
                     ",".join(str(t) for t in sig.targets), entry_price, qty,
                     premium_cost, available, "capital_insufficient", channel),
                )
            return {"placed": False, "reason": f"Capital: need ₹{premium_cost:,.0f}, have ₹{available:,.0f}"}

    # For CH2 free-channel defaults, recalculate SL/TGT from actual entry price
    # (channel gives trigger price but entry may differ, especially for ABOVE signals)
    sig_sl = sig.stop_loss
    sig_tgt = sig.targets[0] if sig.targets else 0
    if channel == "ch2" and entry_price > 0 and sig.trigger_price > 0:
        trigger_sl_pct = sig_sl / sig.trigger_price if sig_sl > 0 else 0.70
        is_default_sl = abs(trigger_sl_pct - 0.70) < 0.02
        if is_default_sl:
            sig_sl = round(entry_price * 0.70, 2)
            log.info("[CH2] Recalc SL from entry %.2f: %.2f→%.2f (TGT stays %.2f)",
                     entry_price, sig.stop_loss, sig_sl, sig_tgt)

    # Recalculate SL based on actual entry price so max loss stays within cap
    max_sl_rs = _loss_cap_for_channel(channel)
    sl_from_entry = entry_price - (max_sl_rs / qty) if qty > 0 else sig_sl
    actual_sl = round(max(sig_sl, sl_from_entry), 2)

    trade_row = {
        "ts": __import__("src.utils.market_calendar", fromlist=["now_ist"]).now_ist().isoformat(timespec="seconds"),
        "symbol": f"{sig.symbol} {int(sig.strike)} {sig.option_type}",
        "side": "BUY",
        "qty": qty,
        "price": entry_price,
        "stop_price": actual_sl,
        "target_price": sig_tgt,
        "broker_key": instrument_token,
        "mode": config.MODE,
        "status": "OPEN",
        "is_hedge": False,
        "index_entry": sig.strike,
        "pnl": None,
        "exit_price": None,
        "channel": channel,
        "filter_score": filter_score,
        "targets_remaining": ",".join(str(t) for t in sig.targets[1:]) if channel in ("ch2", "ch3") and len(sig.targets) > 1 else None,
    }

    try:
        is_live = channel in LIVE_CHANNELS
        order_type = "MARKET" if channel in ("ch2", "ch3") else "SL"
        result = uc.place_order(
            instrument_token=instrument_token,
            quantity=qty,
            transaction_type="BUY" if sig.action == "BUY" else "SELL",
            price=0,
            trigger_price=0 if order_type == "MARKET" else sig.trigger_price,
            order_type=order_type,
            force_live=is_live,
        )
        order_id = (result.get("order_ids") or ["?"])[0]
    except Exception as exc:  # noqa: BLE001
        return {"placed": False, "reason": f"Order failed: {exc}"}

    trade_id = db.insert_trade(trade_row)

    return {
        "placed": True,
        "trade_id": trade_id,
        "order_id": order_id,
        "symbol": trade_row["symbol"],
        "qty": qty,
        "entry": entry_price,
        "sl": sig.stop_loss,
        "target": sig.targets[0] if sig.targets else 0,
        "broker_key": instrument_token,
    }


# ---------------------------------------------------------------------------
# Trade exit (close an open trade in the DB)
# ---------------------------------------------------------------------------
def _close_trade_by_id(trade_id: int, exit_price: float, reason: str) -> None:
    """Close a specific trade by its DB id."""
    try:
        # Slippage: simulate selling at bid (slightly below LTP)
        # Skip slippage for SL exits — price is already the SL level
        # A profit-floor is already the configured protection level.  Do not
        # subtract another bid/slippage buffer after it is triggered; that
        # turns a ₹1,000 floor into a materially lower realized exit.
        if reason not in ("sl_hit", "profit_floor"):
            exit_price = round(exit_price * (1 - SLIPPAGE_PCT), 2)

        from src.storage import db
        db.init_db()
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, price, qty, symbol, channel, broker_key FROM trades WHERE id = ? AND status = 'OPEN'",
                (trade_id,),
            ).fetchone()
            if not row:
                return

            # Place real sell order for live channels
            ch = row["channel"] or ""
            if ch in LIVE_CHANNELS and row["broker_key"]:
                try:
                    from src.broker.upstox_client import UpstoxClient
                    _uc = UpstoxClient()
                    _uc.place_order(
                        instrument_token=row["broker_key"],
                        quantity=row["qty"],
                        transaction_type="SELL",
                        order_type="MARKET",
                        price=0,
                        trigger_price=0,
                        force_live=True,
                    )
                    log.info("[LIVE-EXIT] Sell order placed for trade %d (%s)", trade_id, row["symbol"])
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

            # Extract base symbol for guardrail tracking (e.g. "TECHM 1460 PE" → "TECHM")
            _base_sym = (row["symbol"] or "").split()[0]

            # Free capital if this was an OEH/ORB trade
            if row["id"] in _oeh_capital_locked:
                _oeh_free(row["id"], net_pnl)
                _oeh_record_pnl(net_pnl)
                if reason in ("max_loss_cap", "sl_hit") and OEH_SL_COOLDOWN:
                    _oeh_sl_blocked.add(_base_sym)
                    log.info("[OEH] SL cooldown: %s blocked for rest of day", _base_sym)
            if row["id"] in _oel_capital_locked:
                _oel_free(row["id"], net_pnl)
                _oel_record_pnl(net_pnl)
                if reason in ("max_loss_cap", "sl_hit") and OEL_SL_COOLDOWN:
                    _oel_sl_blocked.add(_base_sym)
                    log.info("[OEL] SL cooldown: %s blocked for rest of day", _base_sym)
            if row["id"] in _orb_capital_locked:
                _orb_free(row["id"], net_pnl)
                _orb_record_pnl(net_pnl)
                if reason in ("max_loss_cap", "sl_hit") and ORB_SL_COOLDOWN:
                    _orb_sl_blocked.add(_base_sym)
                    log.info("[ORB] SL cooldown: %s blocked for rest of day", _base_sym)
            if row["id"] in _pdhl_capital_locked:
                _pdhl_free(row["id"], net_pnl)
                _pdhl_record_pnl(net_pnl)
            if row["id"] in _orf_capital_locked:
                _orf_free(row["id"], net_pnl)
                _orf_record_pnl(net_pnl)
            if row["id"] in _aft_capital_locked:
                _aft_free(row["id"], net_pnl)
                _aft_record_pnl(net_pnl)
            if row["id"] in _bsq_capital_locked:
                _bsq_free(row["id"], net_pnl)
                _bsq_record_pnl(net_pnl)
                if reason in ("max_loss_cap", "sl_hit") and BSQ_SL_COOLDOWN:
                    _bsq_sl_blocked.add(_base_sym)
                    log.info("[BSQ] SL cooldown: %s blocked for rest of day", _base_sym)

            log.info(
                "AUTO-CLOSE (id=%d) %s: entry=%.2f exit=%.2f gross=%.2f "
                "charges=%.2f net=%.2f reason=%s",
                row["id"], row["symbol"], entry_price, exit_price, gross_pnl,
                charges["total"], net_pnl, reason,
            )
            _notify(
                f"*Auto-close: {reason}*\n"
                f"{row['symbol']}\n"
                f"Entry: {entry_price} | Exit: {exit_price}\n"
                f"Gross: {gross_pnl:+.0f} | Charges: {charges['total']:.0f} | "
                f"Net: {net_pnl:+.0f}"
            )
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to close trade %d: %s", trade_id, exc)


def _handle_followup(action: str, exit_price: float | None, channel: str, ch_label: str,
                     original_sig: ParsedSignal | None = None) -> None:
    """Act on 'close near cost': close the matching open trade at current LTP.

    If original_sig is provided (from a reply-to message), match by symbol.
    Otherwise fall back to closing the most recent open trade for the channel.
    """
    from src.storage import db
    from src.broker.upstox_data import UpstoxData
    db.init_db()
    with db.get_conn() as conn:
        ch_filter = "(channel IS NULL OR channel = 'ch1')" if channel == "ch1" else "channel = 'ch2'"
        rows = conn.execute(
            f"SELECT id, symbol, price, qty, broker_key FROM trades "
            f"WHERE status = 'OPEN' AND ({ch_filter}) ORDER BY id DESC"
        ).fetchall()

    if not rows:
        log.info("[%s] Close-near-cost but no open trades.", ch_label)
        _notify(f"[{ch_label}] Received close-near-cost but no open trades found.")
        return

    # Match the specific trade if we parsed the replied-to signal
    target_trade = None
    if original_sig:
        match_sym = f"{original_sig.symbol} {int(original_sig.strike)} {original_sig.option_type}"
        for trade in rows:
            if trade["symbol"].upper() == match_sym.upper():
                target_trade = trade
                break
        if not target_trade:
            log.warning("[%s] Reply-to signal '%s' didn't match any open trade. "
                        "Open trades: %s", ch_label, match_sym,
                        [r["symbol"] for r in rows])

    # If reply-to did not match, do NOT close a random trade
    if not target_trade:
        if original_sig:
            log.info("[%s] Reply-to trade already closed, skipping.", ch_label)
            _notify(f"[{ch_label}] Close-near-cost skipped: replied-to trade already closed.")
            return
        target_trade = rows[0]
        log.info("[%s] No reply-to, closing most recent open: %s", ch_label, target_trade["symbol"])

    # Get current LTP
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
                log.warning("[%s] Could not get LTP for %s.", ch_label, target_trade["symbol"])
                _notify(f"[{ch_label}] Close-near-cost failed: could not get LTP for {target_trade['symbol']}")
                return
        except Exception as exc:
            log.warning("[%s] LTP fetch failed for %s: %s", ch_label, target_trade["symbol"], exc)
            _notify(f"[{ch_label}] Close-near-cost failed: LTP fetch error")
            return
    else:
        log.warning("[%s] No broker_key for trade %d.", ch_label, target_trade["id"])
        _notify(f"[{ch_label}] Close-near-cost failed: no broker key for {target_trade['symbol']}")
        return

    _close_trade_by_id(target_trade["id"], ltp, "channel_exit")
    log.info("[%s] Close-near-cost: %s at %.2f", ch_label, target_trade["symbol"], ltp)
    _notify(f"[{ch_label}] Close-near-cost executed: {target_trade['symbol']} at {ltp}")


def _move_sl(channel: str, ch_label: str, symbol: str | None, new_sl: float | None, to_cost: bool) -> None:
    """Move stop loss for a trade (SL COST or explicit SL level)."""
    from src.storage import db
    db.init_db()
    with db.get_conn() as conn:
        ch_filter = "(channel IS NULL OR channel = 'ch1')" if channel == "ch1" else f"channel = '{channel}'"
        rows = conn.execute(
            f"SELECT id, symbol, price, stop_price FROM trades "
            f"WHERE status = 'OPEN' AND ({ch_filter}) ORDER BY id DESC"
        ).fetchall()

    if not rows:
        log.info("[%s] MOVE_SL but no open trades.", ch_label)
        return

    target = None
    if symbol:
        for r in rows:
            if r["symbol"].upper() == symbol.upper():
                target = r
                break
    if not target:
        target = rows[0]

    if to_cost:
        new_sl = target["price"]

    if new_sl is None or new_sl <= 0:
        log.warning("[%s] MOVE_SL: no valid SL value for %s", ch_label, target["symbol"])
        return

    old_sl = target["stop_price"]
    with db.get_conn() as conn:
        conn.execute("UPDATE trades SET stop_price = ? WHERE id = ?", (new_sl, target["id"]))
    log.info("[%s] SL moved: %s %.2f → %.2f", ch_label, target["symbol"], old_sl, new_sl)
    _notify(f"[{ch_label}] SL moved: {target['symbol']} {old_sl:.2f} → {new_sl:.2f}")


# ---------------------------------------------------------------------------
# Channel 2 signal parser — "Shrivastav G Prime" format
#
# Signals come in two patterns:
#   A) All in one message:  NIFTY 24250 CE\nABOVE 118\nTGT 128/140/170+\nSl below 108
#   B) Split across 2 messages sent seconds apart:
#        msg1: NIFTY 24150 CE\nNear 150
#        msg2: TGT 160/175/200+\nSl 8-9 point
#
# We buffer a partial signal (header + entry but no TGT/SL) and complete it
# when the next message supplies TGT + SL within 60 seconds.
# ---------------------------------------------------------------------------
_ch2_pending: dict[str, Any] | None = None
_ch2_pending_ts: float = 0.0

_ch2_queued_signal: ParsedSignal | None = None
_ch2_queued_task: Any = None
_ch2_trigger_held: ParsedSignal | None = None
_ch2_last_is_above: bool = False
_ch2_last_executed: ParsedSignal | None = None
_ch2_last_reentry_ts: float = 0.0
_ch2_msg_signals: dict[int, ParsedSignal] = {}  # msg_id → signal for reply tracking
_ch2_msg_replies: dict[int, int] = {}  # msg_id → reply_to_msg_id (for chain walking)
_ch2_executed_roots: set[int] = set()  # root signal IDs already executed
_ch2_inst_to_root: dict[str, int] = {}  # instrument_key → root_id (fallback dedup)
_ch2_inst_last_exec_ts: dict[str, float] = {}  # instrument_key → epoch (cooldown)
_ch2_trigger_held_msg_id: int = 0
_ch2_trigger_held_is_fallback: bool = False
_ch2_trigger_held_is_reentry: bool = False
_ch2_reentry_origins: set[int] = set()
_ch2_last_near_flush_ts: float = 0.0
_ch2_buffer_start_id: int | None = None
_ch2_buffer_links: dict[int, int] = {}  # completion_msg_id → buffer_start_id (split-signal dedup)
CH2_INST_COOLDOWN = 10 * 60  # 10-min same-instrument cooldown

# CH1 queued signal — 5s delay for cancel/wait protection (like CH2)
_ch1_queued_signal: ParsedSignal | None = None
_ch1_queued_task: Any = None
_ch1_queued_channel: str = ""
_ch1_queued_label: str = ""

# CH1 ABOVE trigger hold — multiple signals held until price crosses trigger or channel activates
# Each entry: { "sym_key": { "sig": ParsedSignal, "channel": str, "label": str, "broker_key": str } }
_ch1_held_above: dict = {}

# CH1 split-message buffer — holds incomplete "BUY X" headers for combining with details
_ch1_msg_buffer: str = ""
_ch1_msg_buffer_ts: float = 0.0
_CH1_BUFFER_WINDOW = 5.0  # seconds to wait for completion message

_RE_REENTRY = re.compile(
    r'(?:'
    r'(?:ABOVE|NEAR)\.?\s+(?:LAST\s+SWING\s+HIGH|HIGH|SAME\s+(?:RANGE|LEVEL)|THIS\s+LEVEL|(\d+))\s*'
    r'(?:AGAIN|NEW\s+(?:BUY|TRADE)|FOCUS|(?:U\s+(?:CAN\s+)?)?PLAN|ENTER|WITH\s+TIGHT|OPEN|ALSO\s+OPEN|TRY\s+WITH\s+TIGHT)'
    r'|SAME\s+(?:RANGE|LEVEL)\s+(?:AGAIN|OPEN|FOCUS)'
    r'|NEAR\s+SAME\s+(?:RANGE|LEVEL)'
    r'|ABOVE\.?\s+(\d+)\s+(?:NEW\s+(?:BUY|TRADE)|AGAIN|FOCUS|(?:U\s+(?:CAN\s+)?)?PLAN|WITH\s+TIGHT|THIS\s+LEVEL|KEEP\s+YOUR\s+EYES)'
    r'|ABOVE\s+(?:HIGH|LAST\s+SWING\s+HIGH|DAY\s+HIGH)\s+(?:AGAIN|FOCUS)'
    r'|ABOVE\s+(\d+)\s+(?:PE|CE)\s+SIDE'
    r'|(?:BELOW|BELWO)\s+(?:DAY\s+LOW|(\d+))\s+NEW\s+BUY'
    r'|SL\s+HIT\s*[,.]?\s*(?:REBUY|RE[\s-]*BUY|RE[\s-]*ENTER)\s+(?:FROM\s+)?(?:LOW\s+)?(?:NEAR\s+)?(\d+(?:\.\d+)?)?'
    r')',
    re.IGNORECASE,
)

_CH2_SYMBOL_RE = re.compile(
    r'(?:(?:Intra|positional|Note)[/\s]*)*'
    r'((?:BANK\s*NIFTY|NIFTY|SENSEX|FINNIFTY|MIDCPNIFTY|[A-Za-z&]{2,20}))'
    r'\s+(\d+)\s*(CE|PE)',
    re.IGNORECASE | re.MULTILINE,
)
_CH2_ENTRY_RE = re.compile(
    r'(?:ABOVE|ABO|NEAR|Entry\s+near|BUY\s*@|CMP)\s*[:\-]?\s*(\d+(?:\.\d+)?)',
    re.IGNORECASE,
)
_CH2_TGT_RE = re.compile(
    r'(?:TGT|TARGET)\s*[:\-]?\s*([\d\s,/.+\-l|]+)',
    re.IGNORECASE,
)
_CH2_SL_RE = re.compile(
    r'(?:^|[^A-Z])(?:SL|Stop\s*loss)\s*(?:bel\w*\s*|use\s*|just\s+below\s*)?(\d+(?:\.\d+)?(?:\s*[-–]\s*\d+)?)\s*(po(?:int)?)?',
    re.IGNORECASE,
)
_CH2_SKIP: set[str] = set()  # no skips — commodities enabled


def _ch2_inst_key(sig: ParsedSignal) -> str:
    return f"{sig.symbol.replace(' ', '').upper()} {int(sig.strike)} {sig.option_type}"


def _ch2_resolve_signal_via_chain(start_msg_id: int) -> ParsedSignal | None:
    """Walk reply chain upward until we find a msg_id registered in _ch2_msg_signals."""
    visited: set[int] = set()
    current = start_msg_id
    while current:
        if current in _ch2_msg_signals:
            return _ch2_msg_signals[current]
        if current in visited:
            break
        visited.add(current)
        parent_reply = _ch2_msg_replies.get(current)
        if parent_reply:
            current = parent_reply
        else:
            break
    return None


def _ch2_find_root_signal_id(msg_id: int) -> int:
    """Walk reply chain upward to find the topmost signal msg_id (root trade).

    Also follows buffer links: if a split signal was registered under both
    msg A (header) and msg B (TGT/SL), the buffer link B→A ensures both
    resolve to the same root.
    """
    visited: set[int] = set()
    current = _ch2_buffer_links.get(msg_id, msg_id)
    last_signal = current if current in _ch2_msg_signals else None
    while current:
        if current in visited:
            break
        visited.add(current)
        if current in _ch2_msg_signals:
            last_signal = current
        parent_reply = _ch2_msg_replies.get(current)
        if parent_reply:
            parent_reply = _ch2_buffer_links.get(parent_reply, parent_reply)
            current = parent_reply
            continue
        break
    if current in _ch2_msg_signals:
        last_signal = current
    return last_signal or msg_id


def _ch2_can_execute(sig: ParsedSignal, msg_id: int, origin_msg_id: int | None = None,
                     is_fallback: bool = False, own_root: bool = False) -> bool:
    """Check instrument cooldown + root-signal dedup. Returns True if trade can proceed.

    own_root=True skips reply-chain walk and uses msg_id directly as the root.
    Used for price-based re-entries which are genuinely new trades despite
    replying to an older signal.
    """
    if len(_ch2_msg_signals) > 500:
        _ch2_msg_signals.clear()
        _ch2_msg_replies.clear()
        _ch2_executed_roots.clear()
        _ch2_inst_to_root.clear()
        _ch2_inst_last_exec_ts.clear()
        log.info("[CH2] Cleared dedup state (>500 entries)")
    key = _ch2_inst_key(sig)
    now = _time.time()

    if key in _ch2_inst_last_exec_ts:
        elapsed = now - _ch2_inst_last_exec_ts[key]
        if elapsed < CH2_INST_COOLDOWN:
            log.info("[CH2] INST COOLDOWN: %s executed %.0fm ago (need %.0fm)",
                     key, elapsed / 60, CH2_INST_COOLDOWN / 60)
            return False

    root_id = msg_id if own_root else _ch2_find_root_signal_id(origin_msg_id or msg_id)

    if is_fallback and key in _ch2_inst_to_root:
        existing_root = _ch2_inst_to_root[key]
        if existing_root in _ch2_executed_roots:
            log.info("[CH2] FALLBACK DEDUP: %s → root=%d already executed", key, existing_root)
            return False

    if root_id in _ch2_executed_roots:
        log.info("[CH2] ROOT DEDUP: %s root=%d already executed", key, root_id)
        return False

    _ch2_executed_roots.add(root_id)
    _ch2_inst_to_root[key] = root_id
    _ch2_inst_last_exec_ts[key] = now
    return True


def _loss_cap_for_channel(ch: str) -> float:
    if ch == "ch2f":
        return CH2F_MAX_LOSS
    if ch == "ch2":
        return CH2_MAX_LOSS
    if ch in ("oeh", "oel", "orb", "orb_ce", "orb_pe", "pdhl", "orf", "aft", "bsq", "bsq_ce", "bsq_pe"):
        return OEH_MAX_SL
    return MAX_LOSS_PER_TRADE


def _floor_for_channel(ch: str) -> float:
    if ch in ("ch3",):
        return 0
    if ch == "ch2f":
        return CH2F_PROFIT_FLOOR
    if ch in ("oeh", "oel", "orb", "orb_ce", "orb_pe", "pdhl", "orf", "aft", "bsq", "bsq_ce", "bsq_pe"):
        return OEH_FLOOR_STEP
    return PROFIT_TARGET


def _floor_levels_for_channel(ch: str) -> list[float] | None:
    if ch == "oeh":
        return OEH_FLOOR_LEVELS
    if ch == "oel":
        return OEL_FLOOR_LEVELS
    if ch in ("orb", "orb_ce", "orb_pe"):
        return ORB_FLOOR_LEVELS
    if ch == "pdhl":
        return PDHL_FLOOR_LEVELS
    if ch == "orf":
        return ORF_FLOOR_LEVELS
    if ch == "aft":
        return AFT_FLOOR_LEVELS
    if ch in ("bsq", "bsq_ce", "bsq_pe"):
        return BSQ_FLOOR_LEVELS
    if ch == "ch2":
        return CH2_FLOOR_LEVELS
    if ch in ("ch1", "ch1b"):
        return CH1_FLOOR_LEVELS
    return None


def _execute_and_notify(sig: ParsedSignal, channel: str, ch_label: str, override_entry_price: float | None = None) -> None:
    """Execute a channel signal with filter scoring and notifications."""
    global _ch2_last_executed
    if channel == "ch2":
        _ch2_last_executed = sig
    filt = None
    filter_score = None
    try:
        from src.signals.smart_filter import evaluate_signal
        # CH2 is latency-sensitive: smart-filter market/news calls must never
        # hold a Telegram signal for minutes when Upstox is slow or rate-limited.
        # Run the optional score with a short deadline and execute on timeout.
        if channel == "ch2":
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
            timeout_s = float(os.getenv("CH2_FILTER_TIMEOUT_SEC", "5"))
            pool = ThreadPoolExecutor(max_workers=1)
            future = pool.submit(evaluate_signal, sig.symbol, sig.option_type,
                                 channel, sig.trigger_price)
            try:
                filt = future.result(timeout=max(0.5, timeout_s))
            except FutureTimeout:
                log.warning("[CH2] Smart filter timed out after %.1fs; executing signal", timeout_s)
                filt = None
            finally:
                # Do not wait for a stuck network call; the signal must proceed.
                pool.shutdown(wait=False, cancel_futures=True)
        else:
            filt = evaluate_signal(sig.symbol, sig.option_type, channel, sig.trigger_price)
        filter_score = filt.score
        log.info("[%s] FILTER: score=%d action=%s reasons=%s",
                 ch_label, filt.score, filt.action, filt.reasons)
    except Exception as exc:
        log.warning("Smart filter failed: %s", exc)

    filter_line = f"Filter: {filt.action} (score {filt.score}/100)" if filt else "Filter: unavailable"
    reason_lines = "\n".join(f"  • {r}" for r in filt.reasons[:5]) if filt else ""
    filter_tag = ""
    if filt and filt.action == "SKIP":
        filter_tag = " (filter: SKIP)"
    elif filt and filt.action == "REDUCE":
        filter_tag = " (filter: REDUCE)"

    _notify(
        f"*[{ch_label}] Signal received — executing{filter_tag}*\n"
        f"{sig.action} {sig.symbol} {int(sig.strike)} {sig.option_type}\n"
        f"Entry ABOVE {sig.trigger_price} | SL: {sig.stop_loss} | "
        f"Targets: {', '.join(str(t) for t in sig.targets)}\n"
        f"{filter_line}\n{reason_lines}"
    )

    result = execute_signal(sig, channel=channel, filter_score=filter_score, override_entry_price=override_entry_price)
    if result["placed"]:
        _notify(
            f"*[{ch_label}] Order placed*\n"
            f"{result['symbol']} x{result['qty']}\n"
            f"Entry: {result['entry']} | SL: {result['sl']} | "
            f"Target: {result['target']} | Floor: ₹{PROFIT_TARGET}\n"
            f"{filter_line}"
        )
        log.info("[%s] Order placed: %s", ch_label, result)
    else:
        _notify(f"[{ch_label}] Signal not executed: {result['reason']}")
        log.warning("[%s] Signal not executed: %s", ch_label, result["reason"])

    if channel == "ch2" and CH2F_ENABLED:
        _maybe_execute_ch2f(sig)


def _maybe_execute_ch2f(sig: ParsedSignal) -> None:
    """Shadow-execute on ch2f if the signal passes optimized filters."""
    # Regime-based filter: BEARISH→PE only, BULLISH→CE only, FLAT→both
    if _nifty_regime == "BEARISH" and sig.option_type != "PE":
        log.info("[CH2F] SKIP CE signal (regime BEARISH): %s %s %s", sig.symbol, int(sig.strike), sig.option_type)
        return
    if _nifty_regime == "BULLISH" and sig.option_type != "CE":
        log.info("[CH2F] SKIP PE signal (regime BULLISH): %s %s %s", sig.symbol, int(sig.strike), sig.option_type)
        return
    if _nifty_regime == "FLAT":
        log.info("[CH2F] FLAT regime — allowing %s: %s %s", sig.option_type, sig.symbol, int(sig.strike))

    from src.utils.market_calendar import now_ist
    hr = now_ist().hour
    if hr in CH2F_SKIP_HOURS:
        log.info("[CH2F] SKIP hour %d signal: %s %s %s", hr, sig.symbol, int(sig.strike), sig.option_type)
        return

    log.info("[CH2F] Executing filtered signal: %s %s %s", sig.symbol, int(sig.strike), sig.option_type)
    result = execute_signal(sig, channel="ch2f")
    if result["placed"]:
        _notify(
            f"*[CH2F] Filtered order placed*\n"
            f"{result['symbol']} x{result['qty']}\n"
            f"Entry: {result['entry']} | SL: {result['sl']} | "
            f"Target: {result['target']} | Floor: ₹{CH2F_PROFIT_FLOOR}"
        )
        log.info("[CH2F] Order placed: %s", result)
    else:
        log.info("[CH2F] Not executed: %s", result["reason"])


def parse_signal_ch2(text: str) -> ParsedSignal | None:
    """Parse Channel 2 (Shrivastav G free / @shrivistav) signal format.

    Handles both VIP format (with SL/targets) and free format (SL VIP → default 30% SL, 2× target).
    """
    global _ch2_pending, _ch2_pending_ts, _ch2_last_is_above
    text = text.strip()
    clean = text.replace("**", "")
    clean = re.sub(r'[\U0001F600-\U0001FAFF☀-➿❤️‍]+', ' ', clean).strip()

    if len(clean) < 5:
        return None

    upper = clean.upper()
    if any(skip in upper for skip in ("DISCLAIMER", "WATCH LIST", "IMPORTANT",
                                       "FAKE ALERT", "OFFER", "APPLICATION",
                                       "FOLLOW THIS", "PLS READ",
                                       "PERFORMANCE", "MEMBERS SEND",
                                       "CONGRATULATIONS", "ENTER AFTER BREAK",
                                       "CALL NO", "RESULT", "PROFIT BOOKED",
                                       "JOIN VIP", "PREMIUM", "CONTACT",
                                       "WHATSAPP", "T.ME/")):
        return None

    if re.fullmatch(r'\d+(?:\.\d+)?', clean):
        # Bare number — if there's a pending partial with no trigger, use as trigger
        if _ch2_pending and not _ch2_pending.get("trigger") and _time.time() - _ch2_pending_ts < 90:
            price = float(clean)
            if price > 10:
                sym = _ch2_pending["symbol"]
                strike = _ch2_pending["strike"]
                ot = _ch2_pending["opt_type"]
                sl = round(price * 0.70, 2)
                tgt1 = round(price * 2.0, 2)
                _ch2_last_is_above = _ch2_pending.get("is_above", False)
                _ch2_pending = None
                log.info("[CH2] Bare-number trigger for pending %s %s %s: price=%.0f sl=%.0f tgt=%.0f",
                         sym, strike, ot, price, sl, tgt1)
                return ParsedSignal(
                    action="BUY", symbol=sym, strike=strike, option_type=ot,
                    trigger_price=price, stop_loss=sl, targets=[tgt1],
                )
        return None

    if re.search(r'NOT\s+ACTIVE\s+AVOID', upper):
        _ch2_pending = None
        return None

    if re.search(r'WAIT\s+FOR\s+TRIGGER', upper):
        return None

    if "HAZING" in upper or "HEDGE" in upper:
        return None

    lines = [l.strip() for l in text.splitlines() if l.strip()]

    sym_match = _CH2_SYMBOL_RE.search(clean)
    entry_match = _CH2_ENTRY_RE.search(clean)
    tgt_match = _CH2_TGT_RE.search(clean)
    sl_match = _CH2_SL_RE.search(clean)

    has_symbol = sym_match is not None
    has_tgt = tgt_match is not None
    has_sl = sl_match is not None

    if has_symbol:
        raw_sym = sym_match.group(1).upper().strip()
        raw_sym = re.sub(r'\s+', ' ', raw_sym)
        if raw_sym == "BANK NIFTY":
            raw_sym = "BANKNIFTY"

        if raw_sym in _CH2_SKIP:
            return None

        strike = float(sym_match.group(2))
        opt_type = sym_match.group(3).upper()
        trigger = float(entry_match.group(1)) if entry_match else 0.0

        has_above = bool(re.search(r'\bABO(?:VE)?\b', upper))

        if has_tgt and has_sl:
            targets = _ch2_extract_targets(tgt_match)
            sl = _ch2_extract_sl(sl_match, trigger)
            if sl <= 0 or not targets:
                return None

            is_swing = (
                ("POSITIONAL" in upper)
                or ("HOLD WITH PATIENCE" in upper)
                or (re.search(r'\bSWING\b', upper) and not re.search(r'SWING\s+HIGH|SWING\s+LOW', upper))
            )
            if is_swing and "INTRA" not in upper:
                return None

            _ch2_last_is_above = has_above
            _ch2_pending = None
            return ParsedSignal(
                action="BUY",
                symbol=raw_sym,
                strike=strike,
                option_type=opt_type,
                trigger_price=trigger,
                stop_loss=sl,
                targets=targets,
            )
        elif "VIP" in upper and trigger > 0:
            sl = round(trigger * 0.70, 2)
            tgt1 = round(trigger * 2.0, 2)
            _ch2_last_is_above = has_above
            _ch2_pending = None
            log.info("[CH2] Free signal (SL VIP → defaults): %s %s %s trigger=%.0f sl=%.0f tgt=%.0f",
                     raw_sym, strike, opt_type, trigger, sl, tgt1)
            return ParsedSignal(
                action="BUY",
                symbol=raw_sym,
                strike=strike,
                option_type=opt_type,
                trigger_price=trigger,
                stop_loss=sl,
                targets=[tgt1],
            )
        else:
            _ch2_pending = {
                "symbol": raw_sym, "strike": strike, "opt_type": opt_type,
                "trigger": trigger, "is_above": has_above,
            }
            _ch2_pending_ts = _time.time()
            log.info("[CH2] Buffered partial signal: %s %s %s trigger=%.0f above=%s (waiting for TGT/SL)",
                     raw_sym, strike, opt_type, trigger, has_above)
            return None

    if not has_symbol and _ch2_pending:
        if _time.time() - _ch2_pending_ts > 120:
            _ch2_pending = None
            return None

        # Update entry if mentioned (e.g., "Try near 145", "Near 160 also")
        if entry_match and not _ch2_pending.get("trigger"):
            _ch2_pending["trigger"] = float(entry_match.group(1))
        if not entry_match and not _ch2_pending.get("trigger"):
            near_m = re.search(r'(?:try\s+)?near\s+(\d+)', upper)
            if near_m:
                _ch2_pending["trigger"] = float(near_m.group(1))

        # Store TGT in buffer if we got it
        if has_tgt and "targets" not in _ch2_pending:
            _ch2_pending["targets"] = _ch2_extract_targets(tgt_match)
            _ch2_pending["tgt_ts"] = _time.time()
            log.info("[CH2] Buffer updated with targets: %s", _ch2_pending["targets"][:3])

        # Store SL in buffer if we got it
        if has_sl and "sl" not in _ch2_pending:
            trigger = _ch2_pending.get("trigger", 0)
            _ch2_pending["sl"] = _ch2_extract_sl(sl_match, trigger)
            log.info("[CH2] Buffer updated with SL: %s", _ch2_pending["sl"])

        # "tight sl" → use 8% of entry as default SL
        if "TIGHT SL" in upper and "sl" not in _ch2_pending and _ch2_pending.get("trigger"):
            default_sl = round(_ch2_pending["trigger"] * 0.92)
            _ch2_pending["sl"] = default_sl
            log.info("[CH2] Buffer: tight SL → default %.0f", default_sl)

        # Try to complete: need at minimum targets + (SL or default)
        targets = _ch2_pending.get("targets")
        trigger = _ch2_pending.get("trigger", 0)
        sl = _ch2_pending.get("sl", 0)

        # If trigger is still 0 but we have targets, try LTP as trigger
        if targets and trigger <= 0:
            try:
                from src.broker.upstox_data import UpstoxData, load_cached_token
                _tok = load_cached_token()
                if _tok:
                    _ud = UpstoxData(access_token=_tok)
                    _sym = _ch2_pending["symbol"]
                    _strike = _ch2_pending["strike"]
                    _ot = _ch2_pending["opt_type"]
                    from src.broker.upstox_client import UpstoxClient
                    _uc = UpstoxClient()
                    _ikey = _uc.find_option(_sym, _strike, _ot)
                    if _ikey:
                        _ltp_d = _ud._get("/v2/market-quote/ltp",
                                          params={"instrument_key": _ikey}).get("data", {})
                        for _v in _ltp_d.values():
                            _lp = _v.get("last_price")
                            if _lp and _lp > 0:
                                trigger = float(_lp)
                                _ch2_pending["trigger"] = trigger
                                log.info("[CH2] No trigger in message — using LTP %.1f as entry", trigger)
                                break
            except Exception as _e:
                log.warning("[CH2] LTP lookup for trigger failed: %s", _e)

        if targets and trigger > 0:
            if sl <= 0:
                # Have TGT but no SL yet — wait for one more message unless buffer is old
                tgt_age = _time.time() - _ch2_pending.get("tgt_ts", _ch2_pending_ts)
                if tgt_age < 8:
                    return None  # give SL message a chance to arrive
                # Timeout — use default SL
                idx_syms = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}
                if _ch2_pending["symbol"] in idx_syms:
                    sl = round(trigger * 0.90)
                else:
                    sl = round(trigger * 0.85)
                log.info("[CH2] No explicit SL after wait — using default: %.0f (entry=%.0f)", sl, trigger)

            if sl > 0:
                _ch2_last_is_above = _ch2_pending.get("is_above", False)
                sig = ParsedSignal(
                    action="BUY",
                    symbol=_ch2_pending["symbol"],
                    strike=_ch2_pending["strike"],
                    option_type=_ch2_pending["opt_type"],
                    trigger_price=trigger,
                    stop_loss=sl,
                    targets=targets,
                )
                _ch2_pending = None
                return sig

    return None


def _ch2_extract_targets(tgt_match: re.Match) -> list[float]:
    raw = tgt_match.group(1)
    raw = re.sub(r'\bll\b', '/', raw)
    nums = re.findall(r'\d+(?:\.\d+)?', raw)
    return [float(n) for n in nums if float(n) > 0]


def _ch2_extract_sl(sl_match: re.Match, trigger: float) -> float:
    raw_val = sl_match.group(1).strip()
    is_points = sl_match.group(2) is not None

    if '-' in raw_val or '–' in raw_val:
        parts = re.split(r'[-–]', raw_val)
        sl_val = float(parts[0].strip())
    else:
        sl_val = float(raw_val)

    if is_points and trigger > 0:
        return trigger - sl_val
    if trigger > 0 and sl_val / trigger < 0.20:
        return trigger - sl_val
    return sl_val


# ---------------------------------------------------------------------------
# Channel 3 signal parser — BullRun Premium (SENSEX index options only)
# ---------------------------------------------------------------------------
def parse_signal_ch3(text: str) -> ParsedSignal | None:
    """Parse BullRun Premium format.

    Signal: SENSEX 76900 CE ABOVE 540 - 45  (shorthand: 540-545)
    Targets: TARGET 580 - 620 - 660++
    SL: SL 500
    Control messages (Trade Triggered, Target Achieved, DONE FOR THE DAY) → None.
    """
    clean = text.replace("**", "").replace("__", "").replace("*", "").strip()
    clean = re.sub(r'[^\x00-\x7F]+', ' ', clean).strip()
    clean = re.sub(r'\s+', ' ', clean)

    if len(clean) < 10:
        return None

    upper = clean.upper()

    if any(kw in upper for kw in (
        "TRIGGERED", "TARGET ACHIEVED", "TARGETS ACHIEVED", "DONE FOR THE DAY",
        "ADD WATCHLIST", "WATCHLIST", "PREMIUM PERFORMANCE",
    )):
        return None

    sym_m = re.search(r'(SENSEX|NIFTY|BANKNIFTY|BANK\s*NIFTY)\s+(\d+)\s*(CE|PE)', upper)
    if not sym_m:
        return None

    symbol_raw = sym_m.group(1).replace(" ", "")
    strike = float(sym_m.group(2))
    option_type = sym_m.group(3)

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
    )


# ---------------------------------------------------------------------------
# Scanner (ch5) — resolve ATM strike and execute
# ---------------------------------------------------------------------------
def _resolve_atm_strike(symbol: str, option_type: str) -> ParsedSignal | None:
    """Get the stock LTP, find nearest ATM strike, fetch option premium.

    Uses cached master data for eq_keys, strike steps, and option keys.
    Only makes 2 API calls: stock LTP + option LTP (down from 4+).
    """
    from src.broker.upstox_data import UpstoxData

    try:
        ud = UpstoxData()
        sym_upper = symbol.replace(" ", "").upper()

        # Step 1: get stock LTP — use cached eq_key
        upstox_key = config.UPSTOX_INDEX_KEYS.get(f"NSE:{sym_upper}")
        if not upstox_key:
            upstox_key = _cached_eq_keys.get(sym_upper, f"NSE_EQ|{sym_upper}")

        ltp_data = ud._get("/v2/market-quote/ltp",
                           params={"instrument_key": upstox_key}).get("data", {})
        stock_ltp = None
        for item in ltp_data.values():
            stock_ltp = item.get("last_price")
            break
        if not stock_ltp or stock_ltp <= 0:
            log.warning("[ATM] Could not get LTP for %s", symbol)
            return None

        # Step 2: find ATM strike — use cached strike step
        strike_step = _cached_strike_steps.get(sym_upper, 50)
        atm_strike = round(stock_ltp / strike_step) * strike_step

        # Step 3: get option key from cached option_keys (no API call)
        sym_options = _cached_option_keys.get(sym_upper, {})
        opt_info = None
        for off in [0, strike_step, -strike_step, 2*strike_step, -2*strike_step]:
            s = atm_strike + off
            info = sym_options.get(s, {}).get(option_type)
            if info:
                opt_info = info
                if off == 0:
                    break  # prefer exact ATM

        if not opt_info:
            log.warning("[ATM] No cached option key for %s %s %s", symbol, atm_strike, option_type)
            # Fallback to old method
            from src.broker.upstox_client import UpstoxClient
            uc = UpstoxClient()
            opt, lot_size = _resolve_channel_option(uc, symbol, atm_strike, option_type)
            if opt is None:
                return None
            opt_key = opt.get("instrument_key") or opt.get("instrument_token", "")
        else:
            opt_key = opt_info["key"]

        # Step 4: get option premium LTP (1 API call)
        opt_ltp_data = ud._get("/v2/market-quote/ltp",
                               params={"instrument_key": opt_key}).get("data", {})
        premium = None
        for item in opt_ltp_data.values():
            premium = item.get("last_price")
            break
        if not premium or premium <= 0:
            log.warning("[ATM] Could not get premium for %s %s %s", symbol, atm_strike, option_type)
            return None

        sl = round(premium * (1 - SCANNER_SL_PCT), 2)
        target = round(premium * SCANNER_TARGET_MULT, 2)

        log.info("[ATM] Resolved: %s LTP=%.2f → strike=%d %s premium=%.2f SL=%.2f TGT=%.2f",
                 symbol, stock_ltp, atm_strike, option_type, premium, sl, target)

        return ParsedSignal(
            action="BUY",
            symbol=symbol,
            strike=atm_strike,
            option_type=option_type,
            trigger_price=premium,
            stop_loss=sl,
            targets=[target],
        )
    except Exception as exc:
        log.error("[ATM] Resolution failed for %s: %s", symbol, exc)
        return None


async def _run_scanner_once():
    """Run the market scanner and auto-execute top signals as ch5."""
    from src.signals.market_scanner import MarketScanner
    from src.broker.upstox_data import load_cached_token

    log.info("[CH5] Scanner starting...")

    token = load_cached_token()
    if not token:
        log.error("[CH5] No valid Upstox token — scanner cannot resolve ATM strikes")
        _notify("*[CH5] Scanner SKIPPED* — No Upstox token for today. Cannot resolve option strikes.")
        return

    _notify("*[CH5] Scanner running — scanning for signals...*")

    try:
        scanner = MarketScanner()
        signals = scanner.scan()
    except Exception as exc:
        log.error("[CH5] Scanner failed: %s", exc, exc_info=True)
        _notify(f"[CH5] Scanner error: {exc}")
        return

    if not signals:
        log.info("[CH5] No signals found")
        _notify("[CH5] No signals found today")
        return

    qualified = [s for s in signals if s.confidence >= SCANNER_MIN_CONFIDENCE]
    if not qualified:
        log.info("[CH5] No signals above confidence threshold (%d)", SCANNER_MIN_CONFIDENCE)
        _notify(f"[CH5] {len(signals)} signals found but none above {SCANNER_MIN_CONFIDENCE} confidence")
        return

    top = qualified[:SCANNER_MAX_TRADES]
    summary_lines = []
    executed = 0

    for scan_sig in top:
        log.info("[CH5] Processing: %s %s (confidence=%d, strategy=%s)",
                 scan_sig.symbol, scan_sig.option_type, scan_sig.confidence, scan_sig.strategy)

        parsed = _resolve_atm_strike(scan_sig.symbol, scan_sig.option_type)
        if parsed is None:
            summary_lines.append(f"SKIP {scan_sig.symbol} {scan_sig.option_type} — could not resolve ATM")
            continue

        result = execute_signal(parsed, channel="ch5", max_lots=1)
        if result["placed"]:
            executed += 1
            reasons_str = "; ".join(scan_sig.reasons[:3])
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"(confidence {scan_sig.confidence}, {scan_sig.strategy})"
            )
            _notify(
                f"*[CH5] Auto-trade placed*\n"
                f"{result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Target: {result['target']}\n"
                f"Confidence: {scan_sig.confidence}/100 | Strategy: {scan_sig.strategy}\n"
                f"Reasons: {reasons_str}"
            )
        else:
            summary_lines.append(f"FAIL {scan_sig.symbol} {scan_sig.option_type} — {result['reason']}")

    summary = "\n".join(summary_lines)
    log.info("[CH5] Scanner done: %d/%d executed\n%s", executed, len(top), summary)
    _notify(f"*[CH5] Scanner complete: {executed}/{len(top)} trades placed*\n{summary}")


# ---------------------------------------------------------------------------
# Parallel candle fetch helper
# ---------------------------------------------------------------------------
async def _parallel_fetch_candles(ud, sym_key_pairs, from_dt, to_dt, interval,
                                  batch_size=5, label=""):
    """Fetch candles for many symbols in parallel using thread pool.
    Returns dict {symbol: candles_list (non-empty only)}.
    batch_size kept small (5) to avoid Upstox/Cloudflare 429 rate limits.
    Each call hits 2 endpoints (historical + intraday), so 5 workers = 10 reqs."""
    import asyncio
    import time as _pt
    from concurrent.futures import ThreadPoolExecutor

    results = {}
    empty_count = 0
    rate_limited = False

    def _fetch_one(sym, inst_key):
        nonlocal rate_limited
        for attempt in range(3):
            try:
                candles = ud.historical_data(inst_key, from_dt, to_dt, interval)
                if candles:
                    return sym, candles
                _pt.sleep(0.5 * (attempt + 1))
            except Exception as exc:
                if "429" in str(exc) or "rate_limited" in str(exc):
                    rate_limited = True
                    _pt.sleep(5.0 * (attempt + 1))
                else:
                    _pt.sleep(1.0 * (attempt + 1))
        return sym, None

    loop = asyncio.get_event_loop()
    for i in range(0, len(sym_key_pairs), batch_size):
        if rate_limited:
            await asyncio.sleep(10.0)
            rate_limited = False
        batch = sym_key_pairs[i:i + batch_size]
        with ThreadPoolExecutor(max_workers=batch_size) as pool:
            futures = [
                loop.run_in_executor(pool, _fetch_one, sym, key)
                for sym, key in batch
            ]
            batch_results = await asyncio.gather(*futures)
        for sym, candles in batch_results:
            if candles:
                results[sym] = candles
            else:
                empty_count += 1
        if i + batch_size < len(sym_key_pairs):
            await asyncio.sleep(0.3)
    if label:
        log.info("[%s] Parallel fetch done: %d/%d ok, %d empty",
                 label, len(results), len(sym_key_pairs), empty_count)
    return results


# ---------------------------------------------------------------------------
# OEH Early List — 1-min candle scan at 09:16, list only (no trades)
# ---------------------------------------------------------------------------
async def _run_oeh_list():
    """Scan OEH universe at 9:16 using the first 1-min candle, send list only."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token

    IST = ZoneInfo(config.TIMEZONE)
    log.info("[OEH-LIST] Early scan starting (1-min candle)...")

    try:
        await _ensure_master_loaded()
    except Exception as exc:
        log.error("[OEH-LIST] Master load failed: %s", exc)
        _notify(f"[OEH] Early list error: {exc}")
        return

    token = load_cached_token()
    if not token:
        log.error("[OEH-LIST] No Upstox token")
        _notify("*[OEH] Early list SKIPPED* — No Upstox token.")
        return

    ud = UpstoxData(access_token=token)
    eq_keys = _cached_eq_keys

    today = datetime.now(IST).date()
    from_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    to_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=16)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in OEH_UNIVERSE
        if sym not in OEH_BLOCKLIST and sym in eq_keys
    ]

    all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, from_dt, to_dt, "1minute",
                                                batch_size=20, label="OEH-LIST")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 1:
            continue
        open_price = candles[0]["open"]
        if open_price <= 0:
            continue
        max_high = candles[0]["high"]
        if max_high > open_price + OEH_TOLERANCE:
            continue
        entry_price = candles[0]["close"]
        drop_pct = (open_price - entry_price) / open_price * 100
        if drop_pct < OEH_MIN_DROP_PCT:
            continue
        candidates.append({
            "symbol": sym, "open": open_price, "close": entry_price,
            "high": max_high, "drop_pct": drop_pct,
        })

    candidates.sort(key=lambda x: x["drop_pct"], reverse=True)

    if not candidates:
        _notify(f"📋 *[OEH] No Open=High stocks at 9:16* (scanned {scanned})")
        log.info("[OEH-LIST] No candidates (scanned %d)", scanned)
        return

    lines = [f"📋 *[OEH] Open=High Stocks — {today.strftime('%d %b %Y')}*", ""]
    for i, c in enumerate(candidates, 1):
        lines.append(
            f"{i}. *{c['symbol']}* — Open {c['open']:.2f}, "
            f"CMP {c['close']:.2f} (↓{c['drop_pct']:.1f}%)"
        )
    lines.append(f"\nScanned {scanned} stocks, {len(candidates)} OEH candidates")
    lines.append("_(1-min candle — early detection, verify at 9:20)_")

    msg = "\n".join(lines)
    _notify(msg)
    log.info("[OEH-LIST] Sent %d candidates:\n%s", len(candidates), msg)


# ---------------------------------------------------------------------------
# OEH Scanner — Open=High bearish signal scanner
# ---------------------------------------------------------------------------
async def _run_oeh_scan():
    """Scan F&O universe at 9:30 AM for OEH (Open=High) stocks, buy PEs."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token

    IST = ZoneInfo(config.TIMEZONE)
    if not mc.is_market_open():
        log.info("[OEH] Market not open, skipping scan")
        return
    log.info("[OEH] Scanner starting...")

    if _oeh_daily_cap_hit():
        log.info("[OEH] Daily cap already hit (pnl=₹%.0f), skipping scan", _oeh_daily_pnl)
        _notify(f"*[OEH] Scan skipped* — daily cap hit (PnL: ₹{_oeh_daily_pnl:,.0f})")
        return

    token = load_cached_token()
    if not token:
        log.error("[OEH] No valid Upstox token — scanner cannot run")
        _notify("*[OEH] Scanner SKIPPED* — No Upstox token for today.")
        return

    _notify("*[OEH] Scanning for Open=High stocks...*")

    try:
        await _ensure_master_loaded()
    except Exception as exc:
        log.error("[OEH] Failed to load instrument master: %s", exc)
        _notify(f"[OEH] Scanner error: {exc}")
        return

    ud = UpstoxData(access_token=token)
    eq_keys = _cached_eq_keys
    lot_sizes = _cached_lot_sizes

    today = datetime.now(IST).date()
    from_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    to_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=25)

    # NIFTY trend filter: skip if NIFTY is green (bullish day)
    nifty_key = config.UPSTOX_INDEX_KEYS.get("NSE:NIFTY 50")
    if nifty_key:
        try:
            nifty_candles = ud.historical_data(nifty_key, from_dt, to_dt, "5minute")
            if nifty_candles and len(nifty_candles) >= 1:
                nifty_open = nifty_candles[0]["open"]
                nifty_close = nifty_candles[0]["close"]
                if nifty_close > nifty_open:
                    log.info("[OEH] NIFTY is green (open=%.1f close=%.1f) — proceeding anyway (floor strategy)",
                             nifty_open, nifty_close)
                    _notify(f"[OEH] NIFTY is green at 9:20 "
                            f"(open={nifty_open:.1f} → {nifty_close:.1f}). "
                            f"Proceeding — floor strategy handles green days.")
                log.info("[OEH] NIFTY is red (open=%.1f close=%.1f) — proceeding with scan",
                         nifty_open, nifty_close)
        except Exception as exc:
            log.warning("[OEH] Could not fetch NIFTY data, proceeding anyway: %s", exc)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in OEH_UNIVERSE
        if sym not in OEH_BLOCKLIST and sym in eq_keys
    ]

    # --- FAST PRE-FILTER: bulk OHLC in 1-2 API calls ---
    all_eq_keys = [key for _, key in sym_key_pairs]
    key_to_sym = {key: sym for sym, key in sym_key_pairs}
    try:
        bulk_ohlc = ud.market_quote_ohlc(all_eq_keys)
    except Exception as exc:
        log.warning("[OEH] Bulk OHLC failed (%s), falling back to candle fetch", exc)
        bulk_ohlc = {}

    if bulk_ohlc:
        pre_filtered = []
        for key, ohlc in bulk_ohlc.items():
            sym = key_to_sym.get(key)
            if not sym:
                continue
            opn, high = ohlc["open"], ohlc["high"]
            if opn <= 0:
                continue
            if high > opn + OEH_TOLERANCE:
                continue
            ltp = ohlc["ltp"] or ohlc["close"]
            drop_pct = (opn - ltp) / opn * 100
            if drop_pct < OEH_MIN_DROP_PCT:
                continue
            pre_filtered.append((sym, eq_keys[sym]))
        log.info("[OEH] Bulk OHLC pre-filter: %d/%d pass OEH criteria",
                 len(pre_filtered), len(sym_key_pairs))
        fetch_pairs = pre_filtered
    else:
        fetch_pairs = sym_key_pairs

    all_candles = await _parallel_fetch_candles(ud, fetch_pairs, from_dt, to_dt, "5minute",
                                                batch_size=20, label="OEH")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 1:
            continue
        open_price = candles[0]["open"]
        if open_price <= 0:
            continue
        max_high = candles[0]["high"]
        if max_high > open_price + OEH_TOLERANCE:
            continue
        entry_price = candles[0]["close"]
        drop_pct = (open_price - entry_price) / open_price * 100
        if drop_pct < OEH_MIN_DROP_PCT:
            continue
        candidates.append({
            "symbol": sym, "open": open_price, "entry": entry_price,
            "max_high": max_high, "drop_pct": drop_pct,
        })

    log.info("[OEH] Scanned %d stocks, found %d OEH candidates (blocked %d)",
             scanned, len(candidates), len(OEH_BLOCKLIST))

    if not candidates:
        _notify(f"[OEH] No OEH candidates found today (scanned {scanned} stocks)")
        return

    candidates.sort(key=lambda x: x["drop_pct"], reverse=True)

    # Reset capital pool when no trades are active (all closed/freed)
    if not _oeh_capital_locked:
        _oeh_init_capital()

    # Guardrail: time cutoff
    from zoneinfo import ZoneInfo
    _now_ist = datetime.now(ZoneInfo(config.TIMEZONE))
    _cutoff_h, _cutoff_m = map(int, OEH_TIME_CUTOFF.split(":"))
    if _now_ist.hour > _cutoff_h or (_now_ist.hour == _cutoff_h and _now_ist.minute > _cutoff_m):
        log.info("[OEH] Past time cutoff %s, skipping scan", OEH_TIME_CUTOFF)
        return

    summary_lines = []
    executed = 0
    skipped_capital = 0
    skipped_guardrail = 0

    for c in candidates:
        if _oeh_daily_cap_hit():
            log.info("[OEH] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _oeh_daily_pnl)
            break
        if _oeh_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]

        # Guardrail: per-stock entry limit
        if _oeh_sym_entry_count.get(sym, 0) >= OEH_MAX_ENTRIES_PER_SYM:
            skipped_guardrail += 1
            continue

        # Guardrail: SL cooldown
        if OEH_SL_COOLDOWN and sym in _oeh_sl_blocked:
            skipped_guardrail += 1
            continue

        parsed = _resolve_atm_strike(sym, "PE")
        if parsed is None:
            summary_lines.append(f"SKIP {sym} PE — could not resolve ATM")
            continue

        oeh_lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - OEH_SL_PCT)
        sl_cap_price = parsed.trigger_price - (OEH_MAX_SL / oeh_lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * oeh_lot
        if trade_capital > _oeh_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel="oeh", max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _oeh_allocate(result["trade_id"], actual_capital)
            _oeh_sym_entry_count[sym] = _oeh_sym_entry_count.get(sym, 0) + 1
            executed += 1
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"(OEH drop={c['drop_pct']:.1f}%) [cap: ₹{_oeh_capital_avail:,.0f}]"
            )
            _notify(
                f"*[OEH] Trade #{executed}*\n"
                f"{result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_oeh_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} PE — {result['reason']}")

    summary = "\n".join(summary_lines[:20])
    log.info("[OEH] Scan done: %d executed, %d skipped (capital), %d skipped (guardrail)\n%s",
             executed, skipped_capital, skipped_guardrail, summary)
    _notify(
        f"*[OEH] Scan complete: {executed} trades placed*\n"
        f"Candidates: {len(candidates)} | Skipped (capital): {skipped_capital}\n"
        f"Capital remaining: ₹{_oeh_capital_avail:,.0f}\n{summary[:500]}"
    )


# ---------------------------------------------------------------------------
# ORB (Opening Range Breakout) scanner
# ---------------------------------------------------------------------------
async def _run_orb_scan():
    """Scan F&O universe for ORB breakouts after first 5-min candle."""
    global _orb_daily_trade_count
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token, _expiry_to_date

    IST = ZoneInfo(config.TIMEZONE)
    if not mc.is_market_open():
        log.info("[ORB] Market not open, skipping scan")
        return
    log.info("[ORB] Scanner starting...")

    if _orb_daily_cap_hit():
        log.info("[ORB] Daily cap already hit (pnl=₹%.0f), skipping scan", _orb_daily_pnl)
        _notify(f"*[ORB] Scan skipped* — daily cap hit (PnL: ₹{_orb_daily_pnl:,.0f})")
        return

    token = load_cached_token()
    if not token:
        log.error("[ORB] No valid Upstox token")
        _notify("*[ORB] Scanner SKIPPED* — No Upstox token.")
        return

    _notify("*[ORB] Scanning for Opening Range Breakouts...*")

    try:
        master = await _ensure_master_loaded()
    except Exception as exc:
        log.error("[ORB] Failed to load instrument master: %s", exc)
        _notify(f"[ORB] Scanner error: {exc}")
        return

    ud = UpstoxData(access_token=token)
    eq_keys = _cached_eq_keys
    lot_sizes = _cached_lot_sizes

    # Build option master from cached master
    opt_master = {}
    for inst in (_cached_master or []):
        if inst.get("segment") != "NSE_FO":
            continue
        itype = (inst.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        tsym = (inst.get("trading_symbol") or "").upper()
        base = re.match(r'^([A-Z&]+)', tsym)
        if not base:
            continue
        sym_name = base.group(1)
        strike_val = float(inst.get("strike_price", 0))
        ed = _expiry_to_date(inst.get("expiry"))
        if ed and strike_val > 0:
            opt_master[(sym_name, ed, strike_val, itype)] = inst.get("instrument_key")
            ls = int(inst.get("lot_size") or 0)
            if ls > 0:
                lot_sizes[sym_name] = ls

    today = datetime.now(IST).date()
    full_from = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    full_to = datetime.combine(today, datetime.min.time()).replace(hour=15, minute=30)

    # Phase 0: Bulk OHLC pre-filter — skip stocks with negligible day range
    sym_key_pairs_all = [
        (sym, eq_keys[sym]) for sym in ORB_UNIVERSE
        if sym not in ORB_BLOCKLIST and sym in eq_keys
    ]
    ikeys = [k for _, k in sym_key_pairs_all]
    key_to_sym = {k: s for s, k in sym_key_pairs_all}
    try:
        ohlc_data = ud.market_quote_ohlc(ikeys)
    except Exception as exc:
        log.warning("[ORB] Bulk OHLC failed (%s), proceeding with all stocks", exc)
        ohlc_data = {}

    if ohlc_data:
        sym_key_pairs = []
        for sym, ikey in sym_key_pairs_all:
            q = ohlc_data.get(ikey)
            if not q or q["open"] <= 0:
                continue
            day_range_pct = (q["high"] - q["low"]) / q["open"] * 100
            if day_range_pct < 0.2:
                continue
            sym_key_pairs.append((sym, ikey))
        log.info("[ORB] Bulk OHLC pre-filter: %d/%d pass", len(sym_key_pairs), len(sym_key_pairs_all))
    else:
        sym_key_pairs = sym_key_pairs_all

    # Phase 1: Fetch 5-min candles in parallel, identify opening ranges and breakouts
    all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, full_from, full_to, "5minute",
                                                batch_size=20, label="ORB")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 3:
            continue

        range_high = candles[0]["high"]
        range_low = candles[0]["low"]
        range_open = candles[0]["open"]
        if range_open <= 0:
            continue

        range_pct = (range_high - range_low) / range_open * 100
        if range_pct < ORB_MIN_RANGE_PCT or range_pct > ORB_MAX_RANGE_PCT:
            continue

        for dc in candles[1:]:
            t = str(dc.get("date", dc.get("timestamp", "")))
            if dc["high"] > range_high:
                candidates.append({
                    "symbol": sym, "direction": "bullish",
                    "range_pct": range_pct, "breakout_time": t,
                    "breakout_price": dc["close"],
                })
                break
            elif dc["low"] < range_low:
                candidates.append({
                    "symbol": sym, "direction": "bearish",
                    "range_pct": range_pct, "breakout_time": t,
                    "breakout_price": dc["close"],
                })
                break

    log.info("[ORB] Scanned %d stocks, found %d breakouts", scanned, len(candidates))

    if not candidates:
        _notify(f"[ORB] No breakouts found (scanned {scanned} stocks)")
        return

    # Sort by range_pct descending (strongest ranges first)
    candidates.sort(key=lambda x: x["range_pct"], reverse=True)

    # NIFTY regime filter — FLAT = both sides allowed
    regime = await _detect_nifty_regime()
    skipped_regime = 0
    if regime == "BEARISH":
        before = len(candidates)
        candidates = [c for c in candidates if c["direction"] != "bullish"]
        skipped_regime = before - len(candidates)
        if skipped_regime:
            log.info("[ORB] NIFTY BEARISH — skipped %d bullish(CE) candidates", skipped_regime)
    elif regime == "BULLISH":
        before = len(candidates)
        candidates = [c for c in candidates if c["direction"] != "bearish"]
        skipped_regime = before - len(candidates)
        if skipped_regime:
            log.info("[ORB] NIFTY BULLISH — skipped %d bearish(PE) candidates", skipped_regime)
    elif regime == "FLAT":
        log.info("[ORB] NIFTY FLAT — allowing both CE and PE candidates")

    if not candidates:
        _notify(f"[ORB] No breakouts after regime filter (regime={regime}, skipped {skipped_regime})")
        return

    # Initialize capital pool (only on first scan of the day, not rescans)
    if not _orb_capital_locked:
        _orb_init_capital()

    # Guardrail: time cutoff
    from zoneinfo import ZoneInfo
    _now_ist = datetime.now(ZoneInfo(config.TIMEZONE))
    _cutoff_h, _cutoff_m = map(int, ORB_TIME_CUTOFF.split(":"))
    if _now_ist.hour > _cutoff_h or (_now_ist.hour == _cutoff_h and _now_ist.minute > _cutoff_m):
        log.info("[ORB] Past time cutoff %s, skipping scan", ORB_TIME_CUTOFF)
        return

    summary_lines = []
    executed = 0
    skipped_capital = 0
    skipped_guardrail = 0

    for c in candidates:
        if _orb_daily_cap_hit():
            log.info("[ORB] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _orb_daily_pnl)
            break
        if _orb_daily_trade_count >= ORB_MAX_TRADES_PER_DAY:
            log.info("[ORB] Daily trade cap reached (%d)", ORB_MAX_TRADES_PER_DAY)
            break
        if _orb_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]

        # Guardrail: per-stock entry limit
        if _orb_sym_entry_count.get(sym, 0) >= ORB_MAX_ENTRIES_PER_SYM:
            skipped_guardrail += 1
            continue

        # Guardrail: SL cooldown
        if ORB_SL_COOLDOWN and sym in _orb_sl_blocked:
            skipped_guardrail += 1
            continue

        opt_type = "CE" if c["direction"] == "bullish" else "PE"
        orb_channel = "orb_ce" if opt_type == "CE" else "orb_pe"

        parsed = _resolve_atm_strike(sym, opt_type)
        if parsed is None:
            continue

        orb_lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - ORB_SL_PCT)
        sl_cap_price = parsed.trigger_price - (ORB_MAX_SL_RS / orb_lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * orb_lot
        if trade_capital > _orb_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel=orb_channel, max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _orb_allocate(result["trade_id"], actual_capital)
            _orb_sym_entry_count[sym] = _orb_sym_entry_count.get(sym, 0) + 1
            _orb_daily_trade_count += 1
            executed += 1
            dir_tag = "▲" if c["direction"] == "bullish" else "▼"
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"({dir_tag} rng={c['range_pct']:.1f}%) [cap: ₹{_orb_capital_avail:,.0f}]"
            )
            _notify(
                f"*[{orb_channel.upper()}] Trade #{executed}*\n"
                f"{dir_tag} {result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_orb_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} {opt_type} — {result['reason']}")

    summary = "\n".join(summary_lines[:20])  # limit summary to 20 lines
    log.info("[ORB] Scan done: %d executed, %d skipped (capital), %d skipped (guardrail)\n%s",
             executed, skipped_capital, skipped_guardrail, summary)
    _notify(
        f"*[ORB] Scan complete*\n"
        f"Executed: {executed} | Skipped (capital): {skipped_capital}\n"
        f"Breakouts: {len(candidates)} | Capital remaining: ₹{_orb_capital_avail:,.0f}\n"
        f"{''.join(summary_lines[:10])}"
    )


# ---------------------------------------------------------------------------
# PDH/PDL Breakout scanner
# ---------------------------------------------------------------------------
async def _run_pdhl_scan():
    """Scan F&O universe for previous-day high/low breakouts."""
    import re
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token, _expiry_to_date

    IST = ZoneInfo(config.TIMEZONE)
    if not mc.is_market_open():
        log.info("[PDHL] Market not open, skipping scan")
        return
    log.info("[PDHL] Scanner starting...")

    if _pdhl_daily_cap_hit():
        log.info("[PDHL] Daily cap already hit (pnl=₹%.0f), skipping scan", _pdhl_daily_pnl)
        _notify(f"*[PDHL] Scan skipped* — daily cap hit (PnL: ₹{_pdhl_daily_pnl:,.0f})")
        return

    token = load_cached_token()
    if not token:
        log.error("[PDHL] No valid Upstox token")
        _notify("*[PDHL] Scanner SKIPPED* — No Upstox token.")
        return

    _notify("*[PDHL] Scanning for Previous Day High/Low Breakouts...*")

    try:
        ud = UpstoxData(access_token=token)
        master = ud._load_master()
    except Exception as exc:
        log.error("[PDHL] Failed to load instrument master: %s", exc)
        _notify(f"[PDHL] Scanner error: {exc}")
        return

    eq_keys = {}
    for inst in master:
        if inst.get("segment") == "NSE_EQ":
            tsym = (inst.get("trading_symbol") or "").upper()
            if tsym:
                eq_keys[tsym] = inst.get("instrument_key")

    global PDHL_UNIVERSE
    if not PDHL_UNIVERSE:
        PDHL_UNIVERSE = _build_fno_universe(master)
        log.info("[PDHL] Built F&O universe: %d stocks", len(PDHL_UNIVERSE))

    lot_sizes = {}
    for inst in master:
        if inst.get("segment") != "NSE_FO":
            continue
        itype = (inst.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        tsym = (inst.get("trading_symbol") or "").upper()
        base = re.match(r'^([A-Z&]+)', tsym)
        if not base:
            continue
        ls = int(inst.get("lot_size") or 0)
        if ls > 0:
            lot_sizes[base.group(1)] = ls

    today = datetime.now(IST).date()
    prev_day = today - timedelta(days=1)
    while prev_day.weekday() >= 5:
        prev_day -= timedelta(days=1)

    prev_from = datetime.combine(prev_day, datetime.min.time()).replace(hour=9, minute=15)
    prev_to = datetime.combine(prev_day, datetime.min.time()).replace(hour=15, minute=30)
    today_from = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    today_to = datetime.combine(today, datetime.min.time()).replace(hour=15, minute=30)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in PDHL_UNIVERSE
        if sym not in PDHL_BLOCKLIST and sym in eq_keys
    ]

    # Fetch prev day candles in parallel
    prev_candles_all = await _parallel_fetch_candles(ud, sym_key_pairs, prev_from, prev_to, "day",
                                                     batch_size=20, label="PDHL-prev")

    # Build PDH/PDL map and filter to stocks that have prev day data
    pdhl_map = {}
    today_pairs = []
    for sym, candles in prev_candles_all.items():
        if not candles:
            continue
        pdh = candles[0]["high"]
        pdl = candles[0]["low"]
        if pdh <= 0 or pdl <= 0 or pdh <= pdl:
            continue
        pdhl_map[sym] = (pdh, pdl)
        inst_key = eq_keys.get(sym)
        if inst_key:
            today_pairs.append((sym, inst_key))

    # Fetch today's candles in parallel
    today_candles_all = await _parallel_fetch_candles(ud, today_pairs, today_from, today_to, "5minute",
                                                      batch_size=20, label="PDHL-today")

    candidates = []
    scanned = len(today_candles_all)

    for sym, today_candles in today_candles_all.items():
        if not today_candles:
            continue
        pdh, pdl = pdhl_map[sym]
        for dc in today_candles:
            if dc["close"] > pdh:
                candidates.append({
                    "symbol": sym, "direction": "bullish",
                    "pdh": pdh, "pdl": pdl, "breakout_price": dc["close"],
                })
                break
            elif dc["close"] < pdl:
                candidates.append({
                    "symbol": sym, "direction": "bearish",
                    "pdh": pdh, "pdl": pdl, "breakout_price": dc["close"],
                })
                break

    log.info("[PDHL] Scanned %d stocks, found %d breakouts", scanned, len(candidates))

    if not candidates:
        _notify(f"[PDHL] No breakouts found (scanned {scanned} stocks)")
        return

    if _pdhl_capital_avail <= 0 and not _pdhl_capital_locked:
        _pdhl_init_capital()

    summary_lines = []
    executed = 0
    skipped_capital = 0

    for c in candidates:
        if _pdhl_daily_cap_hit():
            log.info("[PDHL] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _pdhl_daily_pnl)
            break
        if _pdhl_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]
        opt_type = "CE" if c["direction"] == "bullish" else "PE"

        parsed = _resolve_atm_strike(sym, opt_type)
        if parsed is None:
            continue

        lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - PDHL_SL_PCT)
        sl_cap_price = parsed.trigger_price - (PDHL_MAX_SL_RS / lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * lot
        if trade_capital > _pdhl_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel="pdhl", max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _pdhl_allocate(result["trade_id"], actual_capital)
            executed += 1
            dir_tag = "▲" if c["direction"] == "bullish" else "▼"
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"({dir_tag} PDH={c['pdh']:.0f} PDL={c['pdl']:.0f}) [cap: ₹{_pdhl_capital_avail:,.0f}]"
            )
            _notify(
                f"*[PDHL] Trade #{executed}*\n"
                f"{dir_tag} {result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"PDH: {c['pdh']:.2f} | PDL: {c['pdl']:.2f}\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_pdhl_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} {opt_type} — {result['reason']}")

    log.info("[PDHL] Scan done: %d executed, %d skipped (capital)", executed, skipped_capital)
    _notify(
        f"*[PDHL] Scan complete*\n"
        f"Executed: {executed} | Skipped (capital): {skipped_capital}\n"
        f"Breakouts: {len(candidates)} | Capital remaining: ₹{_pdhl_capital_avail:,.0f}\n"
        f"Daily PnL: ₹{_pdhl_daily_pnl:,.0f}"
    )


# ---------------------------------------------------------------------------
# ORF (Opening Range Fade) scanner
# ---------------------------------------------------------------------------
async def _run_orf_scan():
    """Scan F&O universe for failed ORB breakouts that fade back into range."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token, _expiry_to_date

    IST = ZoneInfo(config.TIMEZONE)
    if not mc.is_market_open():
        log.info("[ORF] Market not open, skipping scan")
        return
    log.info("[ORF] Scanner starting...")

    if _orf_daily_cap_hit():
        log.info("[ORF] Daily cap already hit (pnl=₹%.0f), skipping scan", _orf_daily_pnl)
        _notify(f"*[ORF] Scan skipped* — daily cap hit (PnL: ₹{_orf_daily_pnl:,.0f})")
        return

    token = load_cached_token()
    if not token:
        log.error("[ORF] No valid Upstox token")
        _notify("*[ORF] Scanner SKIPPED* — No Upstox token.")
        return

    _notify("*[ORF] Scanning for Opening Range Fade signals...*")

    try:
        ud = UpstoxData(access_token=token)
        master = ud._load_master()
    except Exception as exc:
        log.error("[ORF] Failed to load instrument master: %s", exc)
        _notify(f"[ORF] Scanner error: {exc}")
        return

    eq_keys = {}
    for inst in master:
        if inst.get("segment") == "NSE_EQ":
            tsym = (inst.get("trading_symbol") or "").upper()
            if tsym:
                eq_keys[tsym] = inst.get("instrument_key")

    global ORF_UNIVERSE
    if not ORF_UNIVERSE:
        ORF_UNIVERSE = _build_fno_universe(master)
        log.info("[ORF] Built F&O universe: %d stocks", len(ORF_UNIVERSE))

    lot_sizes = {}
    for inst in master:
        if inst.get("segment") != "NSE_FO":
            continue
        itype = (inst.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        tsym = (inst.get("trading_symbol") or "").upper()
        base = re.match(r'^([A-Z&]+)', tsym)
        if not base:
            continue
        ls = int(inst.get("lot_size") or 0)
        if ls > 0:
            lot_sizes[base.group(1)] = ls

    today = datetime.now(IST).date()
    full_from = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    full_to = datetime.combine(today, datetime.min.time()).replace(hour=15, minute=30)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in ORF_UNIVERSE
        if sym not in ORF_BLOCKLIST and sym in eq_keys
    ]

    all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, full_from, full_to, "1minute",
                                                batch_size=20, label="ORF")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 20:
            continue

        def _ct(c):
            ts = str(c.get("date", c.get("timestamp", "")))
            if "T" in ts:
                return ts.split("T")[1][:5]
            return ts[-8:-3] if len(ts) >= 8 else ts

        or_candles = [c for c in candles if _ct(c) < "09:20"]
        if len(or_candles) < 3:
            continue

        rh = max(c["high"] for c in or_candles)
        rl = min(c["low"] for c in or_candles)
        ro = or_candles[0]["open"]
        if ro <= 0 or rh <= rl:
            continue
        rp = (rh - rl) / ro * 100
        if rp < ORF_MIN_RANGE_PCT or rp > ORF_MAX_RANGE_PCT:
            continue

        breakout_min_up = rh * (1 + ORF_BREAKOUT_MIN_PCT / 100)
        breakout_min_dn = rl * (1 - ORF_BREAKOUT_MIN_PCT / 100)

        post_or = [c for c in candles if "09:20" <= _ct(c) <= "10:30"]

        breakout_type = None
        breakout_idx = None

        for i, cn in enumerate(post_or):
            if cn["high"] >= breakout_min_up:
                breakout_type = "up"
                breakout_idx = i
                break
            elif cn["low"] <= breakout_min_dn:
                breakout_type = "down"
                breakout_idx = i
                break

        if breakout_type is None:
            continue

        for j in range(breakout_idx + 1, min(breakout_idx + 1 + ORF_FADE_WINDOW, len(post_or))):
            cn = post_or[j]
            if breakout_type == "up" and cn["close"] < rh:
                candidates.append({
                    "symbol": sym, "direction": "bearish", "opt_type": "PE",
                    "breakout_price": cn["close"], "range_pct": rp,
                })
                break
            elif breakout_type == "down" and cn["close"] > rl:
                candidates.append({
                    "symbol": sym, "direction": "bullish", "opt_type": "CE",
                    "breakout_price": cn["close"], "range_pct": rp,
                })
                break

    log.info("[ORF] Scanned %d stocks, found %d fade signals", scanned, len(candidates))

    if not candidates:
        _notify(f"[ORF] No fade signals found (scanned {scanned} stocks)")
        return

    candidates.sort(key=lambda x: x["range_pct"], reverse=True)

    if _orf_capital_avail <= 0 and not _orf_capital_locked:
        _orf_init_capital()

    summary_lines = []
    executed = 0
    skipped_capital = 0

    for c in candidates:
        if _orf_daily_cap_hit():
            log.info("[ORF] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _orf_daily_pnl)
            break
        if _orf_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]
        opt_type = c["opt_type"]

        parsed = _resolve_atm_strike(sym, opt_type)
        if parsed is None:
            continue

        lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - ORF_SL_PCT)
        sl_cap_price = parsed.trigger_price - (ORF_MAX_SL_RS / lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * lot
        if trade_capital > _orf_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel="orf", max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _orf_allocate(result["trade_id"], actual_capital)
            executed += 1
            dir_tag = "▼" if c["direction"] == "bearish" else "▲"
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"({dir_tag} fade rng={c['range_pct']:.1f}%) [cap: ₹{_orf_capital_avail:,.0f}]"
            )
            _notify(
                f"*[ORF] Trade #{executed}*\n"
                f"{dir_tag} {result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_orf_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} {opt_type} — {result['reason']}")

    log.info("[ORF] Scan done: %d executed, %d skipped (capital)", executed, skipped_capital)
    _notify(
        f"*[ORF] Scan complete*\n"
        f"Executed: {executed} | Skipped (capital): {skipped_capital}\n"
        f"Fade signals: {len(candidates)} | Capital remaining: ₹{_orf_capital_avail:,.0f}\n"
        f"Daily PnL: ₹{_orf_daily_pnl:,.0f}"
    )


# ---------------------------------------------------------------------------
# AFT (Afternoon Momentum) scanner
# ---------------------------------------------------------------------------
async def _run_aft_scan():
    """Scan F&O universe for lunchtime range breakouts with volume confirmation."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token, _expiry_to_date

    IST = ZoneInfo(config.TIMEZONE)
    if not mc.is_market_open():
        log.info("[AFT] Market not open, skipping scan")
        return
    log.info("[AFT] Scanner starting...")

    if _aft_daily_cap_hit():
        log.info("[AFT] Daily cap already hit (pnl=₹%.0f), skipping scan", _aft_daily_pnl)
        _notify(f"*[AFT] Scan skipped* — daily cap hit (PnL: ₹{_aft_daily_pnl:,.0f})")
        return

    token = load_cached_token()
    if not token:
        log.error("[AFT] No valid Upstox token")
        _notify("*[AFT] Scanner SKIPPED* — No Upstox token.")
        return

    _notify("*[AFT] Scanning for Afternoon Momentum breakouts...*")

    try:
        ud = UpstoxData(access_token=token)
        master = ud._load_master()
    except Exception as exc:
        log.error("[AFT] Failed to load instrument master: %s", exc)
        _notify(f"[AFT] Scanner error: {exc}")
        return

    eq_keys = {}
    for inst in master:
        if inst.get("segment") == "NSE_EQ":
            tsym = (inst.get("trading_symbol") or "").upper()
            if tsym:
                eq_keys[tsym] = inst.get("instrument_key")

    global AFT_UNIVERSE
    if not AFT_UNIVERSE:
        AFT_UNIVERSE = _build_fno_universe(master)
        log.info("[AFT] Built F&O universe: %d stocks", len(AFT_UNIVERSE))

    lot_sizes = {}
    for inst in master:
        if inst.get("segment") != "NSE_FO":
            continue
        itype = (inst.get("instrument_type") or "").upper()
        if itype not in ("CE", "PE"):
            continue
        tsym = (inst.get("trading_symbol") or "").upper()
        base = re.match(r'^([A-Z&]+)', tsym)
        if not base:
            continue
        ls = int(inst.get("lot_size") or 0)
        if ls > 0:
            lot_sizes[base.group(1)] = ls

    today = datetime.now(IST).date()
    full_from = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    full_to = datetime.combine(today, datetime.min.time()).replace(hour=15, minute=30)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in AFT_UNIVERSE
        if sym not in AFT_BLOCKLIST and sym in eq_keys
    ]

    all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, full_from, full_to, "5minute",
                                                batch_size=20, label="AFT")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 30:
            continue

        def _ct(c):
            ts = str(c.get("date", c.get("timestamp", "")))
            if "T" in ts:
                return ts.split("T")[1][:5]
            return ts[-8:-3] if len(ts) >= 8 else ts

        lunch_high = 0
        lunch_low = float("inf")
        lunch_vols = []

        for cn in candles:
            t = _ct(cn)
            if t < AFT_RANGE_START:
                continue
            if t >= AFT_RANGE_END:
                break
            lunch_high = max(lunch_high, cn["high"])
            lunch_low = min(lunch_low, cn["low"])
            lunch_vols.append(cn.get("volume", 0) or 1)

        if not lunch_vols or lunch_high <= lunch_low:
            continue

        lunch_range_pct = (lunch_high - lunch_low) / lunch_low * 100
        if lunch_range_pct < AFT_MIN_RANGE_PCT:
            continue

        avg_lunch_vol = sum(lunch_vols) / len(lunch_vols)
        if avg_lunch_vol <= 0:
            avg_lunch_vol = 1

        for cn in candles:
            t = _ct(cn)
            if t < AFT_RANGE_END:
                continue
            if t >= AFT_HARD_EXIT:
                break
            vol = cn.get("volume", 0) or 0

            if cn["close"] > lunch_high and vol >= avg_lunch_vol * AFT_VOL_MULT:
                candidates.append({
                    "symbol": sym, "direction": "bullish", "opt_type": "CE",
                    "breakout_price": cn["close"],
                    "vol_ratio": vol / avg_lunch_vol,
                })
                break
            elif cn["close"] < lunch_low and vol >= avg_lunch_vol * AFT_VOL_MULT:
                candidates.append({
                    "symbol": sym, "direction": "bearish", "opt_type": "PE",
                    "breakout_price": cn["close"],
                    "vol_ratio": vol / avg_lunch_vol,
                })
                break

    log.info("[AFT] Scanned %d stocks, found %d momentum signals", scanned, len(candidates))

    if not candidates:
        _notify(f"[AFT] No momentum signals found (scanned {scanned} stocks)")
        return

    candidates.sort(key=lambda x: x.get("vol_ratio", 0), reverse=True)

    if _aft_capital_avail <= 0 and not _aft_capital_locked:
        _aft_init_capital()

    summary_lines = []
    executed = 0
    skipped_capital = 0

    for c in candidates:
        if _aft_daily_cap_hit():
            log.info("[AFT] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _aft_daily_pnl)
            break
        if _aft_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]
        opt_type = c["opt_type"]

        parsed = _resolve_atm_strike(sym, opt_type)
        if parsed is None:
            continue

        lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - AFT_SL_PCT)
        sl_cap_price = parsed.trigger_price - (AFT_MAX_SL_RS / lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * lot
        if trade_capital > _aft_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel="aft", max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _aft_allocate(result["trade_id"], actual_capital)
            executed += 1
            dir_tag = "▲" if c["direction"] == "bullish" else "▼"
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"({dir_tag} vol={c['vol_ratio']:.1f}x) [cap: ₹{_aft_capital_avail:,.0f}]"
            )
            _notify(
                f"*[AFT] Trade #{executed}*\n"
                f"{dir_tag} {result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"Vol ratio: {c['vol_ratio']:.1f}x\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_aft_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} {opt_type} — {result['reason']}")

    log.info("[AFT] Scan done: %d executed, %d skipped (capital)", executed, skipped_capital)
    _notify(
        f"*[AFT] Scan complete*\n"
        f"Executed: {executed} | Skipped (capital): {skipped_capital}\n"
        f"Signals: {len(candidates)} | Capital remaining: ₹{_aft_capital_avail:,.0f}\n"
        f"Daily PnL: ₹{_aft_daily_pnl:,.0f}"
    )


# ---------------------------------------------------------------------------
# OEL Early List — 1-min candle scan at 09:16, list only (no trades)
# ---------------------------------------------------------------------------
async def _run_oel_list():
    """Scan OEL universe at 9:16 using the first 1-min candle, send list only."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token

    IST = ZoneInfo(config.TIMEZONE)
    log.info("[OEL-LIST] Early scan starting (1-min candle)...")

    try:
        await _ensure_master_loaded()
    except Exception as exc:
        log.error("[OEL-LIST] Master load failed: %s", exc)
        _notify(f"[OEL] Early list error: {exc}")
        return

    token = load_cached_token()
    if not token:
        log.error("[OEL-LIST] No Upstox token")
        _notify("*[OEL] Early list SKIPPED* — No Upstox token.")
        return

    ud = UpstoxData(access_token=token)
    eq_keys = _cached_eq_keys

    today = datetime.now(IST).date()
    from_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    to_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=16)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in OEL_UNIVERSE
        if sym not in OEL_BLOCKLIST and sym in eq_keys
    ]

    all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, from_dt, to_dt, "1minute",
                                                batch_size=20, label="OEL-LIST")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 1:
            continue
        open_price = candles[0]["open"]
        if open_price <= 0:
            continue
        min_low = candles[0]["low"]
        if min_low < open_price - OEL_TOLERANCE:
            continue
        entry_price = candles[0]["close"]
        rise_pct = (entry_price - open_price) / open_price * 100
        if rise_pct < OEL_MIN_RISE_PCT:
            continue
        candidates.append({
            "symbol": sym, "open": open_price, "close": entry_price,
            "low": min_low, "rise_pct": rise_pct,
        })

    candidates.sort(key=lambda x: x["rise_pct"], reverse=True)

    if not candidates:
        _notify(f"📋 *[OEL] No Open=Low stocks at 9:16* (scanned {scanned})")
        log.info("[OEL-LIST] No candidates (scanned %d)", scanned)
        return

    lines = [f"📋 *[OEL] Open=Low Stocks — {today.strftime('%d %b %Y')}*", ""]
    for i, c in enumerate(candidates, 1):
        lines.append(
            f"{i}. *{c['symbol']}* — Open {c['open']:.2f}, "
            f"CMP {c['close']:.2f} (↑{c['rise_pct']:.1f}%)"
        )
    lines.append(f"\nScanned {scanned} stocks, {len(candidates)} OEL candidates")
    lines.append("_(1-min candle — early detection, verify at 9:20)_")

    msg = "\n".join(lines)
    _notify(msg)
    log.info("[OEL-LIST] Sent %d candidates:\n%s", len(candidates), msg)


# ---------------------------------------------------------------------------
# OEL Scanner — Open=Low bullish signal scanner
# ---------------------------------------------------------------------------
async def _run_oel_scan():
    """Scan F&O universe at 9:20 AM for OEL (Open=Low) stocks, buy CEs."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.broker.upstox_data import UpstoxData, load_cached_token

    IST = ZoneInfo(config.TIMEZONE)
    log.info("[OEL] Scanner starting...")

    token = load_cached_token()
    if not token:
        log.error("[OEL] No valid Upstox token — scanner cannot run")
        _notify("*[OEL] Scanner SKIPPED* — No Upstox token for today.")
        return


    try:
        await _ensure_master_loaded()
    except Exception as exc:
        log.error("[OEL] Failed to load instrument master: %s", exc)
        _notify(f"[OEL] Scanner error: {exc}")
        return

    ud = UpstoxData(access_token=token)
    eq_keys = _cached_eq_keys

    # Gift Nifty pre-market direction gate
    # Compare Gift Nifty LTP vs NIFTY 50 previous close to gauge opening direction
    GIFT_NIFTY_KEY = "GLOBAL_INDEX|SGX NIFTY"
    nifty_key = config.UPSTOX_INDEX_KEYS.get("NSE:NIFTY 50")
    OEL_PREMARKET_THRESHOLD = 0.3  # skip if gap < 0.3% bullish
    gift_ok = True  # default: proceed if data unavailable
    try:
        ohlc = ud.market_quote_ohlc([GIFT_NIFTY_KEY, nifty_key])
        gift = ohlc.get(GIFT_NIFTY_KEY, {})
        nifty = ohlc.get(nifty_key, {})
        gift_ltp = gift.get("ltp", 0)
        nifty_prev_close = nifty.get("close", 0)
        if gift_ltp > 0 and nifty_prev_close > 0:
            gap_pct = (gift_ltp - nifty_prev_close) / nifty_prev_close * 100
            log.info("[OEL] Gift Nifty LTP=%.1f, NIFTY prev close=%.1f, gap=%.2f%%",
                     gift_ltp, nifty_prev_close, gap_pct)
            if gap_pct >= OEL_PREMARKET_THRESHOLD:
                _notify(f"*[OEL] Gift Nifty BULLISH* (gap +{gap_pct:.2f}%) — proceeding with scan")
            elif gap_pct <= -OEL_PREMARKET_THRESHOLD:
                log.info("[OEL] Gift Nifty BEARISH (gap %.2f%%) — skipping OEL scan", gap_pct)
                _notify(f"*[OEL] Scan SKIPPED* — Gift Nifty bearish (gap {gap_pct:+.2f}%, "
                        f"LTP={gift_ltp:.1f} vs prev close={nifty_prev_close:.1f})")
                gift_ok = False
            else:
                log.info("[OEL] Gift Nifty FLAT (gap %.2f%%) — skipping OEL scan", gap_pct)
                _notify(f"*[OEL] Scan SKIPPED* — Gift Nifty flat (gap {gap_pct:+.2f}%, "
                        f"threshold ±{OEL_PREMARKET_THRESHOLD}%)")
                gift_ok = False
        else:
            log.warning("[OEL] Gift Nifty data incomplete (ltp=%.1f, prev_close=%.1f), proceeding",
                        gift_ltp, nifty_prev_close)
    except Exception as exc:
        log.warning("[OEL] Gift Nifty check failed (%s), proceeding with scan", exc)

    if not gift_ok:
        return

    _notify("*[OEL] Scanning for Open=Low stocks...*")

    today = datetime.now(IST).date()
    from_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
    to_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=50)

    sym_key_pairs = [
        (sym, eq_keys[sym]) for sym in OEL_UNIVERSE
        if sym not in OEL_BLOCKLIST and sym in eq_keys
    ]

    # --- FAST PRE-FILTER: bulk OHLC in 1-2 API calls (same pattern as OEH) ---
    all_eq_keys = [key for _, key in sym_key_pairs]
    key_to_sym = {key: sym for sym, key in sym_key_pairs}
    try:
        bulk_ohlc = ud.market_quote_ohlc(all_eq_keys)
    except Exception as exc:
        log.warning("[OEL] Bulk OHLC failed (%s), falling back to full candle fetch", exc)
        bulk_ohlc = {}

    if bulk_ohlc:
        pre_filtered = []
        for key, ohlc in bulk_ohlc.items():
            sym = key_to_sym.get(key)
            if not sym:
                continue
            opn, low = ohlc["open"], ohlc["low"]
            if opn <= 0:
                continue
            if low < opn - OEL_TOLERANCE:
                continue
            ltp = ohlc["ltp"] or ohlc["close"]
            rise_pct = (ltp - opn) / opn * 100
            if rise_pct < OEL_MIN_RISE_PCT:
                continue
            pre_filtered.append((sym, eq_keys[sym]))
        log.info("[OEL] Bulk OHLC pre-filter: %d/%d pass OEL criteria",
                 len(pre_filtered), len(sym_key_pairs))
        fetch_pairs = pre_filtered
    else:
        fetch_pairs = sym_key_pairs

    all_candles = await _parallel_fetch_candles(ud, fetch_pairs, from_dt, to_dt, "5minute",
                                                batch_size=20, label="OEL")

    candidates = []
    scanned = len(all_candles)

    for sym, candles in all_candles.items():
        if not candles or len(candles) < 1:
            continue
        open_price = candles[0]["open"]
        if open_price <= 0:
            continue
        min_low = candles[0]["low"]
        if min_low < open_price - OEL_TOLERANCE:
            continue
        entry_price = candles[0]["close"]
        rise_pct = (entry_price - open_price) / open_price * 100
        if rise_pct < OEL_MIN_RISE_PCT:
            continue
        candidates.append({
            "symbol": sym, "open": open_price, "entry": entry_price,
            "min_low": min_low, "rise_pct": rise_pct,
        })

    log.info("[OEL] Scanned %d stocks, found %d OEL candidates", scanned, len(candidates))

    if not candidates:
        _notify(f"[OEL] No OEL candidates found today (scanned {scanned} stocks)")
        return

    candidates.sort(key=lambda x: x["rise_pct"], reverse=True)

    # Reset capital pool when no trades are active
    if not _oel_capital_locked:
        _oel_init_capital()

    # Guardrail: time cutoff
    from zoneinfo import ZoneInfo
    _now_ist = datetime.now(ZoneInfo(config.TIMEZONE))
    _cutoff_h, _cutoff_m = map(int, OEL_TIME_CUTOFF.split(":"))
    if _now_ist.hour > _cutoff_h or (_now_ist.hour == _cutoff_h and _now_ist.minute > _cutoff_m):
        log.info("[OEL] Past time cutoff %s, skipping scan", OEL_TIME_CUTOFF)
        return

    summary_lines = []
    executed = 0
    skipped_capital = 0
    skipped_guardrail = 0

    lot_sizes = _cached_lot_sizes or {}

    for c in candidates:
        if _oel_daily_cap_hit():
            log.info("[OEL] Daily cap hit mid-scan (pnl=₹%.0f), stopping", _oel_daily_pnl)
            break
        if _oel_capital_avail < 5000:
            skipped_capital += len(candidates) - candidates.index(c)
            break

        sym = c["symbol"]

        # Guardrail: per-stock entry limit
        if _oel_sym_entry_count.get(sym, 0) >= OEL_MAX_ENTRIES_PER_SYM:
            skipped_guardrail += 1
            continue

        # Guardrail: SL cooldown
        if OEL_SL_COOLDOWN and sym in _oel_sl_blocked:
            skipped_guardrail += 1
            continue

        parsed = _resolve_atm_strike(sym, "CE")
        if parsed is None:
            summary_lines.append(f"SKIP {sym} CE — could not resolve ATM")
            continue

        oel_lot = lot_sizes.get(sym, 1) * 2
        sl_pct_price = parsed.trigger_price * (1 - OEL_SL_PCT)
        sl_cap_price = parsed.trigger_price - (OEL_MAX_SL / oel_lot)
        parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
        parsed.targets = []

        trade_capital = parsed.trigger_price * oel_lot
        if trade_capital > _oel_capital_avail:
            skipped_capital += 1
            continue

        result = execute_signal(parsed, channel="oel", max_lots=2)
        if result["placed"]:
            actual_capital = result["entry"] * result["qty"]
            _oel_allocate(result["trade_id"], actual_capital)
            _oel_sym_entry_count[sym] = _oel_sym_entry_count.get(sym, 0) + 1
            executed += 1
            summary_lines.append(
                f"BUY {result['symbol']} x{result['qty']} @ {result['entry']:.2f} "
                f"(OEL rise={c['rise_pct']:.1f}%) [cap: ₹{_oel_capital_avail:,.0f}]"
            )
            _notify(
                f"*[OEL] Trade #{executed}*\n"
                f"{result['symbol']} x{result['qty']}\n"
                f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹500→₹1000→₹1500...\n"
                f"Capital: ₹{actual_capital:,.0f} locked | ₹{_oel_capital_avail:,.0f} available"
            )
        else:
            summary_lines.append(f"FAIL {sym} CE — {result['reason']}")

    summary = "\n".join(summary_lines)
    log.info("[OEL] Scan done: %d/%d executed (skipped %d capital, %d guardrail)\n%s",
             executed, len(candidates), skipped_capital, skipped_guardrail, summary)
    _notify(
        f"*[OEL] Scan complete: {executed} trades placed*\n"
        f"Candidates: {len(candidates)} | Skipped (capital): {skipped_capital}\n"
        f"Capital remaining: ₹{_oel_capital_avail:,.0f}\n{summary}"
    )


# ---------------------------------------------------------------------------
# EOD Report — daily summary sent to Telegram
# ---------------------------------------------------------------------------
def _build_eod_report(target_date: str | None = None) -> str:
    """Build a formatted EOD report for the given date (default: today)."""
    from zoneinfo import ZoneInfo
    from datetime import date, datetime
    from src.storage import db as _db
    IST = ZoneInfo(config.TIMEZONE)

    if target_date is None:
        target_date = datetime.now(IST).strftime("%Y-%m-%d")

    _db.init_db()

    channels = [
        ("ch1", "CH1 Paid"),
        ("ch2", "CH2 G Prime"),
        ("oeh", "OEH Scanner"),
        ("oel", "OEL Scanner"),
        ("orb", "ORB Scanner"),
        ("orb_ce", "ORB CE"),
        ("orb_pe", "ORB PE"),
        ("pdhl", "PDHL Scanner"),
        ("orf", "ORF Scanner"),
        ("aft", "AFT Scanner"),
        ("bsq", "BSQ Scanner"),
        ("bsq_ce", "BSQ CE"),
        ("bsq_pe", "BSQ PE"),
    ]

    lines = []
    lines.append(f"📊 *DAY END REPORT — {target_date}*")
    lines.append("")

    grand_pnl = 0
    grand_wins = 0
    grand_losses = 0
    grand_trades = 0
    grand_charges = 0

    with _db.get_conn() as conn:
        for ch_key, ch_label in channels:
            if ch_key in ("oeh", "oel"):
                ch_filter = f"channel='{ch_key}'"
            elif ch_key == "ch1":
                ch_filter = "channel IN ('ch1','ch1b')"
            else:
                ch_filter = f"channel='{ch_key}'"

            rows = conn.execute(
                f"SELECT id, ts, symbol, price, exit_price, pnl, status, "
                f"stop_price, target_price, qty, charges "
                f"FROM trades WHERE {ch_filter} AND ts >= ? AND ts < ? ORDER BY ts",
                (f"{target_date}T00:00:00", f"{target_date}T23:59:59")
            ).fetchall()

            if not rows:
                continue

            closed = [r for r in rows if r["status"] and r["status"] != "OPEN"]
            open_trades = [r for r in rows if r["status"] == "OPEN"]

            ch_pnl = sum((r["pnl"] or 0) for r in closed)
            ch_charges = sum((r["charges"] or 0) for r in closed)
            ch_wins = sum(1 for r in closed if (r["pnl"] or 0) > 0)
            ch_losses = sum(1 for r in closed if (r["pnl"] or 0) <= 0)
            ch_best = max((r["pnl"] or 0) for r in closed) if closed else 0
            ch_worst = min((r["pnl"] or 0) for r in closed) if closed else 0

            grand_pnl += ch_pnl
            grand_wins += ch_wins
            grand_losses += ch_losses
            grand_trades += len(closed)
            grand_charges += ch_charges

            wr = f"{ch_wins / len(closed) * 100:.0f}%" if closed else "—"
            icon = "🟢" if ch_pnl >= 0 else "🔴"

            lines.append(f"{icon} *{ch_label}*")
            lines.append(f"  Trades: {len(closed)} ({ch_wins}W / {ch_losses}L) | WR: {wr}")
            lines.append(f"  P&L: ₹{ch_pnl:+,.0f} | Charges: ₹{ch_charges:,.0f}")
            lines.append(f"  Best: ₹{ch_best:+,.0f} | Worst: ₹{ch_worst:+,.0f}")

            if open_trades:
                lines.append(f"  ⚠️ {len(open_trades)} still OPEN")

            lines.append("")

            for r in closed:
                pnl = r["pnl"] or 0
                icon_t = "✅" if pnl > 0 else "❌"
                status = (r["status"] or "").replace("CLOSED_", "").replace("_", " ").title()
                entry_p = f"{r['price']:.1f}" if r["price"] else "—"
                exit_p = f"{r['exit_price']:.1f}" if r["exit_price"] else "—"
                lines.append(
                    f"  {icon_t} {r['symbol']}"
                    f"\n     Entry: {entry_p} → Exit: {exit_p} | Qty: {r['qty']}"
                    f"\n     P&L: ₹{pnl:+,.0f} | {status}"
                )
            lines.append("")

    # --- Index Straddle Strategies ---
    try:
        from src.strategy.intraday_tracker import get_live_summary
        strat_summary = get_live_summary()
        if strat_summary:
            strat_pnl = sum(d.get("combined_pnl", 0) for d in strat_summary.values())
            strat_count = sum(d.get("closed_count", 0) for d in strat_summary.values())
            if strat_count > 0:
                icon = "🟢" if strat_pnl >= 0 else "🔴"
                lines.append(f"{icon} *Index Straddles*")
                for sname, d in strat_summary.items():
                    sp = d.get("combined_pnl", 0)
                    sc = d.get("closed_count", 0)
                    so = d.get("open_count", 0)
                    if sc or so:
                        lines.append(f"  {sname}: ₹{sp:+,.0f} ({sc} closed{f', {so} open' if so else ''})")
                lines.append(f"  P&L: ₹{strat_pnl:+,.0f}")
                lines.append("")
                grand_pnl += strat_pnl
                grand_trades += strat_count
    except Exception:
        log.warning("Could not load strategy summary for EOD report")

    # --- Stock Credit Spreads ---
    try:
        from src.strategy.stock_runner import get_today_detail
        stock_today = get_today_detail()
        if stock_today:
            stock_total = 0
            stock_count = 0
            stock_lines = []
            for sname, data in stock_today.items():
                trades = data.get("stocks", {})
                if not trades:
                    continue
                sp = data.get("day_pnl", 0)
                stock_total += sp
                sc = len(trades)
                stock_count += sc
                wins = sum(1 for t in trades.values() if (t.get("net_pnl") or 0) > 0)
                stock_lines.append(f"  {sname.replace('_', ' ')}: ₹{sp:+,.0f} ({sc} trades, {wins}W)")
                for stock, t in trades.items():
                    tag = "BP" if "bull" in (t.get("direction") or "") else "BC"
                    pnl = t.get("net_pnl") or 0
                    icon_t = "✅" if pnl > 0 else "❌"
                    stock_lines.append(
                        f"    {icon_t} {stock} [{tag}] ₹{pnl:+,.0f} "
                        f"({t.get('exit_reason', '—')})"
                    )
            if stock_count > 0:
                icon = "🟢" if stock_total >= 0 else "🔴"
                lines.append(f"{icon} *Stock Spreads*")
                lines.extend(stock_lines)
                lines.append(f"  P&L: ₹{stock_total:+,.0f}")
                lines.append("")
                grand_pnl += stock_total
                grand_trades += stock_count
    except Exception:
        log.warning("Could not load stock strategy for EOD report")

    # --- Live Stock Spreads (real prices) ---
    try:
        from src.strategy.stock_executor import get_today_entries, get_open_positions
        live_entries = get_today_entries()
        live_open = get_open_positions()
        live_lines = []
        live_total = 0
        live_count = 0
        if live_entries:
            for e in live_entries:
                tag = "BP" if "bull" in (e.get("direction") or "") else "BC"
                status = e.get("status", "OPEN")
                pnl = e.get("net_pnl") or 0
                if status == "OPEN":
                    live_lines.append(
                        f"  ⏳ {e['stock']} [{tag}] {int(e['sell_strike'])}/{int(e['buy_strike'])} "
                        f"credit={e['net_credit']:.2f} OPEN"
                    )
                else:
                    icon_t = "✅" if pnl > 0 else "❌"
                    live_total += pnl
                    live_count += 1
                    live_lines.append(
                        f"  {icon_t} {e['stock']} [{tag}] ₹{pnl:+,.0f} ({e.get('exit_reason', '—')})"
                    )
        if live_open:
            open_not_today = [p for p in live_open if p["entry_date"] != date.today().isoformat()]
            if open_not_today:
                live_lines.append(f"  Carrying {len(open_not_today)} older positions")
        if live_lines:
            lines.append("📊 *Live Stock Spreads (ema20 rsi60)*")
            lines.extend(live_lines)
            if live_count:
                lines.append(f"  Closed P&L: ₹{live_total:+,.0f}")
            lines.append("")
            grand_pnl += live_total
            grand_trades += live_count
    except Exception:
        log.warning("Could not load live stock spread data for EOD report")

    if grand_trades == 0:
        lines.append("No trades today.")
        return "\n".join(lines)

    net_pnl = grand_pnl - grand_charges
    grand_icon = "🟢" if grand_pnl >= 0 else "🔴"
    grand_wr = f"{grand_wins / grand_trades * 100:.0f}%" if grand_trades else "—"

    lines.append("━" * 28)
    lines.append(f"{grand_icon} *TOTAL: ₹{grand_pnl:+,.0f}*")
    lines.append(f"  Channel trades: {grand_wins}W / {grand_losses}L")
    lines.append(f"  Charges: ₹{grand_charges:,.0f}")
    lines.append("")
    lines.append("_Trading Buddy • Auto-generated_")

    return "\n".join(lines)


def send_eod_report(target_date: str | None = None) -> None:
    """Build and send the EOD report via Telegram."""
    report = _build_eod_report(target_date)
    log.info("[EOD] Sending day-end report...")
    _notify(report)
    log.info("[EOD] Report sent.")


# ---------------------------------------------------------------------------
# Telegram listener — tri-channel
# ---------------------------------------------------------------------------
def _normalize_channel_id(raw: str) -> int | None:
    """Convert a channel ID string to Telethon's -100-prefixed int format."""
    try:
        raw_id = int(raw)
        if raw_id > 0:
            return int(f"-100{raw_id}")
        elif not str(raw_id).startswith("-100"):
            return int(f"-100{abs(raw_id)}")
        return raw_id
    except ValueError:
        return None


async def start_listener() -> None:
    """Connect to Telegram and listen for signals in both channels."""
    from telethon import TelegramClient, events
    from src.utils import market_calendar as mc

    api_id = int(os.getenv("TELEGRAM_API_ID", "0"))
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    phone = os.getenv("TELEGRAM_PHONE", "")
    ch1_id = os.getenv("SIGNAL_CHANNEL_ID", "")
    ch1b_id = os.getenv("SIGNAL_CHANNEL1B_ID", "")
    ch2_id = os.getenv("SIGNAL_CHANNEL2_ID", "")
    ch2_vip_id = os.getenv("SIGNAL_CH2_VIP_ID", "")
    vip_saver_id = os.getenv("VIP_MESSAGE_SAVER_CHANNEL_ID", "")
    ch3_id = os.getenv("SIGNAL_CHANNEL3_ID", "")
    ch2_vip_phone = os.getenv("TELEGRAM_VIP_PHONE", "")

    if not all([api_id, api_hash, phone, ch1_id]):
        log.error("Missing env vars: TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_PHONE, SIGNAL_CHANNEL_ID")
        return

    ch1_int = _normalize_channel_id(ch1_id)
    ch1b_int = _normalize_channel_id(ch1b_id) if ch1b_id else None
    ch2_int = _normalize_channel_id(ch2_id) if ch2_id else None
    ch2_vip_int = _normalize_channel_id(ch2_vip_id) if ch2_vip_id else None
    ch3_int = _normalize_channel_id(ch3_id) if ch3_id else None
    vip_saver_int = _normalize_channel_id(vip_saver_id) if vip_saver_id else None

    # CH3 runs in its own isolated service (ch3_listener.py) — do NOT listen here
    isolated_ch1 = os.path.exists(os.path.join(config.DATA_DIR, ".ch1_isolated"))
    primary = None if isolated_ch1 else (ch1_int or ch1_id)
    listen_channels = [c for c in [primary, ch1b_int, ch2_int] if c]
    ch1b_ids = {ch1b_int} if ch1b_int else set()
    ch2_ids = {ch2_int} if ch2_int else set()
    if ch2_vip_int:
        ch2_ids.add(ch2_vip_int)
    ch3_ids: set = set()  # CH3 handled by ch3_listener

    # VIP channel lives on a separate Telegram account — needs its own client
    vip_listen_channels = [ch2_vip_int] if ch2_vip_int else []

    session_path = os.path.join(os.path.dirname(__file__), "..", "..", "data", "telegram_user.session")
    client = TelegramClient(session_path, api_id, api_hash)

    # Second client for VIP channel (different Telegram account)
    vip_client = None
    if ch2_vip_int and ch2_vip_phone:
        vip_session = os.path.join(os.path.dirname(__file__), "..", "..", "data", "telegram_vip.session")
        vip_client = TelegramClient(vip_session, api_id, api_hash)

    _telegram_connected = False
    _vip_connected = False
    vip_message_saver = None
    try:
        await client.start(phone=phone)
        me = await client.get_me()
        log.info("Logged in as %s (id=%s)", me.first_name, me.id)
        ch_list = "ch1"
        if ch1b_int:
            ch_list += " + ch1b"
        if ch2_int:
            ch_list += " + ch2"
        if ch2_vip_int:
            ch_list += " + ch2vip"
        _notify(f"Channel listener started as {me.first_name} ({ch_list})")
        _telegram_connected = True
        # Pre-resolve all channel entities so Telethon's event filter works
        for _ch_id in listen_channels:
            try:
                await client.get_entity(_ch_id)
                log.info("Resolved entity for channel %s", _ch_id)
            except Exception as _ent_err:
                log.warning("Could not resolve entity for channel %s: %s", _ch_id, _ent_err)

        # Optional read-only capture for auto-deleting premium channels.  This
        # handler is intentionally separate from on_signal so saved messages
        # can never create trades or affect channel state.
        if vip_saver_int:
            try:
                from src.notify.vip_message_saver import VipMessageSaver

                vip_message_saver = VipMessageSaver.from_env(vip_saver_int)
                if vip_message_saver is not None:
                    await client.get_entity(vip_saver_int)

                    @client.on(events.NewMessage(chats=[vip_saver_int]))
                    async def on_vip_message_saved(event):
                        try:
                            saved = await vip_message_saver.save(event)
                            if saved:
                                log.info("[VIP-SAVER] saved message id=%s", event.message.id)
                        except Exception:
                            log.exception("[VIP-SAVER] failed to save message id=%s", getattr(event.message, "id", "?"))

                    log.info(
                        "[VIP-SAVER] enabled for channel %s; output=%s; until=%s",
                        vip_saver_int,
                        vip_message_saver.output_dir,
                        vip_message_saver.until.isoformat() if vip_message_saver.until else "indefinite",
                    )
                else:
                    log.info("[VIP-SAVER] channel configured but saver is disabled")
            except Exception as _saver_err:
                log.warning("[VIP-SAVER] could not start for channel %s: %s", vip_saver_int, _saver_err)
    except Exception as _tg_err:
        log.warning("Telegram connection failed (%s) — running scanners only (no channel signals)", _tg_err)
        _notify(f"*[SYSTEM] Telegram offline* — {_tg_err}. Scanners (OEH/OEL/ORB/BSQ) will run normally.")

    # Connect VIP client
    if vip_client:
        try:
            await vip_client.start(phone=ch2_vip_phone)
            vip_me = await vip_client.get_me()
            log.info("VIP client logged in as %s (id=%s)", vip_me.first_name, vip_me.id)
            _vip_connected = True
            for _ch_id in vip_listen_channels:
                try:
                    await vip_client.get_entity(_ch_id)
                    log.info("VIP: Resolved entity for channel %s", _ch_id)
                except Exception as _ent_err:
                    log.warning("VIP: Could not resolve entity for channel %s: %s", _ch_id, _ent_err)
        except Exception as _vip_err:
            log.warning("VIP Telegram connection failed: %s", _vip_err)

    # --- Background position monitor: checks LTP every 5s, auto-closes ---
    global _peak_net

    _monitor_fail_count = 0

    _ch1_above_check_counter = 0

    async def _monitor_positions():
        """Periodically check open positions and auto-close on target/SL/floor."""
        nonlocal _monitor_fail_count, _ch1_above_check_counter
        global _ch1_held_above
        from src.storage import db
        while True:
            await asyncio.sleep(1)
            try:
                # --- CH1 ABOVE price monitor: check ALL held signals for trigger cross ---
                _ch1_above_check_counter += 1
                if _ch1_held_above:
                    try:
                        from src.broker.upstox_data import UpstoxData, load_cached_token
                        _above_token = load_cached_token()
                        if _above_token:
                            # Batch all broker keys into one LTP call
                            broker_keys = [h["broker_key"] for h in _ch1_held_above.values() if h.get("broker_key")]
                            if broker_keys:
                                _above_ud = UpstoxData(access_token=_above_token)
                                _above_ltp_data = await asyncio.to_thread(
                                    lambda: _above_ud._get(
                                        "/v2/market-quote/ltp",
                                        params={"instrument_key": ",".join(broker_keys)}
                                    ).get("data", {})
                                )
                                activated_keys = []
                                for sym_key, hold in list(_ch1_held_above.items()):
                                    bk = hold.get("broker_key", "")
                                    if not bk:
                                        continue
                                    for _above_item in _above_ltp_data.values():
                                        item_key = _above_item.get("instrument_token") or ""
                                        if bk not in item_key and item_key not in bk:
                                            continue
                                        _above_ltp = _above_item.get("last_price")
                                        if _above_ltp and _above_ltp > 0:
                                            trig = hold["sig"].trigger_price
                                            if trig > 0 and _above_ltp >= trig:
                                                activated_keys.append(sym_key)
                                                log.info("[%s] ABOVE auto-activated: LTP %.2f >= trigger %.2f — executing %s",
                                                         hold["label"], _above_ltp, trig, sym_key)
                                                _notify(f"[{hold['label']}] ABOVE auto-activated:\n"
                                                        f"LTP {_above_ltp:.1f} crossed trigger {trig:.0f}\n"
                                                        f"{sym_key}")
                                                await asyncio.to_thread(_execute_and_notify, hold["sig"], hold["channel"], hold["label"], _above_ltp)
                                            break
                                for k in activated_keys:
                                    _ch1_held_above.pop(k, None)
                    except Exception as exc:
                        log.warning("CH1 ABOVE price monitor error (%d held): %s",
                                    len(_ch1_held_above), exc)

                db.init_db()
                with db.get_conn() as conn:
                    rows = conn.execute(
                        "SELECT id, symbol, price, qty, stop_price, target_price, "
                        "broker_key, channel, targets_remaining, peak_price, ts "
                        "FROM trades WHERE status = 'OPEN' AND broker_key IS NOT NULL "
                        "AND (? = 0 OR COALESCE(channel,'ch1') != 'ch1')",
                        (int(isolated_ch1),),
                    ).fetchall()
                if not rows:
                    # Check for trades closed externally (e.g. from dashboard)
                    for _cap_locked, _cap_free, _cap_pnl, _tag in [
                        (_oeh_capital_locked, _oeh_free, _oeh_record_pnl, "OEH"),
                        (_oel_capital_locked, _oel_free, _oel_record_pnl, "OEL"),
                        (_orb_capital_locked, _orb_free, _orb_record_pnl, "ORB"),
                        (_bsq_capital_locked, _bsq_free, _bsq_record_pnl, "BSQ"),
                    ]:
                        if _cap_locked:
                            with db.get_conn() as conn2:
                                for tid in list(_cap_locked):
                                    st = conn2.execute("SELECT status, pnl FROM trades WHERE id = ?", (tid,)).fetchone()
                                    if st and st["status"] != "OPEN":
                                        _cap_free(tid, st["pnl"] or 0)
                                        _cap_pnl(st["pnl"] or 0)
                                        log.info("[%s] Detected external close for trade %d, freed capital", _tag, tid)
                    continue

                # Also check locked trades not in the OPEN set (closed externally while others still open)
                open_ids = {r["id"] for r in rows}
                for _cap_locked, _cap_free, _cap_pnl, _tag in [
                    (_oeh_capital_locked, _oeh_free, _oeh_record_pnl, "OEH"),
                    (_oel_capital_locked, _oel_free, _oel_record_pnl, "OEL"),
                    (_orb_capital_locked, _orb_free, _orb_record_pnl, "ORB"),
                    (_bsq_capital_locked, _bsq_free, _bsq_record_pnl, "BSQ"),
                ]:
                    stale = [tid for tid in _cap_locked if tid not in open_ids]
                    if stale:
                        with db.get_conn() as conn2:
                            for tid in stale:
                                st = conn2.execute("SELECT status, pnl FROM trades WHERE id = ?", (tid,)).fetchone()
                                if st and st["status"] != "OPEN":
                                    _cap_free(tid, st["pnl"] or 0)
                                    _cap_pnl(st["pnl"] or 0)
                                    log.info("[%s] Detected external close for trade %d, freed capital", _tag, tid)

                keys = {r["broker_key"]: r for r in rows}
                from src.broker.upstox_data import UpstoxData, load_cached_token
                token = load_cached_token()
                if not token:
                    if _monitor_fail_count % 360 == 0:
                        log.error("SL MONITOR: No valid Upstox token for today! "
                                  "SL/target checks DISABLED until token is refreshed. "
                                  "%d open trades unprotected.", len(rows))
                        _notify("*SL MONITOR DOWN* — No Upstox token for today. "
                                f"{len(rows)} open trades have NO SL protection! "
                                "Refresh token ASAP.")
                    _monitor_fail_count += 1
                    continue

                ud = UpstoxData(access_token=token)
                ltp_data = await asyncio.to_thread(
                    lambda: ud._get("/v2/market-quote/ltp",
                                    params={"instrument_key": ",".join(keys)}).get("data", {})
                )

                if not ltp_data:
                    if _monitor_fail_count % 60 == 0:
                        log.warning("SL MONITOR: LTP API returned empty data for %d trades — "
                                    "token may be expired or API down", len(rows))
                    _monitor_fail_count += 1
                    continue

                _monitor_fail_count = 0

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

                    # Load peak from DB if not in memory (survives restarts)
                    prev_peak = _peak_net.get(tid)
                    if prev_peak is None:
                        prev_peak = trade["peak_price"] or 0
                    _peak_net[tid] = max(prev_peak, net_pnl)

                    # Persist peak to DB when it changes
                    if _peak_net[tid] > prev_peak:
                        with db.get_conn() as conn:
                            conn.execute("UPDATE trades SET peak_price = ? WHERE id = ?",
                                         (_peak_net[tid], tid))

                    # Check max loss cap FIRST (PnL-based) — catches gap-through-SL
                    ch = trade["channel"] or "ch1"
                    loss_cap = _loss_cap_for_channel(ch)
                    # For CH2: dynamic cap = qty * (entry - SL) * 1.1 so cap never fires before real SL
                    if ch == "ch2" and trade["stop_price"] and trade["price"] and trade["qty"]:
                        sl_dist = abs(trade["price"] - trade["stop_price"])
                        dynamic_cap = trade["qty"] * sl_dist * 1.1
                        loss_cap = max(loss_cap, dynamic_cap)
                    if net_pnl <= -(loss_cap):
                        log.warning("MAX LOSS CAP for %s: net_pnl=₹%.0f hit -₹%d cap. Force closing.",
                                    trade["symbol"], net_pnl, loss_cap)
                        _close_trade_by_id(tid, ltp, "max_loss_cap")
                        _peak_net.pop(tid, None)
                        _notify(
                            f"🛑 *MAX LOSS CAP* — {trade['symbol']}\n"
                            f"Loss hit ₹{abs(net_pnl):,.0f} (cap: ₹{loss_cap:,})\n"
                            f"Auto-closed to protect capital."
                        )
                    elif trade["target_price"] and ltp >= trade["target_price"] and ch not in ("ch1", "ch1b"):
                        remaining = trade["targets_remaining"] or ""
                        if remaining:
                            next_tgts = [float(t) for t in remaining.split(",") if t.strip()]
                            new_sl = trade["target_price"]
                            if next_tgts:
                                new_tgt = next_tgts.pop(0)
                                new_remaining = ",".join(str(t) for t in next_tgts) if next_tgts else None
                                with db.get_conn() as conn:
                                    conn.execute(
                                        "UPDATE trades SET stop_price=?, target_price=?, "
                                        "targets_remaining=? WHERE id=?",
                                        (new_sl, new_tgt, new_remaining, tid))
                                log.info("[%s] TGT TRAIL %s: SL→%.0f TGT→%.0f remaining=%s",
                                         ch.upper(), trade["symbol"], new_sl, new_tgt, new_remaining)
                                _notify(f"🎯 *TGT hit* — {trade['symbol']}\n"
                                        f"SL trailed → {new_sl} | Next TGT → {new_tgt}")
                            else:
                                log.info("ALL TGT hit for %s: LTP=%.2f",
                                         trade["symbol"], ltp)
                                _close_trade_by_id(tid, ltp, "all_tgt_hit")
                                _peak_net.pop(tid, None)
                        else:
                            log.info("CHANNEL TARGET hit for %s: LTP=%.2f >= target=%.2f net=₹%.0f",
                                     trade["symbol"], ltp, trade["target_price"], net_pnl)
                            _close_trade_by_id(tid, ltp, "target_hit")
                            _peak_net.pop(tid, None)
                    elif trade["stop_price"] and ltp <= trade["stop_price"]:
                        sl_exit = trade["stop_price"]
                        log.info("SL HIT for %s: LTP=%.2f <= SL=%.2f — exiting at SL %.2f net=₹%.0f",
                                 trade["symbol"], ltp, trade["stop_price"], sl_exit, net_pnl)
                        _close_trade_by_id(tid, sl_exit, "sl_hit")
                        _peak_net.pop(tid, None)
                    else:
                        ch = trade["channel"] or "ch1"
                        levels = _floor_levels_for_channel(ch)
                        peak = _peak_net[tid]
                        if levels is not None:
                            stepped_floor = 0
                            for fl in levels:
                                if peak >= fl:
                                    stepped_floor = fl
                        else:
                            step = _floor_for_channel(ch)
                            stepped_floor = int(peak // step) * step if step > 0 and peak >= step else 0
                        if stepped_floor > 0 and net_pnl <= stepped_floor:
                            log.info("FLOOR EXIT for %s: peak=₹%.0f floor=₹%d current=₹%.0f",
                                     trade["symbol"], peak, stepped_floor, net_pnl)
                            _close_trade_by_id(tid, ltp, "profit_floor")
                            _peak_net.pop(tid, None)
                            _notify(
                                f"🔒 *Profit floor hit* — {trade['symbol']}\n"
                                f"Peak: ₹{peak:+,.0f} | Floor: ₹{stepped_floor:,} | Exit: ₹{net_pnl:+,.0f}"
                            )
                        elif stepped_floor == 0:
                            max_hold = None
                            tag = ""
                            if ch in ("orb", "orb_ce", "orb_pe") and ORB_MAX_HOLD_MINS:
                                max_hold = ORB_MAX_HOLD_MINS
                                tag = "ORB"
                            if max_hold:
                                from datetime import datetime as _dt
                                from zoneinfo import ZoneInfo as _ZI
                                _ist = _ZI(config.TIMEZONE)
                                entry_ts = trade["ts"]
                                if entry_ts:
                                    entry_dt = _dt.fromisoformat(entry_ts) if isinstance(entry_ts, str) else entry_ts
                                    if entry_dt.tzinfo is None:
                                        entry_dt = entry_dt.replace(tzinfo=_ist)
                                    elapsed = (_dt.now(_ist) - entry_dt).total_seconds() / 60
                                    if elapsed >= max_hold and net_pnl >= 0:
                                        log.info("[%s] MAX HOLD %dmin for %s: elapsed=%.1fmin net=₹%.0f — closing (profitable)",
                                                 tag, max_hold, trade["symbol"], elapsed, net_pnl)
                                        _close_trade_by_id(tid, ltp, "max_hold")
                                        _peak_net.pop(tid, None)
                                        _notify(
                                            f"⏱️ *Max hold exit* — {trade['symbol']}\n"
                                            f"Held {elapsed:.0f}min (limit: {max_hold}min) | PnL: ₹{net_pnl:+,.0f}"
                                        )
                                    elif elapsed >= max_hold and net_pnl < 0:
                                        log.info("[%s] MAX HOLD %dmin for %s: elapsed=%.1fmin net=₹%.0f — SKIPPING (at loss, let SL handle)",
                                                 tag, max_hold, trade["symbol"], elapsed, net_pnl)
            except Exception as exc:  # noqa: BLE001
                _monitor_fail_count += 1
                if _monitor_fail_count % 60 == 0:
                    log.error("Monitor tick error (repeated %dx): %s", _monitor_fail_count, exc)
                else:
                    log.warning("Monitor tick error: %s", exc)

    asyncio.get_event_loop().create_task(_monitor_positions())
    log.info("Position monitor started (target=₹%d, max_loss=₹%d, check every 1s)",
             PROFIT_TARGET, MAX_LOSS_PER_TRADE)

    # --- Scanner (ch5): run once daily at SCANNER_RUN_TIME ---
    async def _scanner_scheduler():
        """Wait until SCANNER_RUN_TIME IST each day, then run the scanner."""
        from zoneinfo import ZoneInfo
        from datetime import datetime, time as dt_time, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, SCANNER_RUN_TIME.split(":"))
        first_run = True

        while True:
            if not SCANNER_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            # Catch-up: if process started after scheduled time but before 15:00,
            # run the scanner immediately on first iteration
            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 30:
                        log.info("[CH5] Missed scheduled %s by %.0f min — too stale, skipping", SCANNER_RUN_TIME, mins_late)
                    else:
                        log.info("[CH5] Missed scheduled %s run — catching up now", SCANNER_RUN_TIME)
                        await _run_scanner_once()
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[CH5] Next scanner run at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[CH5] Not a trading day, skipping scanner")
                continue

            await _run_scanner_once()

    # asyncio.get_event_loop().create_task(_scanner_scheduler())
    log.info("Scanner (ch5) DISABLED — only OEH + OEL + ORB active")

    # --- Pre-warm: load master + build universe in background thread ---
    try:
        await _ensure_master_loaded()
        log.info("[STARTUP] Master pre-warmed: %d instruments, universe ready", len(_cached_master or []))
    except Exception as exc:
        log.warning("[STARTUP] Master pre-warm failed (will retry at scan time): %s", exc)

    _recover_capital_from_db()

    # --- Pre-market warm-up: refresh token + master at 08:55 IST daily ---
    async def _pre_market_warmup():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        from src.broker.upstox_data import automated_login
        IST = ZoneInfo(config.TIMEZONE)

        while True:
            now = datetime.now(IST)
            target = now.replace(hour=8, minute=55, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)
            wait_secs = (target - now).total_seconds()
            log.info("[WARMUP] Next pre-market warmup at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[WARMUP] Not a trading day, skipping")
                continue

            try:
                log.info("[WARMUP] Refreshing Upstox token...")
                await asyncio.to_thread(automated_login)
                log.info("[WARMUP] Token refreshed OK")
            except Exception as exc:
                log.error("[WARMUP] Token refresh failed: %s", exc)

            try:
                global _cached_master, _cached_master_date
                _cached_master = None
                _cached_master_date = None
                await _ensure_master_loaded()
                log.info("[WARMUP] Master pre-loaded: %d instruments — ready for 09:15",
                         len(_cached_master or []))
                _notify("*[WARMUP] Pre-market ready* — token refreshed, "
                        f"{len(_cached_master or [])} instruments loaded. Ready for 09:15.")
            except Exception as exc:
                log.error("[WARMUP] Master pre-load failed: %s", exc)

    asyncio.get_event_loop().create_task(_pre_market_warmup())
    log.info("Pre-market warmup scheduled — runs daily at 08:55 IST")

    # --- OEH Scanner: run once daily at OEH_RUN_TIME ---
    async def _oeh_scheduler():
        """Wait until OEH_RUN_TIME IST each day, then scan for OEH stocks."""
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, OEH_RUN_TIME.split(":"))
        first_run = True

        while True:
            if not OEH_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 300:
                        log.info("[OEH] Missed scheduled %s by %.0f min — market likely closed, skipping", OEH_RUN_TIME, mins_late)
                        continue
                    log.info("[OEH] Missed scheduled %s run — catching up now", OEH_RUN_TIME)
                    try:
                        await _run_oeh_scan()
                    except Exception as exc:
                        log.error("[OEH] Catch-up scan failed: %s", exc, exc_info=True)
                else:
                    continue
            else:
                first_run = False

                target = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now >= target:
                    target += timedelta(days=1)

                wait_secs = (target - now).total_seconds()
                log.info("[OEH] Next scan at %s IST (in %.0f min)",
                         target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
                await asyncio.sleep(wait_secs)

                if not mc.is_trading_day():
                    log.info("[OEH] Not a trading day, skipping scan")
                    continue

                try:
                    await _run_oeh_scan()
                except Exception as exc:
                    log.error("[OEH] Scheduler scan failed: %s", exc, exc_info=True)

            log.info("[OEH] Single scan done — no re-entries, waiting for next trading day")

            # Sleep until next trading day's scheduled time
            now3 = datetime.now(IST)
            next_run = now3.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=1)
            wait_next = (next_run - now3).total_seconds()
            log.info("[OEH] Done for today. Next scan at %s IST (in %.0f min)",
                     next_run.strftime("%Y-%m-%d %H:%M"), wait_next / 60)
            await asyncio.sleep(wait_next)
            first_run = True

    # asyncio.get_event_loop().create_task(_oeh_scheduler())
    log.info("OEH scanner started — runs daily at %s IST", OEH_RUN_TIME)

    # --- OEH Early List: send stock list at 09:16 IST ---
    async def _oeh_list_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, OEH_LIST_TIME.split(":"))

        while True:
            now = datetime.now(IST)
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[OEH-LIST] Next early list at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[OEH-LIST] Not a trading day, skipping")
                continue

            await _run_oeh_list()

    # asyncio.get_event_loop().create_task(_oeh_list_scheduler())
    log.info("OEH early list scheduler started — runs daily at %s IST", OEH_LIST_TIME)

    # --- OEL Scanner: run once daily at OEL_RUN_TIME ---
    async def _oel_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, OEL_RUN_TIME.split(":"))
        first_run = True

        while True:
            if not OEL_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 300:
                        log.info("[OEL] Missed scheduled %s by %.0f min — too stale, skipping", OEL_RUN_TIME, mins_late)
                    else:
                        log.info("[OEL] Missed scheduled %s run — catching up now", OEL_RUN_TIME)
                        try:
                            await _run_oel_scan()
                        except Exception as exc:
                            log.error("[OEL] Catch-up scan failed: %s", exc, exc_info=True)
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[OEL] Next scan at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[OEL] Not a trading day, skipping scan")
                continue

            try:
                await _run_oel_scan()
            except Exception as exc:
                log.error("[OEL] Scheduler scan failed: %s", exc, exc_info=True)

    # DISABLED — only CH1/CH2/CH3/OEH active
    # asyncio.get_event_loop().create_task(_oel_scheduler())
    # log.info("OEL scanner started — runs daily at %s IST", OEL_RUN_TIME)

    # --- OEL Early List: send stock list at 09:16 IST ---
    async def _oel_list_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, OEL_LIST_TIME.split(":"))

        while True:
            now = datetime.now(IST)
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[OEL-LIST] Next early list at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[OEL-LIST] Not a trading day, skipping")
                continue

            await _run_oel_list()

    # asyncio.get_event_loop().create_task(_oel_list_scheduler())
    log.info("OEL early list scheduler started — runs daily at %s IST", OEL_LIST_TIME)

    # --- ORB Scanner: runs at 09:25 (initial) + 09:45 (rescan with recycled capital) ---
    ORB_RESCAN_TIME = "09:45"

    async def _orb_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, ORB_RUN_TIME.split(":"))
        h2, m2 = map(int, ORB_RESCAN_TIME.split(":"))
        first_run = True

        while True:
            if not ORB_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    rescan_t = now.replace(hour=h2, minute=m2, second=0, microsecond=0)
                    rescan_late = (now - rescan_t).total_seconds() / 60 if now > rescan_t else -1
                    if mins_late <= 300:
                        if ORB_SKIP_FIRST_SCAN:
                            log.info("[ORB] Skipping first scan (catch-up) — waiting for rescan")
                        else:
                            log.info("[ORB] Missed scheduled %s run — catching up now (%.0f min late)", ORB_RUN_TIME, mins_late)
                            try:
                                await _run_orb_scan()
                            except Exception as exc:
                                log.error("[ORB] Catch-up scan failed: %s", exc, exc_info=True)
                        if now > rescan_t:
                            log.info("[ORB] Also missed rescan at %s — running now", ORB_RESCAN_TIME)
                            try:
                                await _run_orb_scan()
                            except Exception as exc:
                                log.error("[ORB] Catch-up rescan failed: %s", exc, exc_info=True)
                    elif now > rescan_t and rescan_late <= 300:
                        log.info("[ORB] Initial %s too stale (%.0f min), but rescan %s only %.0f min late — running",
                                 ORB_RUN_TIME, mins_late, ORB_RESCAN_TIME, rescan_late)
                        try:
                            await _run_orb_scan()
                        except Exception as exc:
                            log.error("[ORB] Catch-up rescan failed: %s", exc, exc_info=True)
                    else:
                        log.info("[ORB] Missed scheduled %s by %.0f min — too stale, skipping", ORB_RUN_TIME, mins_late)
                    # Fall through to rescan loop (don't skip to next day)
                else:
                    first_run = False

                    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    if now >= target:
                        target += timedelta(days=1)

                    wait_secs = (target - now).total_seconds()
                    log.info("[ORB] Next scan at %s IST (in %.0f min)",
                             target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
                    await asyncio.sleep(wait_secs)

                    if not mc.is_trading_day():
                        log.info("[ORB] Not a trading day, skipping scan")
                        continue

                    if ORB_SKIP_FIRST_SCAN:
                        log.info("[ORB] Skipping first scan (09:25) — waiting for rescan")
                    else:
                        try:
                            await _run_orb_scan()
                        except Exception as exc:
                            log.error("[ORB] Scheduler scan failed: %s", exc, exc_info=True)

            # Rescan every 5 min until market close, whenever capital is freed
            while True:
                await asyncio.sleep(300)
                if not mc.is_market_open():
                    log.info("[ORB] Market closed, stopping rescans")
                    break
                if _orb_daily_cap_hit():
                    log.info("[ORB] Daily cap hit, stopping rescans")
                    break
                if _orb_daily_trade_count >= ORB_MAX_TRADES_PER_DAY:
                    log.info("[ORB] Daily trade cap reached (%d), stopping rescans", ORB_MAX_TRADES_PER_DAY)
                    break
                if _orb_capital_avail > 5000:
                    log.info("[ORB] Rescan starting — ₹%.0f available", _orb_capital_avail)
                    try:
                        await _run_orb_scan()
                    except Exception as exc:
                        log.error("[ORB] Rescan failed: %s", exc, exc_info=True)
                else:
                    log.debug("[ORB] Rescan skipped — only ₹%.0f available", _orb_capital_avail)

            # Sleep until next trading day's scheduled time (fixes after-hours spam)
            now3 = datetime.now(IST)
            next_run = now3.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=1)
            wait_next = (next_run - now3).total_seconds()
            log.info("[ORB] Done for today. Next scan at %s IST (in %.0f min)",
                     next_run.strftime("%Y-%m-%d %H:%M"), wait_next / 60)
            await asyncio.sleep(wait_next)
            first_run = True

    # asyncio.get_event_loop().create_task(_orb_scheduler())
    log.info("ORB scanner started — runs at %s + %s IST (capital: ₹%.0f)",
             ORB_RUN_TIME, ORB_RESCAN_TIME, ORB_CAPITAL)

    # --- BSQ (Bollinger Squeeze Breakout) Scanner ---

    async def _run_bsq_scan():
        """Scan F&O universe for Bollinger squeeze breakout signals on 5-min candles."""
        global _bsq_daily_trade_count
        import math
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from src.broker.upstox_data import UpstoxData, load_cached_token

        IST = ZoneInfo(config.TIMEZONE)
        if not mc.is_market_open():
            log.info("[BSQ] Market not open, skipping scan")
            return

        if _bsq_daily_cap_hit():
            log.info("[BSQ] Daily cap already hit (pnl=₹%.0f), skipping scan", _bsq_daily_pnl)
            return

        now = datetime.now(IST)
        cutoff_h, cutoff_m = map(int, BSQ_TIME_CUTOFF.split(":"))
        if now.hour > cutoff_h or (now.hour == cutoff_h and now.minute > cutoff_m):
            log.info("[BSQ] Past time cutoff %s, skipping scan", BSQ_TIME_CUTOFF)
            return

        if _bsq_capital_avail < 5000:
            log.debug("[BSQ] Only ₹%.0f available, skipping scan", _bsq_capital_avail)
            return

        token = load_cached_token()
        if not token:
            log.error("[BSQ] No valid Upstox token")
            return

        try:
            await _ensure_master_loaded()
        except Exception as exc:
            log.error("[BSQ] Failed to load instrument master: %s", exc)
            return

        ud = UpstoxData(access_token=token)
        eq_keys = _cached_eq_keys
        lot_sizes = _cached_lot_sizes

        today = now.date()
        from_dt = datetime.combine(today, datetime.min.time()).replace(hour=9, minute=15)
        to_dt = now

        sym_key_pairs_all = [
            (sym, eq_keys[sym]) for sym in OEH_UNIVERSE
            if sym not in BSQ_BLOCKLIST and sym in eq_keys
        ]

        # Bulk OHLC pre-filter: only fetch candles for stocks with some volatility
        try:
            all_eq_keys = [key for _, key in sym_key_pairs_all]
            key_to_sym = {key: sym for sym, key in sym_key_pairs_all}
            bulk_ohlc = ud.market_quote_ohlc(all_eq_keys)
        except Exception as exc:
            log.warning("[BSQ] Bulk OHLC failed (%s), fetching all stocks", exc)
            bulk_ohlc = {}

        if bulk_ohlc:
            sym_key_pairs = []
            for key, ohlc in bulk_ohlc.items():
                sym = key_to_sym.get(key)
                if not sym:
                    continue
                opn, high, low = ohlc.get("open", 0), ohlc.get("high", 0), ohlc.get("low", 0)
                if opn <= 0:
                    continue
                day_range_pct = (high - low) / opn * 100
                if day_range_pct < 1.0:
                    continue
                sym_key_pairs.append((sym, eq_keys[sym]))
            log.info("[BSQ] Bulk OHLC pre-filter: %d/%d stocks have range > 1.0%%",
                     len(sym_key_pairs), len(sym_key_pairs_all))
        else:
            sym_key_pairs = sym_key_pairs_all

        all_candles = await _parallel_fetch_candles(ud, sym_key_pairs, from_dt, to_dt, "5minute",
                                                    batch_size=40, label="BSQ")

        candidates = []
        for sym, candles in all_candles.items():
            if not candles or len(candles) < 25:
                continue

            # Compute Bollinger Bands
            closes = []
            widths = []
            was_squeezed = False

            for ci, c_bar in enumerate(candles):
                closes.append(c_bar["close"])
                c_ts = str(c_bar.get("date") or c_bar.get("timestamp") or ci)
                seen_key = f"bsq:{sym}:{c_ts}"

                if len(closes) < BSQ_BB_PERIOD:
                    continue

                window = closes[-BSQ_BB_PERIOD:]
                sma = sum(window) / BSQ_BB_PERIOD
                var = sum((x - sma) ** 2 for x in window) / BSQ_BB_PERIOD
                std = math.sqrt(var)
                bb_upper = sma + BSQ_BB_STD * std
                bb_lower = sma - BSQ_BB_STD * std
                bb_width = (bb_upper - bb_lower) / sma if sma > 0 else 0
                widths.append(bb_width)

                # Compute bandwidth percentile
                if len(widths) >= 10:
                    recent_w = sorted(widths[-50:])
                    rank = sum(1 for w in recent_w if bb_width > w)
                    pctile = (rank / len(recent_w)) * 100
                else:
                    pctile = 50

                if pctile <= BSQ_SQUEEZE_PCTILE:
                    was_squeezed = True
                    continue

                if was_squeezed and seen_key not in _bsq_processed_candles:
                    price = c_bar["close"]
                    if price > bb_upper:
                        candidates.append({
                            "symbol": sym,
                            "option_type": "CE",
                            "breakout_strength": (price - bb_upper) / bb_upper * 100 if bb_upper > 0 else 0,
                            "close": price,
                            "_seen_key": seen_key,
                        })
                        was_squeezed = False
                    elif price < bb_lower:
                        candidates.append({
                            "symbol": sym,
                            "option_type": "PE",
                            "breakout_strength": (bb_lower - price) / bb_lower * 100 if bb_lower > 0 else 0,
                            "close": price,
                            "_seen_key": seen_key,
                        })
                        was_squeezed = False
                    else:
                        was_squeezed = False

            # Mark all candles as processed
            for ci, c_bar in enumerate(candles):
                c_ts = str(c_bar.get("date") or c_bar.get("timestamp") or ci)
                _bsq_processed_candles.add(f"bsq:{sym}:{c_ts}")

        if not candidates:
            log.info("[BSQ] No new squeeze breakout signals (%d stocks scanned)", len(all_candles))
            return

        # NIFTY direction filter — FLAT = both sides allowed
        regime = await _detect_nifty_regime()
        if regime == "BEARISH":
            before = len(candidates)
            candidates = [c for c in candidates if c["option_type"] != "CE"]
            skipped_nifty = before - len(candidates)
            if skipped_nifty:
                log.info("[BSQ] NIFTY BEARISH — skipped %d CE candidates", skipped_nifty)
        elif regime == "BULLISH":
            before = len(candidates)
            candidates = [c for c in candidates if c["option_type"] != "PE"]
            skipped_nifty = before - len(candidates)
            if skipped_nifty:
                log.info("[BSQ] NIFTY BULLISH — skipped %d PE candidates", skipped_nifty)
        elif regime == "FLAT":
            log.info("[BSQ] NIFTY FLAT — allowing both CE and PE candidates")

        candidates.sort(key=lambda x: x["breakout_strength"], reverse=True)
        log.info("[BSQ] Found %d squeeze breakout candidates (after NIFTY filter)", len(candidates))

        if not _bsq_capital_locked:
            _bsq_init_capital()

        executed = 0
        skipped_capital = 0
        skipped_guardrail = 0

        for c in candidates:
            if _bsq_daily_cap_hit():
                break
            if _bsq_capital_avail < 5000:
                skipped_capital += len(candidates) - candidates.index(c)
                break

            sym = c["symbol"]

            if _bsq_sym_entry_count.get(sym, 0) >= BSQ_MAX_ENTRIES_PER_SYM:
                skipped_guardrail += 1
                continue

            if BSQ_SL_COOLDOWN and sym in _bsq_sl_blocked:
                skipped_guardrail += 1
                continue

            ot = c["option_type"]
            parsed = _resolve_atm_strike(sym, ot)
            if parsed is None:
                continue

            bsq_lot = lot_sizes.get(sym, 1) * 2
            sl_pct_price = parsed.trigger_price * (1 - BSQ_SL_PCT)
            sl_cap_price = parsed.trigger_price - (BSQ_MAX_SL / bsq_lot)
            parsed.stop_loss = round(max(sl_pct_price, sl_cap_price), 2)
            parsed.targets = []

            trade_capital = parsed.trigger_price * bsq_lot
            if trade_capital > _bsq_capital_avail:
                skipped_capital += 1
                continue

            bsq_ch = "bsq_ce" if ot == "CE" else "bsq_pe"
            result = execute_signal(parsed, channel=bsq_ch, max_lots=2)
            if result["placed"]:
                actual_capital = result["entry"] * result["qty"]
                _bsq_allocate(result["trade_id"], actual_capital)
                _bsq_sym_entry_count[sym] = _bsq_sym_entry_count.get(sym, 0) + 1
                _bsq_daily_trade_count += 1
                executed += 1
                _notify(
                    f"*[BSQ] Trade #{executed}*\n"
                    f"{result['symbol']} {ot} x{result['qty']}\n"
                    f"Entry: {result['entry']} | SL: {result['sl']} | Floors: ₹2K→₹3.5K→...\n"
                    f"Squeeze breakout: {c['breakout_strength']:.2f}%\n"
                    f"Capital: ₹{actual_capital:,.0f} locked | ₹{_bsq_capital_avail:,.0f} available"
                )

        if executed > 0:
            _notify(
                f"*[BSQ] Scan: {executed} trades placed*\n"
                f"Candidates: {len(candidates)} | Skip (capital): {skipped_capital}\n"
                f"Capital: ₹{_bsq_capital_avail:,.0f}"
            )
        log.info("[BSQ] Scan done: %d executed, %d skip(cap), %d skip(guard)",
                 executed, skipped_capital, skipped_guardrail)

    async def _bsq_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, BSQ_RUN_TIME.split(":"))
        first_run = True

        while True:
            if first_run:
                first_run = False
                now = datetime.now(IST)
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 300:
                        log.info("[BSQ] Missed scheduled %s by %.0f min — skipping", BSQ_RUN_TIME, mins_late)
                    else:
                        log.info("[BSQ] Missed scheduled %s run — catching up now", BSQ_RUN_TIME)
                        try:
                            await _run_bsq_scan()
                        except Exception as exc:
                            log.error("[BSQ] Catch-up scan failed: %s", exc, exc_info=True)
                else:
                    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    if now >= target:
                        target += timedelta(days=1)
                    wait_secs = (target - now).total_seconds()
                    log.info("[BSQ] Next scan at %s IST (in %.0f min)",
                             target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
                    await asyncio.sleep(wait_secs)

                    if not mc.is_trading_day():
                        first_run = True
                        continue

                    try:
                        await _run_bsq_scan()
                    except Exception as exc:
                        log.error("[BSQ] Scheduler scan failed: %s", exc, exc_info=True)

            while True:
                await asyncio.sleep(BSQ_RESCAN_INTERVAL)
                if not mc.is_market_open():
                    log.info("[BSQ] Market closed, stopping rescans")
                    break
                if _bsq_daily_cap_hit():
                    log.info("[BSQ] Daily cap hit, stopping rescans")
                    break
                now2 = datetime.now(IST)
                ch, cm2 = map(int, BSQ_TIME_CUTOFF.split(":"))
                if now2.hour > ch or (now2.hour == ch and now2.minute > cm2):
                    log.info("[BSQ] Past cutoff %s, stopping rescans", BSQ_TIME_CUTOFF)
                    break
                if _bsq_capital_avail > 5000:
                    log.info("[BSQ] Rescan starting — ₹%.0f available", _bsq_capital_avail)
                    try:
                        await _run_bsq_scan()
                    except Exception as exc:
                        log.error("[BSQ] Rescan failed: %s", exc, exc_info=True)
                else:
                    log.debug("[BSQ] Rescan skipped — only ₹%.0f available", _bsq_capital_avail)

            # Sleep until next trading day's scheduled time (fixes after-hours spam)
            now3 = datetime.now(IST)
            next_run = now3.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=1)
            wait_next = (next_run - now3).total_seconds()
            log.info("[BSQ] Done for today. Next scan at %s IST (in %.0f min)",
                     next_run.strftime("%Y-%m-%d %H:%M"), wait_next / 60)
            await asyncio.sleep(wait_next)
            first_run = True

    # if BSQ_ENABLED:
    #     asyncio.get_event_loop().create_task(_bsq_scheduler())
        log.info("BSQ scanner started — runs from %s IST every %ds (capital: ₹%.0f)",
                 BSQ_RUN_TIME, BSQ_RESCAN_INTERVAL, BSQ_CAPITAL)

    # --- PDHL Scanner: runs at 09:25 (initial) + 09:45 (rescan) ---
    PDHL_RESCAN_TIME = "09:45"

    async def _pdhl_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, PDHL_RUN_TIME.split(":"))
        h2, m2 = map(int, PDHL_RESCAN_TIME.split(":"))
        first_run = True

        while True:
            if not PDHL_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 30:
                        log.info("[PDHL] Missed scheduled %s by %.0f min — too stale, skipping", PDHL_RUN_TIME, mins_late)
                    else:
                        log.info("[PDHL] Missed scheduled %s run — catching up now", PDHL_RUN_TIME)
                        try:
                            await _run_pdhl_scan()
                        except Exception as exc:
                            log.error("[PDHL] Catch-up scan failed: %s", exc, exc_info=True)
                        rescan_t = now.replace(hour=h2, minute=m2, second=0, microsecond=0)
                        if now > rescan_t:
                            log.info("[PDHL] Also missed rescan at %s — running now", PDHL_RESCAN_TIME)
                            try:
                                await _run_pdhl_scan()
                            except Exception as exc:
                                log.error("[PDHL] Catch-up rescan failed: %s", exc, exc_info=True)
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[PDHL] Next scan at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[PDHL] Not a trading day, skipping scan")
                continue

            try:
                await _run_pdhl_scan()
            except Exception as exc:
                log.error("[PDHL] Scheduler scan failed: %s", exc, exc_info=True)

            # Rescan every 5 min until market close, whenever capital is freed
            while True:
                await asyncio.sleep(300)
                if not mc.is_market_open():
                    log.info("[PDHL] Market closed, stopping rescans")
                    break
                if _pdhl_daily_cap_hit():
                    log.info("[PDHL] Daily cap hit, stopping rescans")
                    break
                if _pdhl_capital_avail > 5000:
                    log.info("[PDHL] Rescan starting — ₹%.0f available", _pdhl_capital_avail)
                    try:
                        await _run_pdhl_scan()
                    except Exception as exc:
                        log.error("[PDHL] Rescan failed: %s", exc, exc_info=True)
                else:
                    log.debug("[PDHL] Rescan skipped — only ₹%.0f available", _pdhl_capital_avail)

    # asyncio.get_event_loop().create_task(_pdhl_scheduler())
    log.info("PDHL scanner DISABLED — only OEH + OEL + ORB active")

    # --- ORF Scanner: runs at 09:30, rescans every 5 min until 11:30 ---
    async def _orf_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, ORF_RUN_TIME.split(":"))
        first_run = True

        while True:
            if not ORF_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 30:
                        log.info("[ORF] Missed scheduled %s by %.0f min — too stale, skipping", ORF_RUN_TIME, mins_late)
                    else:
                        log.info("[ORF] Missed scheduled %s run — catching up now", ORF_RUN_TIME)
                        try:
                            await _run_orf_scan()
                        except Exception as exc:
                            log.error("[ORF] Catch-up scan failed: %s", exc, exc_info=True)
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[ORF] Next scan at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[ORF] Not a trading day, skipping scan")
                continue

            try:
                await _run_orf_scan()
            except Exception as exc:
                log.error("[ORF] Scheduler scan failed: %s", exc, exc_info=True)

            # Rescan every 5 min until ORF_TIME_EXIT
            while True:
                await asyncio.sleep(300)
                now2 = datetime.now(IST)
                if not mc.is_market_open() or now2.strftime("%H:%M") >= ORF_TIME_EXIT:
                    log.info("[ORF] Past %s or market closed, stopping rescans", ORF_TIME_EXIT)
                    break
                if _orf_daily_cap_hit():
                    log.info("[ORF] Daily cap hit, stopping rescans")
                    break
                if _orf_capital_avail > 5000:
                    log.info("[ORF] Rescan starting — ₹%.0f available", _orf_capital_avail)
                    try:
                        await _run_orf_scan()
                    except Exception as exc:
                        log.error("[ORF] Rescan failed: %s", exc, exc_info=True)

    # asyncio.get_event_loop().create_task(_orf_scheduler())
    log.info("ORF scanner DISABLED — only OEH + OEL + ORB active")

    # --- AFT Scanner: runs at 13:35, rescans every 5 min until 15:10 ---
    async def _aft_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, AFT_RUN_TIME.split(":"))
        first_run = True

        while True:
            if not AFT_ENABLED:
                await asyncio.sleep(60)
                continue

            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 30:
                        log.info("[AFT] Missed scheduled %s by %.0f min — too stale, skipping", AFT_RUN_TIME, mins_late)
                    else:
                        log.info("[AFT] Missed scheduled %s run — catching up now", AFT_RUN_TIME)
                        try:
                            await _run_aft_scan()
                        except Exception as exc:
                            log.error("[AFT] Catch-up scan failed: %s", exc, exc_info=True)
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[AFT] Next scan at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[AFT] Not a trading day, skipping scan")
                continue

            try:
                await _run_aft_scan()
            except Exception as exc:
                log.error("[AFT] Scheduler scan failed: %s", exc, exc_info=True)

            # Rescan every 5 min until AFT_HARD_EXIT
            while True:
                await asyncio.sleep(300)
                now2 = datetime.now(IST)
                if not mc.is_market_open() or now2.strftime("%H:%M") >= AFT_HARD_EXIT:
                    log.info("[AFT] Past %s or market closed, stopping rescans", AFT_HARD_EXIT)
                    break
                if _aft_daily_cap_hit():
                    log.info("[AFT] Daily cap hit, stopping rescans")
                    break
                if _aft_capital_avail > 5000:
                    log.info("[AFT] Rescan starting — ₹%.0f available", _aft_capital_avail)
                    try:
                        await _run_aft_scan()
                    except Exception as exc:
                        log.error("[AFT] Rescan failed: %s", exc, exc_info=True)

    # asyncio.get_event_loop().create_task(_aft_scheduler())
    log.info("AFT scanner DISABLED — only OEH + OEL + ORB active")

    # --- Stock Credit Spread Runner: run once daily at 09:45 IST ---
    STOCK_RUN_TIME = "09:45"

    async def _stock_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, STOCK_RUN_TIME.split(":"))
        first_run = True

        while True:
            now = datetime.now(IST)

            if first_run and mc.is_trading_day():
                first_run = False
                scheduled = now.replace(hour=h, minute=m, second=0, microsecond=0)
                if now > scheduled:
                    mins_late = (now - scheduled).total_seconds() / 60
                    if mins_late > 30:
                        log.info("[STOCK] Missed scheduled %s by %.0f min — too stale, skipping", STOCK_RUN_TIME, mins_late)
                    else:
                        log.info("[STOCK] Missed scheduled %s run — catching up now", STOCK_RUN_TIME)
                        try:
                            await _run_stock_strategy()
                        except Exception as exc:
                            log.error("[STOCK] Catch-up run failed: %s", exc, exc_info=True)
                    continue
            first_run = False

            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[STOCK] Next run at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[STOCK] Not a trading day, skipping")
                continue

            try:
                await _run_stock_strategy()
            except Exception as exc:
                log.error("[STOCK] Scheduler run failed: %s", exc, exc_info=True)

    async def _run_stock_strategy():
        """Run stock credit spread strategies for today."""
        from src.strategy.stock_runner import run_day
        from src.utils import market_calendar as mc
        import asyncio

        today = mc.now_ist().date()
        log.info("[STOCK] Running stock credit spread strategies for %s", today)
        _notify(f"*[STOCK] Running credit spread strategies for {today}...*")

        result = await asyncio.get_event_loop().run_in_executor(None, run_day, today, 1)

        total_pnl = 0.0
        total_trades = 0
        lines = []
        for strat, data in result.items():
            strat_pnl = data.get("day_pnl", 0)
            stocks = {k: v for k, v in data.get("stocks", {}).items() if not v.get("skipped")}
            total_pnl += strat_pnl
            total_trades += len(stocks)
            if stocks:
                lines.append(f"  {strat}: ₹{strat_pnl:+,.0f} ({len(stocks)} trades)")

        summary = "\n".join(lines) if lines else "  No new trades today"
        log.info("[STOCK] Done: %d trades, P&L: ₹%.0f\n%s", total_trades, total_pnl, summary)
        _notify(
            f"*[STOCK] Credit spreads — {today}*\n"
            f"Trades: {total_trades} | P&L: ₹{total_pnl:+,.0f}\n{summary}"
        )

    # asyncio.get_event_loop().create_task(_stock_scheduler())
    log.info("Stock strategy DISABLED — only OEH + OEL + ORB active")

    # --- EOD Report: send daily at 15:35 IST ---
    async def _eod_report_scheduler():
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        IST = ZoneInfo(config.TIMEZONE)

        h, m = map(int, EOD_REPORT_TIME.split(":"))

        while True:
            now = datetime.now(IST)
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if now >= target:
                target += timedelta(days=1)

            wait_secs = (target - now).total_seconds()
            log.info("[EOD] Next report at %s IST (in %.0f min)",
                     target.strftime("%Y-%m-%d %H:%M"), wait_secs / 60)
            await asyncio.sleep(wait_secs)

            if not mc.is_trading_day():
                log.info("[EOD] Not a trading day, skipping report")
                continue

            try:
                send_eod_report()
            except Exception as exc:
                log.error("[EOD] Failed to send report: %s", exc)

    asyncio.get_event_loop().create_task(_eod_report_scheduler())
    log.info("EOD report scheduler started — runs daily at %s IST", EOD_REPORT_TIME)

    if not _telegram_connected:
        log.info("Telegram offline — skipping channel signal handler, scanners running")

    @client.on(events.NewMessage(outgoing=True, pattern=r'^/(stop|start)ch3$'))
    async def on_ch3_command(event):
        global CH3_ENABLED
        cmd = event.message.text.strip().lower()
        if cmd == "/stopch3":
            CH3_ENABLED = False
            _ch3_set_enabled(False)
            log.info("[CH3] DISABLED by user command")
            _notify("*[CH3] STOPPED* — no new trades will be placed. Open trades will still be monitored.")
        elif cmd == "/startch3":
            CH3_ENABLED = True
            _ch3_set_enabled(True)
            log.info("[CH3] ENABLED by user command")
            _notify("*[CH3] STARTED* — live trading resumed (1 lot SENSEX).")

    _last_msg_time = [_time.time()]

    _all_listen = listen_channels + vip_listen_channels  # for reference

    @client.on(events.NewMessage(chats=listen_channels if _telegram_connected else []))
    async def on_signal(event):
        global _ch2_queued_signal, _ch2_queued_task, _ch2_trigger_held, _ch2_last_executed, _ch2_last_reentry_ts
        global _ch2_trigger_held_msg_id, _ch2_trigger_held_is_fallback, _ch2_trigger_held_is_reentry
        global _ch2_buffer_start_id, _ch2_reentry_origins

        _last_msg_time[0] = _time.time()

        text = event.message.text or ""
        if not text.strip():
            return

        chat_id = event.chat_id
        if chat_id in ch3_ids:
            channel, ch_label = "ch3", "CH3"
        elif chat_id in ch2_ids:
            _is_vip = (ch2_vip_int and chat_id == ch2_vip_int)
            channel, ch_label = "ch2", ("CH2-VIP" if _is_vip else "CH2")
        elif chat_id in ch1b_ids:
            channel, ch_label = "ch1b", "CH1B"
        else:
            channel, ch_label = "ch1", "CH1"

        log.info("[%s] Channel message: %s", ch_label, text[:120])


        # --- CH2: handle control messages before parsing ---
        if channel == "ch2":
            # Track reply chains for chain-walking
            if event.message.reply_to and event.message.reply_to.reply_to_msg_id:
                _ch2_msg_replies[event.message.id] = event.message.reply_to.reply_to_msg_id

            upper_ctl = text.strip().upper()

            # "WAIT FOR TRIGGER" or "ENTER AFTER BREAK" — hold the queued signal
            if (re.search(r'WAIT\s+FOR\s+TRIGGER', upper_ctl)
                    or re.search(r'ENTER\s+AFTER\s+BREAK', upper_ctl)
                    or re.search(r'WAIT\s+FOR\s+RANGE', upper_ctl)):
                if _ch2_queued_task and _ch2_queued_signal:
                    _ch2_queued_task.cancel()
                    _ch2_trigger_held = _ch2_queued_signal
                    _ch2_trigger_held_msg_id = event.message.id
                    _ch2_trigger_held_is_fallback = False
                    _ch2_trigger_held_is_reentry = False
                    _ch2_queued_signal = None
                    _ch2_queued_task = None
                    log.info("[CH2] WAIT FOR TRIGGER — held: %s %s %s",
                             _ch2_trigger_held.symbol, int(_ch2_trigger_held.strike),
                             _ch2_trigger_held.option_type)
                    _notify(f"[CH2] Signal held — waiting for trigger:\n"
                            f"{_ch2_trigger_held.symbol} {int(_ch2_trigger_held.strike)} "
                            f"{_ch2_trigger_held.option_type}")
                else:
                    log.info("[CH2] WAIT FOR TRIGGER — no queued signal to hold")
                return

            # STRIKE CORRECTION: "It's XXXXX CE/PE"
            corr_m = re.search(r"IT'?S\s+(\d+)\s+(CE|PE)", upper_ctl)
            if corr_m and len(text.strip()) < 30:
                new_strike = float(corr_m.group(1))
                new_opt = corr_m.group(2)
                if _ch2_trigger_held:
                    old = _ch2_trigger_held
                    _ch2_trigger_held = ParsedSignal(
                        action=old.action, symbol=old.symbol,
                        strike=new_strike, option_type=new_opt,
                        trigger_price=old.trigger_price,
                        stop_loss=old.stop_loss, targets=old.targets,
                    )
                    _ch2_msg_signals[event.message.id] = _ch2_trigger_held
                    log.info("[CH2] STRIKE CORRECTION: %s %s %s → %s %s",
                             old.symbol, int(old.strike), old.option_type,
                             int(new_strike), new_opt)
                elif _ch2_queued_signal:
                    old = _ch2_queued_signal
                    _ch2_queued_signal = ParsedSignal(
                        action=old.action, symbol=old.symbol,
                        strike=new_strike, option_type=new_opt,
                        trigger_price=old.trigger_price,
                        stop_loss=old.stop_loss, targets=old.targets,
                    )
                    _ch2_msg_signals[event.message.id] = _ch2_queued_signal
                    log.info("[CH2] STRIKE CORRECTION: %s %s %s → %s %s",
                             old.symbol, int(old.strike), old.option_type,
                             int(new_strike), new_opt)
                return

            # "Active"/"Actt" — execute held signal OR reply-to signal
            clean_ctl = re.sub(r'[\U0001F600-\U0001FAFF☀-➿❤️‍\s]+', '', text).strip()
            if (re.search(r'\bACTIVE\b|\bACTT\b', upper_ctl)
                    and not re.search(r'NOT\s+ACTIVE', upper_ctl)
                    and len(clean_ctl) < 15):
                act_sig = None
                act_origin = event.message.id
                act_is_fallback = False
                # Try reply chain first
                if event.message.reply_to and event.message.reply_to.reply_to_msg_id:
                    act_sig = _ch2_resolve_signal_via_chain(event.message.reply_to.reply_to_msg_id)
                    if act_sig:
                        act_origin = event.message.id
                        log.info("[CH2] ACTIVE via chain from #%d: %s %s %s",
                                 event.message.reply_to.reply_to_msg_id,
                                 act_sig.symbol, int(act_sig.strike), act_sig.option_type)
                # Check if reply chain resolved through a re-entry origin
                act_is_reentry = bool(
                    event.message.reply_to
                    and event.message.reply_to.reply_to_msg_id in _ch2_reentry_origins
                ) if act_sig else False
                # Fall back to trigger_held
                if not act_sig and _ch2_trigger_held:
                    # If a NEAR just auto-flushed within 90s, bare Active (no reply)
                    # is confirming that flush, not firing trigger_held
                    has_reply = event.message.reply_to and event.message.reply_to.reply_to_msg_id
                    if not has_reply and (_time.time() - _ch2_last_near_flush_ts) < 90:
                        log.info("[CH2] ACTIVE ignored: NEAR just flushed, bare Active confirms flush")
                        return
                    act_sig = _ch2_trigger_held
                    act_origin = _ch2_trigger_held_msg_id or event.message.id
                    act_is_fallback = _ch2_trigger_held_is_fallback
                    act_is_reentry = _ch2_trigger_held_is_reentry
                if act_sig:
                    _ch2_trigger_held = None
                    _ch2_trigger_held_is_reentry = False
                    if _ch2_can_execute(act_sig, event.message.id,
                                        origin_msg_id=act_origin, is_fallback=act_is_fallback,
                                        own_root=act_is_reentry):
                        log.info("[CH2] ACTIVE — executing: %s %s %s",
                                 act_sig.symbol, int(act_sig.strike), act_sig.option_type)
                        _notify(f"[CH2] Trigger ACTIVE — executing:\n"
                                f"{act_sig.symbol} {int(act_sig.strike)} {act_sig.option_type}")
                        await asyncio.to_thread(_execute_and_notify, act_sig, channel, ch_label)
                    _ch2_msg_signals[event.message.id] = act_sig
                return

            # "Focus" as reply — hold the replied-to signal for later activation
            if (re.search(r'\bFOCUS\b', upper_ctl) and len(clean_ctl) < 15
                    and event.message.reply_to and event.message.reply_to.reply_to_msg_id):
                ref_sig = _ch2_resolve_signal_via_chain(event.message.reply_to.reply_to_msg_id)
                if ref_sig:
                    _ch2_trigger_held = ref_sig
                    _ch2_trigger_held_msg_id = event.message.id
                    _ch2_trigger_held_is_fallback = False
                    _ch2_trigger_held_is_reentry = False
                    _ch2_msg_signals[event.message.id] = ref_sig
                    trade_sym = f"{ref_sig.symbol} {int(ref_sig.strike)} {ref_sig.option_type}"
                    log.info("[CH2] FOCUS via chain — held: %s", trade_sym)
                    _notify(f"[CH2] Focus (held): {trade_sym}")
                    return

            # "Avoid" as reply — cancel the referenced signal
            if (re.search(r'\bAVOID\b', upper_ctl) and len(clean_ctl) < 15
                    and event.message.reply_to and event.message.reply_to.reply_to_msg_id):
                ref_sig = _ch2_resolve_signal_via_chain(event.message.reply_to.reply_to_msg_id)
                if ref_sig:
                    trade_sym = f"{ref_sig.symbol} {int(ref_sig.strike)} {ref_sig.option_type}"
                    if _ch2_trigger_held and _ch2_inst_key(_ch2_trigger_held) == _ch2_inst_key(ref_sig):
                        _ch2_trigger_held = None
                    log.info("[CH2] AVOID via chain — skipping: %s", trade_sym)
                    _notify(f"[CH2] Avoid (cancelled): {trade_sym}")
                    return

            # "Not active avoid" — cancel queued or held signal
            if re.search(r'NOT\s+ACTIVE', upper_ctl):
                cancelled = []
                if _ch2_queued_task:
                    _ch2_queued_task.cancel()
                    if _ch2_queued_signal:
                        cancelled.append(f"{_ch2_queued_signal.symbol} "
                                         f"{int(_ch2_queued_signal.strike)} "
                                         f"{_ch2_queued_signal.option_type}")
                    _ch2_queued_signal = None
                    _ch2_queued_task = None
                if _ch2_trigger_held:
                    cancelled.append(f"{_ch2_trigger_held.symbol} "
                                     f"{int(_ch2_trigger_held.strike)} "
                                     f"{_ch2_trigger_held.option_type}")
                    _ch2_trigger_held = None
                if cancelled:
                    log.info("[CH2] NOT ACTIVE — cancelled: %s", cancelled)
                    _notify(f"[CH2] Signal cancelled (not active): {', '.join(cancelled)}")
                else:
                    log.info("[CH2] NOT ACTIVE — nothing queued to cancel")
                return

            # Re-entry: "Above X again/focus/new buy/plan", "same range again",
            # "Above last swing high", "Above X pe/ce side", "Below day low" etc.
            reentry_m = _RE_REENTRY.search(upper_ctl)
            if reentry_m:
                last = None
                is_fallback = False
                has_reply = bool(event.message.reply_to and event.message.reply_to.reply_to_msg_id)
                if has_reply:
                    last = _ch2_resolve_signal_via_chain(event.message.reply_to.reply_to_msg_id)
                    if last:
                        log.info("[CH2] RE-ENTRY via chain from #%d",
                                 event.message.reply_to.reply_to_msg_id)
                if not last and not has_reply:
                    last = _ch2_last_executed
                    is_fallback = True
                    if last:
                        log.info("[CH2] RE-ENTRY FALLBACK to last_executed: %s %s",
                                 last.symbol, int(last.strike))
                if not last:
                    return
                now_ts = _time.time()
                if now_ts - _ch2_last_reentry_ts < 60:
                    log.info("[CH2] RE-ENTRY skipped (duplicate within 60s)")
                    return
                new_entry = last.trigger_price
                for g in reentry_m.groups():
                    if g:
                        val = float(g)
                        if val < 1000:
                            new_entry = val
                        break
                side_m = re.search(r'(CE|PE)\s+SIDE', upper_ctl)
                opt_type = side_m.group(1) if side_m else last.option_type
                max_tgt = max(last.targets) if last.targets else 0
                if new_entry > max_tgt * 1.5 and max_tgt > 0:
                    log.info("[CH2] RE-ENTRY SKIP: entry=%.0f > max TGT=%.0f × 1.5 (wrong instrument)",
                             new_entry, max_tgt)
                    return
                sl_ratio = last.stop_loss / last.trigger_price if last.trigger_price > 0 else 0.90
                re_sig = ParsedSignal(
                    action="BUY",
                    symbol=last.symbol,
                    strike=last.strike,
                    option_type=opt_type,
                    trigger_price=new_entry,
                    stop_loss=round(new_entry * sl_ratio),
                    targets=last.targets,
                )
                trade_sym = f"{last.symbol} {int(last.strike)} {opt_type}"
                _ch2_last_reentry_ts = now_ts
                _ch2_msg_signals[event.message.id] = re_sig
                _ch2_reentry_origins.add(event.message.id)
                has_above = bool(re.search(r'\bABO(?:VE)?\b', upper_ctl))
                # A re-entry with a specific numeric price different from the
                # original trigger is a real entry instruction ("Near 320 try
                # with tight sl").  Execute it like a NEAR signal.
                # Vague guidance without a new price ("Above high again focus",
                # "Same level again") only sets trigger_held for ACTIVE.
                has_new_price = (new_entry != last.trigger_price)
                if has_new_price and not has_above:
                    if _ch2_can_execute(re_sig, event.message.id,
                                        origin_msg_id=event.message.id,
                                        is_fallback=is_fallback, own_root=True):
                        log.info("[CH2] RE-ENTRY executing (new price %.0f): %s @ %.0f SL=%.0f",
                                 new_entry, trade_sym, new_entry, re_sig.stop_loss)
                        _notify(f"[CH2] Re-entry executing (price {new_entry}):\n"
                                f"{trade_sym} @ {new_entry} SL={re_sig.stop_loss}")
                        await asyncio.to_thread(_execute_and_notify, re_sig, channel, ch_label)
                    else:
                        log.info("[CH2] RE-ENTRY blocked by dedup: %s", trade_sym)
                else:
                    _ch2_trigger_held = re_sig
                    _ch2_trigger_held_msg_id = event.message.id
                    _ch2_trigger_held_is_fallback = is_fallback
                    _ch2_trigger_held_is_reentry = True
                    log.info("[CH2] RE-ENTRY held (%s%s): %s @ %.0f SL=%.0f",
                             "ABOVE" if has_above else "GUIDANCE",
                             " FALLBACK" if is_fallback else "", trade_sym, new_entry, re_sig.stop_loss)
                    _notify(f"[CH2] Re-entry held ({('ABOVE' if has_above else 'guidance')}):\n"
                            f"{trade_sym} @ {new_entry} SL={re_sig.stop_loss}\n"
                            f"Waiting for Active...")
                return

            # Re-entry via reply with "AGAIN" — parse original signal, execute
            if (event.message.reply_to and event.message.reply_to.reply_to_msg_id
                    and re.search(r'\bAGAIN\b', upper_ctl)):
                try:
                    reply_id = event.message.reply_to.reply_to_msg_id
                    ref_sig = _ch2_resolve_signal_via_chain(reply_id)
                    if not ref_sig:
                        orig_msg = await client.get_messages(event.chat_id, ids=reply_id)
                        if orig_msg and orig_msg.text:
                            ref_sig = parse_signal_ch2(orig_msg.text)
                    if ref_sig:
                        trade_sym = f"{ref_sig.symbol} {int(ref_sig.strike)} {ref_sig.option_type}"
                        reply_sig = parse_signal_ch2(text)
                        if reply_sig and reply_sig.stop_loss and reply_sig.targets:
                            ref_sig = reply_sig
                        if _ch2_can_execute(ref_sig, event.message.id,
                                            origin_msg_id=event.message.id):
                            tgt0 = ref_sig.targets[0] if ref_sig.targets else 0
                            log.info("[CH2] AGAIN executing: %s SL=%.1f TGT=%.1f",
                                     trade_sym, ref_sig.stop_loss, tgt0)
                            _notify(f"*[CH2] Re-entry executing:*\n{trade_sym}\n"
                                    f"SL: {ref_sig.stop_loss} | TGT: {tgt0}")
                            await asyncio.to_thread(_execute_and_notify, ref_sig, channel, ch_label)
                        else:
                            log.info("[CH2] AGAIN blocked by dedup: %s", trade_sym)
                        _ch2_msg_signals[event.message.id] = ref_sig
                        return
                except Exception as exc:
                    log.warning("[CH2] Re-entry parse failed: %s", exc)

        # --- Parse signal ---
        # --- Parse signal ---
        if channel == "ch3":
            if not _ch3_is_enabled():
                log.info("[CH3] Disabled — ignoring signal")
                return
            sig = parse_signal_ch3(text)
        elif channel == "ch2":
            had_pending = _ch2_pending is not None
            sig = parse_signal_ch2(text)
            if not had_pending and _ch2_pending is not None:
                _ch2_buffer_start_id = event.message.id
                log.info("[CH2] Buffer start: msg %d", event.message.id)
        else:
            # --- CH1/CH1B: Gemini-first classification (fallback to Anthropic+regex) ---
            global _ch1_queued_signal, _ch1_queued_task, _ch1_queued_channel, _ch1_queued_label
            global _ch1_held_above, _ch1_msg_buffer, _ch1_msg_buffer_ts

            # Combine with buffered header if within window
            combined_text = text
            if _ch1_msg_buffer and (_time.time() - _ch1_msg_buffer_ts) < _CH1_BUFFER_WINDOW:
                combined_text = _ch1_msg_buffer + "\n" + text
                log.info("[%s] Combined buffered header with new message: %s", ch_label, combined_text[:120])
                _ch1_msg_buffer = ""
                _ch1_msg_buffer_ts = 0.0
            elif _ch1_msg_buffer:
                log.info("[%s] Buffer expired (%.1fs), discarding: %s",
                         ch_label, _time.time() - _ch1_msg_buffer_ts, _ch1_msg_buffer[:60])
                _ch1_msg_buffer = ""
                _ch1_msg_buffer_ts = 0.0

            # --- FAST REGEX PRE-CLASSIFICATION (before Gemini) ---
            _upper = combined_text.upper().strip()

            # "SL COST" → move SL to entry price (instant, no LLM)
            _sl_cost_m = re.match(r'^[\s]*(\d+\.?\d*)\s*,?\s*SL\s*COST\s*$', _upper)
            if _sl_cost_m:
                log.info("[%s] FAST: SL COST detected — moving SL to entry", ch_label)
                await asyncio.to_thread(_move_sl, channel, ch_label, None, None, True)
                return

            # "BOOK OR TRAIL" → trail SL to the given price (NOT close)
            _trail_m = re.match(r'^[\s]*(\d+\.?\d*)\s*,?\s*BOOK\s*(?:OR|/)\s*TRAIL\s*$', _upper)
            if _trail_m:
                trail_price = float(_trail_m.group(1))
                if _ch1_held_above:
                    log.info("[%s] FAST: BOOK OR TRAIL %.2f — SKIPPED (held ABOVE signal active, trail is commentary)",
                             ch_label, trail_price)
                    return
                log.info("[%s] FAST: BOOK OR TRAIL %.2f — trailing SL", ch_label, trail_price)
                await asyncio.to_thread(_move_sl, channel, ch_label, None, trail_price, False)
                return

            # "BOOK SMALL" → close trade at market
            _book_small_m = re.match(r'^[\s]*(\d+\.?\d*)\s*,?\s*BOOK\s*SMALL\s*$', _upper)
            if _book_small_m:
                log.info("[%s] FAST: BOOK SMALL — closing trade", ch_label)
                await asyncio.to_thread(_handle_followup, "book", None, channel, ch_label)
                return

            # "CLOSE NEAR COST" / "CLOSE AT COST" → close trade
            if re.search(r'CLOSE\s*(NEAR|AT)\s*COST', _upper):
                log.info("[%s] FAST: CLOSE NEAR COST — closing trade", ch_label)
                await asyncio.to_thread(_handle_followup, "book", None, channel, ch_label)
                return

            # "NOT ACTIVATED IGNORE" / "IGNORE NOT ACTIVATED" → cancel
            if re.search(r'(NOT\s*ACTIVATED\s*(IGNORE)?|IGNORE\s*NOT\s*ACTIVATED)', _upper):
                log.info("[%s] FAST: NOT ACTIVATED — cancelling", ch_label)
                if _ch1_queued_signal and _ch1_queued_task:
                    _ch1_queued_task.cancel()
                    _ch1_queued_signal = None
                    _ch1_queued_task = None
                if _ch1_held_above:
                    held_syms = list(_ch1_held_above.keys())
                    _ch1_held_above.clear()
                    log.info("[%s] Cancelled held ABOVE: %s", ch_label, held_syms)
                _notify(f"[{ch_label}] NOT ACTIVATED — all pending signals cancelled")
                return

            # "WAIT TO ACTIVATE" → keep signal queued, don't cancel
            if re.search(r'WAIT\s*(TO|FOR)\s*ACTIVAT', _upper):
                log.info("[%s] FAST: WAIT TO ACTIVATE — keeping signal queued", ch_label)
                return

            # "BOOK PROFIT" / bare "BOOK" with a price → close trade
            _book_m = re.match(r'^[\s]*(\d+\.?\d*)\s*,?\s*BOOK\s*(PROFIT)?\s*$', _upper)
            if _book_m:
                log.info("[%s] FAST: BOOK (PROFIT) — closing trade", ch_label)
                await asyncio.to_thread(_handle_followup, "book", None, channel, ch_label)
                return

            # "AFTER SL" / bare "SL" → already hit SL, ignore
            if re.match(r'^[\s]*(\d+\.?\d*\s*,?\s*)?AFTER\s+SL\s*$', _upper) or _upper.strip() == 'SL':
                log.info("[%s] FAST: AFTER SL / SL — ignoring (already handled by monitor)", ch_label)
                return

            # Short non-signal messages (greetings, commentary) — skip
            if len(combined_text.strip()) < 10 and not re.search(r'\d+\s*(CE|PE)', _upper):
                log.info("[%s] Short message, not a signal — skipping", ch_label)
                return

            # Header-only "BUY SYMBOL" — buffer for next message to combine
            _header_m = re.match(r'^(BUY|SELL)\s+([A-Z][A-Z\s]*[A-Z])\s*$', _upper)
            if _header_m and not re.search(r'\d', combined_text):
                _ch1_msg_buffer = combined_text.strip()
                _ch1_msg_buffer_ts = _time.time()
                log.info("[%s] Buffered header: %s (waiting for details)", ch_label, _ch1_msg_buffer)
                return

            # --- Pure regex signal parsing (no LLM) ---
            sig = _parse_signal_regex(combined_text)

        if sig is not None:
            log.info("[%s] Parsed signal: %s %s %s %s trigger=%.2f SL=%.2f targets=%s",
                     ch_label, sig.action, sig.symbol, sig.strike, sig.option_type,
                     sig.trigger_price, sig.stop_loss, sig.targets)

            if channel == "ch2":
                # If this completed a split buffer, register under the first msg too
                completed_buffer_start = None
                if had_pending and _ch2_pending is None and _ch2_buffer_start_id:
                    _ch2_msg_signals[_ch2_buffer_start_id] = sig
                    completed_buffer_start = _ch2_buffer_start_id
                    _ch2_buffer_links[event.message.id] = _ch2_buffer_start_id
                    _ch2_buffer_start_id = None
                    log.info("[CH2] Buffer complete: registered under both %d and %d",
                             completed_buffer_start, event.message.id)

                _ch2_msg_signals[event.message.id] = sig
                is_above_in_text = bool(re.search(r'\bABO(?:VE)?\b', text, re.I))
                is_near_in_text = bool(re.search(r'\bNEAR\b', text, re.I))
                is_above = is_above_in_text and not is_near_in_text
                if not is_above_in_text and not is_near_in_text:
                    is_above = _ch2_last_is_above
                if is_above:
                    _ch2_queued_signal = None
                    if _ch2_queued_task:
                        _ch2_queued_task.cancel()
                        _ch2_queued_task = None
                    _above_msg_id = completed_buffer_start or event.message.id

                    # Fast entry: check LTP immediately — if already above trigger, enter now
                    _ch2_above_entered = False
                    _ch2_above_ltp_val = 0.0
                    if sig.trigger_price > 0:
                        _ch2_ltp_above = False
                        try:
                            from src.broker.upstox_client import UpstoxClient
                            uc = UpstoxClient()
                            opt, _ = _resolve_channel_option(
                                uc, sig.symbol, sig.strike, sig.option_type, monthly=False)
                            if opt:
                                _inst_key = opt.get("instrument_key") or opt.get("instrument_token", "")
                                if _inst_key:
                                    from src.broker.upstox_data import UpstoxData, load_cached_token
                                    _tok = load_cached_token()
                                    if _tok:
                                        _ud = UpstoxData(access_token=_tok)
                                        _ltp_data = _ud._get(
                                            "/v2/market-quote/ltp",
                                            params={"instrument_key": _inst_key}
                                        ).get("data", {})
                                        for _item in _ltp_data.values():
                                            _ltp = _item.get("last_price")
                                            if _ltp and _ltp > 0 and _ltp >= sig.trigger_price:
                                                _ch2_ltp_above = True
                                                _ch2_above_ltp_val = _ltp
                                                log.info("[CH2] ABOVE LTP check: %.2f >= trigger %.2f — will enter",
                                                         _ltp, sig.trigger_price)
                                            else:
                                                log.info("[CH2] ABOVE LTP check: %.2f < trigger %.2f — holding",
                                                         _ltp if _ltp else 0, sig.trigger_price)
                                            break
                        except Exception as exc:
                            log.warning("[CH2] ABOVE LTP check failed: %s", exc)

                        if _ch2_ltp_above:
                            _notify(f"[CH2] ABOVE immediate entry:\n"
                                    f"{sig.symbol} {int(sig.strike)} {sig.option_type}")
                            if _ch2_can_execute(sig, _above_msg_id, origin_msg_id=_above_msg_id):
                                log.info("[CH2] ABOVE dedup passed — executing via thread")
                                try:
                                    await asyncio.to_thread(_execute_and_notify, sig, channel, ch_label, _ch2_above_ltp_val or None)
                                    log.info("[CH2] ABOVE execution thread completed")
                                except Exception as exc:
                                    log.error("[CH2] ABOVE execution FAILED: %s", exc, exc_info=True)
                            else:
                                log.info("[CH2] ABOVE exec blocked by dedup")
                            _ch2_above_entered = True

                    if not _ch2_above_entered:
                        _ch2_trigger_held = sig
                        _ch2_trigger_held_msg_id = _above_msg_id
                        _ch2_trigger_held_is_fallback = False
                        _ch2_trigger_held_is_reentry = False
                        log.info("[CH2] ABOVE signal — held (LTP below trigger): %s %s %s trigger=%.0f",
                                 sig.symbol, int(sig.strike), sig.option_type, sig.trigger_price)
                        _notify(f"[CH2] Signal held (ABOVE trigger):\n"
                                f"{sig.symbol} {int(sig.strike)} {sig.option_type} ABOVE {sig.trigger_price}\n"
                                f"SL: {sig.stop_loss} | TGT: {sig.targets[0] if sig.targets else 0}\n"
                                f"Waiting for price or Active...")
                    return

                # NEAR / immediate signal — execute immediately (fast entry like CH3)
                _ch2_last_near_flush_ts = _time.time()
                _ch2_queued_signal = None
                if _ch2_queued_task:
                    _ch2_queued_task.cancel()
                    _ch2_queued_task = None
                _frozen_msg_id = event.message.id
                log.info("[CH2] NEAR signal — immediate entry: %s %s %s trigger=%.0f",
                         sig.symbol, int(sig.strike), sig.option_type, sig.trigger_price)
                if _ch2_can_execute(sig, _frozen_msg_id, origin_msg_id=_frozen_msg_id):
                    log.info("[CH2] NEAR dedup passed — executing via thread")
                    try:
                        await asyncio.to_thread(_execute_and_notify, sig, channel, ch_label)
                        log.info("[CH2] NEAR execution thread completed")
                    except Exception as exc:
                        log.error("[CH2] NEAR execution FAILED: %s", exc, exc_info=True)
                else:
                    log.info("[CH2] NEAR exec blocked by dedup: %s %s %s",
                             sig.symbol, int(sig.strike), sig.option_type)
                return

            # --- Non-CH2: check ABOVE hold before executing ---
            is_above_ch1 = bool(re.search(r'\bABOVE\b', combined_text, re.I))
            if is_above_ch1 and channel != "ch2":
                sym_key = f"{sig.symbol} {int(sig.strike)} {sig.option_type}"

                def _resolve_above_and_check(sig, channel, ch_label, sym_key):
                    """Resolve instrument + immediate LTP check in thread."""
                    broker_key = ""
                    try:
                        from src.broker.upstox_client import UpstoxClient
                        uc = UpstoxClient()
                        use_monthly = channel in ("ch1", "ch1b")
                        opt, _ = _resolve_channel_option(
                            uc, sig.symbol, sig.strike, sig.option_type, monthly=use_monthly)
                        if opt:
                            broker_key = opt.get("instrument_key") or opt.get("instrument_token", "")
                            log.info("[%s] ABOVE hold resolved instrument: %s", ch_label, broker_key)
                    except Exception as exc:
                        log.warning("[%s] Could not resolve instrument for ABOVE hold: %s", ch_label, exc)

                    if broker_key and sig.trigger_price > 0:
                        try:
                            from src.broker.upstox_data import UpstoxData, load_cached_token
                            _imm_token = load_cached_token()
                            if _imm_token:
                                _imm_ud = UpstoxData(access_token=_imm_token)
                                _imm_ltp_data = _imm_ud._get(
                                    "/v2/market-quote/ltp",
                                    params={"instrument_key": broker_key}
                                ).get("data", {})
                                for _imm_item in _imm_ltp_data.values():
                                    _imm_ltp = _imm_item.get("last_price")
                                    if _imm_ltp and _imm_ltp > 0 and _imm_ltp >= sig.trigger_price:
                                        log.info("[%s] ABOVE immediate entry: LTP %.2f >= trigger %.2f — entering NOW",
                                                 ch_label, _imm_ltp, sig.trigger_price)
                                        _notify(f"[{ch_label}] ABOVE immediate entry:\n"
                                                f"LTP {_imm_ltp:.1f} already >= trigger {sig.trigger_price:.0f}\n"
                                                f"{sym_key} — entering now!")
                                        _execute_and_notify(sig, channel, ch_label, _imm_ltp)
                                        return broker_key, True
                                    break
                        except Exception as exc:
                            log.warning("[%s] ABOVE immediate LTP check failed: %s", ch_label, exc)
                    return broker_key, False

                broker_key, _entered_immediately = await asyncio.to_thread(
                    _resolve_above_and_check, sig, channel, ch_label, sym_key)

                if _entered_immediately:
                    return

                _ch1_held_above[sym_key] = {
                    "sig": sig, "channel": channel, "label": ch_label, "broker_key": broker_key
                }
                if _ch1_queued_task:
                    _ch1_queued_task.cancel()
                _ch1_queued_signal = None
                _ch1_queued_task = None
                log.info("[%s] ABOVE signal — held (price monitor + channel): %s trigger=%.0f [total held: %d]",
                         ch_label, sym_key, sig.trigger_price, len(_ch1_held_above))
                _notify(f"[{ch_label}] Signal held (ABOVE trigger):\n"
                        f"{sym_key} ABOVE {sig.trigger_price}\n"
                        f"SL: {sig.stop_loss} | TGT: {sig.targets[0] if sig.targets else 0}\n"
                        f"Monitoring live price for auto-entry... [{len(_ch1_held_above)} held]")
                return

            # Non-ABOVE CH1: queue with 5s delay for cancel/wait protection
            if channel in ("ch1", "ch1b"):
                if _ch1_queued_task:
                    _ch1_queued_task.cancel()
                _ch1_queued_signal = sig
                _ch1_queued_channel = channel
                _ch1_queued_label = ch_label
                _frozen_sig = sig

                async def _ch1_delayed_exec():
                    global _ch1_queued_signal, _ch1_queued_task
                    await asyncio.sleep(5)
                    if _ch1_queued_signal is _frozen_sig:
                        _ch1_queued_signal = None
                        _ch1_queued_task = None
                        await asyncio.to_thread(_execute_and_notify, _frozen_sig, _ch1_queued_channel, _ch1_queued_label)

                _ch1_queued_task = asyncio.create_task(_ch1_delayed_exec())
                log.info("[%s] Signal queued (5s): %s %s %s",
                         ch_label, sig.symbol, int(sig.strike), sig.option_type)
                _notify(f"[{ch_label}] Signal detected (5s queue):\n"
                        f"{sig.symbol} {int(sig.strike)} {sig.option_type} @ {sig.trigger_price}\n"
                        f"SL: {sig.stop_loss} | TGT: {sig.targets[0] if sig.targets else 0}")
                return

            await asyncio.to_thread(_execute_and_notify, sig, channel, ch_label)
            return

        # --- Follow-up: "close near cost" → exit the tagged trade at current LTP ---
        action, exit_price = _classify_followup(text)
        if action == "book":
            original_sig = None
            if event.message.reply_to and event.message.reply_to.reply_to_msg_id:
                try:
                    orig_msg = await client.get_messages(event.chat_id, ids=event.message.reply_to.reply_to_msg_id)
                    if orig_msg and orig_msg.text:
                        if channel == "ch3":
                            original_sig = parse_signal_ch3(orig_msg.text)
                        elif channel == "ch2":
                            original_sig = parse_signal_ch2(orig_msg.text)
                        else:
                            original_sig = _parse_signal_regex(orig_msg.text)
                        log.info("[%s] Reply-to signal: %s %s %s",
                                 ch_label, original_sig.symbol if original_sig else "?",
                                 original_sig.strike if original_sig else "?",
                                 original_sig.option_type if original_sig else "?")
                except Exception as exc:
                    log.warning("[%s] Could not fetch replied-to message: %s", ch_label, exc)
            log.info("[%s] Close-near-cost instruction detected", ch_label)
            await asyncio.to_thread(_handle_followup, action, exit_price, channel, ch_label, original_sig)
            return

        # --- CH2: bare number as price-based ABOVE activation ---
        if channel == "ch2" and _ch2_trigger_held:
            bare_num = re.match(r'^\s*(\d+(?:\.\d+)?)\s*$', text.strip())
            if bare_num:
                price_now = float(bare_num.group(1))
                trig = _ch2_trigger_held.trigger_price
                if trig > 0 and price_now >= trig:
                    act_sig = _ch2_trigger_held
                    act_origin = _ch2_trigger_held_msg_id or event.message.id
                    act_is_fallback = _ch2_trigger_held_is_fallback
                    act_is_reentry = _ch2_trigger_held_is_reentry
                    _ch2_trigger_held = None
                    _ch2_trigger_held_is_reentry = False
                    if _ch2_can_execute(act_sig, event.message.id,
                                        origin_msg_id=act_origin, is_fallback=act_is_fallback,
                                        own_root=act_is_reentry):
                        log.info("[CH2] ABOVE price activation: %.1f >= trigger %.1f -- executing %s %s %s",
                                 price_now, trig, act_sig.symbol, int(act_sig.strike), act_sig.option_type)
                        _notify(f"[CH2] Price {price_now} crossed trigger {trig} -- ABOVE activated:\n"
                                f"{act_sig.symbol} {int(act_sig.strike)} {act_sig.option_type}")
                        await asyncio.to_thread(_execute_and_notify, act_sig, channel, ch_label)
                    _ch2_msg_signals[event.message.id] = act_sig
                    return
                else:
                    log.info("[CH2] Running price %.1f < trigger %.1f, still waiting", price_now, trig)
                    return

        # --- CH1: ABOVE activation via bare number or "Active" keyword (multi-hold) ---
        if channel in ("ch1", "ch1b") and _ch1_held_above:
            upper_stripped = text.strip().upper()
            # "Active" / "Activated" keyword — activate ALL held signals
            if re.search(r'\bACTIV(?:E|ATED)\b', upper_stripped):
                to_activate = list(_ch1_held_above.items())
                _ch1_held_above.clear()
                for sym_key, hold in to_activate:
                    log.info("[%s] ABOVE activated (Active keyword) — executing %s", ch_label, sym_key)
                    _notify(f"[{ch_label}] ABOVE activated:\n{sym_key}")
                    await asyncio.to_thread(_execute_and_notify, hold["sig"], hold["channel"], hold["label"])
                return
            # Bare number — activate any held signal whose trigger is met
            bare_num = re.match(r'^\s*(\d+(?:\.\d+)?)\s*$', text.strip())
            if bare_num:
                price_now = float(bare_num.group(1))
                activated_any = False
                for sym_key, hold in list(_ch1_held_above.items()):
                    trig = hold["sig"].trigger_price
                    if trig > 0 and price_now >= trig:
                        _ch1_held_above.pop(sym_key, None)
                        log.info("[%s] ABOVE activated (bare number %.1f >= trigger %.1f) — executing %s",
                                 ch_label, price_now, trig, sym_key)
                        _notify(f"[{ch_label}] ABOVE activated:\n{sym_key}")
                        await asyncio.to_thread(_execute_and_notify, hold["sig"], hold["channel"], hold["label"])
                        activated_any = True
                if not activated_any:
                    log.info("[%s] Price %.1f didn't cross any held trigger", ch_label, price_now)
                return
            # "BOOK OR TRAIL" with a price >= trigger — activate matching held signal
            if re.search(r'BOOK\s*(?:OR|&)\s*TRAIL', upper_stripped):
                book_price_m = re.search(r'(\d+(?:\.\d+)?)', text)
                if book_price_m:
                    bp = float(book_price_m.group(1))
                    for sym_key, hold in list(_ch1_held_above.items()):
                        trig = hold["sig"].trigger_price
                        if trig > 0 and bp >= trig:
                            _ch1_held_above.pop(sym_key, None)
                            log.info("[%s] BOOK OR TRAIL at %.1f >= trigger %.1f — activating %s",
                                     ch_label, bp, trig, sym_key)
                            _handle_followup("book", bp, channel, ch_label)
                            return

        # --- CH1 split-message buffer: if this looks like a "BUY X" header, buffer it ---
        if channel in ("ch1", "ch1b") and re.match(r'^\s*(?:BUY|SELL)\s+[A-Z]{2,}(?:\s+[A-Z]+)?\s*$', text.strip(), re.I):
            _ch1_msg_buffer = text.strip()
            _ch1_msg_buffer_ts = _time.time()
            log.info("[%s] Buffered incomplete signal header: %s", ch_label, _ch1_msg_buffer)
            return

        log.info("[%s] Not an entry signal or follow-up, skipping.", ch_label)

    # Stale-stream health check — detect dead Telethon update streams and restart.
    _health_restart_count = [0]
    _health_ping_ok = [0.0]  # last successful ping time
    async def _health_check():
        while True:
            await asyncio.sleep(30)
            now = _time.time()
            silence = now - _last_msg_time[0]
            try:
                if not client.is_connected():
                    log.warning("[HEALTH] Connection lost — reconnecting...")
                    await client.connect()
                    log.info("[HEALTH] Reconnected (was disconnected)")
                    _last_msg_time[0] = _time.time()
                elif silence > 600:
                    # 10 minutes without ANY message — stream is definitely dead
                    ist_now = mc.now_ist()
                    if 9 <= ist_now.hour < 16:
                        _health_restart_count[0] += 1
                        log.error("[HEALTH] No messages for %.0fs — stream dead (restart #%d), exiting for systemd restart",
                                  silence, _health_restart_count[0])
                        _notify("⚠️ *STREAM DEAD* — No messages for "
                                f"{int(silence)}s. Restarting process (#{_health_restart_count[0]})...")
                        await asyncio.sleep(1)
                        import sys
                        sys.exit(1)
                elif silence > 90:
                    # Ping to verify connection is alive — reset timer on success
                    me = await client.get_me()
                    _health_ping_ok[0] = _time.time()
                    _last_msg_time[0] = _time.time()  # ping success = stream alive
                    log.debug("[HEALTH] Ping OK (silence was %.0fs, reset)", silence)
            except Exception as exc:
                log.warning("[HEALTH] Check failed (%s) — reconnecting...", exc)
                try:
                    await client.connect()
                    _last_msg_time[0] = _time.time()
                    log.info("[HEALTH] Reconnected after failure")
                except Exception as exc2:
                    log.error("[HEALTH] Reconnect failed: %s — will retry in 30s", exc2)

    # Register on_signal on VIP client too (same handler, different Telegram account)
    if vip_client and _vip_connected:
        @vip_client.on(events.NewMessage(chats=vip_listen_channels))
        async def on_vip_signal(event):
            await on_signal(event)

    if _telegram_connected:
        asyncio.get_event_loop().create_task(_health_check())
        channels_str = f"ch1={ch1_id}"
        if ch1b_id:
            channels_str += f", ch1b={ch1b_id}"
        if ch2_id:
            channels_str += f", ch2={ch2_id}"
        if ch2_vip_id:
            channels_str += f", ch2vip={ch2_vip_id}"
        # CH3 runs in its own service (ch3_listener.py)
        log.info("Listening for signals: %s ...", channels_str)
        print(f"Listening for signals: {channels_str} ... (Ctrl-C to stop)")

        # Catch up on missed messages from the last 5 minutes (covers restart gaps)
        try:
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            cutoff = _dt.now(_tz.utc) - _td(minutes=5)
            ist_now = mc.now_ist()
            if 9 <= ist_now.hour < 16:
                catchup_count = 0
                for ch_entity_id in listen_channels:
                    try:
                        entity = await client.get_entity(ch_entity_id)
                        recent = []
                        async for msg in client.iter_messages(entity, limit=20):
                            if msg.date and msg.date.replace(tzinfo=_tz.utc) < cutoff:
                                break
                            if msg.text and msg.text.strip():
                                recent.append(msg)
                        # Replay in chronological order (oldest first)
                        for msg in reversed(recent):
                            catchup_count += 1
                            log.info("[CATCHUP] Replaying msg id=%s from %s: %.80s",
                                     msg.id, msg.date.strftime("%H:%M:%S"), msg.text.replace('\n', ' '))
                            # Telethon Message has .message (alias for .text), .chat_id, .id, .reply_to
                            # on_signal accesses event.message.text — Message.message is itself,
                            # so we wrap it: set msg.message = msg (Message already has .text, .id, .reply_to)
                            class _CatchupEvent:
                                def __init__(self, m):
                                    self.message = m
                                    self.chat_id = m.chat_id
                            await on_signal(_CatchupEvent(msg))
                    except Exception as exc:
                        log.warning("[CATCHUP] Failed for channel %s: %s", ch_entity_id, exc)
                if catchup_count:
                    log.info("[CATCHUP] Replayed %d messages from last 5 minutes", catchup_count)
                else:
                    log.info("[CATCHUP] No recent messages to replay")
        except Exception as exc:
            log.warning("[CATCHUP] Catch-up failed: %s", exc)

        # Run both clients concurrently if VIP is connected
        if vip_client and _vip_connected:
            await asyncio.gather(
                client.run_until_disconnected(),
                vip_client.run_until_disconnected(),
            )
        else:
            await client.run_until_disconnected()
    else:
        log.info("Running in scanner-only mode (no Telegram). Ctrl-C to stop.")
        print("Running in scanner-only mode (no Telegram). Ctrl-C to stop.")
        while True:
            await asyncio.sleep(3600)


def main() -> int:
    asyncio.run(start_listener())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
