"""CH1 stock option instructions. Pure functions shared by replay and paper trading."""
from dataclasses import dataclass
import calendar
import re

NUMBER = r"\d+(?:\.\d+)?"
CALL = re.compile(
    rf"BUY (?P<name>[A-Z0-9&.-]+(?: [A-Z0-9&.-]+)*) (?P<strike>{NUMBER}) *(?P<side>CE|PE) "
    rf"(?P<kind>ABOVE|AT) (?P<low>{NUMBER})(?: *[-–] *(?P<high>{NUMBER}))? "
    rf"SL (?P<sl>{NUMBER})(?P<tail>.*)"
)
ALIASES = {"DATAPATTERN": "DATAPATTNS", "KALYANJIL": "KALYANKJIL",
           "BHARATFORGE": "BHARATFORG", "FEDERALBANK": "FEDERALBNK", "DELIVERY": "DELHIVERY",
           "HEROMOTO": "HEROMOTOCO", "LICHSG": "LICHSGFIN", "REC": "RECLTD",
           "PERSEISTENT": "PERSISTENT", "TATACONSUN": "TATACONSUM",
           "LIC": "LICI", "BAJAJAUTO": "BAJAJ-AUTO", "NAMINDIA": "NAM-INDIA",
           # Upstox uses BOSCHLTD while the Telegram channel says BOSCH.
           "BOSCH": "BOSCHLTD"}


@dataclass(frozen=True)
class Call:
    name: str
    strike: float
    side: str
    low: float
    high: float | None
    sl: float
    targets: tuple[float, ...]
    month: int | None

    @property
    def symbol(self):
        return f"{self.name} {self.strike:g} {self.side}"


def clean(text):
    return " ".join(text.upper().replace("*", "").split())


def parse(text):
    m = CALL.fullmatch(clean(text))
    if not m:
        return None
    tail = m["tail"].strip().removesuffix("WAIT TO ACTIVATE").strip()
    month = None
    # The channel sends both "JANUARY SERIES" and the shorter "... JANUARY".
    # Strip the month suffix before validating target metadata.
    months = {calendar.month_name[i].upper(): i for i in range(1, 13)}
    words = tail.split()
    if words and words[-1] == "SERIES" and len(words) >= 2 and words[-2] in months:
        month = months[words[-2]]
        tail = " ".join(words[:-2])
    elif words and words[-1] in months:
        month = months[words[-1]]
        tail = " ".join(words[:-1])
    # Targets are metadata for the audit only. Never infer a missing SL from them.
    targets = ()
    if tail:
        label, _, values = tail.partition(" ")
        if label not in ("TARGET", "TARGETS", "TGT", "TAKE", "TAKEN", m["name"]):
            return None
        if not re.fullmatch(r"[0-9O., /]+", values):
            return None
        targets = tuple(float(v) for v in re.split(r"[ /,]+", values) if re.fullmatch(NUMBER, v))
    low, sl = float(m["low"]), float(m["sl"])
    high = float(m["high"] or low) if m["kind"] == "AT" else None
    if (not 0 < sl < low <= (high or low)
            or (m["high"] and high is None) or float(m["strike"]) <= 0):
        return None
    return Call(m["name"], float(m["strike"]), m["side"], low, high, sl, targets, month)


def decision(call, price, lot):
    """Check the quoted premium, then charge slippage separately on the fill."""
    if price < call.low or (call.high is not None and price > call.high):
        return "wait"
    if round((price - call.low) * lot, 2) > 750:
        return "wait"
    return "enter"


def floor_for(peak):
    return int(peak // 500) * 500 if peak >= 1000 else 0
