# NIFTY Strategy Lab

Standalone historical replay for 19 December 2025 through 18 December 2026.
No order entry, trading database, production settings or services. Requires
Python 3.10+, NumPy and (for downloads only) fyers-apiv3 with expired F&O support.
Set FYERS_CLIENT_ID and FYERS_ACCESS_TOKEN in your shell for missing data.

From the repository root run:

    python3 strategy_lab/market.py
    python3 -m unittest discover -s strategy_lab
    python3 strategy_lab/lab.py

The downloader resumes from the local ignored cache. It uses the nearest
expiry including expiry day, resolving expired contracts from FYERS lists.
The last weekly series was active on the study date. Its verified prefix and
the date boundaries are study-specific. Once that series expires, missing
December 22 contracts use expired history instead. The offline
replay requires no token. Each run regenerates results/trades.json locally.

## Experiment design

Include the full February 1 session. Skip November 8 (no regular opening).
Use spot bars from 09:15 through 09:29 IST. Choose the nearest 50-point strike
at 09:29 close, ties upward. Buy one lot at 09:30 open (75 through the
December 30 2025 expiry, then 65). Hold to the 10:30, 12:30 or 15:15 open.
No intraday stops, averaging, reversals or overlapping positions. Skip flat
signals. CE denotes bullish, PE bearish. Both are purchases.

* Momentum follows the sign of the first 15 minutes. Fade takes the opposite.
* Gap follow uses the session open relative to the prior 15:29 candle close.
  Gap fade takes the opposite. No prior close on the first day.
* Breakout requires a 09:29 close outside the 09:15–09:19 range.
* Trend requires the gap and 15-minute move to agree.
* Ridge uses 60 sessions of warm-up, then standardizes and refits each day
  on all earlier sessions only (penalty 25). Separate CE and PE targets
  are realized rupees after costs. Choose the larger positive prediction or
  skip. Inputs are the gap (zero for missing first observation), 15- and
  5-minute returns, range as a fraction of open, close location, calendar
  days to expiry, and absolute 15-minute return.

Check every entry and exit bar for positive volume. Modeled slippage is
₹0.25 per unit per side, stressed to ₹0.50 with signals fixed. Estimated
fees include ₹20 each way, STT, exchange, SEBI, stamp duty and GST. Assumes
fills at candle opens adjusted for slippage. Quotes, latency and actual broker
bills may differ. P&L is for fixed size with a ₹200,000 premium budget.

Use August 19–October 18 for validation. Pick highest validation net among
variants with at least 10 validation trades. Evaluate October 19–December 18
separately, allowing the predeclared daily model refit. Full-year ranking is
descriptive and includes discovery data. The final months have previously
been explored for other strategies. Seek fresh forward evidence before use.

Net is the sum after costs. WR counts positive net trades. Closed drawdown
uses cumulative net from zero. Marked drawdown includes estimated liquidation
at available minute closes and realized exits, not within-minute extremes.
All times in results are minutes from 09:15. The trade file includes fills
adjusted for slippage and the round-trip fee estimate.

## Advanced walk-forward run

Install strategy_lab/requirements.txt in a dedicated Python environment.
Run market.py and history.py with FYERS installed to populate both caches.
For offline runs use python strategy_lab/advanced.py. On Apple Silicon if
OpenMP is missing, set DYLD_LIBRARY_PATH for that command to the environment's
site-packages/sklearn/.dylibs directory and OMP_NUM_THREADS=1. Output is
results/advanced.json, including parameters by effective date, stress results,
individual fills and exit minutes relative to 09:15.

The 60 preceding complete sessions train the models before Dec 19.
The first 40 evaluation sessions use fixed settings. Optuna then tunes
each of breakout, XGBoost and LightGBM on preceding walk-forward returns
at offsets 40, 88, 136 and on October 19. Each search has 32 seeded trials,
requires 10 trades, and maximizes net less half of closed drawdown.
Parameters are frozen after October 19; models refit every 24 sessions
within each block on expanding prior data, including earlier realized
outcomes. The last two months were previously explored in the original lab.

Two regressors forecast CE and PE after-cost profit, with the better side
required to beat the selected rupee threshold. Added inputs include option
returns and volatility, price efficiency, breakout and regime. Opening
range at least 1.5 times the prior 20-session median means volatile;
otherwise absolute move at least 60% of range means trend, else range.
Search allows skipping one regime or trading all.

Stops use the mean one-minute option true range over the opening 15 minutes.
Initial distance is 2, 3 or 5 times that value. Trail distance is 3, 5 or 8.
Default is 3 and 4. A high tightens the stop from the following minute.
Fills use the lower of a breached stop and the traded bar open, less slippage.
Zero-volume bars cannot trigger stops. These are modeled fills without
tick rounding or order book depth. Stress replays the same signals with
doubled slippage and recalculates stops. No production integration.

## Plain-English Strategy Lab

The lightweight interpreter is the safe entry point for custom strategies:
describe the rules in normal language, inspect the structured interpretation,
and resolve every ambiguity before a replay is allowed. It is separate from
the live dashboard and trading workers.

Run it from the repository root:

    PYTHONPATH=. python3 -m strategy_lab.web_app

Open port 8010. `GET /health` is the service check. The page now provides the
complete local workflow: interpret the text, review the normalized rules,
select a date range, and click **Confirm & run backtest**. `POST /api/interpret`
returns the normalized strategy, ambiguities, warnings, and
`ready_for_confirmation`; `POST /api/backtest` refuses unresolved rules and
returns summary metrics, every fill, and visibly listed skipped days.

The first replay adapter supports NIFTY breakout/retest strategies using the
cached one-minute index and option candles. It never fabricates a missing
contract: a cache miss is reported as a skipped day. This service has no broker
write path, no SQLite access, and no order API.

For the VM, install only this isolated service after pulling the commit:

    sudo cp deploy/strategy-lab.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now strategy-lab.service

Do not include it in the live trading service restart workflow. Check it with
`curl http://127.0.0.1:8010/health` and stop it with
`sudo systemctl disable --now strategy-lab.service` if required.
