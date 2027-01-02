"""Memory-light end-to-end Strategy Lab web UI."""
from __future__ import annotations

import csv
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from strategy_lab.replay import run_backtest
from strategy_lab.script_contract import validate_script
from strategy_lab.spec import parse_strategy

PROMPT = """Convert the user's strategy idea into ONE copy-ready Trading Buddy Strategy Lab description. Do not write Python. Do not invent missing rules; ask a clarification question instead. Use only one supported underlying: NIFTY, BANKNIFTY, or SENSEX. The final description must use this exact labelled format and wording:

Underlying: <NIFTY|BANKNIFTY|SENSEX>
Reference: <one|five|...>-minute candle from HH:MM to HH:MM IST
Entry confirmation: <state whether a breakout needs a candle close and a later retest; describe both CE and PE directions>
CE contract: nearest ATM CE (or an explicitly chosen strike rule)
PE contract: nearest ATM PE (or an explicitly chosen strike rule)
CE stop: <reference candle low OR most recent prior low below the reference low OR another explicit rule>
PE stop: <reference candle high OR most recent prior high above the reference high OR another explicit rule>
After stop-loss: <immediate opposite entry OR stop for the day OR wait for a new signal>
Exit: close everything at EOD HH:MM IST (or state the exact non-EOD exit rule)
Floor: <disabled OR enabled with a rupee step, for example ₹1000 per step>
Lots: <positive integer>
Maximum trades per day: <positive integer>
Expiry: <nearest weekly expiry OR nearest monthly expiry OR nearest expiry>

Keep the times in 24-hour HH:MM form. Include the words “candle from” before the reference times. Return only the final labelled description after all required details are known."""

HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Trading Buddy Strategy Lab</title>
<style>
body{font-family:system-ui;margin:0;background:#f5f7fb;color:#172033}main{max-width:1180px;margin:24px auto;padding:0 16px}.card{background:#fff;border:1px solid #e1e6ef;border-radius:14px;padding:20px;margin:14px 0;box-shadow:0 2px 8px #1720330d}.tabs{display:flex;gap:8px;margin:18px 0}.tab{background:#e2e8f0;color:#172033;margin:0}.tab.active{background:#135bec;color:#fff}.panel{display:none}.panel.active{display:block}textarea{width:100%;min-height:180px;border:1px solid #cbd5e1;border-radius:10px;padding:12px;font:inherit;box-sizing:border-box}textarea.prompt{min-height:230px;background:#f8fafc}button{background:#135bec;color:#fff;border:0;border-radius:9px;padding:11px 18px;font-weight:700;cursor:pointer;margin:10px 8px 0 0}.secondary{background:#334155}button:disabled{opacity:.45;cursor:not-allowed}input{padding:8px;border:1px solid #cbd5e1;border-radius:8px;margin:8px 12px 0 4px}pre{white-space:pre-wrap;background:#0f172a;color:#dbeafe;padding:14px;border-radius:10px;overflow:auto}.ok{color:#087f5b}.bad{color:#c92a2a}.metric-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}.metric{background:#f1f5f9;padding:12px;border-radius:10px}.metric b{display:block;font-size:20px}.table-wrap{overflow:auto;max-height:620px}table{width:100%;border-collapse:collapse;font-size:13px;white-space:nowrap}th,td{border-bottom:1px solid #e2e8f0;padding:8px;text-align:right}th{background:#f1f5f9;position:sticky;top:0}td:first-child,th:first-child,td:nth-child(2),th:nth-child(2){text-align:left}@media(max-width:700px){.metric-grid{grid-template-columns:repeat(2,1fr)}}
</style><style>
:root{--ink:#172033;--muted:#64748b;--line:#e4eaf2;--blue:#2563eb;--blue-dark:#1d4ed8;--soft:#f7f9fc;--green:#0f9f74}
body{background:radial-gradient(circle at 8% -10%,#eaf2ff 0,#f7f9fc 38%,#f4f7fb 100%);color:var(--ink)}
main{max-width:1160px;margin:0 auto;padding:28px 20px 56px}
.hero{position:relative;overflow:hidden;padding:30px 32px;margin:0 0 20px;border-radius:22px;background:linear-gradient(135deg,#14264b 0%,#1d4ed8 68%,#4f8cff 100%);color:#fff;box-shadow:0 18px 45px #1d4ed82b}
.hero:after{content:"";position:absolute;width:280px;height:280px;right:-80px;top:-100px;border-radius:50%;background:#ffffff1c}
.eyebrow{font-size:11px;letter-spacing:.14em;text-transform:uppercase;font-weight:800;color:#c9dcff;margin-bottom:12px}.hero h1{margin:0;font-size:clamp(28px,4vw,42px);letter-spacing:-.04em}.hero p{max-width:650px;margin:10px 0 18px;color:#e6efff;font-size:15px;line-height:1.55}.hero-badge{display:inline-flex;align-items:center;gap:7px;padding:8px 12px;border-radius:999px;background:#ffffff1c;color:#f8fbff;font-size:12px;font-weight:700}.hero-badge:first-letter{color:#69e6b5}
.card{border:1px solid var(--line);border-radius:18px;padding:24px;margin:16px 0;box-shadow:0 8px 25px #1720330a}.strategy-card{padding:26px}.card h2{margin:0 0 6px;font-size:20px;letter-spacing:-.02em}.section-title{display:flex;justify-content:space-between;gap:16px;align-items:flex-start}.section-title p,.hint{color:var(--muted);font-size:13px;line-height:1.5;margin:4px 0 0}.mode{padding:7px 10px;border-radius:999px;background:#ecfdf5;color:#087f5b;font-size:11px;font-weight:800;white-space:nowrap}.date-row{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:18px 0 4px}.date-field{display:flex;flex-direction:column;gap:7px;color:#475569;font-size:12px;font-weight:700}.date-field input{margin:0;width:100%;box-sizing:border-box}.action-row{display:flex;flex-wrap:wrap;gap:10px;margin-top:16px}.action-row button{margin:0}.results-card{min-height:220px}.result-head{display:flex;align-items:center;justify-content:space-between;gap:12px}.result-label{font-size:11px;color:var(--muted);font-weight:800;letter-spacing:.1em}.result-head button{margin:0}.metric-grid{gap:12px}.metric{border:1px solid var(--line);background:linear-gradient(180deg,#fff,#f8fafc);padding:15px;border-radius:13px}.metric small{color:var(--muted);font-weight:700}.metric b{margin-top:5px;font-size:23px;letter-spacing:-.03em}.table-wrap{border:1px solid var(--line);border-radius:12px;margin-top:16px}.table-wrap table{margin:0}.table-wrap th{background:#f8fafc;color:#475569;font-size:11px;text-transform:uppercase;letter-spacing:.04em}.table-wrap td{padding:10px 9px}.secondary{background:#475569}button{background:var(--blue);box-shadow:0 4px 10px #2563eb26}button:hover{background:var(--blue-dark);transform:translateY(-1px)}button{transition:transform .15s,background .15s}input,textarea{background:#fff;transition:border .15s,box-shadow .15s}input:focus,textarea:focus{outline:0;border-color:#7ba6ff;box-shadow:0 0 0 4px #2563eb14}@media(max-width:700px){main{padding:16px 12px 40px}.hero{padding:24px 20px;border-radius:18px}.strategy-card{padding:20px}.section-title{display:block}.mode{display:inline-block;margin-top:12px}.date-row{grid-template-columns:1fr}.metric-grid{grid-template-columns:repeat(2,1fr)}.result-head{align-items:flex-start;flex-direction:column}.result-head button{width:100%}}
.interpretation-card{display:none}#tabScript,#script{display:none!important}
</style></head><body><main><header class="hero"><div class="eyebrow">Trading Buddy · Research workspace</div><h1>Strategy Lab</h1><p>Turn your trading idea into a reproducible paper-trading backtest with transparent entries, exits, and costs.</p><span class="hero-badge">● Historical replay · No live orders</span></header>
<nav class="tabs"><button id="tabContent" class="tab active" onclick="showTab('content')">Strategy content</button><button id="tabScript" class="tab" onclick="showTab('script')">Python script</button></nav>
<section id="content" class="panel active">
<section class="card strategy-card"><div class="section-title"><div><h2>Describe your strategy</h2><p>Use plain English. The lab converts it into explicit rules before replaying historical data.</p></div><span class="mode">PAPER MODE</span></div><textarea id="text">Take the NIFTY candle from 11:40 to 11:45. If price breaks above the high and later retests it, buy the nearest ATM CE. If it breaks below the low and later retests it, buy the nearest ATM PE. Use the most recent prior low/high as the stop. Reverse immediately after stop-loss. Close at EOD 15:15. No floor. Use 2 lots and maximum 4 trades per day with weekly expiry.</textarea><p class="hint">Tip: include the reference candle, entry confirmation, stop, exit, lot size, and trade limit.</p><div class="date-row"><label class="date-field">Start date<input id="start" type="date" value="2026-01-01"></label><label class="date-field">End date<input id="end" type="date" value="2026-12-18"></label></div><div class="action-row"><button onclick="interpret()">Check strategy</button><button id="run" class="secondary" onclick="runBacktest()" disabled>Run backtest</button></div></section>
<section class="card interpretation-card"><h2>Interpretation</h2><div id="status">Not run yet.</div><pre id="output"></pre></section>
<section class="card results-card"><div class="result-head"><div><h2>Backtest results</h2><div class="result-label">READY WHEN YOU ARE</div></div><button id="csv" class="secondary" onclick="downloadCsv()" disabled>Download CSV</button></div><div id="results">Check the strategy above to unlock a historical replay.</div><div id="metrics" class="metric-grid"></div><div class="table-wrap"><table><thead><tr><th>Day</th><th>Side</th><th>Strike</th><th>Qty</th><th>Entry time</th><th>Entry</th><th>Exit time</th><th>Exit</th><th>Reason</th><th>Fees</th><th>P&amp;L</th><th>Index SL</th></tr></thead><tbody id="tradeRows"></tbody></table></div></section>
</section>
<section id="script" class="panel"><section class="card"><h2>Python strategy input</h2><p>Paste a script generated from the contract prompt. The lab validates it without executing arbitrary code.</p><textarea id="scriptText" class="prompt" placeholder="def generate_signals(candles, config):\n    return []"></textarea><br><button class="secondary" onclick="validateScript()">Validate Python script</button><pre id="scriptStatus"></pre></section><section class="card"><h2>Copy-ready AI prompt</h2><p>Copy this prompt into any AI model to generate a compatible strategy script.</p><textarea class="prompt" readonly>""" + PROMPT + """</textarea><button class="secondary" onclick="copyPrompt()">Copy prompt</button></section><section class="card"><h2>Required contract</h2><p>Your script must define <code>generate_signals(candles, config)</code>. Validation rejects imports and broker, OS, database, network, and subprocess access.</p></section></section>
<script>
let parsed=null,lastRequest=null;
function showTab(name){document.querySelectorAll('.panel').forEach(x=>x.classList.remove('active'));document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));document.getElementById(name).classList.add('active');document.getElementById(name==='content'?'tabContent':'tabScript').classList.add('active')}
function esc(v){return String(v??'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]))}
async function interpret(){const out=document.getElementById('output'),status=document.getElementById('status'),run=document.getElementById('run');status.textContent='Parsing...';run.disabled=true;try{const r=await fetch('/api/interpret',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:document.getElementById('text').value})});parsed=await r.json();status.innerHTML=parsed.ready_for_confirmation?'<b class="ok">Ready for confirmation</b>':'<b class="bad">Clarification required before backtest</b>';run.disabled=!parsed.ready_for_confirmation;out.textContent=JSON.stringify(parsed,null,2)}catch(e){status.innerHTML='<b class="bad">'+e+'</b>'}}
function renderTrades(rows){document.getElementById('tradeRows').innerHTML=rows.map(t=>'<tr><td>'+esc(t.day)+'</td><td>'+esc(t.side)+'</td><td>'+esc(t.strike)+'</td><td>'+esc(t.quantity)+'</td><td>'+esc(t.entry_time)+'</td><td>'+esc(t.entry_price)+'</td><td>'+esc(t.exit_time)+'</td><td>'+esc(t.exit_price)+'</td><td>'+esc(t.exit_reason)+'</td><td>'+esc(t.fees)+'</td><td>'+esc(t.pnl)+'</td><td>'+esc(t.index_stop)+'</td></tr>').join('')}
function renderMetrics(s,skipped){document.getElementById('metrics').innerHTML='<div class="metric"><small>Trades</small><b>'+s.trades+'</b></div><div class="metric"><small>Net profit</small><b>₹'+s.net_profit+'</b></div><div class="metric"><small>Win rate</small><b>'+s.win_rate+'%</b></div><div class="metric"><small>Max drawdown</small><b>₹'+s.max_drawdown+'</b></div>';document.getElementById('results').innerHTML='<small>Skipped days: '+skipped+'</small>'}
async function runBacktest(){if(!parsed||!parsed.ready_for_confirmation)return;document.getElementById('results').textContent='Running historical replay; missing candles will be downloaded when credentials are available...';document.getElementById('tradeRows').innerHTML='';document.getElementById('metrics').innerHTML='';document.getElementById('csv').disabled=true;lastRequest={text:document.getElementById('text').value,start_date:document.getElementById('start').value,end_date:document.getElementById('end').value};try{const r=await fetch('/api/backtest',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(lastRequest)});const d=await r.json();if(!r.ok)throw new Error(d.error||'Backtest failed');renderMetrics(d.summary,d.skipped_days.length);renderTrades(d.trades);document.getElementById('csv').disabled=!d.trades.length}catch(e){document.getElementById('results').innerHTML='<b class="bad">'+e+'</b>'}}
async function downloadCsv(){if(!lastRequest)return;const r=await fetch('/api/backtest.csv',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(lastRequest)});if(!r.ok){alert('CSV export failed');return}const blob=await r.blob(),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='strategy_lab_trades_'+lastRequest.start_date+'_'+lastRequest.end_date+'.csv';a.click();URL.revokeObjectURL(url)}
async function validateScript(){const out=document.getElementById('scriptStatus');out.textContent='Validating...';try{const r=await fetch('/api/script/validate',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({script:document.getElementById('scriptText').value})});out.textContent=JSON.stringify(await r.json(),null,2)}catch(e){out.textContent='Validation failed: '+e}}
function copyPrompt(){navigator.clipboard.writeText(document.querySelector('#script textarea[readonly]').value).then(()=>alert('Prompt copied'))}
</script></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TradingBuddyStrategyLab/1.2"
    def _send(self,status:int,body:bytes,content_type:str,extra:dict[str,str]|None=None)->None:
        self.send_response(status);self.send_header("Content-Type",content_type);self.send_header("Content-Length",str(len(body)));self.send_header("Cache-Control","no-store")
        for key,value in (extra or {}).items(): self.send_header(key,value)
        self.end_headers();self.wfile.write(body)
    def do_GET(self)->None:
        if self.path in ("/","/index.html"): self._send(200,HTML.encode(),"text/html; charset=utf-8")
        elif self.path=="/health": self._send(200,b'{"status":"ok","service":"strategy-lab"}',"application/json")
        else: self._send(404,b'{"error":"not found"}',"application/json")
    def do_POST(self)->None:
        if self.path not in ("/api/interpret","/api/backtest","/api/backtest.csv","/api/script/validate"):
            self._send(404,b'{"error":"not found"}',"application/json");return
        try:
            payload=json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))))
            if not isinstance(payload,dict): raise ValueError("JSON object required.")
            if self.path=="/api/script/validate":
                self._send(200,json.dumps(validate_script(str(payload.get("script",""))).to_dict()).encode(),"application/json");return
            text=str(payload.get("text",""))
            if len(text.strip())<20: raise ValueError("Describe the strategy in more detail.")
            parsed=parse_strategy(text)
            if self.path=="/api/interpret": result=parsed.to_dict()
            else:
                if not parsed.ready_for_confirmation: raise ValueError("Resolve all ambiguities before running the backtest.")
                result=run_backtest(parsed.spec,str(payload.get("start_date","")),str(payload.get("end_date",""))).to_dict()
                if self.path=="/api/backtest.csv":
                    columns=["day","side","strike","quantity","entry_time","entry_price","exit_time","exit_price","exit_reason","fees","pnl","index_stop"];stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=columns,extrasaction="ignore");writer.writeheader();writer.writerows(result["trades"])
                    filename="strategy_lab_trades_"+str(payload.get("start_date","range"))+"_"+str(payload.get("end_date","range"))+".csv";self._send(200,stream.getvalue().encode(),"text/csv; charset=utf-8",{"Content-Disposition":"attachment; filename="+filename});return
            self._send(200,json.dumps(result).encode(),"application/json")
        except (ValueError,json.JSONDecodeError,KeyError,RuntimeError) as exc: self._send(422,json.dumps({"error":str(exc),"type":exc.__class__.__name__}).encode(),"application/json")
        except Exception as exc: self._send(500,json.dumps({"error":"Backtest failed safely: "+str(exc)[:240],"type":exc.__class__.__name__}).encode(),"application/json")
    def log_message(self,_format:str,*_args:Any)->None:return

def serve(host:str="0.0.0.0",port:int|None=None)->None: ThreadingHTTPServer((host,port or int(os.environ.get("STRATEGY_LAB_PORT","8010"))),Handler).serve_forever()
if __name__=="__main__": serve()
