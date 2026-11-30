# Crypto AI Agent V6

A read-only crypto market scanner for **WEEX Spot** and **WEEX USDT Futures**. It generates analysis and risk plans only; it never submits, cancels, or manages exchange orders.

## Strategy and scanning

- Scans the CoinMarketCap top-50 universe, with CoinGecko fallback, then intersects it with symbols actually listed on WEEX. A custom universe is also supported.
- Uses four research profiles: strict, balanced, opportunity, and ADX/ATR regime-aware.
- Multi-timeframe rules: **1h is the directional context, 15m is the primary entry, 5m is a secondary entry only when aligned with both 15m and 1h, and 4h is context-only**.
- Indicators include EMA20/EMA50, RSI, MACD, ATR, ADX, rolling VWAP, Bollinger Bands and volume averages.
- Builds ATR-based stop/target and size estimates using the configured risk budget.
- RSS headlines are timestamped and recent high-impact keyword matches can suppress alerts. This is a heuristic filter, not an economic calendar or a substitute for manual review.
- Signal quality is a confluence grade, **not a win probability**.

## Current default risk settings

- Planning capital: **100 USDT**
- Risk budget: **1% per trade**
- Planning leverage cap: **1x**
- Maximum simulated holding time: **24 hours**
- Daily loss guard: **3% per independent symbol/market simulation** in the per-symbol backtest

These are planning assumptions, not a guarantee of actual fills or losses.

## Telegram

Repository Actions secrets are required:
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

If either secret is missing, Telegram is disabled. Alerts are paper-only while the strategy has not passed profitability validation. Only fresh closed-candle signals are eligible; a short freshness window prevents the same signal from being re-sent on each five-minute scan. No orders are ever placed.

## GitHub Actions

- Scanner workflow: best-effort five-minute schedule.
- Historical backtest: weekly schedule and pull-request validation.
- GitHub scheduled workflows run from the default branch. Because PR #2 is intentionally kept open pending validation, the V6 recurring schedule is **not active on the default branch yet**. PR-triggered checks still run.
- Workflow artifacts contain timestamped JSON and CSV reports.

## Historical backtest

Run manually:

```bash
python backtest.py --days 90 --symbols BTC ETH BNB SOL XRP DOGE ADA LINK AVAX TRX --markets SPOT FUTURES
```

The backtest:
- Uses closed 15m signals aligned with the latest fully closed 1h context.
- Enters at the next 15m open and holds for at most 24 hours.
- Assumes stop-first if stop and target touch in the same candle.
- Includes configurable per-side fees and slippage.
- Includes historical WEEX futures funding at settlement timestamps.
- Reports a chronological 70/30 in-sample/out-of-sample split.

**Important limitation:** per-symbol/per-market aggregates are independent simulations, not a combined account portfolio. Correlated concurrent positions, liquidation/margin rules and mark-to-market portfolio drawdown are not fully modelled. The historical 15m backtest also does not validate the secondary 5m alert path. A positive historical result would not prove future profitability.

The current research results have not demonstrated a stable positive out-of-sample edge. Keep alerts paper-only and do not use them as a basis for live trading.

## Setup and tests

Python 3.11+:

```bash
python -m pip install -r requirements.txt
python main.py
python -m unittest discover -s tests -v
```

No exchange API key is required. The user reviews the reports and, if ever appropriate, executes any trade manually.

## Price-action engine (initial integration)

The scanner now attaches an explainable `price_action` section to each timeframe analysis:

- Closed-candle anatomy: doji, hammer-family candles, shooting-star-family candles, spinning tops, marubozu and bullish/bearish engulfing.
- Confirmed swing highs/lows, basic HH/HL and LH/LL market structure, BOS/CHoCH candidates.
- Candidate support/resistance levels, trendline fits and a third-touch proximity flag.
- Fibonacci retracement levels (38.2%, 50%, 61.8%, 78.6%).
- Heuristic range/spike regime and candidate triangle, channel/flag and head-and-shoulders formations.

These are feature detections, **not yet an autonomous trade strategy**. Pattern names alone do not trigger trades. The initial version intentionally labels formations as candidates and requires later closed-candle confirmation. Order blocks, supply/demand zone validation, harmonic PRZ detection, channel scoring, neckline/breakout validation and price-action-driven backtesting remain subsequent implementation work. The existing indicator/profile signal engine has not yet been replaced; alerts remain paper-only.


## Indicator confirmation suite

The scanner now reports RSI(14), MACD(12,26,9) and histogram, EMA/SMA 20/50/100/200, ATR(14), ADX(14), rolling VWAP(20), relative volume(20), and OBV with its EMA trend. These are contextual confirmations, not independent entry triggers. The candle history default is 260 closed bars so the 200-period averages have sufficient data. The backtest and scanner must be evaluated before any indicator is promoted into the entry rules.


### Indicator-filter out-of-sample sensitivity
The historical backtest now records directional indicator confirmation on each simulated trade and runs a separate out-of-sample sensitivity table at minimum scores of 3/6, 4/6, and 5/6. These are diagnostic variants, not automatically enabled production filters. Compare trade count, net PnL after fees/slippage/funding, profit factor, and expectancy; do not select a threshold from the same holdout and call it validated. A promising threshold must be frozen and tested on a later untouched period and then forward-paper tested.


## Price-action setup engine (research-only)

A separate `price_action_setup` is now attached to each 15m scan result. Its first conservative setup is a closed-candle break, retest and rejection:
- 15m swing-level break, followed by a retest and a directional rejection/engulfing candle.
- 1h market structure must align; an opposing 4h structure can veto the setup.
- If 5m history is available, the final closed 5m candle must confirm the same direction.
- A candidate order-block zone is reported only as context; it is not treated as valid support/resistance by itself.
- Entry, stop and target are reference estimates, not orders or guaranteed fills.

This is an independent research output. It does **not** override existing BUY/SHORT/WAIT signals, is not yet validated by the historical backtester, and must not be used for live trading. The next validation task is to run the exact same setup function through historical replay with realistic costs before considering it as a decision engine.
