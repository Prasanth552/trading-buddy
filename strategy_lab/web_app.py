"""Memory-light end-to-end Strategy Lab web UI."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from strategy_lab.replay import run_backtest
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
</style></head><body><main><h1>Trading Buddy Strategy Lab</h1>
<p>Describe a strategy, review the normalized rules, then confirm and run the historical replay.</p>
<section class="card"><textarea id="text">Take the NIFTY candle from 11:40 to 11:45. If price breaks above the high and later retests it, buy the nearest ATM CE. If it breaks below the low and later retests it, buy the nearest ATM PE. Use the most recent prior low/high as the stop. Reverse immediately after stop-loss. Close at EOD 15:15. No floor. Use 2 lots and maximum 4 trades per day with weekly expiry.</textarea><br>
<label>Start date <input id="start" type="date" value="2026-01-01"></label><label>End date <input id="end" type="date" value="2026-12-18"></label><br>
<button onclick="interpret()">Interpret strategy</button><button id="run" class="secondary" onclick="runBacktest()" disabled>Confirm &amp; run backtest</button></section>
<section class="card"><h2>Interpretation</h2><div id="status">Not run yet.</div><pre id="output"></pre></section>
<section class="card"><h2>Backtest results</h2><div id="results">Interpret and confirm a strategy to run it.</div><pre id="trades"></pre></section>
<script>
let parsed=null;
async function interpret(){const out=document.getElementById('output'),status=document.getElementById('status'),run=document.getElementById('run');status.textContent='Parsing...';run.disabled=true;try{const r=await fetch('/api/interpret',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:document.getElementById('text').value})});parsed=await r.json();status.innerHTML=parsed.ready_for_confirmation?'<b class="ok">Ready for confirmation</b>':'<b class="bad">Clarification required before backtest</b>';run.disabled=!parsed.ready_for_confirmation;out.textContent=JSON.stringify(parsed,null,2)}catch(e){status.innerHTML='<b class="bad">'+e+'</b>'}}
async function runBacktest(){if(!parsed||!parsed.ready_for_confirmation)return;const results=document.getElementById('results'),trades=document.getElementById('trades');results.textContent='Running cached historical replay...';trades.textContent='';try{const r=await fetch('/api/backtest',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:document.getElementById('text').value,start_date:document.getElementById('start').value,end_date:document.getElementById('end').value})});const d=await r.json();if(!r.ok)throw new Error(d.error||'Backtest failed');const s=d.summary;results.innerHTML='<b>'+s.trades+' trades</b> · Net ₹'+s.net_profit+' · WR '+s.win_rate+'% · Max DD ₹'+s.max_drawdown+'<br><small>Skipped days: '+d.skipped_days.length+'</small>';trades.textContent=JSON.stringify(d.trades,null,2)}catch(e){results.innerHTML='<b class="bad">'+e+'</b>'}}
</script></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TradingBuddyStrategyLab/1.1"

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
        if self.path not in ("/api/interpret", "/api/backtest"):
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload: Any = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSON object required.")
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
