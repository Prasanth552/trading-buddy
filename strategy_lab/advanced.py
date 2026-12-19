"""Chronological research only. No broker client or live actions."""
import json
from functools import lru_cache

import numpy as np
import optuna
import lightgbm as lgb
import xgboost as xgb

from lab import ROOT, TEST, EXITS, load, stats, cost, spot, expiries
from datetime import date
from history import history

SIDES = ('CE', 'PE')
DEFAULT = dict(end=360, risk=3, trail=4, gate='all', trees=30, depth=2, threshold=0)
WARM = 60


def context(rows):
    features, regimes, atr = [], [], []
    for i, r in enumerate(rows):
        gap, move, recent, width, location, days, absolute = r[-1]
        widths = [x[-1][3] for x in rows[max(0,i-20):i]]
        relative = width / max(.00001, float(np.median(widths)) if widths else width)
        efficiency = absolute / max(width, .00001)
        regime = 'volatile' if relative >= 1.5 else 'trend' if efficiency >= .6 else 'range'
        regimes.append(regime)
        changes = []
        for side in SIDES:
            bars = r[4][side]
            tr = []
            prev = bars[0][0]
            for m in range(15):
                o,h,l,c,v = bars[m]
                if v:
                    tr.append(max(h,prev)-min(l,prev))
                    prev = c
            if not tr:
                raise ValueError(r[0])
            atr.append(float(np.mean(tr)))
            changes.extend([prev/bars[0][0]-1, atr[-1]/prev])
        features.append(r[-1]+[relative, efficiency, r[-2]['breakout'],
                               int(regime=='volatile'), int(regime=='trend')]+changes)
    return np.asarray(features), regimes, atr


def execute(r, side, end, atr, risk, trail, slip=.25):
    d,exp,strike,q,options,_,_ = r
    b = options[side]
    buy = b[15][0]+slip
    if buy*q+50>200000:
        raise ValueError('Premium budget exceeded')
    stop = max(.05,buy-risk*atr) if risk else 0
    reason = 'time'
    raw = b[end][0]
    minute = end
    if risk:
        for k in range(15,end):
            o,h,l,c,v = b[k]
            if not v:
                continue
            if l <= stop:
                minute, raw, reason = k, min(o,stop), 'stop'
                break
            # A high can tighten the stop only on the following bar.
            stop = max(stop,h-trail*atr)
    sell = max(0,raw-slip)
    fees = cost(d,buy,sell,q)
    return dict(day=str(d),expiry=str(exp),strike=strike,side=side,qty=q,
                buy=round(buy,4),sell=round(sell,4),fees=round(fees,4),
                pnl=round((sell-buy)*q-fees,2),minute=minute,reason=reason)


def forecast(kind,p,x,y,cut,end):
    result = []
    for target in y[:cut].T:
        args = dict(max_depth=p['depth'],learning_rate=.05,n_estimators=p['trees'],
                    n_jobs=1,random_state=73)
        if kind=='xgb':
            model = xgb.XGBRegressor(**args,min_child_weight=10,tree_method='hist')
            model.fit(x[:cut],target)
            result.append(model.predict(x[cut:end]))
        else:
            model = lgb.LGBMRegressor(**args,num_leaves=2**p['depth'],
                                      min_child_samples=10,verbosity=-1,force_col_wise=True)
            model.fit(x[:cut],target)
            result.append(model.booster_.predict(x[cut:end],num_threads=1))
    return np.array(result).T


def suggest(trial,kind):
    p = dict(end=trial.suggest_categorical('end',list(EXITS)),
             risk=trial.suggest_categorical('risk',[2,3,5]),
             trail=trial.suggest_categorical('trail',[3,5,8]),
             gate=trial.suggest_categorical('gate',['all','skip_volatile','skip_range','skip_trend']))
    if kind!='breakout':
        p.update(depth=trial.suggest_int('depth',1,3),
                 trees=trial.suggest_categorical('trees',[20,50,80]),
                 threshold=trial.suggest_categorical('threshold',[0,250,500]))
    return p


