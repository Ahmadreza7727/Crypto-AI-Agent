"""Historical, fee-aware research backtest for the WEEX multi-timeframe strategy.

This is a research tool, not a live execution engine. Signals are evaluated only
on closed 15m candles and entered at the next candle open. If stop and target
are both touched in one candle, the stop is assumed to fill first.
"""
import argparse
import bisect
import csv
import json
import math
import os
import time
from datetime import datetime, timezone

import pandas as pd

import main as agent
from price_action_strategy import evaluate_price_action_setup
from strategy_lab import (
    evaluate_liquidity_sweep, evaluate_trend_pullback,
    evaluate_range_reversion, evaluate_volatility_expansion,
)


def fetch_history(market, symbol, timeframe, limit, cfg):
    """Fetch closed history in large pages, falling back to 100 if WEEX rejects them."""
    interval_ms = agent.timeframe_ms(timeframe)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    current_open_ms = (now_ms // interval_ms) * interval_ms
    start_ms = max(0, current_open_ms - int(limit) * interval_ms)
    page_start = start_ms
    rows_all = []
    retries = int(cfg["scanner"].get("api_retries", 3))
    pause = max(0.0, float(cfg["scanner"].get("request_pause_seconds", 0.1)))
    max_page_size = max(100, min(1000, int(cfg.get("backtest", {}).get("history_page_size", 1000))))

    if market == "SPOT":
        url = f"{agent.SPOT_URL}/api/v3/market/historyKlines"
    elif market == "FUTURES":
        url = f"{agent.FUTURES_URL}/capi/v3/market/historyKlines"
    else:
        raise ValueError(f"Unsupported market: {market}")

    while page_start < current_open_ms:
        remaining_bars = max(1, (current_open_ms - page_start + interval_ms - 1) // interval_ms)
        page_size = min(max_page_size, remaining_bars)
        page_end = min(page_start + page_size * interval_ms - 1, current_open_ms - 1)
        params = {
            "symbol": f"{symbol}USDT",
            "interval": timeframe,
            "startTime": page_start,
            "endTime": page_end,
            "limit": int(page_size),
        }
        if market == "FUTURES":
            params["priceType"] = "LAST"

        try:
            rows = agent.request_json(url, params=params, retries=retries)
        except Exception as exc:
            message = str(exc).lower()
            response = getattr(exc, "response", None)
            if response is not None:
                message += " " + str(getattr(response, "text", "")).lower()
            limit_rejected = page_size > 100 and (
                "400" in message or ("limit" in message and "429" not in message)
            )
            if not limit_rejected:
                raise
            page_size = min(100, remaining_bars)
            params["limit"] = int(page_size)
            params["endTime"] = min(page_start + page_size * interval_ms - 1, current_open_ms - 1)
            rows = agent.request_json(url, params=params, retries=retries)

        if not isinstance(rows, list):
            raise ValueError(f"Unexpected historical candle response for {market} {symbol} {timeframe}")
        if not rows:
            break

        rows_all.extend(rows)
        valid_times = []
        for row in rows:
            try:
                valid_times.append(int(row[0]))
            except (TypeError, ValueError, IndexError):
                continue
        if not valid_times:
            break

        next_start = max(valid_times) + interval_ms
        if next_start <= page_start:
            raise RuntimeError("Historical candle pagination did not advance")
        page_start = next_start
        if pause:
            time.sleep(pause)

    df = agent.prepare_dataframe(rows_all)
    return df


def fetch_funding_history(symbol, start_ms, end_ms, cfg):
    """Fetch actual WEEX historical funding settlements in <=7-day windows."""
    url = f"{agent.FUTURES_URL}/capi/v3/market/fundingRate"
    retries = int(cfg["scanner"].get("api_retries", 3))
    pause = max(0.0, float(cfg["scanner"].get("request_pause_seconds", 0.1)))
    rows_all = []
    cursor = int(start_ms)
    window_ms = 7 * 24 * 60 * 60 * 1000
    while cursor <= int(end_ms):
        window_end = min(cursor + window_ms - 1, int(end_ms))
        rows = agent.request_json(url, params={
            "symbol": f"{symbol}USDT", "startTime": cursor,
            "endTime": window_end, "limit": 1000
        }, retries=retries)
        if not isinstance(rows, list):
            raise ValueError(f"Unexpected WEEX funding response for {symbol}")
        rows_all.extend(rows)
        cursor = window_end + 1
        if pause:
            time.sleep(pause)
    unique = {}
    for row in rows_all:
        try:
            stamp = int(row["fundingTime"])
            rate = float(row["fundingRate"])
            mark = float(row["markPrice"])
            if mark > 0:
                unique[stamp] = {"funding_time_ms": stamp, "funding_rate": rate, "mark_price": mark}
        except (KeyError, TypeError, ValueError):
            continue
    return [unique[key] for key in sorted(unique)]


def funding_cost_for_trade(direction, quantity, entry_time_ms, exit_time_ms, funding_rates):
    """Positive value is paid by the position; negative value is received."""
    direction_sign = 1.0 if direction == "LONG" else -1.0
    total = 0.0
    for item in funding_rates or []:
        stamp = int(item["funding_time_ms"])
        if int(entry_time_ms) < stamp <= int(exit_time_ms):
            total += direction_sign * float(quantity) * float(item["mark_price"]) * float(item["funding_rate"])
    return total


def classify_market_regime(row, cfg):
    """Classify a closed candle using ADX and ATR percentage; never a forecast."""
    routing = cfg.get("regime_routing", {})
    if not routing.get("enabled", False):
        return "unclassified"
    close = float(row["close"])
    atr = float(row["ATR"])
    adx = float(row["ADX"]) if pd.notna(row.get("ADX")) else float("nan")
    if close <= 0 or atr <= 0 or pd.isna(adx):
        return "unknown"
    if (atr / close) * 100 >= float(routing.get("max_atr_pct", 2.5)):
        return "high_volatility"
    if adx >= float(routing.get("adx_trend_min", 25)):
        return "trending"
    if adx <= float(routing.get("adx_range_max", 18)):
        return "ranging"
    return "transitional"


def direction_at(df, index, cfg):
    """Evaluate the configured strategy votes at one already-closed candle."""
    if index < 1 or index >= len(df):
        return "WAIT"
    row, prev = df.iloc[index], df.iloc[index - 1]
    needed = [
        "close", "EMA20", "EMA50", "RSI", "MACD", "MACD_SIGNAL",
        "ATR", "BB_UPPER", "BB_LOWER"
    ]
    if row[needed].isna().any():
        return "WAIT"

    strategy_cfg = cfg["strategies"]
    regime = classify_market_regime(row, cfg)
    if cfg.get("regime_routing", {}).get("enabled", False):
        if regime in ("high_volatility", "unknown"):
            return "WAIT"
        import copy
        strategy_cfg = copy.deepcopy(strategy_cfg)
        if regime == "ranging":
            strategy_cfg["ema_rsi_macd"]["enabled"] = False
            strategy_cfg["breakout_volume"]["enabled"] = False
            strategy_cfg["bollinger_rsi"]["enabled"] = True
        elif regime == "trending":
            strategy_cfg["ema_rsi_macd"]["enabled"] = True
            strategy_cfg["breakout_volume"]["enabled"] = True
            strategy_cfg["bollinger_rsi"]["enabled"] = False
        else:
            strategy_cfg["ema_rsi_macd"]["enabled"] = True
            strategy_cfg["breakout_volume"]["enabled"] = False
            strategy_cfg["bollinger_rsi"]["enabled"] = False
    votes = []
    for name, settings in strategy_cfg.items():
        if settings.get("enabled", False):
            vote, _ = agent.strategy_vote(name, row, prev, settings)
            votes.append(vote)

    if not votes:
        return "WAIT"
    minimum = agent.required_strategy_votes(cfg, len(votes))
    bullish = sum(vote > 0 for vote in votes)
    bearish = sum(vote < 0 for vote in votes)
    if bullish >= minimum and bullish > bearish:
        return "LONG"
    if bearish >= minimum and bearish > bullish:
        return "SHORT"
    return "WAIT"


def map_closed_context_index(context_open_ms, fifteen_open_ms, fifteen_index, context_interval_ms):
    """Return the latest context candle fully closed by the 15m signal close."""
    context_closes = [value + int(context_interval_ms) for value in context_open_ms]
    decision_time = int(fifteen_open_ms[fifteen_index]) + 900_000
    return bisect.bisect_right(context_closes, decision_time) - 1


def map_closed_hour_index(hour_open_ms, fifteen_open_ms, fifteen_index):
    return map_closed_context_index(
        hour_open_ms, fifteen_open_ms, fifteen_index, 3_600_000
    )


def diagnose_period(market, df15, df1h, df4h, cfg, start_index, end_index):
    """Count candidate signals after each gate without placing simulated trades."""
    counts = {
        "bars_checked": 0,
        "15m_long": 0,
        "15m_short": 0,
        "1h_long": 0,
        "1h_short": 0,
        "aligned_15m_1h": 0,
        "after_spot_direction_rule": 0,
        "after_4h_filter": 0,
        "after_vwap_filter": 0,
        "after_candle_filter": 0,
        "valid_atr_and_entry": 0,
    }
    times15 = (df15["time"].astype("int64") // 1_000_000).tolist()
    times1h = (df1h["time"].astype("int64") // 1_000_000).tolist()
    times4h = (df4h["time"].astype("int64") // 1_000_000).tolist()
    filters = cfg.get("entry_filters", {})
    block_if_4h_opposed = bool(filters.get("block_if_4h_opposed", False))
    require_vwap = bool(filters.get("require_vwap_alignment", False))
    require_candle = bool(filters.get("require_candle_confirmation", False))
    stop_at = min(int(end_index), len(df15))

    for i in range(max(60, int(start_index)), stop_at - 1):
        counts["bars_checked"] += 1
        hour_index = map_closed_context_index(times1h, times15, i, 3_600_000)
        if hour_index < 60:
            continue
        hour_direction = direction_at(df1h, hour_index, cfg)
        entry_direction = direction_at(df15, i, cfg)
        if entry_direction == "LONG":
            counts["15m_long"] += 1
        elif entry_direction == "SHORT":
            counts["15m_short"] += 1
        if hour_direction == "LONG":
            counts["1h_long"] += 1
        elif hour_direction == "SHORT":
            counts["1h_short"] += 1
        if entry_direction not in ("LONG", "SHORT") or entry_direction != hour_direction:
            continue
        counts["aligned_15m_1h"] += 1
        if market == "SPOT" and entry_direction == "SHORT":
            continue
        counts["after_spot_direction_rule"] += 1

        signal_row = df15.iloc[i]
        if block_if_4h_opposed:
            four_hour_index = map_closed_context_index(times4h, times15, i, 14_400_000)
            if four_hour_index >= 60:
                four_hour_direction = direction_at(df4h, four_hour_index, cfg)
                if four_hour_direction in ("LONG", "SHORT") and four_hour_direction != entry_direction:
                    continue
        counts["after_4h_filter"] += 1

        if require_vwap:
            vwap = signal_row["VWAP20"]
            close = float(signal_row["close"])
            if pd.isna(vwap) or (
                entry_direction == "LONG" and close <= float(vwap)
            ) or (
                entry_direction == "SHORT" and close >= float(vwap)
            ):
                continue
        counts["after_vwap_filter"] += 1

        if require_candle:
            candle_open = float(signal_row["open"])
            candle_close = float(signal_row["close"])
            if (
                entry_direction == "LONG" and candle_close <= candle_open
            ) or (
                entry_direction == "SHORT" and candle_close >= candle_open
            ):
                continue
        counts["after_candle_filter"] += 1

        atr = float(signal_row["ATR"])
        next_open = float(df15.iloc[i + 1]["open"])
        if pd.notna(atr) and atr > 0 and next_open > 0:
            counts["valid_atr_and_entry"] += 1

    return counts


def resolve_bar_exit(direction, high, low, stop, target):
    """Conservative intrabar fill: stop wins if stop and target both touch."""
    if direction == "LONG":
        if low <= stop:
            return float(stop), "STOP"
        if high >= target:
            return float(target), "TARGET"
    elif direction == "SHORT":
        if high >= stop:
            return float(stop), "STOP"
        if low <= target:
            return float(target), "TARGET"
    else:
        raise ValueError(f"Unsupported direction: {direction}")
    return None, None


def all_in_risk_per_unit(entry, stop, fee_rate, slippage):
    """Stop distance plus estimated exit slippage and round-trip taker fees."""
    return abs(float(entry) - float(stop)) + float(stop) * float(slippage) + float(fee_rate) * (float(entry) + float(stop))


def signal_quality_at(row, previous_row, cfg, direction, one_hour_direction, four_hour_direction):
    """Mirror the live scanner's confluence grade for a historical 15m setup."""
    strategy_cfg = {
        name: dict(settings)
        for name, settings in cfg.get("strategies", {}).items()
    }
    regime = classify_market_regime(row, cfg)
    routing = cfg.get("regime_routing", {})
    if routing.get("enabled", False):
        if regime in ("high_volatility", "unknown"):
            return {"score": 0, "grade": "LOW", "enabled": 0, "agreeing": 0, "regime": regime}
        if regime == "ranging":
            for name, settings in strategy_cfg.items():
                settings["enabled"] = name == "bollinger_rsi"
        elif regime == "trending":
            for name, settings in strategy_cfg.items():
                settings["enabled"] = name in ("ema_rsi_macd", "breakout_volume")
        else:
            for name, settings in strategy_cfg.items():
                settings["enabled"] = name == "ema_rsi_macd"

    votes = []
    for name, settings in strategy_cfg.items():
        if settings.get("enabled", False):
            vote, _ = agent.strategy_vote(name, row, previous_row, settings)
            votes.append(vote)

    enabled = max(1, len(votes))
    bullish = sum(1 for vote in votes if vote > 0)
    bearish = sum(1 for vote in votes if vote < 0)
    agreeing = max(bullish, bearish)
    score = int(40 * min(agreeing, enabled) / enabled)

    if one_hour_direction == direction:
        score += 20
    if four_hour_direction == direction:
        score += 10

    close = float(row["close"])
    vwap = row.get("VWAP20")
    if pd.notna(vwap) and (
        (direction == "LONG" and close > float(vwap))
        or (direction == "SHORT" and close < float(vwap))
    ):
        score += 10

    candle_open = float(row["open"])
    if (
        (direction == "LONG" and close > candle_open)
        or (direction == "SHORT" and close < candle_open)
    ):
        score += 10

    if enabled < 2:
        score = min(score, 74)
    grade = "HIGH" if score >= 75 else "MEDIUM" if score >= 55 else "LOW"
    return {
        "score": score,
        "grade": grade,
        "enabled": len(votes),
        "agreeing": agreeing,
        "regime": regime,
        "indicator_confirmation": agent.indicator_confirmation(row, direction),
    }


def simulate_period(market, df15, df1h, df4h, cfg, start_index, end_index, fee_rate_pct, slippage_pct, funding_rates=None, minimum_quality=None, daily_loss_guard_enabled=True, min_indicator_score=None):
    """Run a non-overlapping, single-symbol simulation over [start_index,end_index)."""
    risk_cfg = cfg["risk"]
    capital = float(risk_cfg.get("capital_usdt", 250))
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    atr_mult = float(risk_cfg.get("atr_stop_multiplier", 1.5))
    rr = float(risk_cfg.get("risk_reward_ratio", 2.0))
    max_leverage = float(risk_cfg.get("planning_max_leverage", 1.0))
    max_hold_hours = float(cfg.get("backtest", {}).get("max_holding_hours", 24))
    max_hold_bars = max(1, int(max_hold_hours * 4))
    fee_rate = float(fee_rate_pct) / 100.0
    slippage = float(slippage_pct) / 100.0
    risk_budget = capital * risk_pct / 100.0

    times15 = (df15["time"].astype("int64") // 1_000_000).tolist()
    times1h = (df1h["time"].astype("int64") // 1_000_000).tolist()
    times4h = (df4h["time"].astype("int64") // 1_000_000).tolist()
    filters = cfg.get("entry_filters", {})
    block_if_4h_opposed = bool(filters.get("block_if_4h_opposed", False))
    require_vwap = bool(filters.get("require_vwap_alignment", False))
    require_candle = bool(filters.get("require_candle_confirmation", False))
    trades = []
    daily_loss_limit = capital * float(risk_cfg.get("daily_loss_limit_pct", 3.0)) / 100.0
    current_day = None
    daily_realized_pnl = 0.0
    daily_guard_triggers = 0
    i = max(60, int(start_index))
    stop_at = min(int(end_index), len(df15))

    while i < stop_at - 1:
        signal_day = df15.iloc[i]["time"].date()
        if signal_day != current_day:
            current_day = signal_day
            daily_realized_pnl = 0.0
        if daily_loss_guard_enabled and daily_realized_pnl <= -daily_loss_limit:
            i += 1
            continue
        hour_index = map_closed_context_index(times1h, times15, i, 3_600_000)
        if hour_index < 60:
            i += 1
            continue

        hour_direction = direction_at(df1h, hour_index, cfg)
        entry_direction = direction_at(df15, i, cfg)
        if entry_direction not in ("LONG", "SHORT") or entry_direction != hour_direction:
            i += 1
            continue
        if market == "SPOT" and entry_direction == "SHORT":
            i += 1
            continue

        signal_row = df15.iloc[i]
        four_hour_index = map_closed_context_index(
            times4h, times15, i, 14_400_000
        )
        four_hour_direction = None
        if four_hour_index >= 60:
            four_hour_direction = direction_at(df4h, four_hour_index, cfg)
        if block_if_4h_opposed and four_hour_direction in ("LONG", "SHORT") and four_hour_direction != entry_direction:
            i += 1
            continue

        quality = signal_quality_at(
            signal_row, df15.iloc[i - 1], cfg, entry_direction,
            hour_direction, four_hour_direction
        )
        if minimum_quality:
            quality_rank = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}
            minimum_rank = quality_rank.get(str(minimum_quality).upper(), 2)
            if quality_rank.get(quality["grade"], 0) < minimum_rank:
                i += 1
                continue
        indicator_context = quality.get("indicator_confirmation", {})
        if min_indicator_score is not None and int(indicator_context.get("score", 0)) < int(min_indicator_score):
            i += 1
            continue

        if require_vwap:
            vwap = signal_row["VWAP20"]
            close = float(signal_row["close"])
            if pd.isna(vwap) or (
                entry_direction == "LONG" and close <= float(vwap)
            ) or (
                entry_direction == "SHORT" and close >= float(vwap)
            ):
                i += 1
                continue
        if require_candle:
            candle_open = float(signal_row["open"])
            candle_close = float(signal_row["close"])
            if (
                entry_direction == "LONG" and candle_close <= candle_open
            ) or (
                entry_direction == "SHORT" and candle_close >= candle_open
            ):
                i += 1
                continue

        entry_index = i + 1
        entry_row = df15.iloc[entry_index]
        atr = float(signal_row["ATR"])
        raw_entry = float(entry_row["open"])
        if not pd.notna(atr) or atr <= 0 or raw_entry <= 0:
            i += 1
            continue

        if entry_direction == "LONG":
            entry = raw_entry * (1 + slippage)
        else:
            entry = raw_entry * (1 - slippage)

        stop_distance = atr * atr_mult
        if entry_direction == "LONG":
            stop = entry - stop_distance
            target = entry + stop_distance * rr
        else:
            stop = entry + stop_distance
            target = entry - stop_distance * rr

        if stop <= 0 or target <= 0 or stop_distance <= 0:
            i += 1
            continue

        risk_per_unit = all_in_risk_per_unit(entry, stop, fee_rate, slippage)
        risk_quantity = risk_budget / risk_per_unit
        max_quantity = (capital * max_leverage) / entry
        quantity = min(risk_quantity, max_quantity)
        actual_risk = quantity * risk_per_unit
        if quantity <= 0 or actual_risk <= 0:
            i += 1
            continue

        last_exit_index = min(entry_index + max_hold_bars - 1, stop_at - 1)
        exit_price = None
        exit_reason = "TIME"
        exit_index = last_exit_index

        for j in range(entry_index, last_exit_index + 1):
            bar = df15.iloc[j]
            hit_price, reason = resolve_bar_exit(
                entry_direction,
                float(bar["high"]),
                float(bar["low"]),
                stop,
                target
            )
            if reason:
                exit_price = hit_price
                exit_reason = reason
                exit_index = j
                break

        if exit_price is None:
            exit_price = float(df15.iloc[exit_index]["close"])

        if entry_direction == "LONG":
            executed_exit = exit_price * (1 - slippage)
            gross_pnl = (executed_exit - entry) * quantity
        else:
            executed_exit = exit_price * (1 + slippage)
            gross_pnl = (entry - executed_exit) * quantity

        fees = (entry * quantity + executed_exit * quantity) * fee_rate
        entry_time_ms = int(df15.iloc[entry_index]["time"].value // 1_000_000)
        exit_time_ms = int(df15.iloc[exit_index]["time"].value // 1_000_000) + 900_000
        funding_fee = funding_cost_for_trade(
            entry_direction, quantity, entry_time_ms, exit_time_ms, funding_rates
        )
        net_pnl = gross_pnl - fees - funding_fee
        hold_hours = max(0.25, (exit_index - entry_index + 1) * 0.25)
        exit_day = df15.iloc[exit_index]["time"].date()
        if exit_day != current_day:
            current_day = exit_day
            daily_realized_pnl = 0.0
        daily_pnl_after_trade = daily_realized_pnl + net_pnl
        signal_regime = classify_market_regime(signal_row, cfg)
        trades.append({
            "direction": entry_direction,
            "market_regime": signal_regime,
            "signal_quality_score": quality["score"],
            "signal_quality": quality["grade"],
            "enabled_strategy_count": quality["enabled"],
            "agreeing_strategy_votes": quality["agreeing"],
            "indicator_confirmation_score": int(indicator_context.get("score", 0)),
            "indicator_confirmation_out_of": int(indicator_context.get("out_of", 0)),
            "indicator_confirmation_label": indicator_context.get("label", "unknown"),
            "signal_time": df15.iloc[i]["time"].isoformat(),
            "entry_time": df15.iloc[entry_index]["time"].isoformat(),
            "exit_time": df15.iloc[exit_index]["time"].isoformat(),
            "entry_price": round(entry, 10),
            "exit_price": round(executed_exit, 10),
            "stop_loss": round(stop, 10),
            "take_profit": round(target, 10),
            "quantity": round(quantity, 10),
            "actual_initial_risk_usdt": round(actual_risk, 6),
            "gross_pnl_usdt": round(gross_pnl, 6),
            "estimated_fees_usdt": round(fees, 6),
            "funding_fee_usdt": round(funding_fee, 6),
            "net_pnl_usdt": round(net_pnl, 6),
            "daily_realized_pnl_after_trade_usdt": round(daily_pnl_after_trade, 6),
            "daily_loss_guard_triggered": daily_loss_guard_enabled and daily_pnl_after_trade <= -daily_loss_limit,
            "r_multiple": round(net_pnl / actual_risk, 6),
            "exit_reason": exit_reason,
            "holding_hours": round(hold_hours, 3),
        })
        daily_realized_pnl = daily_pnl_after_trade
        if daily_realized_pnl <= -daily_loss_limit:
            daily_guard_triggers += 1
        i = exit_index + 1

    return trades


def simulate_price_action_period(market, df15, df1h, df5m, df4h, cfg, start_index, end_index, fee_rate_pct, slippage_pct, funding_rates=None, setup_evaluator=None, setup_cfg_override=None, strategy_name="price_action"):
    """Replay the same closed-candle PA setup engine used by the live scanner."""
    risk_cfg = cfg["risk"]
    capital = float(risk_cfg.get("capital_usdt", 250))
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    max_leverage = float(risk_cfg.get("planning_max_leverage", 1.0))
    fee_rate = float(fee_rate_pct) / 100.0
    slippage = float(slippage_pct) / 100.0
    risk_budget = capital * risk_pct / 100.0
    max_hold_bars = max(1, int(float(cfg.get("backtest", {}).get("max_holding_hours", 24)) * 4))
    times15 = (df15["time"].astype("int64") // 1_000_000).tolist()
    times1h = (df1h["time"].astype("int64") // 1_000_000).tolist()
    times5m = (df5m["time"].astype("int64") // 1_000_000).tolist()
    times4h = (df4h["time"].astype("int64") // 1_000_000).tolist()
    closes1h = [x + 3_600_000 for x in times1h]
    closes5m = [x + 300_000 for x in times5m]
    closes4h = [x + 14_400_000 for x in times4h]
    setup_cfg = setup_cfg_override if setup_cfg_override is not None else cfg.get("price_action_strategy", {})
    evaluator = setup_evaluator or evaluate_price_action_setup
    trades = []
    daily_loss_limit = capital * float(risk_cfg.get("daily_loss_limit_pct", 3.0)) / 100.0
    current_day = None
    daily_realized_pnl = 0.0
    i = max(40, int(start_index))
    stop_at = min(int(end_index), len(df15))

    while i < stop_at - 1:
        signal_day = df15.iloc[i]["time"].date()
        if signal_day != current_day:
            current_day = signal_day
            daily_realized_pnl = 0.0
        if daily_realized_pnl <= -daily_loss_limit:
            i += 1
            continue
        decision_ms = times15[i] + 900_000
        hour_index = bisect.bisect_right(closes1h, decision_ms) - 1
        four_hour_index = bisect.bisect_right(closes4h, decision_ms) - 1
        five_minute_index = bisect.bisect_right(closes5m, decision_ms) - 1
        if hour_index < 29 or four_hour_index < 0 or five_minute_index < 1:
            i += 1
            continue

        # Bounded trailing windows keep replay efficient and ensure the setup
        # function can only see candles that were closed at the decision time.
        pa_result = evaluator(
            df15.iloc[max(0, i - 179):i + 1],
            df1h.iloc[max(0, hour_index - 119):hour_index + 1],
            df5m.iloc[max(0, five_minute_index - 2):five_minute_index + 1],
            df4h.iloc[max(0, four_hour_index - 79):four_hour_index + 1],
            setup_cfg
        )
        direction = pa_result.get("direction")
        if direction not in ("LONG", "SHORT") or (market == "SPOT" and direction == "SHORT"):
            i += 1
            continue

        entry_index = i + 1
        raw_entry = float(df15.iloc[entry_index]["open"])
        if not math.isfinite(raw_entry) or raw_entry <= 0:
            i += 1
            continue
        entry = raw_entry * (1 + slippage) if direction == "LONG" else raw_entry * (1 - slippage)
        stop = float(pa_result.get("stop_reference", 0))
        target = float(pa_result.get("target_reference", 0))
        if direction == "LONG" and not (0 < stop < entry < target):
            i += 1
            continue
        if direction == "SHORT" and not (0 < target < entry < stop):
            i += 1
            continue

        risk_per_unit = all_in_risk_per_unit(entry, stop, fee_rate, slippage)
        quantity = min(risk_budget / risk_per_unit, (capital * max_leverage) / entry)
        actual_risk = quantity * risk_per_unit
        if quantity <= 0 or actual_risk <= 0:
            i += 1
            continue

        last_exit_index = min(entry_index + max_hold_bars - 1, stop_at - 1)
        exit_price = None
        exit_reason = "TIME"
        exit_index = last_exit_index
        for j in range(entry_index, last_exit_index + 1):
            bar = df15.iloc[j]
            hit_price, reason = resolve_bar_exit(
                direction, float(bar["high"]), float(bar["low"]), stop, target
            )
            if reason:
                exit_price, exit_reason, exit_index = hit_price, reason, j
                break
        if exit_price is None:
            exit_price = float(df15.iloc[exit_index]["close"])

        executed_exit = exit_price * (1 - slippage) if direction == "LONG" else exit_price * (1 + slippage)
        gross_pnl = ((executed_exit - entry) if direction == "LONG" else (entry - executed_exit)) * quantity
        fees = (entry + executed_exit) * quantity * fee_rate
        entry_time_ms = int(df15.iloc[entry_index]["time"].value // 1_000_000)
        exit_time_ms = int(df15.iloc[exit_index]["time"].value // 1_000_000) + 900_000
        funding_fee = funding_cost_for_trade(direction, quantity, entry_time_ms, exit_time_ms, funding_rates)
        net_pnl = gross_pnl - fees - funding_fee
        ob = pa_result.get("order_block") or {}
        exit_day = df15.iloc[exit_index]["time"].date()
        if exit_day != current_day:
            current_day = exit_day
            daily_realized_pnl = 0.0
        daily_realized_pnl += net_pnl
        trades.append({
            "profile": strategy_name,
            "strategy_id": strategy_name,
            "direction": direction,
            "market_regime": "price_action_structure",
            "signal_quality_score": 0,
            "signal_quality": "PA_CONFIRMED",
            "setup_type": (pa_result.get("setup") or {}).get("setup", "unknown"),
            "setup_reason": pa_result.get("reason"),
            "structure_1h": pa_result.get("structure_1h"),
            "structure_4h": pa_result.get("structure_4h"),
            "order_block_candidate": bool(ob),
            "signal_time": df15.iloc[i]["time"].isoformat(),
            "entry_time": df15.iloc[entry_index]["time"].isoformat(),
            "exit_time": df15.iloc[exit_index]["time"].isoformat(),
            "entry_price": round(entry, 10),
            "exit_price": round(executed_exit, 10),
            "stop_loss": round(stop, 10),
            "take_profit": round(target, 10),
            "quantity": round(quantity, 10),
            "actual_initial_risk_usdt": round(actual_risk, 6),
            "gross_pnl_usdt": round(gross_pnl, 6),
            "estimated_fees_usdt": round(fees, 6),
            "funding_fee_usdt": round(funding_fee, 6),
            "net_pnl_usdt": round(net_pnl, 6),
            "daily_realized_pnl_after_trade_usdt": round(daily_realized_pnl, 6),
            "r_multiple": round(net_pnl / actual_risk, 6),
            "exit_reason": exit_reason,
            "holding_hours": round(max(0.25, (exit_index - entry_index + 1) * 0.25), 3),
        })
        i = exit_index + 1

    return trades


def summarize_trades(trades):
    returns = [float(item["r_multiple"]) for item in trades]
    wins = [item for item in trades if item["net_pnl_usdt"] > 0]
    losses = [item for item in trades if item["net_pnl_usdt"] < 0]
    gross_profit = sum(item["net_pnl_usdt"] for item in wins)
    gross_loss = abs(sum(item["net_pnl_usdt"] for item in losses))
    equity_r = 0.0
    peak_r = 0.0
    max_drawdown_r = 0.0
    for value in returns:
        equity_r += value
        peak_r = max(peak_r, equity_r)
        max_drawdown_r = max(max_drawdown_r, peak_r - equity_r)

    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(100 * len(wins) / len(trades), 2) if trades else None,
        "net_pnl_usdt": round(sum(item["net_pnl_usdt"] for item in trades), 6),
        "estimated_fees_usdt": round(sum(item["estimated_fees_usdt"] for item in trades), 6),
        "funding_fee_usdt": round(sum(item.get("funding_fee_usdt", 0.0) for item in trades), 6),
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "expectancy_r": round(sum(returns) / len(returns), 4) if returns else None,
        "total_r": round(sum(returns), 4),
        "max_drawdown_r": round(max_drawdown_r, 4),
        "average_holding_hours": round(
            sum(item["holding_hours"] for item in trades) / len(trades), 3
        ) if trades else None,
    }



def portfolio_quantity_for_limits(available_risk, risk_per_unit, available_gross, entry_price, precision=10):
    """Return executable simulation quantity after applying risk/exposure caps and precision."""
    raw_quantity = min(
        float(available_risk) / float(risk_per_unit),
        float(available_gross) / float(entry_price),
    )
    return round(raw_quantity, int(precision))


def simulate_portfolio(candidates, cfg):
    """Apply shared capital, concurrent-position, gross-exposure and daily-loss limits."""
    risk_cfg = cfg["risk"]
    portfolio_cfg = cfg.get("backtest", {}).get("portfolio", {})
    starting_capital = float(risk_cfg.get("capital_usdt", 100))
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    max_leverage = max(0.0, float(risk_cfg.get("planning_max_leverage", 1.0)))
    daily_loss_pct = max(0.0, float(risk_cfg.get("daily_loss_limit_pct", 3.0)))
    max_concurrent = max(1, int(portfolio_cfg.get("max_concurrent_positions", 3)))
    max_open_risk_pct = max(0.0, float(portfolio_cfg.get("max_open_risk_pct", 3.0)))
    max_gross_exposure_pct = max(0.0, float(portfolio_cfg.get("max_gross_exposure_pct", 100.0)))

    def parse_utc(value):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    parsed_candidates = []
    for candidate in candidates:
        try:
            entry_dt = parse_utc(candidate["entry_time"])
            exit_dt = parse_utc(candidate["exit_time"])
            if exit_dt < entry_dt:
                continue
            parsed_candidates.append((candidate, entry_dt, exit_dt))
        except (KeyError, TypeError, ValueError):
            continue

    def candidate_sort_key(item):
        candidate, entry_dt, _ = item
        score = int(candidate.get("signal_quality_score", 0) or 0)
        spot_long_priority = 0 if candidate.get("market") == "SPOT" and candidate.get("direction") == "LONG" else 1
        return (entry_dt, -score, spot_long_priority, str(candidate.get("symbol", "")))

    parsed_candidates.sort(key=candidate_sort_key)
    equity = starting_capital
    peak_equity = starting_capital
    max_drawdown_usdt = 0.0
    current_day = None
    daily_start_equity = starting_capital
    daily_realized_pnl = 0.0
    open_positions = []
    accepted = []
    decisions = []
    skipped = {
        "daily_loss_limit": 0,
        "max_concurrent_positions": 0,
        "same_asset_already_open": 0,
        "open_risk_limit": 0,
        "gross_exposure_limit": 0,
        "invalid_trade_data": 0,
        "position_too_small": 0,
    }
    max_open_positions_seen = 0
    max_open_risk_usdt = 0.0
    max_gross_exposure_usdt = 0.0

    def close_due(cutoff, force=False):
        nonlocal equity, peak_equity, max_drawdown_usdt
        nonlocal current_day, daily_start_equity, daily_realized_pnl
        due = [
            position for position in open_positions
            if force or position["exit_dt"] <= cutoff
        ]
        due.sort(key=lambda position: position["exit_dt"])
        for position in due:
            open_positions.remove(position)
            exit_day = position["exit_dt"].date()
            if current_day != exit_day:
                current_day = exit_day
                daily_realized_pnl = 0.0
                daily_start_equity = equity
            equity += position["net_pnl_usdt"]
            daily_realized_pnl += position["net_pnl_usdt"]
            peak_equity = max(peak_equity, equity)
            max_drawdown_usdt = max(max_drawdown_usdt, peak_equity - equity)

    for candidate, entry_dt, exit_dt in parsed_candidates:
        close_due(entry_dt)
        entry_day = entry_dt.date()
        if current_day != entry_day:
            current_day = entry_day
            daily_realized_pnl = 0.0
            daily_start_equity = equity

        def reject(reason):
            skipped[reason] += 1
            decisions.append({
                "profile": candidate.get("profile"),
                "market": candidate.get("market"),
                "symbol": candidate.get("symbol"),
                "direction": candidate.get("direction"),
                "signal_quality": candidate.get("signal_quality"),
                "signal_quality_score": candidate.get("signal_quality_score"),
                "entry_time": candidate.get("entry_time"),
                "exit_time": candidate.get("exit_time"),
                "accepted": False,
                "rejection_reason": reason,
            })

        if daily_realized_pnl <= -(daily_start_equity * daily_loss_pct / 100.0):
            reject("daily_loss_limit")
            continue
        if len(open_positions) >= max_concurrent:
            reject("max_concurrent_positions")
            continue

        symbol = str(candidate.get("symbol", ""))
        asset = symbol.split("/")[0].replace("USDT", "").strip()
        if not asset:
            reject("invalid_trade_data")
            continue
        if any(position["asset"] == asset for position in open_positions):
            reject("same_asset_already_open")
            continue

        try:
            original_quantity = float(candidate["quantity"])
            original_risk = float(candidate["actual_initial_risk_usdt"])
            entry_price = float(candidate["entry_price"])
            if original_quantity <= 0 or original_risk <= 0 or entry_price <= 0:
                raise ValueError("non-positive quantity, risk or entry")
        except (KeyError, TypeError, ValueError):
            reject("invalid_trade_data")
            continue

        risk_per_unit = original_risk / original_quantity
        current_open_risk = sum(position["risk_usdt"] for position in open_positions)
        risk_cap = equity * max_open_risk_pct / 100.0
        available_risk = min(equity * risk_pct / 100.0, risk_cap - current_open_risk)
        if available_risk <= 0:
            reject("open_risk_limit")
            continue

        current_gross = sum(position["gross_exposure_usdt"] for position in open_positions)
        gross_cap = equity * max_gross_exposure_pct / 100.0 * max_leverage
        available_gross = gross_cap - current_gross
        if available_gross <= 0:
            reject("gross_exposure_limit")
            continue

        quantity = portfolio_quantity_for_limits(
            available_risk, risk_per_unit, available_gross, entry_price
        )
        if quantity <= 0:
            reject("position_too_small")
            continue
        scale = quantity / original_quantity

        scaled_trade = dict(candidate)
        for field in (
            "gross_pnl_usdt", "estimated_fees_usdt", "funding_fee_usdt",
            "net_pnl_usdt", "actual_initial_risk_usdt"
        ):
            if field in scaled_trade:
                scaled_trade[field] = round(float(scaled_trade[field]) * scale, 8)
        scaled_trade["quantity"] = round(quantity, 10)
        scaled_trade["actual_initial_risk_usdt"] = round(quantity * risk_per_unit, 8)
        scaled_trade["r_multiple"] = round(
            scaled_trade["net_pnl_usdt"] / scaled_trade["actual_initial_risk_usdt"], 6
        ) if scaled_trade["actual_initial_risk_usdt"] else 0.0
        scaled_trade["portfolio_scale"] = round(scale, 8)
        scaled_trade["portfolio_notional_usdt"] = round(quantity * entry_price, 8)
        scaled_trade.pop("daily_realized_pnl_after_trade_usdt", None)
        scaled_trade.pop("daily_loss_guard_triggered", None)

        open_positions.append({
            "exit_dt": exit_dt,
            "net_pnl_usdt": float(scaled_trade["net_pnl_usdt"]),
            "risk_usdt": float(scaled_trade["actual_initial_risk_usdt"]),
            "gross_exposure_usdt": float(scaled_trade["portfolio_notional_usdt"]),
            "asset": asset,
        })
        accepted.append(scaled_trade)
        decisions.append({
            "profile": candidate.get("profile"),
            "market": candidate.get("market"),
            "symbol": candidate.get("symbol"),
            "direction": candidate.get("direction"),
            "signal_quality": candidate.get("signal_quality"),
            "signal_quality_score": candidate.get("signal_quality_score"),
            "entry_time": candidate.get("entry_time"),
            "exit_time": candidate.get("exit_time"),
            "accepted": True,
            "rejection_reason": "",
            "portfolio_scale": round(scale, 8),
            "quantity": round(quantity, 10),
            "actual_initial_risk_usdt": round(quantity * risk_per_unit, 8),
            "portfolio_notional_usdt": round(quantity * entry_price, 8),
            "gross_pnl_usdt": scaled_trade.get("gross_pnl_usdt"),
            "estimated_fees_usdt": scaled_trade.get("estimated_fees_usdt"),
            "funding_fee_usdt": scaled_trade.get("funding_fee_usdt"),
            "net_pnl_usdt": scaled_trade.get("net_pnl_usdt"),
            "r_multiple": scaled_trade.get("r_multiple"),
            "exit_reason": scaled_trade.get("exit_reason"),
            "holding_hours": scaled_trade.get("holding_hours"),
        })
        max_open_positions_seen = max(max_open_positions_seen, len(open_positions))
        max_open_risk_usdt = max(
            max_open_risk_usdt,
            sum(position["risk_usdt"] for position in open_positions)
        )
        max_gross_exposure_usdt = max(
            max_gross_exposure_usdt,
            sum(position["gross_exposure_usdt"] for position in open_positions)
        )

    close_due(datetime.max.replace(tzinfo=timezone.utc), force=True)
    accepted.sort(key=lambda trade: parse_utc(trade["exit_time"]))
    metrics = summarize_trades(accepted)
    metrics.update({
        "starting_capital_usdt": round(starting_capital, 6),
        "ending_equity_usdt": round(equity, 6),
        "net_pnl_usdt": round(equity - starting_capital, 6),
        "return_pct": round((equity / starting_capital - 1.0) * 100.0, 4) if starting_capital else None,
        "max_drawdown_usdt": round(max_drawdown_usdt, 6),
        "max_drawdown_pct_of_peak": round(
            max_drawdown_usdt / peak_equity * 100.0, 4
        ) if peak_equity else None,
        "candidate_trades": len(candidates),
        "accepted_trades": len(accepted),
        "rejected_trades": sum(skipped.values()),
        "skipped": skipped,
        "max_concurrent_positions_seen": max_open_positions_seen,
        "max_open_risk_usdt": round(max_open_risk_usdt, 6),
        "max_gross_exposure_usdt": round(max_gross_exposure_usdt, 6),
    })

    monthly = {}
    for trade in accepted:
        month = parse_utc(trade["exit_time"]).strftime("%Y-%m")
        monthly.setdefault(month, []).append(trade)
    monthly_breakdown = {
        month: summarize_trades(trades)
        for month, trades in sorted(monthly.items())
    }
    settings = {
        "risk_per_trade_pct": risk_pct,
        "max_concurrent_positions": max_concurrent,
        "max_open_risk_pct": max_open_risk_pct,
        "max_gross_exposure_pct": max_gross_exposure_pct,
        "planning_max_leverage": max_leverage,
        "daily_loss_limit_pct": daily_loss_pct,
        "same_asset_across_markets": "only one open position per base asset; spot preferred for same-time long candidates",
    }
    return {
        "metrics": metrics,
        "trades": accepted,
        "decisions": decisions,
        "monthly_breakdown": monthly_breakdown,
        "settings": settings,
    }


def aggregate_profile_results(reports, period="out_of_sample"):
    """Aggregate independent symbol/market trades; explicitly not a portfolio simulation."""
    aggregates = []
    profiles = sorted({item["profile"] for item in reports})
    for profile in profiles:
        trades = []
        for item in reports:
            if item["profile"] == profile:
                trades.extend(item.get(f"{period}_trades", []))
        trades.sort(key=lambda trade: trade["exit_time"])
        aggregates.append({
            "profile": profile,
            "period": period,
            **summarize_trades(trades),
            "scope": "Independent per-symbol/per-market simulations; not combined portfolio equity or concurrent-position accounting."
        })
    return aggregates


def run_backtest(cfg, symbols=None, markets=None, days=None):
    bt_cfg = cfg.get("backtest", {})
    symbols = symbols or bt_cfg.get("symbols", ["BTC", "ETH", "BNB", "SOL", "XRP"])
    markets = markets or bt_cfg.get("markets", ["SPOT", "FUTURES"])
    days = int(days or bt_cfg.get("history_days", 30))
    if days < 3 or days > 180:
        raise ValueError("Backtest history days must be between 3 and 180")

    fee_rate_pct = float(bt_cfg.get("fee_rate_pct", 0.06))
    slippage_pct = float(bt_cfg.get("slippage_pct", 0.02))
    if fee_rate_pct < 0 or slippage_pct < 0:
        raise ValueError("Fee and slippage assumptions cannot be negative")

    limit15 = days * 96 + 60
    limit1h = days * 24 + 60
    limit4h = days * 6 + 60
    limit5m = days * 288 + 60
    reports = []
    price_action_reports = []
    price_action_portfolio_candidates = []
    strategy_lab_reports = []
    strategy_lab_portfolio_candidates = {
        "liquidity_sweep": [], "trend_pullback": [],
        "range_reversion": [], "volatility_expansion": [],
    }
    errors = []
    alert_cfg = cfg.get("telegram", {})
    alert_profile = str(alert_cfg.get("alert_profile", "regime_aware"))
    minimum_quality = str(alert_cfg.get("minimum_signal_quality", "MEDIUM"))
    portfolio_candidates = []

    for market in markets:
        if market not in ("SPOT", "FUTURES"):
            errors.append(f"Unsupported market skipped: {market}")
            continue
        for symbol in symbols:
            symbol = str(symbol).upper().replace("/USDT", "").replace("USDT", "").strip()
            if not symbol:
                continue
            try:
                print(f"[BACKTEST] Loading {market} {symbol} history...", flush=True)
                raw15 = fetch_history(market, symbol, "15m", limit15, cfg)
                raw1h = fetch_history(market, symbol, "1h", limit1h, cfg)
                raw5m = fetch_history(market, symbol, "5m", limit5m, cfg)
                raw4h = fetch_history(market, symbol, "4h", limit4h, cfg)
                df15 = agent.calculate_indicators(raw15)
                df1h = agent.calculate_indicators(raw1h)
                df5m = agent.calculate_indicators(raw5m)
                df4h = agent.calculate_indicators(raw4h)
                history_start = df15["time"].iloc[0]
                history_end = df15["time"].iloc[-1]
                actual_history_days = (history_end - history_start).total_seconds() / 86400.0
                print(
                    f"[BACKTEST] {market} {symbol}: {len(df15)} x 15m candles; "
                    f"{actual_history_days:.1f} days loaded",
                    flush=True
                )
                funding_rates = []
                if market == "FUTURES":
                    start_funding_ms = int(df15["time"].iloc[0].value // 1_000_000)
                    end_funding_ms = int(df15["time"].iloc[-1].value // 1_000_000) + 900_000
                    funding_rates = fetch_funding_history(
                        symbol, start_funding_ms, end_funding_ms, cfg
                    )
                    if not funding_rates:
                        raise ValueError(f"No historical WEEX funding records returned for {symbol}; refusing to report funding-adjusted results")
                split = int(len(df15) * 0.70)
                if split <= 60 or len(df15) - split < 60:
                    raise ValueError("Not enough candles for a 70/30 chronological split")

                pa_in_sample = simulate_price_action_period(
                    market, df15, df1h, df5m, df4h, cfg, 40, split,
                    fee_rate_pct, slippage_pct, funding_rates
                )
                pa_out_of_sample = simulate_price_action_period(
                    market, df15, df1h, df5m, df4h, cfg, split, len(df15),
                    fee_rate_pct, slippage_pct, funding_rates
                )
                for trade in pa_in_sample + pa_out_of_sample:
                    trade["market"] = market
                    trade["symbol"] = f"{symbol}/USDT"
                price_action_reports.append({
                    "market": market,
                    "symbol": f"{symbol}/USDT",
                    "candles_5m": len(df5m),
                    "in_sample": summarize_trades(pa_in_sample),
                    "out_of_sample": summarize_trades(pa_out_of_sample),
                    "in_sample_trades": pa_in_sample,
                    "out_of_sample_trades": pa_out_of_sample,
                })
                for trade in pa_out_of_sample:
                    price_action_portfolio_candidates.append(dict(trade))

                # Four independent candidates share the same replay assumptions,
                # but each receives its own isolated OOS portfolio and report.
                lab_cfg = cfg.get("strategy_lab", {})
                lab_candidates = [
                    ("liquidity_sweep", evaluate_liquidity_sweep),
                    ("trend_pullback", evaluate_trend_pullback),
                    ("range_reversion", evaluate_range_reversion),
                    ("volatility_expansion", evaluate_volatility_expansion),
                ]
                if lab_cfg.get("enabled", True):
                    for strategy_id, evaluator in lab_candidates:
                        candidate_cfg = lab_cfg.get(strategy_id, {})
                        in_trades = simulate_price_action_period(
                            market, df15, df1h, df5m, df4h, cfg, 40, split,
                            fee_rate_pct, slippage_pct, funding_rates,
                            setup_evaluator=evaluator, setup_cfg_override=candidate_cfg,
                            strategy_name=strategy_id
                        )
                        out_trades = simulate_price_action_period(
                            market, df15, df1h, df5m, df4h, cfg, split, len(df15),
                            fee_rate_pct, slippage_pct, funding_rates,
                            setup_evaluator=evaluator, setup_cfg_override=candidate_cfg,
                            strategy_name=strategy_id
                        )
                        for trade in in_trades + out_trades:
                            trade["market"] = market
                            trade["symbol"] = f"{symbol}/USDT"
                        strategy_lab_reports.append({
                            "strategy_id": strategy_id, "market": market,
                            "symbol": f"{symbol}/USDT",
                            "in_sample": summarize_trades(in_trades),
                            "out_of_sample": summarize_trades(out_trades),
                            "in_sample_trades": in_trades,
                            "out_of_sample_trades": out_trades,
                        })
                        strategy_lab_portfolio_candidates[strategy_id].extend(
                            dict(trade) for trade in out_trades
                        )

                for profile_name, profile_cfg in agent.strategy_profiles(cfg):
                    in_sample_trades = simulate_period(
                        market, df15, df1h, df4h, profile_cfg, 60, split,
                        fee_rate_pct, slippage_pct, funding_rates
                    )
                    test_trades = simulate_period(
                        market, df15, df1h, df4h, profile_cfg, split, len(df15),
                        fee_rate_pct, slippage_pct, funding_rates
                    )
                    if profile_name == alert_profile:
                        alert_filtered_trades = simulate_period(
                            market, df15, df1h, df4h, profile_cfg, split, len(df15),
                            fee_rate_pct, slippage_pct, funding_rates,
                            minimum_quality=minimum_quality,
                            daily_loss_guard_enabled=False
                        )
                        portfolio_candidates.extend(alert_filtered_trades)
                        for trade in alert_filtered_trades:
                            trade["profile"] = profile_name
                            trade["market"] = market
                            trade["symbol"] = f"{symbol}/USDT"
                    else:
                        alert_filtered_trades = []

                    indicator_sensitivity = []
                    for threshold in (3, 4, 5):
                        filtered = simulate_period(
                            market, df15, df1h, df4h, profile_cfg, split, len(df15),
                            fee_rate_pct, slippage_pct, funding_rates,
                            minimum_quality=None,
                            daily_loss_guard_enabled=False,
                            min_indicator_score=threshold
                        )
                        indicator_sensitivity.append({
                            "minimum_score": threshold,
                            "out_of": 6,
                            "metrics": summarize_trades(filtered),
                        })

                    if profile_name == alert_profile:
                        in_sample_diagnostics = diagnose_period(
                            market, df15, df1h, df4h, profile_cfg, 60, split
                        )
                        out_of_sample_diagnostics = diagnose_period(
                            market, df15, df1h, df4h, profile_cfg, split, len(df15)
                        )
                    else:
                        in_sample_diagnostics = None
                        out_of_sample_diagnostics = None

                    for trade in in_sample_trades + test_trades:
                        trade["profile"] = profile_name
                        trade["market"] = market
                        trade["symbol"] = f"{symbol}/USDT"
                    reports.append({
                        "profile": profile_name,
                        "profile_label_fa": profile_cfg["profile"]["label_fa"],
                        "market": market,
                        "symbol": f"{symbol}/USDT",
                        "candles_15m": len(df15),
                        "candles_1h": len(df1h),
                        "history_start_utc": history_start.isoformat(),
                        "history_end_utc": history_end.isoformat(),
                        "actual_history_days": round(actual_history_days, 2),
                        "funding_settlements_loaded": len(funding_rates) if market == "FUTURES" else 0,
                        "in_sample": summarize_trades(in_sample_trades),
                        "out_of_sample": summarize_trades(test_trades),
                        "in_sample_diagnostics": in_sample_diagnostics,
                        "out_of_sample_diagnostics": out_of_sample_diagnostics,
                        "alert_filtered_out_of_sample": summarize_trades(alert_filtered_trades) if profile_name == alert_profile else None,
                        "alert_filtered_candidate_trades": len(alert_filtered_trades) if profile_name == alert_profile else None,
                        "indicator_filter_sensitivity": indicator_sensitivity,
                        "in_sample_trades": in_sample_trades,
                        "out_of_sample_trades": test_trades,
                    })
            except Exception as exc:
                errors.append(f"{market} {symbol}: {exc}")

    alert_cfg = cfg.get("telegram", {})
    alert_profile = str(alert_cfg.get("alert_profile", "regime_aware"))
    minimum_quality = str(alert_cfg.get("minimum_signal_quality", "MEDIUM"))
    portfolio = simulate_portfolio(portfolio_candidates, cfg)
    price_action_portfolio = simulate_portfolio(price_action_portfolio_candidates, cfg)
    strategy_lab_portfolios = {
        strategy_id: simulate_portfolio(trades, cfg)
        for strategy_id, trades in strategy_lab_portfolio_candidates.items()
    }
    strategy_lab_oos = {
        strategy_id: summarize_trades([
            trade for item in strategy_lab_reports
            if item["strategy_id"] == strategy_id
            for trade in item["out_of_sample_trades"]
        ])
        for strategy_id in strategy_lab_portfolio_candidates
    }
    alert_filtered_summary = summarize_trades(portfolio_candidates)
    timestamp = datetime.now(timezone.utc)
    out_dir = os.path.join(agent.REPORT_DIR, "backtest")
    os.makedirs(out_dir, exist_ok=True)
    report = {
        "version": "1.6",
        "profiles_tested": ["strict", "balanced", "opportunity", "regime_aware"],
        "generated_at": timestamp.isoformat(),
        "method": "Closed 15m signal aligned with latest fully closed 1h context; profile-specific filters and regime routing; next-15m-open entry; stop-first intrabar handling; fees, slippage and historical futures funding included",
        "markets": markets,
        "symbols": symbols,
        "history_days_requested": days,
        "assumptions": {
            "fee_rate_pct_per_side": fee_rate_pct,
            "slippage_pct_per_side": slippage_pct,
            "max_holding_hours": float(bt_cfg.get("max_holding_hours", 24)),
            "same_bar_stop_and_target": "stop assumed first (conservative)",
            "entry_filters": cfg.get("entry_filters", {}),
            "price_action_replay": "Same deterministic closed-candle setup engine as scanner; 15m decision, latest fully closed 1h/4h structure and 5m trigger; next 15m open entry; shared stop-first, fee, slippage, funding and 24h max-hold assumptions.",
            "funding_fees_included_for_futures": True,
            "funding_source": "WEEX historical /capi/v3/market/fundingRate; actual settlement timestamps, rates and mark prices",
            "funding_fees_included_for_spot": False,
            "daily_loss_limit_pct_per_symbol_simulation": float(cfg["risk"].get("daily_loss_limit_pct", 3.0)),
            "daily_loss_guard_scope": "per-symbol guard in both baseline and price-action independent simulations; separate shared daily realized-loss guards in both portfolio simulations",
            "portfolio_correlation_or_concurrent_capital_constraints_included": True,
            "cross_asset_correlation_model_included": False,
            "mark_to_market_drawdown_and_liquidation_model_included": False,
            "historical_news_filter_included": False,
            "position_sizing": "shared starting capital, per-trade risk budget, max concurrent positions, shared gross-exposure cap and same-asset cross-market exclusion in the selected alert-profile portfolio simulation",
        },
        "results": reports,
        "profile_aggregates": aggregate_profile_results(reports, "out_of_sample"),
        "price_action_results": price_action_reports,
        "strategy_lab": {
            "status": "research_only_not_promoted",
            "comparison": {
                strategy_id: {
                    "out_of_sample": strategy_lab_oos[strategy_id],
                    "portfolio_simulation": {
                        "metrics": strategy_lab_portfolios[strategy_id]["metrics"],
                        "monthly_breakdown": strategy_lab_portfolios[strategy_id]["monthly_breakdown"],
                        "settings": strategy_lab_portfolios[strategy_id]["settings"],
                    },
                } for strategy_id in strategy_lab_portfolios
            },
            "results": strategy_lab_reports,
            "methodology": "Each candidate is backtested independently on identical assets, periods, fills, fees, slippage, funding and risk constraints. Portfolios are isolated by strategy; do not combine candidate results."
        },
        "price_action_out_of_sample": summarize_trades([
            trade for item in price_action_reports for trade in item["out_of_sample_trades"]
        ]),
        "price_action_portfolio_simulation": {
            "metrics": price_action_portfolio["metrics"],
            "monthly_breakdown": price_action_portfolio["monthly_breakdown"],
            "settings": price_action_portfolio["settings"],
            "scope": "Separate shared-capital portfolio simulation for price-action-only candidates."
        },
        "alert_path_validation": {
            "profile": alert_profile,
            "timeframe": "15m primary setup only",
            "minimum_signal_quality": minimum_quality,
            "independent_candidate_summary": alert_filtered_summary,
            "scope": "Quality-gated candidates matching the configured profile and minimum heuristic grade; before shared portfolio constraints."
        },
        "portfolio_simulation": {
            "profile": alert_profile,
            "timeframe": "15m primary setup only; secondary 5m alerts are not included",
            "minimum_signal_quality": minimum_quality,
            "metrics": portfolio["metrics"],
            "monthly_breakdown": portfolio["monthly_breakdown"],
            "settings": portfolio["settings"],
            "scope": "One shared configured capital pool with chronological entries/exits, concurrent-position cap, gross-exposure cap, same-base-asset exclusion across Spot/Futures and shared realized daily-loss limit. No cross-asset correlation, mark-to-market or liquidation model."
        },
        "errors": errors,
        "warning": "Research estimate only. A 70/30 chronological split is not proof of future profitability. Price-action replay uses the same closed-candle scanner engine but remains heuristic; order-block output is contextual candidate metadata, not proof of a valid institutional order block. Point-in-time news filtering is not included. Verify actual exchange fees, funding, slippage and contract rules.",
    }

    stamp = timestamp.strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join(out_dir, f"weex_backtest_{stamp}.json")
    csv_path = os.path.join(out_dir, f"weex_backtest_trades_{stamp}.csv")
    portfolio_csv_path = os.path.join(out_dir, f"weex_backtest_portfolio_{stamp}.csv")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, ensure_ascii=False)

    columns = [
        "profile", "market", "symbol", "period", "direction", "setup_type", "setup_reason",
        "structure_1h", "structure_4h", "order_block_candidate", "signal_time", "entry_time",
        "exit_time", "entry_price", "exit_price", "stop_loss", "take_profit",
        "indicator_confirmation_score", "indicator_confirmation_out_of", "indicator_confirmation_label",
        "quantity", "actual_initial_risk_usdt", "gross_pnl_usdt",
        "estimated_fees_usdt", "funding_fee_usdt", "net_pnl_usdt", "daily_realized_pnl_after_trade_usdt", "daily_loss_guard_triggered", "market_regime", "r_multiple",
        "exit_reason", "holding_hours"
    ]
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for result in reports:
            for period in ("in_sample", "out_of_sample"):
                for trade in result[f"{period}_trades"]:
                    writer.writerow({
                        "market": result["market"],
                        "symbol": result["symbol"],
                        "period": period,
                        **trade
                    })
        for result in price_action_reports:
            for period in ("in_sample", "out_of_sample"):
                for trade in result[f"{period}_trades"]:
                    writer.writerow({
                        "profile": "price_action",
                        "market": result["market"],
                        "symbol": result["symbol"],
                        "period": period,
                        **trade
                    })
        for result in strategy_lab_reports:
            for period in ("in_sample", "out_of_sample"):
                for trade in result[f"{period}_trades"]:
                    writer.writerow({
                        "profile": result["strategy_id"],
                        "market": result["market"],
                        "symbol": result["symbol"],
                        "period": period,
                        **trade
                    })

    with open(portfolio_csv_path, "w", newline="", encoding="utf-8-sig") as handle:
        portfolio_columns = [
            "profile", "market", "symbol", "direction", "signal_quality",
            "signal_quality_score", "indicator_confirmation_score",
            "indicator_confirmation_out_of", "indicator_confirmation_label",
            "entry_time", "exit_time", "accepted",
            "rejection_reason", "portfolio_scale", "quantity",
            "actual_initial_risk_usdt", "portfolio_notional_usdt",
            "gross_pnl_usdt", "estimated_fees_usdt", "funding_fee_usdt",
            "net_pnl_usdt", "r_multiple", "exit_reason", "holding_hours"
        ]
        writer = csv.DictWriter(handle, fieldnames=portfolio_columns, extrasaction="ignore")
        writer.writeheader()
        for decision in portfolio["decisions"]:
            writer.writerow(decision)
        for decision in price_action_portfolio["decisions"]:
            writer.writerow(decision)
        for strategy_portfolio in strategy_lab_portfolios.values():
            for decision in strategy_portfolio["decisions"]:
                writer.writerow(decision)

    report["json_report"] = json_path
    report["csv_report"] = csv_path
    report["portfolio_csv_report"] = portfolio_csv_path
    # Rewrite JSON to include its own report paths.
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, ensure_ascii=False)

    return report


def main():
    parser = argparse.ArgumentParser(description="WEEX strategy research backtest")
    parser.add_argument("--days", type=int, default=None, help="Historical lookback (3-180 days)")
    parser.add_argument("--symbols", nargs="+", default=None, help="Base symbols, e.g. BTC ETH")
    parser.add_argument("--markets", nargs="+", choices=["SPOT", "FUTURES"], default=None)
    args = parser.parse_args()

    cfg = agent.load_config()
    report = run_backtest(cfg, symbols=args.symbols, markets=args.markets, days=args.days)
    print("=" * 64)
    print("WEEX HISTORICAL BACKTEST COMPLETED")
    print("History days:", report["history_days_requested"])
    print("Successful symbol/market tests:", len(report["results"]))
    print("Errors:", len(report["errors"]))
    for item in report["results"]:
        print(
            item["market"], item["symbol"],
            "OOS trades:", item["out_of_sample"]["trades"],
            "OOS win rate:", item["out_of_sample"]["win_rate_pct"],
            "OOS expectancy (R):", item["out_of_sample"]["expectancy_r"],
            "OOS profit factor:", item["out_of_sample"]["profit_factor"],
            "OOS max DD (R):", item["out_of_sample"]["max_drawdown_r"]
        )
    print("Price-action OOS:", json.dumps(report.get("price_action_out_of_sample", {}), ensure_ascii=False))
    print("Strategy-lab comparison:", json.dumps(report.get("strategy_lab", {}).get("comparison", {}), ensure_ascii=False))
    print("Price-action portfolio:", json.dumps(report.get("price_action_portfolio_simulation", {}).get("metrics", {}), ensure_ascii=False))
    print("JSON:", report["json_report"])
    print("CSV:", report["csv_report"])
    print("Portfolio simulation:", json.dumps(report.get("portfolio_simulation", {}).get("metrics", {}), ensure_ascii=False))
    print("Portfolio CSV:", report.get("portfolio_csv_report"))
    if report["errors"]:
        print("Warnings/errors:")
        for error in report["errors"]:
            print("-", error)
        raise SystemExit("Backtest failed closed: one or more symbol/market histories were incomplete.")
    if not report["results"]:
        raise SystemExit("Backtest failed closed: no successful symbol/market tests were produced.")


if __name__ == "__main__":
    main()
