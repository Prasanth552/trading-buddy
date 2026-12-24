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


def signal(high, low, side, bar):
    """Confirm breakout by close, require a later bar containing the boundary."""
    h, l, close = bar
    if side:
        level = high if side == "CE" else low
        if l <= level <= h:
            return side, level
    return ("CE" if close > high else "PE" if close < low else None), None
