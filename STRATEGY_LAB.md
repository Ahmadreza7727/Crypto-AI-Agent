# Strategy Lab — clean-room research track

## Decision

The existing V6 signal stack is frozen as a **baseline only**. It is not the production decision engine and it must not be used to justify live trades.

Do not delete historical code or reports yet: keep them for reproducibility and comparison. Remove them from the active alert path only after the new lab runner is wired and its tests pass. Telegram remains paper-only.

## Why the redesign is necessary

The current research evidence is negative:
- Indicator-profile OOS tests were materially loss-making in prior reports.
- The initial price-action break/retest replay also showed negative OOS expectancy and a losing shared-capital portfolio.
- The scanner currently emits legacy profile signals and a separate price-action setup in parallel. They are not one coherent, validated decision engine.
- Spot and futures versions of the same underlying can duplicate a setup and inflate apparent sample size.

The latest structural-stop / breakout-quality patch is retained as a diagnostic experiment, not presumed to be a fix. Its new workflow result must be recorded before judging it.

## Candidate strategies to test independently

Each strategy gets its own entry function, stop/target logic, trade ledger, OOS metrics and portfolio simulation. Never combine signals until each candidate has been measured independently.

1. **Liquidity sweep and reclaim**
   - Detect a sweep of a confirmed prior swing high/low.
   - Require a close back inside the level and a rejection/engulfing close.
   - Record sweep depth, wick/body ratio, relative volume and higher-timeframe context.
   - Stop beyond the sweep extreme; target the next opposing liquidity/structure level.
   - Long and short results reported separately.

2. **Trend pullback continuation**
   - Determine 1h directional structure from confirmed HH/HL or LH/LL swings.
   - Wait for a 15m retracement into a prior broken structure level / Fibonacci confluence zone.
   - Require a closed-candle rejection and a 5m trigger only as optional timing confirmation.
   - Stop beyond the pullback swing; target next structure/liquidity, with a minimum net reward/risk constraint.

3. **Range-boundary mean reversion**
   - Only operate when a rolling range is objectively classified as ranging (no directional 1h structure, bounded ATR/ADX regime).
   - Enter at the outer range boundary after a failed break/reclaim, not in the middle.
   - Target range midpoint first and opposite boundary only when conditions permit.
   - Disable during volatility expansion / news-risk windows.

4. **Volatility compression expansion**
   - Detect objectively low realized range/ATR relative to its trailing distribution.
   - Require a closed-candle expansion beyond a multi-bar balance area, meaningful volume and no immediate close back inside.
   - Test breakout continuation separately from breakout-retest entries.

## Current implementation status

All four candidate prototypes are now implemented in `strategy_lab.py` and evaluated through the same replay function in `backtest.py`. Each has its own OOS trade ledger and isolated portfolio simulation; the report exposes a four-way comparison rather than blending trades.

Prototype scope is intentionally explicit:
- Liquidity sweep: confirmed swing-level sweep, reclaim close, rejection candle, structural sweep stop.
- Trend pullback: 1h confirmed swing structure plus 15m mean-reversion-to-short-average pullback and rejection. This is a first proxy, not yet full broken-structure / Fibonacci confluence.
- Range reversion: rolling range boundary sweep/reclaim with midpoint target. Objective ADX/news regime gating remains a follow-up validation item.
- Volatility expansion: trailing range-width compression percentile, breakout close and relative-volume confirmation. Breakout-retest is not yet a separate candidate.

The current pull-request workflow runs a 30-day, three-asset smoke-test sample. It is not the required 180-day / broad-universe evidence and cannot qualify a strategy for promotion. Do not describe any candidate as profitable until the full comparison and later forward-paper period are complete.

## Evaluation protocol

- Use identical candle data, timestamps, fill assumptions, fees, slippage, funding and max-hold constraints for all candidates.
- No lookahead: pivots are usable only after right-side confirmation; signal at a closed candle, entry no earlier than next candle open.
- Chronological train / validation / untouched test periods; do not tune on the final test window.
- At least 180 days initially, multiple liquid assets, both directions, and separate SPOT/FUTURES results.
- Deduplicate the same base-asset signal across SPOT/FUTURES in the shared-account simulation.
- Report trade count, net expectancy in R and USDT, profit factor, win rate, max drawdown, average holding time, fees/funding, long-vs-short, market regime and monthly stability.
- Include realistic stop-first intrabar handling and adverse slippage sensitivity.
- Reject strategies whose edge disappears after costs or is concentrated in one asset/month/direction.
- Require forward paper trading before any alert is promoted. No live execution.

## Promotion gates

A candidate may move to a combined portfolio only after:
1. positive net expectancy and profit factor above 1 after all costs on untouched OOS data;
2. enough trades for meaningful inference (target at least 100 OOS trades across a broad universe, with no single asset dominating);
3. drawdown and monthly stability within explicit risk limits;
4. confirmation in a later forward-paper period.

A strategy failing these gates is archived with its result; do not rescue it by adding arbitrary filters.

## Build order

1. Build a common strategy interface and isolated replay harness.
2. Add the four candidates above one at a time.
3. Add positive and negative synthetic tests, including no-lookahead tests.
4. Produce a comparable OOS report for each candidate.
5. Keep only independently validated candidates in the signal engine.
