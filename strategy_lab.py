"""Independent strategy-lab candidates.

Liquidity sweep/reclaim is deliberately isolated from the legacy V6 signal stack.
Only closed candles supplied by the caller are inspected. The replay engine must
enter on the next 15m open; this module never places orders.
"""
from __future__ import annotations

import math


def _num(row, key, default=0.0):
    try:
        value = float(row.get(key, default))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def _confirmed_pivots(rows, kind, left, right):
    key = "high" if kind == "high" else "low"
    pivots = []
    # The right-hand confirmation bars must already exist in the supplied data.
    for i in range(left, len(rows) - right):
        values = [_num(item, key) for item in rows[i-left:i+right+1]]
        value = _num(rows[i], key)
        if values.count(value) == 1 and value == (max(values) if kind == "high" else min(values)):
            pivots.append({"index": i, "price": value})
    return pivots


def _atr(rows, period=14):
    values = []
    for i in range(max(1, len(rows) - period), len(rows)):
        current = rows[i]
        previous_close = _num(rows[i-1], "close")
        high, low = _num(current, "high"), _num(current, "low")
        values.append(max(high-low, abs(high-previous_close), abs(low-previous_close)))
    return sum(values) / len(values) if values else 0.0


def _candle_confirmed(row, previous, direction, min_body_ratio, close_location):
    o, h, low, c = (_num(row, k) for k in ("open", "high", "low", "close"))
    po, pc = _num(previous, "open"), _num(previous, "close")
    span = max(h-low, 1e-12)
    body_ratio = abs(c-o) / span
    location = (c-low) / span
    engulf = (
        c > o and pc < po and min(o,c) <= min(po,pc) and max(o,c) >= max(po,pc)
        if direction == "LONG" else
        c < o and pc > po and min(o,c) <= min(po,pc) and max(o,c) >= max(po,pc)
    )
    directional_close = (
        c > o and location >= close_location
        if direction == "LONG" else
        c < o and location <= 1.0-close_location
    )
    return engulf or (directional_close and body_ratio >= min_body_ratio), body_ratio, location


def _structure(rows, left, right):
    highs = _confirmed_pivots(rows, "high", left, right)
    lows = _confirmed_pivots(rows, "low", left, right)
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


def evaluate_liquidity_sweep(rows_15m, rows_1h=None, rows_5m=None, rows_4h=None, cfg=None):
    """Return a sweep/reclaim setup or WAIT; inputs contain closed candles only."""
    cfg = cfg or {}
    rows = [] if rows_15m is None else list(
        rows_15m.to_dict("records") if hasattr(rows_15m, "to_dict") else rows_15m
    )
    rows_1h = [] if rows_1h is None else list(
        rows_1h.to_dict("records") if hasattr(rows_1h, "to_dict") else rows_1h
    )
    rows_4h = [] if rows_4h is None else list(
        rows_4h.to_dict("records") if hasattr(rows_4h, "to_dict") else rows_4h
    )
    left = int(cfg.get("swing_left", 3))
    right = int(cfg.get("swing_right", 3))
    lookback = int(cfg.get("level_lookback_bars", 48))
    if len(rows) < max(30, left + right + 16):
        return {"ready": False, "direction": "WAIT", "reason": "insufficient_closed_history"}

    current = rows[-1]
    previous = rows[-2]
    atr = _num(current, "ATR", _num(current, "atr"))
    if atr <= 0:
        atr = _atr(rows)
    if atr <= 0:
        return {"ready": True, "direction": "WAIT", "reason": "atr_unavailable"}

    highs = _confirmed_pivots(rows[:-1], "high", left, right)
    lows = _confirmed_pivots(rows[:-1], "low", left, right)
    cutoff = len(rows) - 1 - lookback
    highs = [p for p in highs if p["index"] >= max(left, cutoff)]
    lows = [p for p in lows if p["index"] >= max(left, cutoff)]
    if not highs or not lows:
        return {"ready": True, "direction": "WAIT", "reason": "no_confirmed_liquidity_level"}

    min_depth = float(cfg.get("min_sweep_depth_atr", 0.05)) * atr
    max_depth = float(cfg.get("max_sweep_depth_atr", 0.80)) * atr
    reclaim_buffer = float(cfg.get("reclaim_buffer_atr", 0.02)) * atr
    min_body = float(cfg.get("min_rejection_body_ratio", 0.20))
    close_loc = float(cfg.get("close_location_min", 0.65))
    candidates = []

    for direction, pivots in (("LONG", lows), ("SHORT", highs)):
        # Most recent confirmed levels are evaluated first; a valid reclaim must
        # sweep the level and close back through it on this fully closed candle.
        for pivot in reversed(pivots[-8:]):
            level = float(pivot["price"])
            if direction == "LONG":
                depth = level - _num(current, "low")
                reclaimed = _num(current, "close") >= level + reclaim_buffer
            else:
                depth = _num(current, "high") - level
                reclaimed = _num(current, "close") <= level - reclaim_buffer
            if not (min_depth <= depth <= max_depth and reclaimed):
                continue
            confirmed, body_ratio, location = _candle_confirmed(
                current, previous, direction, min_body, close_loc
            )
            if not confirmed:
                continue
            candidates.append({
                "direction": direction, "level": level, "sweep_extreme": (
                    _num(current, "low") if direction == "LONG" else _num(current, "high")
                ), "sweep_depth_atr": round(depth / atr, 4),
                "rejection_body_ratio": round(body_ratio, 4),
                "close_location": round(location, 4),
                "level_index": pivot["index"], "setup": "liquidity_sweep_reclaim",
            })
            break

    if not candidates:
        return {"ready": True, "direction": "WAIT", "reason": "no_confirmed_sweep_reclaim"}

    setup = candidates[0]
    direction = setup["direction"]
    entry = _num(current, "close")
    stop_buffer = float(cfg.get("stop_buffer_atr", 0.15)) * atr
    stop = setup["sweep_extreme"] - stop_buffer if direction == "LONG" else setup["sweep_extreme"] + stop_buffer
    risk = abs(entry-stop)
    min_stop = float(cfg.get("min_stop_atr", 0.35)) * atr
    max_stop = float(cfg.get("max_stop_atr", 2.50)) * atr
    if (direction == "LONG" and not stop < setup["level"] < entry) or (
        direction == "SHORT" and not entry < setup["level"] < stop
    ):
        return {"ready": True, "direction": "WAIT", "reason": "invalid_sweep_stop", "setup": setup}
    if risk < min_stop or risk > max_stop:
        return {"ready": True, "direction": "WAIT", "reason": "stop_distance_out_of_bounds", "setup": setup}

    rr = float(cfg.get("risk_reward_ratio", 2.0))
    target = entry + risk*rr if direction == "LONG" else entry-risk*rr
    return {
        "ready": True, "direction": direction,
        "reason": "closed_candle_liquidity_sweep_and_reclaim",
        "setup": setup, "structure_1h": _structure(rows_1h, left, right) if rows_1h else "not_provided",
        "structure_4h": _structure(rows_4h, left, right) if rows_4h else "not_provided",
        "entry_reference": entry, "stop_reference": stop, "target_reference": target,
        "risk_reward": rr, "requires_manual_execution": True,
        "note": "Research candidate only; enter no earlier than the next candle open.",
    }
