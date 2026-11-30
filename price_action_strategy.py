"""Rule-based, closed-candle price-action setup engine.

The first version deliberately trades only a confirmed break-and-retest setup:
15m structure break + pullback/retest + rejection candle, aligned with 1h
market structure and optionally vetoed by 4h / confirmed by 5m. It is research
only; it does not place orders and does not infer a profitable edge.
"""
from __future__ import annotations

import math


def _v(row, key, default=0.0):
    try:
        value = float(row.get(key, default))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def _pivots(rows, kind, left=3, right=3):
    key = "high" if kind == "high" else "low"
    out = []
    for i in range(left, len(rows) - right):
        vals = [_v(x, key) for x in rows[i-left:i+right+1]]
        value = _v(rows[i], key)
        if vals.count(value) == 1 and value == (max(vals) if kind == "high" else min(vals)):
            out.append({"index": i, "price": value})
    return out


def _structure(rows, left=3, right=3):
    if len(rows) < left + right + 12:
        return "unknown"
    highs = _pivots(rows, "high", left, right)
    lows = _pivots(rows, "low", left, right)
    if len(highs) < 2 or len(lows) < 2:
        return "unknown"
    hh = highs[-1]["price"] > highs[-2]["price"]
    hl = lows[-1]["price"] > lows[-2]["price"]
    lh = highs[-1]["price"] < highs[-2]["price"]
    ll = lows[-1]["price"] < lows[-2]["price"]
    if hh and hl:
        return "uptrend"
    if lh and ll:
        return "downtrend"
    return "range_or_transition"


def _candle_confirmation(row, previous, direction):
    o, h, low, c = (_v(row, k) for k in ("open", "high", "low", "close"))
    po, pc = _v(previous, "open"), _v(previous, "close")
    span = max(h - low, 1e-12)
    body = abs(c - o)
    lower = min(o, c) - low
    upper = h - max(o, c)
    if direction == "LONG":
        engulf = c > o and pc < po and min(o, c) <= min(po, pc) and max(o, c) >= max(po, pc)
        rejection = c > o and lower >= max(body * 1.5, span * 0.35) and c >= low + span * 0.60
        return engulf or rejection or (c > o and c >= low + span * 0.80 and body / span >= 0.55)
    engulf = c < o and pc > po and min(o, c) <= min(po, pc) and max(o, c) >= max(po, pc)
    rejection = c < o and upper >= max(body * 1.5, span * 0.35) and c <= low + span * 0.40
    return engulf or rejection or (c < o and c <= low + span * 0.20 and body / span >= 0.55)


def _find_break_retest(rows, cfg):
    left = int(cfg.get("swing_left", 3))
    right = int(cfg.get("swing_right", 3))
    if len(rows) < 40:
        return None
    highs = _pivots(rows[:-right], "high", left, right)
    lows = _pivots(rows[:-right], "low", left, right)
    if not highs or not lows:
        return None
    current = len(rows) - 1
    atr = _v(rows[-1], "atr", _v(rows[-1], "ATR"))
    if atr <= 0:
        recent_ranges = [max(_v(x, "high") - _v(x, "low"), 0.0) for x in rows[-15:]]
        atr = sum(recent_ranges) / max(len(recent_ranges), 1)
    if atr <= 0:
        return None
    tolerance_atr = float(cfg.get("retest_tolerance_atr", 0.30))
    max_age = int(cfg.get("break_max_age_bars", 12))
    search_start = max(1, current - max_age)
    candidates = []
    # Only use pivots confirmed before the breakout candle.
    for direction, pivots, key in (("LONG", highs, "high"), ("SHORT", lows, "low")):
        for pivot in pivots:
            level = pivot["price"]
            for break_i in range(max(search_start, pivot["index"] + right + 1), current):
                prior_close = _v(rows[break_i - 1], "close")
                break_close = _v(rows[break_i], "close")
                crossed = prior_close <= level and break_close > level if direction == "LONG" else prior_close >= level and break_close < level
                if not crossed:
                    continue
                # A retest must occur after the break and before the final closed candle.
                retest_slice = rows[break_i + 1:current]
                if not retest_slice:
                    continue
                retest = any(
                    _v(x, "low" if direction == "LONG" else "high") <= level + atr * tolerance_atr
                    and _v(x, "high" if direction == "LONG" else "low") >= level - atr * tolerance_atr
                    for x in retest_slice
                )
                if not retest:
                    continue
                close = _v(rows[-1], "close")
                held = close > level if direction == "LONG" else close < level
                confirmed = _candle_confirmation(rows[-1], rows[-2], direction)
                if held and confirmed:
                    candidates.append({
                        "direction": direction, "level": level, "break_index": break_i,
                        "age_bars": current - break_i, "atr": atr,
                        "setup": "break_retest_rejection"
                    })
    if not candidates:
        return None
    return max(candidates, key=lambda x: x["break_index"])


