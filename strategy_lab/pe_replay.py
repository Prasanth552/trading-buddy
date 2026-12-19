"""Frozen PE volume test. Run pe_history.py first. No parameter fitting."""
from datetime import date
import json
from advanced import execute
from lab import ROOT, stats, cost
from pe_history import candidates, quotes


def quantity(exp):
    if exp < date(2024,5,2):
        return 50
    if exp < date(2025,1,2) or exp == date(2025,1,30):
        return 25
    return 75


def measure(pairs):
    equity = peak = dd = 0
    for t,b in pairs:
        for i in range(15,t['minute']):
            if i not in b or not b[i][4]:
                continue
            sell = max(0,b[i][3]-.25)
            value = equity+(sell-t['buy'])*t['qty']-cost(date.fromisoformat(t['day']),t['buy'],sell,t['qty'])
            peak = max(peak,value)
            dd = max(dd,peak-value)
        equity += t['pnl']
        peak = max(peak,equity)
        dd = max(dd,peak-equity)
    trades = [t for t,_ in pairs]
    return dict(**stats(trades),marked_dd=round(dd,2),stops=sum(t['reason']=='stop' for t in trades))


def replay(year):
    signals = list(candidates(year))
    arms = {'no_stop':[], 'atr_stop':[]}
    for d,exp,k in signals:
        try:
            b = quotes(d,exp,k)
        except RuntimeError as err:
            # Explicit FYERS no_data at both 1m and 5s. Never impute volume.
            if d not in (date(2023,9,12),date(2023,9,28)) or 'pe_single_' not in str(err):
                raise
            print('Unavailable PE, excluded from both arms',d,k)
            continue
        if not all(i in b for i in range(15)):
            raise ValueError(f'Missing opening bars {d}')
        first = sum(b[i][4] for i in range(10))
        last = sum(b[i][4] for i in range(10,15))
        if 2*last<=first:
            continue
        if not b[15][4] or not b[360][4]:
            raise ValueError(f'Untraded fill {d}')
        prev = b[0][0]
        ranges = []
        for i in range(15):
            _,h,l,c,v = b[i]
            if v:
                ranges.append(max(h,prev)-min(l,prev))
                prev = c
        atr = sum(ranges)/len(ranges)
        row = (d,exp,k,quantity(exp),{'PE':b},{},[])
        for arm,risk in [('no_stop',0),('atr_stop',3)]:
            t = execute(row,'PE',360,atr,risk,4)
            t.update(first10=first,last5=last,atr=atr)
            arms[arm].append((t,b))
    print(year,len(signals),{name:measure(v) for name,v in arms.items()})
    return arms


if __name__=='__main__':
    results = {}
    total = {'no_stop':[], 'atr_stop':[]}
    for year in (2023,2024,2025):
        arms = replay(year)
        results[year] = {}
        for name,pairs in arms.items():
            total[name].extend(pairs)
            results[year][name] = dict(summary=measure(pairs),trades=[t for t,_ in pairs])
    results['combined'] = {name:measure(v) for name,v in total.items()}
    print(results['combined'])
    (ROOT/'results').mkdir(exist_ok=True)
    (ROOT/'results'/'pe_prior.json').write_text(json.dumps(results,indent=2))
