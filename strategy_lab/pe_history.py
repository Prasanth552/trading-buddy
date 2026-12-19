"""Fetch only candidate puts for fixed, prior December-to-December windows."""
from datetime import date, timedelta
from market import bars, request, period, premium


def candidates(year, offline=True):
    start, end = date(year-1,12,19), date(year,12,18)
    dates = []
    days = {}
    while start <= end:
        last = min(end,start+timedelta(days=89))
        params = period(start,last)
        through = max(last,start+timedelta(days=12))
        dates.extend(request(f'pe_dates_{start}_{through}', 'expiry_dates', period(start,through),
                             'data.expiry_dates.options', offline))
        raw = request(f'spot_{start}_{last}', 'history',
                      dict(params,resolution='1'), 'candles', offline)
        # FYERS 2023-09-21 09:15 open is above its high. This signal uses
        # only low and close. Omit unused open from the validation projection.
        days.update(bars([(t,c,h,l,c,v) for t,o,h,l,c,v in raw]))
        start = last+timedelta(days=1)
    dates.extend(request(f'pe_tail_{year}', 'expiry_dates',
                         period(start,start+timedelta(days=12)), 'data.expiry_dates.options', offline))
    expiries = sorted(date.fromisoformat(x) for x in dates)
    print(year, len(days), 'sessions; irregular:', [(str(d),len(a)) for d,a in days.items() if len(a)!=375])
    for d,a in sorted(days.items()):
        if 0 not in a or 360 not in a:
            print('outside regular session',d)
            continue
        if a[14][3] < min(a[k][2] for k in range(5)):
            exp = next(x for x in expiries if x>=d)
            strike = int((a[14][3]+25)//50)*50
            yield d,exp,strike


def quotes(d,exp,k,offline=True):
    series = premium(exp,k,'PE',offline)
    if d in series:
        return series[d]
    contracts = request('contracts_'+str(exp),'history_underlying_symbols',
                        dict(symbol='NSE:NIFTY50-INDEX',expiry_date=str(exp)),
                        'data.contracts.options',offline)
    symbol, = [s for s in contracts if s.endswith(str(k)+'PE')]
    raw = request(f'pe_single_{d}_{k}','fno_historical_data',
                  dict(period(d,d,symbol),resolution='1'),'candles',offline)
    return bars(raw)[d]


if __name__=='__main__':
    for year in (2025,2024,2023):
        try:
            signals = list(candidates(year,False))
            print(year,len(signals),'signals')
            for d,exp,k in signals:
                try:
                    quotes(d,exp,k,False)
                except (KeyError,RuntimeError) as exc:
                    print('Missing',d,exp,k,exc)
                    if 'token' in str(exc).lower() or '429' in str(exc):
                        raise
        except RuntimeError as exc:
            print('Unavailable',year,exc)
            if 'token' in str(exc).lower():
                break
