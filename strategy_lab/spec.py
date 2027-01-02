"""Plain-English strategy specification parser.

The parser deliberately produces ambiguities instead of inventing trading rules.
The backtest engine should run only after a user confirms the returned spec.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class StrategySpec:
    underlying: str | None = None
    reference_start: str | None = None
    reference_end: str | None = None
    reference_timeframe: str | None = None
    entry_confirmation: str | None = None
    ce_entry: str | None = None
    pe_entry: str | None = None
    ce_stop: str | None = None
    pe_stop: str | None = None
    after_stop: str | None = None
    exit_mode: str | None = None
    eod_time: str | None = None
    floor_enabled: bool | None = None
    floor_step: float | None = None
    lots: int | None = None
    quantity: int | None = None
    max_trades_per_day: int | None = None
    expiry_rule: str | None = None
    candle_resolution: str | None = None
    source_text: str = field(default="", repr=False)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParseResult:
    spec: StrategySpec
    ambiguities: list[str]
    warnings: list[str]

    @property
    def ready_for_confirmation(self) -> bool:
        return not self.ambiguities

    def to_dict(self) -> dict[str, Any]:
        return {"spec": self.spec.to_dict(), "ambiguities": self.ambiguities,
                "warnings": self.warnings,
                "ready_for_confirmation": self.ready_for_confirmation}


_TIME = r"(?:[01]?\d|2[0-3])\s*:?\s*[0-5]\d"


def _time(value: str) -> str:
    value = re.sub(r"\s+", "", value)
    if ":" not in value:
        value = value[:-2] + ":" + value[-2:]
    hh, mm = value.split(":")
    return f"{int(hh):02d}:{int(mm):02d}"


def _first(pattern: str, text: str, flags: int = re.I) -> str | None:
    match = re.search(pattern, text, flags)
    return match.group(1) if match else None


def parse_strategy(text: str) -> ParseResult:
    """Parse common Trading Buddy wording without silently guessing.

    This is intentionally deterministic and dependency-free. More advanced
    language can be handled by adding a parser rule, while the confirmation
    screen remains the safety boundary.
    """
    raw = " ".join(text.strip().split())
    lower = raw.lower()
    s = StrategySpec(source_text=text)
    ambiguities: list[str] = []
    warnings: list[str] = []

    for name in ("BANKNIFTY", "FINNIFTY", "SENSEX", "NIFTY"):
        if re.search(rf"\b{name}\b", raw, re.I):
            s.underlying = name
            break
    if not s.underlying:
        ambiguities.append("Underlying is missing (for example, NIFTY or BANKNIFTY).")

    range_match = re.search(rf"(?:candle|range|from)\s+({_TIME})\s*(?:to|-)\s*({_TIME})", raw, re.I)
    if range_match:
        s.reference_start, s.reference_end = _time(range_match.group(1)), _time(range_match.group(2))
    else:
        ambiguities.append("Reference candle start and end time are missing.")

    tf = _first(r"\b(\d+)\s*[- ]?minute\b", lower)
    if tf:
        s.reference_timeframe = f"{int(tf)}m"
    elif "five minute" in lower or "five-minute" in lower or "5m" in lower:
        s.reference_timeframe = "5m"
    elif "one minute" in lower or "1m" in lower:
        s.reference_timeframe = "1m"
    elif s.reference_start and s.reference_end:
        sh, sm = map(int, s.reference_start.split(":"))
        eh, em = map(int, s.reference_end.split(":"))
        delta = (eh * 60 + em) - (sh * 60 + sm)
        if delta in (1, 5, 15, 30):
            s.reference_timeframe = f"{delta}m"
        else:
            ambiguities.append("Reference candle timeframe is missing.")
    else:
        ambiguities.append("Reference candle timeframe is missing.")
    s.candle_resolution = _first(r"(?:option|data)\s+candles?\s*(?:at|of)?\s*(\d+)\s*[- ]?minute", lower)
    if s.candle_resolution:
        s.candle_resolution += "m"

    if "retest" in lower or "return" in lower and ("high" in lower or "low" in lower):
        s.entry_confirmation = "breakout_close_then_later_retest"
    elif "break" in lower:
        ambiguities.append("Entry confirmation must say whether breakout requires a close and a later retest.")
    else:
        ambiguities.append("Entry confirmation is missing.")

    s.ce_entry = "nearest_atm_ce" if re.search(r"(?:atm|nearest).*\bce\b|\bce\b.*(?:atm|nearest)", lower) else None
    s.pe_entry = "nearest_atm_pe" if re.search(r"(?:atm|nearest).*\bpe\b|\bpe\b.*(?:atm|nearest)", lower) else None
    if not s.ce_entry:
        ambiguities.append("CE contract selection is missing.")
    if not s.pe_entry:
        ambiguities.append("PE contract selection is missing.")

    if "previous" in lower or "prior" in lower or "recent" in lower:
        s.ce_stop = "most_recent_prior_low_below_reference_low"
        s.pe_stop = "most_recent_prior_high_above_reference_high"
    elif "candle low" in lower or "candle high" in lower:
        s.ce_stop, s.pe_stop = "reference_low", "reference_high"
    else:
        ambiguities.append("Stop rule is missing or unclear (reference stop versus previous qualifying candle).")

    if "reverse" in lower or "opposite" in lower:
        s.after_stop = "immediate_opposite_entry"
    elif "stop" in lower:
        ambiguities.append("After stop-loss, should the strategy reverse, stop for the day, or wait for a new signal?")

    eod = _first(r"(?:eod|end of day|close everything|close all).*?(\d{1,2}\s*:?\s*\d{2})", raw)
    if eod:
        s.eod_time = _time(eod)
        s.exit_mode = "sl_or_eod"
    elif "eod" in lower or "end of day" in lower:
        ambiguities.append("EOD time is missing (for example, 15:15 or 15:30 IST).")
    floor_disabled = re.search(r"no\s+floor|without\s+(?:a\s+)?floor|floor\s*[:\-]?\s*(?:disabled|off)", lower)
    if "floor" in lower and not floor_disabled:
        s.floor_enabled = True
        floor = _first(r"(?:floor|target).*?(?:₹|rs\.?|rupees?)?\s*([\d,]+)", raw)
        if floor:
            s.floor_step = float(floor.replace(",", ""))
        else:
            ambiguities.append("Floor is enabled but its rupee step is missing.")
    elif floor_disabled:
        s.floor_enabled = False
    else:
        s.floor_enabled = None
        ambiguities.append("Floor behaviour is missing: specify a floor step or explicitly disable floors.")

    lots = _first(r"(?:lots?|lot\s*size)\s*[:=]?\s*(\d+)", lower)
    if not lots:
        lots = _first(r"(\d+)\s*lots?", lower)
    if lots:
        s.lots = int(lots)
    else:
        ambiguities.append("Lot size is missing.")
    max_trades = _first(r"(?:maximum|max|limit)(?:\s+trades?\s+per\s+day)?\s*(?:of\s*)?[:=]?\s*(\d+)\s*trades?", lower)
    if not max_trades:
        max_trades = _first(r"(?:maximum|max|limit)\s+trades?\s+per\s+day\s*[:=]?\s*(\d+)", lower)
    if max_trades:
        s.max_trades_per_day = int(max_trades)
    else:
        warnings.append("No daily trade cap was specified; the confirmation screen should require one before execution.")

    if "weekly" in lower:
        s.expiry_rule = "nearest_weekly_expiry"
    elif "monthly" in lower:
        s.expiry_rule = "nearest_monthly_expiry"
    elif "expiry" in lower:
        s.expiry_rule = "nearest_expiry"
    else:
        ambiguities.append("Expiry rule is missing (weekly, monthly, or nearest expiry).")

    return ParseResult(s, sorted(set(ambiguities)), sorted(set(warnings)))
