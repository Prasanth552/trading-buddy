"""CE-PE Crossover Strategy (3m immediate) — autonomous paper trader.

Runs during market hours, builds 3-min candles from Upstox historical data,
detects CE-PE crossover, confirms, enters immediately, trails 6% SL with
cross-confirmation, flips on SL+CONF. Writes trades to DB as channel='cepe'.

Run:  python -m src.notify.cepe_crossover
"""
from __future__ import annotations

import asyncio
import os
import time as _time
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field

from dotenv import load_dotenv
load_dotenv()

import config
from src.storage import db
from src.notify.channel_listener import MAX_DAILY_LOSS_PER_STRATEGY
from src.broker.upstox_data import ensure_upstox_data_session
from src.broker.upstox_client import load_fo_instruments, pick_upstox_option
from src.utils.logging import get_logger

log = get_logger("cepe_crossover")
IST = ZoneInfo(config.TIMEZONE)

CHANNEL = os.getenv("CEPE_CHANNEL", "cepe")
BASE_LOTS = 1
TRAIL_PCT = 6
# Progressive profit floors: once peak reaches each threshold, lock that
# percentage of entry profit. Floors ratchet upward and never loosen.
PROFIT_FLOORS = ((0.05, 0.05), (0.10, 0.10), (0.15, 0.15))
TF_MIN = 3
LIBERATION = 5
SCAN_INTERVAL = 30  # seconds between scans


@dataclass
class CepeCandleBar:
    ts: datetime
    o: float
    h: float
    l: float
    c: float


@dataclass
class TradeState:
    side: str  # "CE" or "PE"
    entry_price: float
    entry_time: datetime
    lots: int
    sl: float
    opp_upper: float
    highest: float
    sl_breached: bool = False
    is_flip: bool = False
    db_id: int = 0


def aggregate(rows, now):
    minutes = {}
    for row in rows:
        ts = datetime.fromisoformat(row[0]).astimezone(IST)
        if ts.date() == now.date() and 555 <= ts.hour * 60 + ts.minute < 930 and ts.second == 0:
            minutes[ts] = row
    bars = []
    for ts in sorted(minutes):
        if ts.minute % 3 or ts + timedelta(minutes=3) > now:
            continue
        group = [minutes.get(ts + timedelta(minutes=i)) for i in range(3)]
        if all(group):
            bars.append(CepeCandleBar(ts, group[0][1], max(r[2] for r in group),
                                      min(r[3] for r in group), group[-1][4]))
    return bars


