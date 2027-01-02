"""Historical data only. All timestamps are IST candle start times."""
import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'cache'
IST = ZoneInfo('Asia/Kolkata')
START, END = date(2025,12,19), date(2026,12,18)
client = None

# Index metadata is deliberately centralized so the replay engine never
# silently assumes NIFTY rules for another underlying.  Lot sizes are the
# exchange contract sizes used by the current historical window; callers may
# override them with an explicit quantity in the strategy specification.
UNDERLYINGS = {
    'NIFTY': {'spot': 'NSE:NIFTY50-INDEX', 'strike_step': 50},
    'BANKNIFTY': {'spot': 'NSE:NIFTYBANK-INDEX', 'strike_step': 100},
    'SENSEX': {'spot': 'BSE:SENSEX-INDEX', 'strike_step': 100},
}
INDEX = UNDERLYINGS['NIFTY']['spot']  # backwards-compatible default for period()


def info(underlying: str) -> dict:
    try:
        return UNDERLYINGS[underlying.upper()]
    except KeyError as exc:
        raise ValueError(f'Unsupported index {underlying}. Supported: {", ".join(UNDERLYINGS)}') from exc


def _key(prefix: str, underlying: str, start: date | None = None, end: date | None = None) -> str:
    # Preserve the existing NIFTY cache names so already-downloaded data keeps
    # working without a migration; other underlyings are namespaced.
    if underlying == 'NIFTY':
        return f'{prefix}_{start}_{end}' if start is not None else f'{prefix}_{end}'
    return f'{prefix}_{underlying}_{start}_{end}' if start is not None else f'{prefix}_{underlying}_{end}'


def request(key, method, params, fields, offline):
    path = CACHE / (key + '.json')
    if path.exists():
        return json.loads(path.read_text())
    if offline:
        raise RuntimeError('Missing cache: ' + key)
    global client
    if client is None:
        from fyers_apiv3 import fyersModel
        if not os.environ.get('FYERS_CLIENT_ID') or not os.environ.get('FYERS_ACCESS_TOKEN'):
            raise RuntimeError('Missing FYERS_CLIENT_ID/FYERS_ACCESS_TOKEN for dynamic historical download.')
        CACHE.mkdir(exist_ok=True)
        client = fyersModel.FyersModel(client_id=os.environ['FYERS_CLIENT_ID'],
            token=os.environ['FYERS_ACCESS_TOKEN'], is_async=False, log_path=str(CACHE)+'/')
    time.sleep(.18)
    response = getattr(client, method)(params)
    result = response
    for field in fields.split('.'):
        result = result.get(field, {}) if isinstance(result,dict) else None
    if response.get('s') != 'ok' or not isinstance(result,list) or not result:
        raise RuntimeError(f"{key}: {response.get('code')} {response.get('s')} {str(response.get('message'))[:120]}")
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(result))
    tmp.replace(path)
    print('cached',key,len(result),flush=True)
    return result


def period(start,end,symbol=INDEX):
    return dict(symbol=symbol,date_format=1,range_from=str(start),range_to=str(end))


def bars(rows):
    days = {}
    for stamp,o,h,l,c,v,*_ in rows:
        t = datetime.fromtimestamp(stamp,IST)
        minute = t.hour*60+t.minute-555
        if 0 <= minute < 375:
            day = days.setdefault(t.date(),{})
            if minute in day or t.second or not (0 < l <= min(o,c) <= max(o,c) <= h):
                raise ValueError(f'Bad bar {t}')
            day[minute] = (o,h,l,c,v)
    return days


def spot(offline, underlying='NIFTY', start=START, end=END):
    symbol = info(underlying)['spot']
    days = {}
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=89))
        rows = request(_key('spot', underlying, cursor, chunk_end), 'history',
                       dict(period(cursor, chunk_end, symbol), resolution='1'), 'candles', offline)
        days.update(bars(rows))
        cursor = chunk_end + timedelta(days=1)
    return {d: days[d] for d in sorted(days) if start <= d <= end and d != date(2026,11,8)}


def expiries(offline, underlying='NIFTY', start=START, end=END):
    values = request(_key('expiries', underlying, end=end), 'expiry_dates',
                     period(start, end, info(underlying)['spot']), 'data.expiry_dates.options', offline)
    return sorted(date.fromisoformat(v) for v in values)


def contracts(underlying, expiry, offline):
    symbol = info(underlying)['spot']
    return request(_key('contracts', underlying, end=expiry), 'history_underlying_symbols',
                   dict(symbol=symbol, expiry_date=str(expiry)), 'data.contracts.options', offline)


def premium(expiry, strike, side, offline, underlying='NIFTY', end=END):
    active = expiry > end and datetime.now(IST).date() <= expiry
    if underlying == 'NIFTY' and expiry == date(2026,12,22) and (CACHE / f'NSE_NIFTY26D22{strike}{side}.json').exists():
        active = True
    if active:
        # Dec 22 weekly prefix verified against the Dec 18 FYERS master.
        if underlying != 'NIFTY' or expiry != date(2026,12,22):
            raise ValueError(expiry)
        symbol = f'NSE:NIFTY26D22{strike}{side}'
    else:
        available = contracts(underlying, expiry, offline)
        matches = [s for s in available if s.endswith(str(strike)+side)]
        if len(matches)!=1:
            raise ValueError((expiry,strike,side,matches))
        symbol = matches[0]
    params = dict(period(expiry-timedelta(days=9), min(end, expiry), symbol), resolution='1')
    rows = request(symbol.replace(':','_'),'history' if active else 'fno_historical_data',params,'candles',offline)
    return bars(rows)


if __name__ == '__main__':
    data = spot(False)
    dates = expiries(False)
    print(len(data),dates[-1],[(str(d),len(a)) for d,a in data.items() if len(a)!=375])
    for d,a in data.items():
        if 14 not in a: continue
        exp = next((x for x in dates if x>=d),date(2026,12,22))
        strike = int((a[14][3]+25)//50)*50
        for side in ('CE','PE'):
            premium(exp,strike,side,False)
