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
INDEX = 'NSE:NIFTY50-INDEX'
START, END = date(2025,12,19), date(2026,12,18)
client = None


def request(key, method, params, fields, offline):
    path = CACHE / (key + '.json')
    if path.exists():
        return json.loads(path.read_text())
    if offline:
        raise RuntimeError('Missing cache: ' + key)
    global client
    if client is None:
        from fyers_apiv3 import fyersModel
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


def spot(offline):
    days = {}
    start = START
    while start <= END:
        end = min(END,start+timedelta(days=89))
        rows = request(f'spot_{start}_{end}','history',dict(period(start,end),resolution='1'),'candles',offline)
        days.update(bars(rows))
        start = end+timedelta(days=1)
    return {d:days[d] for d in sorted(days) if START<=d<=END and d!=date(2026,11,8)}


def expiries(offline):
    values = request('expiries_'+str(END),'expiry_dates',period(START,END),'data.expiry_dates.options',offline)
    return sorted(date.fromisoformat(v) for v in values)


def premium(expiry,strike,side,offline):
    active = expiry > END and datetime.now(IST).date() <= expiry
    if expiry == date(2026,12,22) and (CACHE / f'NSE_NIFTY26D22{strike}{side}.json').exists():
        active = True
    if active:
        # Dec 22 weekly prefix verified against the Dec 18 FYERS master.
        if expiry != date(2026,12,22):
            raise ValueError(expiry)
        symbol = f'NSE:NIFTY26D22{strike}{side}'
    else:
        contracts = request('contracts_'+str(expiry),'history_underlying_symbols',
            dict(symbol=INDEX,expiry_date=str(expiry)),'data.contracts.options',offline)
        matches = [s for s in contracts if s.endswith(str(strike)+side)]
        if len(matches)!=1:
            raise ValueError((expiry,strike,side,matches))
        symbol = matches[0]
    params = dict(period(expiry-timedelta(days=9),min(END,expiry),symbol),resolution='1')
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
