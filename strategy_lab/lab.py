"""Offline, one-lot NIFTY option research. Run after market.py."""
import json
from datetime import date
import numpy as np
from market import ROOT, spot, expiries, premium

VALID = date(2026,8,19)
TEST = date(2026,10,19)
EXITS = (75, 195, 360)  # 10:30, 12:30, 15:15
RULES = ('momentum','fade','gap_follow','gap_fade','breakout','trend','ridge')

def cost(day,buy,sell,q):
    turnover = (buy+sell)*q
    exchange = .0003553 if day >= date(2026,3,1) else .0003503
    stt = .0015 if day >= date(2026,4,1) else .001
    if day < date(2023,4,1):
        exchange, stt = .00053, .0005
    elif day < date(2024,10,1):
        exchange, stt = .000495, .000625
    return (40+turnover*(exchange+.000001))*1.18+sell*q*stt+buy*q*.00003


def load(index=None,dates=None):
    if index is None:
        index = spot(True)
        dates = expiries(True)+[date(2026,12,22)]
    records = []
    prev = None
    for d,a in index.items():
        if set(a)!=set(range(375)):
            raise ValueError(f'Incomplete index {d}')
        exp = next(x for x in dates if x>=d)
        q = 75 if exp<=date(2025,12,30) else 65
        last = a[14][3]
        strike = int((last+25)//50)*50
        options = {}
        for side in ('CE','PE'):
            b = premium(exp,strike,side,True)[d]
            for k in (15,*EXITS):
                if k not in b or b[k][4]<=0:
                    raise ValueError(f'Missing traded price {d} {strike} {side} {k}')
            options[side] = b
        start = a[0][0]
        gap = (start/prev-1) if prev else None
        move = last/start-1
        hi = max(a[k][1] for k in range(15))
        lo = min(a[k][2] for k in range(15))
        first_hi = max(a[k][1] for k in range(5))
        first_lo = min(a[k][2] for k in range(5))
        breakout = int(last>first_hi)-int(last<first_lo)
        direction = int(np.sign(move))
        directions = dict(momentum=direction,fade=-direction,
            gap_follow=int(np.sign(gap or 0)),gap_fade=-int(np.sign(gap or 0)),
            breakout=breakout,trend=direction if (gap or 0)*move>0 else 0)
        features = [gap or 0,move,last/a[9][3]-1,(hi-lo)/start,
                    (last-lo)/max(.01,hi-lo),(exp-d).days,abs(move)]
        records.append((d,exp,strike,q,options,directions,features))
        prev = a[374][3]
    return records


def trade(record,side,end,slip):
    d,exp,strike,q,options,_,_ = record
    buy = options[side][15][0]+slip
    sell = max(0,options[side][end][0]-slip)
    fees = cost(d,buy,sell,q)
    if buy*q+fees>200000:
        raise ValueError('Capital exceeded')
    return dict(day=str(d),expiry=str(exp),strike=strike,side=side,qty=q,
                buy=round(buy,2),sell=round(sell,2),fees=round(fees,2),
                pnl=round((sell-buy)*q-fees,2))


def predictions(rows,end):
    # Both labels are observable after that day's exit. Fit on prior days only.
    X = np.array([r[-1] for r in rows])
    Y = np.array([[trade(r,s,end,.25)['pnl'] for s in ('CE','PE')] for r in rows])
    preds = []
    for i in range(len(rows)):
        if i<60:
            preds.append(0)
            continue
        mean = X[:i].mean(0)
        std = X[:i].std(0).clip(1e-8)
        z = (X[:i]-mean)/std
        coef = np.linalg.solve(z.T@z+25*np.eye(z.shape[1]),z.T@Y[:i])
        scores = Y[:i].mean(0)+(X[i]-mean)/std@coef
        preds.append((1 if scores[0]>=scores[1] else -1) if max(scores)>0 else 0)
    return preds


def stats(trades):
    p = [t['pnl'] for t in trades]
    path = np.cumsum([0]+p)
    return dict(n=len(p),net=round(sum(p),2),
                wr=round(100*sum(v>0 for v in p)/len(p),2) if p else None,
                dd=round(float(max(np.maximum.accumulate(path)-path)),2))


def marked_dd(pairs,trades,end):
    """Track hypothetical liquidation at each available minute close."""
    equity = peak = worst = 0
    for (r,side),t in zip(pairs,trades):
        bars = r[4][side]
        for minute in range(15,end):
            if minute not in bars:
                continue
            sell = max(0,bars[minute][3]-.25)
            value = equity+(sell-t['buy'])*t['qty']-cost(r[0],t['buy'],sell,t['qty'])
            peak = max(peak,value)
            worst = max(worst,peak-value)
        equity += t['pnl']
        peak = max(peak,equity)
        worst = max(worst,peak-equity)
    return round(worst,2)


def run(rows):
    pred = {k:predictions(rows,k) for k in EXITS}
    out = []
    for rule in RULES:
        for end in EXITS:
            signals = [pred[end][i] if rule=='ridge' else r[-2][rule] for i,r in enumerate(rows)]
            pairs = [(r,'CE' if s>0 else 'PE') for r,s in zip(rows,signals) if s]
            trades = [trade(r,s,end,.25) for r,s in pairs]
            valid = [t for t in trades if str(VALID)<=t['day']<str(TEST)]
            test = [t for t in trades if t['day']>=str(TEST)]
            stressed = [trade(r,s,end,.50) for r,s in pairs]
            out.append(dict(rule=rule,exit_minute=end,full=stats(trades),validation=stats(valid),
                            test=stats(test),double_slip=stats(stressed),
                            marked_dd=marked_dd(pairs,trades,end),trades=trades))
    return out


if __name__=='__main__':
    rows = load()
    results = run(rows)
    folder = ROOT/'results'
    folder.mkdir(exist_ok=True)
    (folder/'trades.json').write_text(json.dumps(results,indent=2))
    print('sessions',len(rows),rows[0][0],rows[-1][0])
    eligible = [r for r in results if r['validation']['n']>=10]
    print('validation pick',max(eligible,key=lambda r:r['validation']['net'])['rule'],
          max(eligible,key=lambda r:r['validation']['net'])['exit_minute'])
    for r in sorted(results,key=lambda r:-r['full']['net']):
        print(r['rule'],r['exit_minute'],r['full'],r['validation']['net'],r['test'],r['double_slip']['net'])
