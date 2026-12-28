"""Memory-light end-to-end Strategy Lab web UI."""
from __future__ import annotations

import json
import os
import csv
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from strategy_lab.replay import run_backtest
from strategy_lab.script_contract import validate_script
from strategy_lab.spec import parse_strategy

HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trading Buddy Strategy Lab</title>
<style>
body{font-family:system-ui;margin:0;background:#f5f7fb;color:#172033}main{max-width:1100px;margin:24px auto;padding:0 16px}
.card{background:#fff;border:1px solid #e1e6ef;border-radius:14px;padding:20px;margin:14px 0;box-shadow:0 2px 8px #1720330d}
textarea{width:100%;min-height:180px;border:1px solid #cbd5e1;border-radius:10px;padding:12px;font:inherit;box-sizing:border-box}
button{background:#135bec;color:white;border:0;border-radius:9px;padding:11px 18px;font-weight:700;cursor:pointer;margin:10px 8px 0 0}.secondary{background:#334155}button:disabled{opacity:.45;cursor:not-allowed}
input{padding:8px;border:1px solid #cbd5e1;border-radius:8px;margin:8px 12px 0 4px}pre{white-space:pre-wrap;background:#0f172a;color:#dbeafe;padding:14px;border-radius:10px;overflow:auto}.ok{color:#087f5b}.bad{color:#c92a2a}
table{width:100%;border-collapse:collapse;font-size:13px;white-space:nowrap}th,td{border-bottom:1px solid #e2e8f0;padding:8px;text-align:right}th{background:#f1f5f9;position:sticky;top:0;text-align:right}td:first-child,th:first-child,td:nth-child(2),th:nth-child(2){text-align:left}.table-wrap{overflow:auto;max-height:620px}.prompt{min-height:230px;background:#f8fafc}
</style></head><body><main><h1>Trading Buddy Strategy Lab</h1>
<p>Describe a strategy, review the normalized rules, then confirm and run the historical replay.</p>
<section class="card"><textarea id="text">Take the NIFTY candle from 11:40 to 11:45. If price breaks above the high and later retests it, buy the nearest ATM CE. If it breaks below the low and later retests it, buy the nearest ATM PE. Use the most recent prior low/high as the stop. Reverse immediately after stop-loss. Close at EOD 15:15. No floor. Use 2 lots and maximum 4 trades per day with weekly expiry.</textarea><br>
<label>Start date <input id="start" type="date" value="2026-01-01"></label><label>End date <input id="end" type="date" value="2026-12-18"></label><br>
<button onclick="interpret()">Interpret strategy</button><button id="run" class="secondary" onclick="runBacktest()" disabled>Confirm &amp; run backtest</button></section>
<section class="card"><h2>Interpretation</h2><div id="status">Not run yet.</div><pre id="output"></pre></section>
<section class="card"><h2>Backtest results</h2><div id="results">Interpret and confirm a strategy to run it.</div><button id="csv" class="secondary" onclick="downloadCsv()" disabled>Download trades CSV</button><div class="table-wrap"><table><thead><tr><th>Day</th><th>Side</th><th>Strike</th><th>Qty</th><th>Entry time</th><th>Entry</th><th>Exit time</th><th>Exit</th><th>Reason</th><th>Fees</th><th>P&amp;L</th><th>Index SL</th></tr></thead><tbody id="tradeRows"></tbody></table></div></section>
<section class="card"><h2>Optional Python strategy</h2><p>Paste a script generated from the contract prompt below. The lab validates it without executing arbitrary code.</p><textarea id="script" class="prompt" placeholder="def generate_signals(candles, config):\n    return []"></textarea><br><button class="secondary" onclick="validateScript()">Validate Python script</button><pre id="scriptStatus"></pre><h3>Copy-ready generation prompt</h3><textarea class="prompt" readonly>Write a dependency-free Python 3 strategy module for Trading Buddy Strategy Lab. Do not import modules and do not access files, network, broker APIs, databases, subprocesses, environment variables, or the clock. Define exactly: strategy_info() returning a dict with name and description; generate_signals(candles, config) returning a list of dicts. candles is a list of dicts with timestamp, open, high, low, close, volume. config contains the reference candle start/end, EOD time, and risk settings. Each signal dict must contain timestamp, side (CE or PE), reason, entry_level, stop_level, and expiry_rule. Use only deterministic pure calculations from candles and config. Never look ahead: a signal may use only candles at or before its timestamp. Return [] when there is no valid signal. Include clear comments explaining the entry, stop, and exit assumptions.</textarea></section>
<script>
let parsed=null,lastRequest=null;
async function interpret(){const out=document.getElementById('output'),status=document.getElementById('status'),run=document.getElementById('run');status.textContent='Parsing...';run.disabled=true;try{const r=await fetch('/api/interpret',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:document.getElementById('text').value})});parsed=await r.json();status.innerHTML=parsed.ready_for_confirmation?'<b class="ok">Ready for confirmation</b>':'<b class="bad">Clarification required before backtest</b>';run.disabled=!parsed.ready_for_confirmation;out.textContent=JSON.stringify(parsed,null,2)}catch(e){status.innerHTML='<b class="bad">'+e+'</b>'}}
function esc(v){return String(v??'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]))}
function renderTrades(rows){document.getElementById('tradeRows').innerHTML=rows.map(t=>'<tr><td>'+esc(t.day)+'</td><td>'+esc(t.side)+'</td><td>'+esc(t.strike)+'</td><td>'+esc(t.quantity)+'</td><td>'+esc(t.entry_time)+'</td><td>'+esc(t.entry_price)+'</td><td>'+esc(t.exit_time)+'</td><td>'+esc(t.exit_price)+'</td><td>'+esc(t.exit_reason)+'</td><td>'+esc(t.fees)+'</td><td>'+esc(t.pnl)+'</td><td>'+esc(t.index_stop)+'</td></tr>').join('')}
async function runBacktest(){if(!parsed||!parsed.ready_for_confirmation)return;const results=document.getElementById('results');results.textContent='Running cached historical replay...';document.getElementById('tradeRows').innerHTML='';document.getElementById('csv').disabled=true;lastRequest={text:document.getElementById('text').value,start_date:document.getElementById('start').value,end_date:document.getElementById('end').value};try{const r=await fetch('/api/backtest',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(lastRequest)});const d=await r.json();if(!r.ok)throw new Error(d.error||'Backtest failed');const s=d.summary;results.innerHTML='<b>'+s.trades+' trades</b> · Net ₹'+s.net_profit+' · WR '+s.win_rate+'% · Max DD ₹'+s.max_drawdown+'<br><small>Skipped days: '+d.skipped_days.length+'</small>';renderTrades(d.trades);document.getElementById('csv').disabled=!d.trades.length}catch(e){results.innerHTML='<b class="bad">'+e+'</b>'}}
async function downloadCsv(){if(!lastRequest)return;const r=await fetch('/api/backtest.csv',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(lastRequest)});if(!r.ok){alert('CSV export failed');return}const blob=await r.blob(),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='strategy_lab_trades_'+lastRequest.start_date+'_'+lastRequest.end_date+'.csv';a.click();URL.revokeObjectURL(url)}
async function validateScript(){const out=document.getElementById('scriptStatus');out.textContent='Validating...';try{const r=await fetch('/api/script/validate',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({script:document.getElementById('script').value})});const d=await r.json();out.textContent=JSON.stringify(d,null,2)}catch(e){out.textContent='Validation failed: '+e}}
</script></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TradingBuddyStrategyLab/1.1"

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            self._send(200, HTML.encode(), "text/html; charset=utf-8")
        elif self.path == "/health":
            self._send(200, b'{"status":"ok","service":"strategy-lab"}', "application/json")
        else:
            self._send(404, b'{"error":"not found"}', "application/json")

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in ("/api/interpret", "/api/backtest", "/api/backtest.csv", "/api/script/validate"):
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload: Any = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSON object required.")
            if self.path == "/api/script/validate":
                result = validate_script(str(payload.get("script", ""))).to_dict()
                self._send(200, json.dumps(result).encode(), "application/json")
                return
            text = str(payload.get("text", ""))
            if len(text.strip()) < 20:
                raise ValueError("Describe the strategy in more detail.")
            parsed = parse_strategy(text)
            if self.path == "/api/interpret":
                result = parsed.to_dict()
            else:
                if not parsed.ready_for_confirmation:
                    raise ValueError("Resolve all ambiguities before running the backtest.")
                result = run_backtest(parsed.spec, str(payload.get("start_date", "")), str(payload.get("end_date", ""))).to_dict()
                if self.path == "/api/backtest.csv":
                    columns = ["day", "side", "strike", "quantity", "entry_time", "entry_price", "exit_time", "exit_price", "exit_reason", "fees", "pnl", "index_stop"]
                    stream = io.StringIO()
                    writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(result["trades"])
                    filename = "strategy_lab_trades_" + str(payload.get("start_date", "range")) + "_" + str(payload.get("end_date", "range")) + ".csv"
                    self._send(200, stream.getvalue().encode(), "text/csv; charset=utf-8", {"Content-Disposition": "attachment; filename=" + filename})
                    return
            self._send(200, json.dumps(result).encode(), "application/json")
        except (ValueError, json.JSONDecodeError, KeyError, RuntimeError) as exc:
            self._send(422, json.dumps({"error": str(exc), "type": exc.__class__.__name__}).encode(), "application/json")
        except Exception as exc:  # keep the HTTP worker alive on an unexpected data/provider error
            self._send(500, json.dumps({"error": "Backtest failed safely: " + str(exc)[:240], "type": exc.__class__.__name__}).encode(), "application/json")

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def serve(host: str = "0.0.0.0", port: int | None = None) -> None:
    ThreadingHTTPServer((host, port or int(os.environ.get("STRATEGY_LAB_PORT", "8010"))), Handler).serve_forever()


if __name__ == "__main__":
    serve()