class Replay:
    def __init__(self, rows):
        self.rows = rows
        self.x,self.regimes,self.atr = context(rows)

    @lru_cache(None)
    def fill(self,i,j,end,risk,trail,slip):
        return execute(self.rows[i],SIDES[j],end,self.atr[2*i+j],risk,trail,slip)

    def block(self,kind,p,start,end):
        if kind!='breakout':
            y = np.array([[self.fill(i,j,p['end'],p['risk'],p['trail'],.25)['pnl']
                           for j in range(2)] for i in range(start)])
            scores = forecast(kind,p,self.x,y,start,end)
        trades = []
        for i in range(start,end):
            if p['gate']=='skip_'+self.regimes[i]:
                continue
            if kind=='breakout':
                signal = self.rows[i][-2]['breakout']
                if not signal:
                    continue
                j = int(signal<0)
            else:
                score = scores[i-start]
                if max(score)<=p['threshold']:
                    continue
                j = int(np.argmax(score))
            t = self.fill(i,j,p['end'],p['risk'],p['trail'],.25)
            trades.append(dict(t,index=i,regime=self.regimes[i]))
        return trades

    def tune(self,kind,cut):
        def objective(trial):
            p = suggest(trial,kind)
            trades = []
            for start in range(WARM,cut,24):
                trades.extend(self.block(kind,p,start,min(start+24,cut)))
            s = stats(trades)
            return s['net']-.5*s['dd'] if s['n']>=10 else -1e9
        study = optuna.create_study(direction='maximize',sampler=optuna.samplers.TPESampler(seed=73))
        study.optimize(objective,n_trials=32)
        return study.best_params if study.best_value>-1e9 else DEFAULT

    def run(self,kind):
        test = next(i for i,r in enumerate(self.rows) if r[0]>=TEST)
        switches = [WARM,100,148,196,test,len(self.rows)]
        trades, configs, stressed = [], [], []
        for start,end in zip(switches,switches[1:]):
            p = DEFAULT if start<100 else self.tune(kind,start)
            configs.append([str(self.rows[start][0]),p])
            for k in range(start,end,24):
                block = self.block(kind,p,k,min(k+24,end))
                trades.extend(block)
                for t in block:
                    stressed.append(self.fill(t['index'],SIDES.index(t['side']),p['end'],
                                              p['risk'],p['trail'],.50))
        return self.report(trades,configs,stressed)

    def report(self,trades,configs,stressed):
        peak = equity = worst = 0
        for t in trades:
            r = self.rows[t['index']]
            b = r[4][t['side']]
            for k in range(15,t['minute']):
                if b[k][4]:
                    sell = max(0,b[k][3]-.25)
                    value = equity+(sell-t['buy'])*r[3]-cost(r[0],t['buy'],sell,r[3])
                    peak = max(peak,value)
                    worst = max(worst,peak-value)
            equity += t['pnl']
            peak = max(peak,equity)
            worst = max(worst,peak-equity)
        return dict(full=stats(trades),
                    test=stats([t for t in trades if t['day']>=str(TEST)]),
                    marked_dd=round(worst,2),stress=stats(stressed),configs=configs,trades=trades)


if __name__=='__main__':
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    days, dates = history()
    days.update(spot(True))
    replay = Replay(load(days,sorted(set(dates+expiries(True)+[date(2026,12,22)]))))
    print('Sessions',len(replay.rows)-WARM,'first ML date',replay.rows[WARM][0])
    if len(replay.rows)!=246+WARM:
        raise ValueError('Unexpected coverage')
    results = {}
    for name in ('baseline','dynamic','breakout','xgb','lgb'):
        if name in ('baseline','dynamic'):
            p = dict(DEFAULT,risk=0 if name=='baseline' else 3)
            ts = replay.block('breakout',p,WARM,len(replay.rows))
            stressed = [replay.fill(t['index'],SIDES.index(t['side']),360,p['risk'],4,.50) for t in ts]
            result = replay.report(ts,[[str(replay.rows[WARM][0]),p]],stressed)
        else:
            result = replay.run(name)
        results[name] = result
        print(name,{k:v for k,v in result.items() if k not in ('trades','configs')},flush=True)
    folder = ROOT/'results'
    folder.mkdir(exist_ok=True)
    (folder/'advanced.json').write_text(json.dumps(results,indent=2))
