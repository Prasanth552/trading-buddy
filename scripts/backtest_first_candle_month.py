#!/usr/bin/env python3
"""NIFTY first-candle breakout/retest backtest in index points."""
import argparse, hashlib, json, os, requests
from datetime import date, timedelta, datetime
from zoneinfo import ZoneInfo
from src.notify.nifty_rules import signal

IST=ZoneInfo('Asia/Kolkata'); BASE='https://api-t1.fyers.in/data/history'
CACHE=os.environ.get('FYERS_BACKTEST_CACHE','data/backtest_cache/fyers')
CID,TOK=os.environ.get('FYERS_CLIENT_ID'),os.environ.get('FYERS_ACCESS_TOKEN')
HEAD={'Authorization':f'{CID}:{TOK}'} if CID and TOK else {}; QTY=65

def fetch(symbol, day):
    os.makedirs(CACHE,exist_ok=True); key=hashlib.sha256(symbol.encode()).hexdigest()[:16]
    path=os.path.join(CACHE,f'{day}_{key}.json')
    if os.path.exists(path): return json.load(open(path))
    if not HEAD: raise SystemExit('Missing FYERS token; run fyers_exchange_code.py once.')
    p={'symbol':symbol,'resolution':'1','date_format':'1','range_from':str(day),'range_to':str(day)}
    r=requests.get(BASE,params=p,headers=HEAD,timeout=30); r.raise_for_status()
    candles=r.json().get('candles',[]); json.dump(candles,open(path,'w')); return candles

def session(c):
    t=datetime.fromtimestamp(c[0],IST); return 9*60+15<=t.hour*60+t.minute<=15*60+29

def replay(day, raw):
    candles=sorted(c for c in raw if session(c))
    if not candles: return []
    first=candles[0]; hi,lo=first[2],first[3]
    if (hi-lo)/hi*100>=0.35: return []
    side=entry=required=None; results=[]
    for c in candles[1:]:
        if entry is None:
            side,entry=signal(hi,lo,side,c[2:5],required)
            if entry is not None:
                # A gap through the boundary cannot fill at the skipped index price.
                entry=min(entry,c[1]) if side=="CE" else max(entry,c[1])
            continue
        sl=(side=='CE' and c[4]<lo) or (side=='PE' and c[4]>hi)
        if sl:
            exitp=c[4]; points=round(exitp-entry,2); sign=1 if side=='CE' else -1
            results.append((day,side,entry,exitp,points,round(points*QTY*sign,2),'SL'))
            required=side='PE' if side=='CE' else 'CE'; entry=None
    if entry is not None:
        exitp=candles[-1][4]; points=round(exitp-entry,2); sign=1 if side=='CE' else -1
        results.append((day,side,entry,exitp,points,round(points*QTY*sign,2),'EOD'))
    return results

ap=argparse.ArgumentParser(); ap.add_argument('--from',dest='start',default='2026-11-01'); ap.add_argument('--to',dest='end',default='2026-11-20'); a=ap.parse_args()
results=[]; d=date.fromisoformat(a.start); end=date.fromisoformat(a.end)
while d<=end:
    if d.weekday()<5: results.extend(replay(d,fetch('NSE:NIFTY50-INDEX',d)))
    d+=timedelta(days=1)
print('date,side,entry,exit,points,profit,reason')
for r in results: print(*r,sep=',')
print('SUMMARY trades=',len(results),'wins=',sum(r[5]>0 for r in results),'net=',round(sum(r[5] for r in results),2))