class CepeStrategy:
    def __init__(self):
        self.ud = None
        self.fo_instruments = []
        self.today: date | None = None
        self.atm_strike: float = 0
        self.ce_key: str = ""
        self.pe_key: str = ""
        self.ce_symbol: str = ""
        self.pe_symbol: str = ""
        self.ce_bars: list[CepeCandleBar] = []
        self.pe_bars: list[CepeCandleBar] = []
        self.cross_idx: int | None = None
        self.is_long: bool = False
        self.buy_level: float = 0
        self.buy_sl: float = 0
        self.opp_upper: float = 0
        self.opp_lower: float = 0
        self.bc1 = self.bc2 = self.oc1 = self.oc2 = False
        self.conf_done: bool = False
        self.trade: TradeState | None = None
        self.trades_today: list[dict] = []
        self.state: str = "INIT"  # INIT -> WAIT_CROSS -> WAIT_CONF -> WAIT_ENTRY -> IN_TRADE -> DONE

    def _ensure_session(self):
        if self.ud is None:
            self.ud = ensure_upstox_data_session()
            log.info("Upstox session ready")

    def _load_instruments(self):
        if not self.fo_instruments:
            self.fo_instruments = load_fo_instruments()
            log.info("Loaded %d F&O instruments", len(self.fo_instruments))

    def _find_expiry(self, day: date) -> date:
        wd = day.weekday()
        # Tuesday expiry in 2026
        tue = day + timedelta(days=(1 - wd) % 7) if wd <= 1 else day + timedelta(days=(8 - wd))
        if tue < day:
            tue += timedelta(days=7)
        return tue

    def _pick_option(self, name: str, strike: float, opt_type: str, expiry: date) -> dict | None:
        return pick_upstox_option(
            self.fo_instruments, name, expiry, strike, opt_type, "NSE_FO"
        )

    def bars(self, key, now):
        rows = self.ud._get(f"/v2/historical-candle/intraday/{key}/1minute")["data"]["candles"]
        return aggregate(rows, now)

    def _get_spot_close_927(self):
        for bar in self.bars("NSE_INDEX|Nifty 50", datetime.now(IST)):
            if (bar.ts.hour, bar.ts.minute) == (9, 27):
                return bar.c
        log.error("Missing completed 09:27 NIFTY candle, retrying strike selection")
        return None

    def setup_day(self):
        today = datetime.now(IST).date()
        if self.today == today:
            return
        self.today = today
        self.ud = None
        self.fo_instruments = []
        self.state = "INIT"
        self.cross_idx = None
        self.bc1 = self.bc2 = self.oc1 = self.oc2 = False
        self.conf_done = False
        self.trade = None
        self.trades_today = []
        self.ce_bars = []
        self.pe_bars = []
        log.info("New day: %s", today)

    def init_strike(self):
        self._ensure_session()
        self._load_instruments()
        spot_c = self._get_spot_close_927()
        if spot_c is None:
            return False
        self.atm_strike = round(spot_c / 50) * 50
        if abs(spot_c - self.atm_strike) > 25:
            self.atm_strike = self.atm_strike + 50 if spot_c > self.atm_strike else self.atm_strike - 50

        expiry = self._find_expiry(self.today)
        ce_inst = self._pick_option("NIFTY", self.atm_strike, "CE", expiry)
        pe_inst = self._pick_option("NIFTY", self.atm_strike, "PE", expiry)

        if not ce_inst or not pe_inst:
            # Try next week expiry
            expiry2 = expiry + timedelta(days=7)
            ce_inst = ce_inst or self._pick_option("NIFTY", self.atm_strike, "CE", expiry2)
            pe_inst = pe_inst or self._pick_option("NIFTY", self.atm_strike, "PE", expiry2)

        if not ce_inst or not pe_inst:
            log.error("Cannot find CE/PE instruments for strike %s expiry %s", self.atm_strike, expiry)
            return False

        self.lot_size = int(ce_inst["lot_size"])
        if self.lot_size <= 0 or self.lot_size != int(pe_inst["lot_size"]):
            raise ValueError("Invalid CE/PE lot sizes")
        log.info("Spot close %.2f, instrument lot %s", spot_c, self.lot_size)
        self.ce_key = ce_inst["instrument_key"]
        self.pe_key = pe_inst["instrument_key"]
        self.ce_symbol = ce_inst.get("trading_symbol", f"NIFTY {self.atm_strike} CE")
        self.pe_symbol = pe_inst.get("trading_symbol", f"NIFTY {self.atm_strike} PE")
        log.info("Strike: %s | CE: %s (%s) | PE: %s (%s)",
                 self.atm_strike, self.ce_symbol, self.ce_key, self.pe_symbol, self.pe_key)
        self.state = "WAIT_CROSS"
        return True

    def _bar_minutes(self, bar: CepeCandleBar) -> int:
        return bar.ts.hour * 60 + bar.ts.minute

    def scan(self):
        now = datetime.now(IST)
        m = now.hour * 60 + now.minute

        if m < 9 * 60 + 15:
            return
        if m >= 15 * 60 + 30:
            if self.state == "IN_TRADE" and self._bar_minutes(self.ce_bars[-1]) < 927:
                self.consume(self.bars(self.ce_key, now), self.bars(self.pe_key, now))
            if self.trade and self.state == "IN_TRADE":
                self._exit_trade("EOD")
            if self.state != "DONE":
                self.state = "DONE"
                log.info("Market closed. Trades today: %d", len(self.trades_today))
            return

        if self.state == "INIT":
            if m >= 9 * 60 + 30:
                if not self.init_strike():
                    return
            else:
                return

        if self.state == "DONE":
            return

        self.consume(self.bars(self.ce_key, now), self.bars(self.pe_key, now))

    def consume(self, ce, pe):
        puts = {bar.ts: bar for bar in pe}
        for bar in ce:
            if self.state == "DONE":
                break
            if self.ce_bars and bar.ts <= self.ce_bars[-1].ts:
                continue
            expected = self.ce_bars[-1].ts + timedelta(minutes=3) if self.ce_bars else bar.ts.replace(hour=9, minute=15)
            if bar.ts != expected or bar.ts not in puts:
                log.warning("Missing paired candle at %s", expected)
                break
            self.ce_bars.append(bar)
            self.pe_bars.append(puts[bar.ts])
            n = len(self.ce_bars)
            if self.state == "WAIT_CROSS":
                self._check_cross(n)
            elif self.state == "WAIT_CONF":
                self._check_confirmation(n)
            elif self.state == "IN_TRADE":
                self._check_exit(n)

    def _check_cross(self, n: int):
        skip = max(1, 15 // TF_MIN)
        for i in range(max(skip, n - 1), n):
            bm = self._bar_minutes(self.ce_bars[i])
            if bm < 9 * 60 + 30:
                continue
            if bm >= 14 * 60:
                break
            pd = self.ce_bars[i - 1].c - self.pe_bars[i - 1].c
            cd = self.ce_bars[i].c - self.pe_bars[i].c
            if pd * cd < 0:
                self.cross_idx = i
                self.is_long = cd > 0
                cross_bar_ce = self.ce_bars[i]
                cross_bar_pe = self.pe_bars[i]

                ce_up = cross_bar_pe.h; ce_lo = cross_bar_pe.l
                pe_up = cross_bar_ce.h; pe_lo = cross_bar_ce.l

                if self.is_long:
                    self.buy_level = ce_up; self.buy_sl = ce_lo
                    self.opp_upper = pe_up; self.opp_lower = pe_lo
                else:
                    self.buy_level = pe_up; self.buy_sl = pe_lo
                    self.opp_upper = ce_up; self.opp_lower = ce_lo

                side = "CE" if self.is_long else "PE"
                log.info("CROSS at %s: %s (BUY %s) | Buy=%.2f SL=%.2f",
                         cross_bar_ce.ts.strftime("%H:%M"), "LONG" if self.is_long else "SHORT",
                         side, self.buy_level, self.buy_sl)
                self.state = "WAIT_CONF"
                self.bc1 = self.bc2 = self.oc1 = self.oc2 = False
                self.conf_done = False
                return

    def _check_confirmation(self, n: int):
        buy_bars = self.ce_bars if self.is_long else self.pe_bars
        opp_bars = self.pe_bars if self.is_long else self.ce_bars

        for i in range(max(self.cross_idx + 1, n - 1), n):
            bm = self._bar_minutes(buy_bars[i])
            if bm >= 14 * 60:
                self.state = "DONE"
                log.info("Window closed — no confirmation")
                return

            if not self.bc2:
                if not self.bc1:
                    if buy_bars[i].c > self.buy_level:
                        self.bc1 = True
                        log.info("  bc1✓ at %s C=%.2f", buy_bars[i].ts.strftime("%H:%M"), buy_bars[i].c)
                else:
                    if buy_bars[i].o > self.buy_level and buy_bars[i].c > self.buy_level:
                        self.bc2 = True
                        log.info("  bc2✓ at %s", buy_bars[i].ts.strftime("%H:%M"))

            if not self.oc2:
                if not self.oc1:
                    if opp_bars[i].c < self.opp_lower:
                        self.oc1 = True
                        log.info("  oc1✓ at %s C=%.2f", opp_bars[i].ts.strftime("%H:%M"), opp_bars[i].c)
                else:
                    if opp_bars[i].o < self.opp_lower and opp_bars[i].c < self.opp_lower:
                        self.oc2 = True
                        log.info("  oc2✓ at %s", opp_bars[i].ts.strftime("%H:%M"))

            if self.bc2 and self.oc2 and not self.conf_done:
                self.conf_done = True
                # IMMEDIATE ENTRY at confirmation candle close
                entry_price = buy_bars[i].c
                em = self._bar_minutes(buy_bars[i])
                lots = BASE_LOTS * 2 if em < 10 * 60 + 30 else BASE_LOTS
                side = "CE" if self.is_long else "PE"
                symbol = self.ce_symbol if self.is_long else self.pe_symbol

                log.info("ALL CONFIRMED at %s → IMMEDIATE ENTRY BUY %s @ %.2f (%d lots)",
                         buy_bars[i].ts.strftime("%H:%M"), side, entry_price, lots)

                self.trade = TradeState(
                    side=side, entry_price=entry_price,
                    entry_time=buy_bars[i].ts, lots=lots,
                    sl=self.buy_sl, opp_upper=self.opp_upper,
                    highest=entry_price,
                )

                # Insert trade into DB
                ts_str = datetime.now(IST).isoformat()
                trade_row = {
                    "signal_id": None,
                    "ts": ts_str,
                    "symbol": symbol,
                    "side": "BUY",
                    "qty": lots * self.lot_size,
                    "price": entry_price,
                    "order_id": f"SIM-CEPE-{int(_time.time())}",
                    "mode": "PAPER",
                    "status": "OPEN",
                    "exit_price": None,
                    "pnl": None,
                    "stop_price": self.buy_sl,
                    "target_price": None,
                    "channel": CHANNEL,
                }
                self.trade.db_id = db.insert_trade(trade_row)
                log.info("Trade inserted: id=%d", self.trade.db_id)
                self.state = "IN_TRADE"
                return

    def _check_exit(self, n: int):
        if not self.trade:
            return

        buy_bars = self.ce_bars if self.trade.side == "CE" else self.pe_bars
        opp_bars = self.pe_bars if self.trade.side == "CE" else self.ce_bars

        # Use the latest bar
        if not buy_bars:
            return
        c = buy_bars[-1]
        oc = opp_bars[-1] if opp_bars else None

        if self.trade.sl_breached:
            if oc and oc.h >= self.trade.opp_upper:
                self._exit_trade("SL+CONF", c.c)
                return
            if c.c > self.trade.sl:
                self.trade.sl_breached = False
                log.info("  %s Recovered above SL", c.ts.strftime("%H:%M"))
            return

        if c.l <= self.trade.sl:
            # Profit-protecting floors/trailing stops are executable exits.
            # Opposite-side confirmation is only for a loss-side SL/reversal;
            # never give back a locked profit while waiting for confirmation.
            if self.trade.sl >= self.trade.entry_price:
                self._exit_trade("FLOOR", self.trade.sl)
                return
            self.trade.sl_breached = True
            log.info("  %s SL HIT %.2f (low=%.2f)", c.ts.strftime("%H:%M"), self.trade.sl, c.l)
            if oc and oc.h >= self.trade.opp_upper:
                self._exit_trade("SL+CONF", c.c)
                return
            return

        if c.h > self.trade.highest:
            self.trade.highest = c.h
            trail_sl = self.trade.highest * (1 - TRAIL_PCT / 100)
            floor_sl = self.trade.sl
            for trigger, locked in PROFIT_FLOORS:
                if self.trade.highest >= self.trade.entry_price * (1 + trigger):
                    floor_sl = max(floor_sl, self.trade.entry_price * (1 + locked))
            new_sl = max(self.trade.sl, trail_sl, floor_sl)
            if new_sl > self.trade.sl:
                self.trade.sl = new_sl
                log.info("  %s Trail → %.2f (peak=%.2f)", c.ts.strftime("%H:%M"), self.trade.sl, self.trade.highest)
                # Update DB
                with db.get_conn() as conn:
                    conn.execute("UPDATE trades SET stop_price=?, peak_price=? WHERE id=?",
                                 (self.trade.sl, self.trade.highest, self.trade.db_id))

    def _exit_trade(self, reason: str, exit_price: float | None = None):
        if not self.trade:
            return
        buy_bars = self.ce_bars if self.trade.side == "CE" else self.pe_bars
        if exit_price is None:
            exit_price = buy_bars[-1].c if buy_bars else self.trade.entry_price

        pnl = round((exit_price - self.trade.entry_price) * self.lot_size * self.trade.lots, 2)
        log.info("EXIT %s: %s @ %.2f → %.2f | P&L: Rs %+.2f",
                 reason, self.trade.side, self.trade.entry_price, exit_price, pnl)

        # Update DB
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE trades SET status='CLOSED', exit_price=?, pnl=? WHERE id=?",
                (exit_price, pnl, self.trade.db_id)
            )

        self.trades_today.append({
            "side": self.trade.side, "entry": self.trade.entry_price,
            "exit": exit_price, "pnl": pnl, "reason": reason,
            "is_flip": self.trade.is_flip,
        })

        # Flip on SL+CONF
        if (reason == "SL+CONF" and not self.trade.is_flip
                and sum(t["pnl"] for t in self.trades_today) > -MAX_DAILY_LOSS_PER_STRATEGY[CHANNEL]):
            self._enter_flip()
        else:
            self.state = "DONE"
            total = sum(t["pnl"] for t in self.trades_today)
            log.info("Day done. Total P&L: Rs %+.2f (%d trades)", total, len(self.trades_today))

    def _enter_flip(self):
        opp_side = "PE" if self.trade.side == "CE" else "CE"
        opp_bars = self.pe_bars if self.trade.side == "CE" else self.ce_bars
        buy_bars_old = self.ce_bars if self.trade.side == "CE" else self.pe_bars

        if not opp_bars:
            self.state = "DONE"
            return

        flip_entry = opp_bars[-1].c
        flip_sl = flip_entry * 0.85
        opp_upper_flip = buy_bars_old[-1].h if buy_bars_old else flip_entry * 1.15
        symbol = self.pe_symbol if opp_side == "PE" else self.ce_symbol

        log.info("FLIP: BUY %s @ %.2f (base lots=%d)", opp_side, flip_entry, BASE_LOTS)

        ts_str = datetime.now(IST).isoformat()
        trade_row = {
            "signal_id": None, "ts": ts_str, "symbol": symbol,
            "side": "BUY", "qty": BASE_LOTS * self.lot_size, "price": flip_entry,
            "order_id": f"SIM-CEPE-FLIP-{int(_time.time())}",
            "mode": "PAPER", "status": "OPEN",
            "exit_price": None, "pnl": None,
            "stop_price": flip_sl, "target_price": None,
            "channel": CHANNEL,
        }
        trade_id = db.insert_trade(trade_row)

        self.trade = TradeState(
            side=opp_side, entry_price=flip_entry,
            entry_time=datetime.now(IST), lots=BASE_LOTS,
            sl=flip_sl, opp_upper=opp_upper_flip,
            highest=flip_entry, is_flip=True, db_id=trade_id,
        )
        self.state = "IN_TRADE"


def main():
    db.init_db()
    strategy = CepeStrategy()


    log.info("CE-PE Crossover strategy started (channel=%s)", CHANNEL)

    while True:
        now = datetime.now(IST)
        m = now.hour * 60 + now.minute

        # Only run during market hours (9:15 - 15:35)
        if m < 9 * 60 + 15:
            log.info("Pre-market. Waiting...")
            _time.sleep(60)
            continue
        if m > 15 * 60 + 35:
            log.info("Post-market. Sleeping until tomorrow.")
            strategy.today = None  # reset for next day
            _time.sleep(3600)
            continue

        strategy.setup_day()

        try:
            strategy.scan()
        except Exception as e:
            log.error("Scan error: %s", e, exc_info=True)

        _time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    main()
