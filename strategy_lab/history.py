"""Pre-study FYERS history for model warm-up only."""
from datetime import date, timedelta
from market import START, bars, request, period, premium


def history(offline=True):
    start = date(2025,9,1)
    end = START-timedelta(days=1)
    dates = sorted(date.fromisoformat(v) for v in request(
        'warm_expiries','expiry_dates',period(start,START+timedelta(days=10)),
        'data.expiry_dates.options',offline))
    days = {}
    for a,b in [(start,date(2025,10,31)),(date(2025,11,1),end)]:
        days.update(bars(request('warm_'+str(a),'history',dict(period(a,b),resolution='1'),
                                 'candles',offline)))
    selected = sorted(d for d,v in days.items() if len(v)==375 and d<START)[-60:]
    if len(selected)!=60:
        raise ValueError('Need 60 earlier full sessions')
    return {d:days[d] for d in selected},dates


if __name__=='__main__':
    days,dates = history(False)
    for d,a in days.items():
        exp = next(x for x in dates if x>=d)
        strike = int((a[14][3]+25)//50)*50
        for side in ('CE','PE'):
            premium(exp,strike,side,False)[d]
