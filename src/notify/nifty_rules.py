"""NIFTY paper rules. All prices are premiums unless labelled index."""


def calc_charges(buy, sell, qty):
    """Standard Upstox NSE options estimate, June–December 2026."""
    b, s = buy * qty, sell * qty
    turnover = b + s
    txn = turnover * (0.0003553 + 0.01 / 10_000_000)
    return {"total": round((40 + txn) * 1.18 + s * .0015 +
                           turnover * .000001 + b * .00003, 2)}


def advance_floor(net, threshold, prior, step=1000):
    if net < threshold:
        return prior
    steps = (round(net * 100) - threshold * 100) // (step * 100)
    return max(prior, threshold + steps * step)


def retested(side, level, high, low):
    """A later quote or bar has returned to or through the breakout level."""
    return low <= level if side == "CE" else high >= level


def signal(high, low, side, bar, required=None, previous_close=None):
    """Confirm breakout by close, then wait for a later return, including gaps."""
    h, l, close = bar
    if side and (required is None or side == required):
        level = high if side == "CE" else low
        if retested(side, level, h, l):
            return side, level
    breakout = "CE" if close > high else "PE" if close < low else None
    # After a floor exit, remaining outside the range is not a fresh breakout.
    if side is None and previous_close is not None:
        if (breakout == "CE" and previous_close > high) or (breakout == "PE" and previous_close < low):
            return None, None
    return (breakout if required is None or breakout == required else None), None
