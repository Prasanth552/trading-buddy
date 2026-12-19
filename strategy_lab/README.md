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
