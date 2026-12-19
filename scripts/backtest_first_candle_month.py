#!/usr/bin/env python3
"""NIFTY first-candle breakout/retest replay with persistent candle cache.

The first run needs a FYERS token.  Subsequent strategy iterations reuse
``data/backtest_cache/fyers`` and do not contact FYERS.
"""
import argparse, calendar, hashlib, json, os, requests
from fyers_apiv3 import fyersModel
from datetime import date, timedelta
from zoneinfo import ZoneInfo

IST=ZoneInfo('Asia/Kolkata'); BASE='https://api-t1.fyers.in/data/history'
CACHE=os.environ.get('FYERS_BACKTEST_CACHE', 'data/backtest_cache/fyers')
CID=os.environ.get('FYERS_CLIENT_ID'); TOK=os.environ.get('FYERS_ACCESS_TOKEN')
HEAD={'Authorization':f'{CID}:{TOK}'} if CID and TOK else {}
FYERS=fyersModel.FyersModel(client_id=CID, token=TOK, is_async=False, log_path='') if HEAD else None
CONTRACTS={}

def expired_option_symbol(day, strike, side):
    """Resolve the exact expired symbol; never guess weekly/monthly names."""
    key=(day.isoformat(), strike, side)
    if key in CONTRACTS: return CONTRACTS[key]
    ex=FYERS.expiry_dates({'symbol':'NSE:NIFTY50-INDEX','date_format':1,
                           'range_from':str(day),'range_to':str(day)})
    dates=ex.get('data',{}).get('expiry_dates',{}).get('options',[])
    dates=[x for x in dates if x >= str(day)]
    if not dates: return None
    contracts=FYERS.history_underlying_symbols({'symbol':'NSE:NIFTY50-INDEX','expiry_date':dates[0]})
    options=contracts.get('data',{}).get('contracts',{}).get('options',[])
    needle=f'{int(strike)}{side}'
    found=next((x for x in options if x.endswith(needle)), None)
    CONTRACTS[key]=found
    return found

def fetch_option(symbol, day):
    if not symbol: return []
    key=hashlib.sha256(symbol.encode()).hexdigest()[:16]
    path=os.path.join(CACHE, f'{day}_{key}.json')
    if os.path.exists(path): return json.loads(open(path).read())
    d=FYERS.fno_historical_data({'symbol':symbol,'resolution':'1','date_format':1,
        'range_from':str(day),'range_to':str(day)})
    candles=d.get('candles',[])
    os.makedirs(CACHE,exist_ok=True)
    with open(path,'w') as f: json.dump(candles,f)
    return candles

def fetch(symbol, day):
    os.makedirs(CACHE, exist_ok=True)
    key=hashlib.sha256(symbol.encode()).hexdigest()[:16]
    path=os.path.join(CACHE, f'{day}_{key}.json')
    if os.path.exists(path):
        return json.loads(open(path).read())
    if not HEAD:
        raise SystemExit(f'Missing FYERS token; cannot fetch {symbol} on {day}. Run fyers_exchange_code.py once.')
    p={'symbol':symbol,'resolution':'1','date_format':'1','range_from':str(day),'range_to':str(day)}
    response=requests.get(BASE,params=p,headers=HEAD,timeout=30)
    if response.status_code >= 400:
        # Expired/weekly option symbols may not exist in the vendor history.
        # Cache the miss so repeated strategy runs do not keep requesting it.
        with open(path,'w') as f: json.dump([],f)
        return []
    candles=response.json().get('candles',[])
    with open(path,'w') as f: json.dump(candles,f)
    return candles

def month_symbol(day, strike, side):
    return f'NSE:NIFTY{str(day.year)[2:]}{calendar.month_abbr[day.month].upper()}{strike}{side}'

parser=argparse.ArgumentParser()
parser.add_argument('--from', dest='start', default='2026-11-01')
parser.add_argument('--to', dest='end', default='2026-11-20')
args=parser.parse_args(); start=date.fromisoformat(args.start); end=date.fromisoformat(args.end); results=[]
d=start
while d<=end:
    if d.weekday()<5:
        idx=fetch('NSE:NIFTY50-INDEX',d)
        idx=[x for x in idx if 9*60+15 <= ((__import__('datetime').datetime.fromtimestamp(x[0],IST).hour*60)+__import__('datetime').datetime.fromtimestamp(x[0],IST).minute) <= 15*60+29]
        if idx:
            idx.sort(); first=idx[0]; hi,lo=first[2],first[3]; side=None; entry=None; entry_i=None; broke=False
            for i,c in enumerate(idx[1:],1):
                if not broke and c[2]>hi: broke=True
                if not broke and c[3]<lo: broke='PE'
                if broke is True and c[3] <= hi:
                    side='CE'; entry=c; entry_i=i; break
                if broke=='PE' and c[2] >= lo:
                    side='PE'; entry=c; entry_i=i; break
            if side and entry:
                spot=entry[4]; strike=round(spot/50)*50; sym=expired_option_symbol(d,strike,side); opt=fetch_option(sym,d)
                if opt and len(opt)>entry_i:
                    # align by minute timestamp, not array index
                    om={x[0]:x for x in opt}; oc=om.get(entry[0])
                    if oc:
                        ep=oc[4]; exitp=ep; reason='EOD'
                        reversed_done=False
                        for c in idx[entry_i+1:]:
                            if side=='CE' and c[4] < lo:
                                reason='SL'; oc2=om.get(c[0]); exitp=oc2[4] if oc2 else exitp
                                rev='PE'; rsym=expired_option_symbol(d,strike,rev); ropt=fetch_option(rsym,d); rm={x[0]:x for x in ropt}; re=rm.get(c[0]);
                                if re:
                                    rp=re[4]; rr='EOD'
                                    for rc in idx[idx.index(c)+1:]:
                                        if rc[4]>hi: rr='SL'; r2=rm.get(rc[0]); rp=r2[4] if r2 else rp; break
                                        r2=rm.get(rc[0]);
                                        if r2: rp=r2[4]
                                    results.append((d,rev,strike,re[4],rp,round((rp-re[4])*65,2),rr))
                                break
                            if side=='PE' and c[4] > hi:
                                reason='SL'; oc2=om.get(c[0]); exitp=oc2[4] if oc2 else exitp
                                rev='CE'; rsym=expired_option_symbol(d,strike,rev); ropt=fetch_option(rsym,d); rm={x[0]:x for x in ropt}; re=rm.get(c[0]);
                                if re:
                                    rp=re[4]; rr='EOD'
                                    for rc in idx[idx.index(c)+1:]:
                                        if rc[4]<lo: rr='SL'; r2=rm.get(rc[0]); rp=r2[4] if r2 else rp; break
                                        r2=rm.get(rc[0]);
                                        if r2: rp=r2[4]
                                    results.append((d,rev,strike,re[4],rp,round((rp-re[4])*65,2),rr))
                                break
                            oc2=om.get(c[0]);
                            if oc2: exitp=oc2[4]
                        pnl=round((exitp-ep)*65,2)
                        results.append((d,side,strike,ep,exitp,pnl,reason))
    d+=timedelta(days=1)
print('date,side,strike,entry,exit,pnl,reason')
for r in results: print(*r,sep=',')
print('SUMMARY trades=',len(results),'wins=',sum(r[5]>0 for r in results),'net=',round(sum(r[5] for r in results),2))
