"""Deterministic replay for index opening-range strategies.

This module is deliberately independent of the live trader.  It consumes the
existing historical cache through ``strategy_lab.market`` and returns plain
JSON-compatible results.  It enters only after a confirmed breakout/retest,
uses the requested prior qualifying index level as the stop, and exits at the
configured EOD time.  Missing historical contracts are reported as skipped
days rather than silently substituted.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
import re
from typing import Any

from strategy_lab.spec import StrategySpec


@dataclass
class ReplayResult:
    start_date: str
    end_date: str
    summary: dict[str, Any]
    trades: list[dict[str, Any]]
    skipped_days: list[dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _minute(hhmm: str) -> int:
    hh, mm = map(int, hhmm.split(":"))
    return hh * 60 + mm - (9 * 60 + 15)


def _fees(day: date, buy: float, sell: float, quantity: int) -> float:
    # Same conservative fee model used by the existing offline lab.
    turnover = (buy + sell) * quantity
    exchange = .0003553 if day >= date(2026, 3, 1) else .0003503
    stt = .0015 if day >= date(2026, 4, 1) else .001
    if day < date(2023, 4, 1):
        exchange, stt = .00053, .0005
    elif day < date(2024, 10, 1):
        exchange, stt = .000495, .000625
    return (40 + turnover * (exchange + .000001)) * 1.18 + sell * quantity * stt + buy * quantity * .00003


def _prior_stop(bars: dict[int, tuple], start: int, reference_low: float, reference_high: float, side: str) -> float | None:
    for index in range(start - 1, -1, -1):
        low, high = bars[index][2], bars[index][1]
        if side == "CE" and low < reference_low:
            return float(low)
        if side == "PE" and high > reference_high:
            return float(high)
    return None


def _strike(close: float) -> int:
    return int((close + 25) // 50) * 50


def _close_trade(day: date, side: str, strike: int, quantity: int, entry_minute: int,
                 exit_minute: int, entry_price: float, exit_price: float,
                 reason: str, stop: float | None) -> dict[str, Any]:
    buy, sell = round(entry_price, 2), round(max(0.0, exit_price), 2)
    fees = _fees(day, buy, sell, quantity)
    pnl = (sell - buy) * quantity - fees
    return {
        "day": str(day), "side": side, "strike": strike, "quantity": quantity,
        "entry_minute": entry_minute, "exit_minute": exit_minute,
        "entry_time": (datetime.combine(day, datetime.min.time()) + timedelta(minutes=9 * 60 + 15 + entry_minute)).strftime("%Y-%m-%d %H:%M"),
        "exit_time": (datetime.combine(day, datetime.min.time()) + timedelta(minutes=9 * 60 + 15 + exit_minute)).strftime("%Y-%m-%d %H:%M"),
        "entry_price": buy, "exit_price": sell, "fees": round(fees, 2),
        "pnl": round(pnl, 2), "exit_reason": reason, "index_stop": stop,
    }


def _summary(trades: list[dict[str, Any]]) -> dict[str, Any]:
    values = [float(t["pnl"]) for t in trades]
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": len(values),
        "net_profit": round(sum(values), 2),
        "winning_trades": sum(value > 0 for value in values),
        "losing_trades": sum(value <= 0 for value in values),
        "win_rate": round(100 * sum(value > 0 for value in values) / len(values), 2) if values else 0.0,
        "max_drawdown": round(max_dd, 2),
    }


def _options_with_fallback(market: Any, underlying: str, expiry: date, desired_strike: int,
                           day: date, end: date) -> tuple[int, dict[str, dict[int, tuple]]]:
    """Load exact ATM options, or the nearest cached strike within 50 points.

    Historical cache generation did not always retain every legal strike. A
    bounded fallback keeps the replay reproducible while recording the actual
    strike used in each trade. It never jumps to a distant contract.
    """
    try:
        return desired_strike, {side: market.premium(expiry, desired_strike, side, False, underlying, end)
                               for side in ("CE", "PE")}
    except Exception as exact_error:
        contracts = market.contracts(underlying, expiry, False)
        strikes = sorted({int(match.group(1)[-5:]) for symbol in contracts
                          if (match := re.search(r"(\d+)(?:CE|PE)$", symbol))},
                         key=lambda value: (abs(value - desired_strike), value))
        for candidate in strikes:
            if abs(candidate - desired_strike) > market.info(underlying)["strike_step"]:
                break
            try:
                options = {side: market.premium(expiry, candidate, side, False, underlying, end)
                           for side in ("CE", "PE")}
                if all(day in history for history in options.values()):
                    return candidate, options
            except Exception:
                continue
        raise exact_error


def run_backtest(spec: StrategySpec, start_date: str, end_date: str) -> ReplayResult:
    """Run the confirmed supported strategy against cached historical data."""
    from strategy_lab import market
    underlying = (spec.underlying or "").upper()
    if underlying not in market.UNDERLYINGS:
        raise ValueError(f"Unsupported index {underlying or '(missing)'}. Supported: {', '.join(market.UNDERLYINGS)}")
    if not spec.reference_start or not spec.reference_end or not spec.eod_time:
        raise ValueError("Reference candle and EOD time are required.")
    if spec.lots is None:
        raise ValueError("Lot count is required.")
    begin, finish = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if begin > finish:
        raise ValueError("Start date must not be after end date.")
    if spec.max_trades_per_day is None:
        max_per_day = 999
    else:
        max_per_day = spec.max_trades_per_day
    spot = market.spot(False, underlying, begin, finish)
    expiries = market.expiries(False, underlying, begin, finish)
    ref_start, ref_end, eod = _minute(spec.reference_start), _minute(spec.reference_end), _minute(spec.eod_time)
    if ref_start < 0 or ref_end <= ref_start or eod <= ref_end:
        raise ValueError("Reference and EOD times are outside the regular session or reversed.")
    if spec.quantity:
        quantity = int(spec.quantity)
    else:
        lot_sizes = {
            "NIFTY": 75 if begin <= date(2025, 12, 30) else 65,
            "BANKNIFTY": 35 if begin <= date(2025, 12, 30) else 30,
            "SENSEX": 20,
        }
        quantity = lot_sizes[underlying] * spec.lots
    trades: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    for day, bars in spot.items():
        if day < begin or day > finish:
            continue
        if any(index not in bars for index in range(375)):
            skipped.append({"day": str(day), "reason": "incomplete spot session"})
            continue
        reference = [bars[index] for index in range(ref_start, ref_end)]
        reference_high = max(row[1] for row in reference)
        reference_low = min(row[2] for row in reference)
        strike_step = market.info(underlying)["strike_step"]
        strike = int((reference[-1][3] + strike_step / 2) // strike_step) * strike_step
        try:
            expiry = next(expiry for expiry in expiries if expiry >= day)
            strike, option_history = _options_with_fallback(market, underlying, expiry, strike, day, finish)
            option_bars = {side: option_history[side].get(day, {}) for side in ("CE", "PE")}
            if not all(option_bars.values()):
                raise RuntimeError("option session candles missing")
        except Exception as exc:  # cache miss is a visible skip, never a fabricated fill
            skipped.append({"day": str(day), "reason": f"option data unavailable: {str(exc)[:140]}"})
            continue

        day_trades = 0
        armed = {"CE": False, "PE": False}
        entered_until = -1
        for index in range(ref_end, min(eod, 374)):
            if day_trades >= max_per_day or index <= entered_until:
                continue
            close = bars[index][3]
            was_armed_ce, was_armed_pe = armed["CE"], armed["PE"]
            if close > reference_high:
                armed["CE"] = True
            if close < reference_low:
                armed["PE"] = True
            side = None
            # A breakout bar cannot also be its own retest; require a later bar.
            if was_armed_ce and bars[index][2] <= reference_high <= bars[index][3]:
                side = "CE"
            elif was_armed_pe and bars[index][1] >= reference_low >= bars[index][3]:
                side = "PE"
            if side is None:
                continue
            entry_minute = index + 1
            if entry_minute >= eod or entry_minute not in option_bars[side]:
                continue
            current_side = side
            current_entry = entry_minute
            while current_side and day_trades < max_per_day:
                if current_side == "CE" and spec.ce_stop == "reference_low":
                    stop = float(reference_low)
                elif current_side == "PE" and spec.pe_stop == "reference_high":
                    stop = float(reference_high)
                else:
                    stop = _prior_stop(bars, ref_start, reference_low, reference_high, current_side)
                if stop is None:
                    skipped.append({"day": str(day), "reason": f"no qualifying prior {current_side} stop"})
                    current_side = None
                    break
                option = option_bars[current_side]
                if current_entry >= eod or current_entry not in option:
                    current_side = None
                    break
                entry_price = float(option[current_entry][0])
                exit_minute, reason = eod, "eod"
                for later in range(current_entry + 1, eod + 1):
                    if later not in option:
                        continue
                    underlying_close = bars[later][3]
                    hit = ((current_side == "CE" and underlying_close <= stop) or
                           (current_side == "PE" and underlying_close >= stop))
                    if hit:
                        exit_minute, reason = later, "stop"
                        break
                if exit_minute not in option:
                    skipped.append({"day": str(day), "reason": f"missing {current_side} exit candle"})
                    current_side = None
                    break
                trades.append(_close_trade(day, current_side, strike, quantity, current_entry, exit_minute,
                                           entry_price, float(option[exit_minute][0]), reason, stop))
                day_trades += 1
                entered_until = exit_minute
                armed[current_side] = False
                if reason != "stop" or spec.after_stop != "immediate_opposite_entry" or exit_minute >= eod:
                    current_side = None
                    break
                opposite = "PE" if current_side == "CE" else "CE"
                if exit_minute not in option_bars[opposite]:
                    current_side = None
                    break
                current_side = opposite
                current_entry = exit_minute

    return ReplayResult(str(begin), str(finish), _summary(trades), trades, skipped)