def _order_block(rows, setup, cfg):
    """Find the last opposite candle before a displacement through the broken level."""
    if not setup:
        return None
    direction = setup["direction"]
    start = max(0, setup["break_index"] - int(cfg.get("order_block_lookback", 8)))
    for i in range(setup["break_index"] - 1, start - 1, -1):
        row = rows[i]
        o, c = _v(row, "open"), _v(row, "close")
        opposite = c < o if direction == "LONG" else c > o
        if not opposite:
            continue
        zone_low = _v(row, "low")
        zone_high = _v(row, "high")
        # A valid zone must be near the retested broken level.
        level = setup["level"]
        if zone_low - setup["atr"] * 0.5 <= level <= zone_high + setup["atr"] * 0.5:
            return {"low": zone_low, "high": zone_high, "source_index": i,
                    "status": "candidate_retest_context"}
    return None


def evaluate_price_action_setup(rows_15m, rows_1h=None, rows_5m=None, rows_4h=None, cfg=None):
    """Return a conservative 15m break/retest setup or WAIT, using closed candles only."""
    cfg = cfg or {}
    # Accept both ordinary candle lists and pandas DataFrames without
    # evaluating a DataFrame's ambiguous truth value.
    rows_15m = [] if rows_15m is None else list(rows_15m.to_dict("records") if hasattr(rows_15m, "to_dict") else rows_15m)
    rows_1h = [] if rows_1h is None else list(rows_1h.to_dict("records") if hasattr(rows_1h, "to_dict") else rows_1h)
    rows_5m = [] if rows_5m is None else list(rows_5m.to_dict("records") if hasattr(rows_5m, "to_dict") else rows_5m)
    rows_4h = [] if rows_4h is None else list(rows_4h.to_dict("records") if hasattr(rows_4h, "to_dict") else rows_4h)
    if len(rows_15m) < 40 or len(rows_1h) < 30:
        return {"ready": False, "direction": "WAIT", "reason": "insufficient_closed_history"}
    left, right = int(cfg.get("swing_left", 3)), int(cfg.get("swing_right", 3))
    trend_1h = _structure(rows_1h, left, right)
    trend_4h = _structure(rows_4h, left, right) if rows_4h else "not_provided"
    setup = _find_break_retest(rows_15m, cfg)
    if not setup:
        return {"ready": True, "direction": "WAIT", "reason": "no_confirmed_15m_break_retest",
                "structure_1h": trend_1h, "structure_4h": trend_4h}
    direction = setup["direction"]
    required_trend = "uptrend" if direction == "LONG" else "downtrend"
    if trend_1h != required_trend:
        return {"ready": True, "direction": "WAIT", "reason": "1h_structure_not_aligned",
                "candidate_direction": direction, "structure_1h": trend_1h,
                "structure_4h": trend_4h, "setup": setup}
    if cfg.get("veto_opposed_4h", True) and trend_4h in ("uptrend", "downtrend"):
        if trend_4h != required_trend:
            return {"ready": True, "direction": "WAIT", "reason": "4h_structure_veto",
                    "candidate_direction": direction, "structure_1h": trend_1h,
                    "structure_4h": trend_4h, "setup": setup}
    if rows_5m and len(rows_5m) >= 3:
        if not _candle_confirmation(rows_5m[-1], rows_5m[-2], direction):
            return {"ready": True, "direction": "WAIT", "reason": "5m_trigger_not_confirmed",
                    "candidate_direction": direction, "structure_1h": trend_1h,
                    "structure_4h": trend_4h, "setup": setup}
    entry = _v(rows_15m[-1], "close")
    recent_lows = [_v(x, "low") for x in rows_15m[-4:]]
    recent_highs = [_v(x, "high") for x in rows_15m[-4:]]
    buffer = setup["atr"] * float(cfg.get("stop_buffer_atr", 0.15))
    stop = min(recent_lows) - buffer if direction == "LONG" else max(recent_highs) + buffer
    risk = abs(entry - stop)
    if risk <= 0:
        return {"ready": True, "direction": "WAIT", "reason": "invalid_stop_distance"}
    rr = float(cfg.get("risk_reward_ratio", 2.0))
    target = entry + risk * rr if direction == "LONG" else entry - risk * rr
    ob = _order_block(rows_15m, setup, cfg)
    return {
        "ready": True, "direction": direction, "reason": "confirmed_15m_break_retest_with_1h_alignment",
        "setup": setup, "order_block": ob, "structure_1h": trend_1h, "structure_4h": trend_4h,
        "entry_reference": entry, "stop_reference": stop, "target_reference": target,
        "risk_reward": rr, "requires_manual_execution": True,
        "note": "Research candidate only; validate fees, slippage, funding and out-of-sample expectancy."
    }
