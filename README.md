# Crypto AI Agent V5

A read-only crypto market scanner for **WEEX Spot** and **WEEX USDT Futures**. It produces analysis and risk plans; it never submits exchange orders.

## What it does

- Scans the CoinMarketCap top-N universe, with CoinGecko fallback, or a custom symbol list.
- Intersects ranked assets with markets actually listed by WEEX.
- Calculates EMA20/EMA50, RSI, MACD, ATR, rolling VWAP, Bollinger Bands and volume averages.
- Uses configurable EMA/RSI/MACD, volume-breakout, Bollinger/RSI and VWAP strategies.
- Enforces multi-timeframe alignment: **1h is the directional filter, 15m is the primary entry timeframe, 5m entries must agree with both 1h and 15m, and 4h is context only**.
- Creates ATR-based stop/target and position-size estimates using the configured capital and risk percentage.
- Writes timestamped JSON and CSV reports; optional RSS headlines and Telegram alerts are supported.
- Runs on GitHub Actions every 15 minutes on a best-effort basis and includes offline unit tests. GitHub may delay scheduled runs, so this is not a guaranteed real-time alerting service.

## Important limitations

This is decision support, not financial advice or a profit guarantee. Signals can be wrong. Backtest results from a simple indicator strategy would not prove future profitability; this release does not claim a validated portfolio backtest. News headlines are displayed as context and are **not** currently a machine-verified trade veto. WEEX endpoint schemas and symbol filters can change; confirm signals and exchange quantity/tick-size rules manually before any trade. Position sizing is an estimate and does not include fees, funding, slippage, liquidation, or exchange minimums.

## Setup

Python 3.11+ is recommended.

```bash
python -m pip install -r requirements.txt
python main.py
```

Edit `config.json` to choose:
- `universe.mode`: `top_cmc` or `custom`
- `universe.limit`: up to 250 ranked assets (WEEX availability may reduce the final count)
- `universe.symbols`: custom base-asset symbols
- `markets`, `timeframes`, enabled strategies and risk settings

Defaults use 250 USDT capital and 1% risk per trade. These are planning inputs only.

## Optional Telegram alerts

Set repository Actions secrets (or local environment variables):
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

Alerts are sent only for filtered 15m/5m signals. Without both values, Telegram is safely disabled.

## Reports

Reports are written to `reports/`:
- `weex_v5_market_*.json`
- `weex_v5_signals_*.csv`

## Tests

```bash
python -m unittest discover -s tests -v
```

## Safety

No API key or exchange account is required. No order placement, cancellation, leverage adjustment, or portfolio mutation is implemented. The user reviews the report and executes any trade manually.
