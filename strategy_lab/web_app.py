"""Memory-light Strategy Lab web UI.

Run from the repository root::

    PYTHONPATH=. python3 -m strategy_lab.web_app

This service only interprets strategy text. It does not place orders and does
not touch the production trading database. It uses only the standard library
so it can run on the e2-small VM without a web-framework dependency.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from strategy_lab.spec import parse_strategy

HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trading Buddy Strategy Lab</title>
<style>
body{font-family:system-ui;margin:0;background:#f5f7fb;color:#172033}main{max-width:1100px;margin:24px auto;padding:0 16px}
.card{background:#fff;border:1px solid #e1e6ef;border-radius:14px;padding:20px;margin:14px 0;box-shadow:0 2px 8px #1720330d}
textarea{width:100%;min-height:180px;border:1px solid #cbd5e1;border-radius:10px;padding:12px;font:inherit;box-sizing:border-box}
button{background:#135bec;color:white;border:0;border-radius:9px;padding:11px 18px;font-weight:700;cursor:pointer;margin-top:10px}
pre{white-space:pre-wrap;background:#0f172a;color:#dbeafe;padding:14px;border-radius:10px;overflow:auto}.ok{color:#087f5b}.bad{color:#c92a2a}
</style></head><body><main><h1>Trading Buddy Strategy Lab</h1>
<p>Describe a strategy in plain English. The lab converts it into explicit rules and highlights anything ambiguous before a backtest.</p>
<section class="card"><textarea id="text" placeholder="Describe the strategy...">Take the NIFTY candle from 11:40 to 11:45. If price breaks above the high and later retests it, buy the nearest ATM CE. If it breaks below the low and retests it, buy the nearest ATM PE. Use the most recent prior low/high as the stop. Reverse immediately after stop-loss. Close at EOD 15:15. No floor. Use 2 lots and maximum 4 trades per day with weekly expiry.</textarea><br><button onclick="interpret()">Interpret strategy</button></section>
<section class="card"><h2>Interpretation</h2><div id="status">Not run yet.</div><pre id="output"></pre></section>
<script>async function interpret(){const out=document.getElementById('output'),status=document.getElementById('status');status.textContent='Parsing...';try{const r=await fetch('/api/interpret',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:document.getElementById('text').value})});const d=await r.json();status.innerHTML=d.ready_for_confirmation?'<b class="ok">Ready for user confirmation</b>':'<b class="bad">Clarification required before backtest</b>';out.textContent=JSON.stringify(d,null,2)}catch(e){status.innerHTML='<b class="bad">'+e+'</b>'}}</script></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TradingBuddyStrategyLab/1.0"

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
        if self.path != "/api/interpret":
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload: Any = json.loads(self.rfile.read(length))
            text = str(payload.get("text", "")) if isinstance(payload, dict) else ""
            if len(text.strip()) < 20:
                raise ValueError("Describe the strategy in more detail.")
            result = parse_strategy(text).to_dict()
            self._send(200, json.dumps(result).encode(), "application/json")
        except (ValueError, json.JSONDecodeError) as exc:
            self._send(400, json.dumps({"error": str(exc)}).encode(), "application/json")

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def serve(host: str = "0.0.0.0", port: int | None = None) -> None:
    if port is None:
        port = int(os.environ.get("STRATEGY_LAB_PORT", "8010"))
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    serve()
