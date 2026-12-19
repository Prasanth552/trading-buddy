#!/usr/bin/env python3
"""One-month NIFTY first-candle breakout/retest CE/PE paper replay."""
import os, requests, calendar
from datetime import date, timedelta
from zoneinfo import ZoneInfo

IST=ZoneInfo('Asia/Kolkata'); BASE='https://api-t1.fyers.in/data/history'
CID=os.environ['FYERS_CLIENT_ID']; TOK=os.environ['FYERS_ACCESS_TOKEN']
HEAD={'Authorization':f'{CID}:{TOK}'}

def fetch(symbol, day):
    p={'symbol':symbol,'resolution':'1','date_format':'1','range_from':str(day),'range_to':str(day)}
    d=requests.get(BASE,params=p,headers=HEAD,timeout=30).json()
    return d.get('candles',[])

def month_symbol(day, strike, side):
    return f'NSE:NIFTY{str(day.year)[2:]}{calendar.month_abbr[day.month].upper()}{strike}{side}'

start=date(2026,11,19); end=date(2026,12,18); results=[]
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
                spot=entry[4]; strike=round(spot/50)*50; sym=month_symbol(d,strike,side); opt=fetch(sym,d)
                if opt and len(opt)>entry_i:
                    # align by minute timestamp, not array index
                    om={x[0]:x for x in opt}; oc=om.get(entry[0])
                    if oc:
                        ep=oc[4]; exitp=ep; reason='EOD'
                        for c in idx[entry_i+1:]:
                            if side=='CE' and c[4] < lo: reason='SL'; oc2=om.get(c[0]); exitp=oc2[4] if oc2 else exitp; break
                            if side=='PE' and c[4] > hi: reason='SL'; oc2=om.get(c[0]); exitp=oc2[4] if oc2 else exitp; break
                            oc2=om.get(c[0]);
                            if oc2: exitp=oc2[4]
                        pnl=round((exitp-ep)*65,2)
                        results.append((d,side,strike,ep,exitp,pnl,reason))
    d+=timedelta(days=1)
print('date,side,strike,entry,exit,pnl,reason')
for r in results: print(*r,sep=',')
print('SUMMARY trades=',len(results),'wins=',sum(r[5]>0 for r in results),'net=',round(sum(r[5] for r in results),2))
