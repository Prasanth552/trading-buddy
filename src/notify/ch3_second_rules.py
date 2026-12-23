"""Account 2 only. Persist the original ladder across process restarts."""
import json
from decimal import Decimal

OFFSETS = {"SENSEX": 10, "BANKNIFTY": 10, "NIFTY": 5}


def ladder(targets):
    if len(targets) != 3 or not 0 < targets[0] < targets[1] < targets[2]:
        raise ValueError("Three increasing targets required")
    return json.dumps(list(targets))


def advance(symbol, entry, stored, price):
    first, second, third = json.loads(stored)
    offset = OFFSETS[symbol.split()[0]]
    if price >= third:
        return None
    if price >= second:
        return first + offset, third
    if price >= first:
        return float(Decimal(str(entry)) + offset), second
    raise ValueError("Target not reached")
