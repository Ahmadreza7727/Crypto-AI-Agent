"""Deterministic, explainable price-action feature extraction.

This module detects candle anatomy, swing structure, basic chart formations,
trendline/channel interactions and Fibonacci retracement zones. It does not
claim visual certainty: pattern detections are candidates requiring context
and confirmation from a closed candle.
"""
from __future__ import annotations

import math
from typing import Any


def _num(value: Any, default: float = 0.0) -> float:
    try:
        x = float(value)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def candle_pattern(row: dict, previous: dict | None = None) -> list[dict]:
    """Classify candle shapes using range-normalized anatomy and context."""
    o, h, low, c = (_num(row.get(k)) for k in ("open", "high", "low", "close"))
    span = max(h - low, 1e-12)
    body = abs(c - o)
    upper, lower = h - max(o, c), min(o, c) - low
    body_pct, close_pos = body / span, (c - low) / span
    out = []

    if body_pct <= 0.10:
        out.append({"name": "doji", "type": "indecision", "strength": "shape_only"})
    if body_pct >= 0.88 and upper / span <= 0.06 and lower / span <= 0.06:
        out.append({"name": "marubozu_bullish" if c > o else "marubozu_bearish",
                    "type": "continuation_or_reversal", "strength": "shape_only"})
    if body_pct <= 0.35 and lower >= max(body * 2.0, span * 0.55) and upper <= span * 0.18:
        out.append({"name": "hammer" if close_pos >= 0.55 else "hanging_man_candidate",
                    "type": "potential_reversal", "strength": "needs_location"})
    if body_pct <= 0.35 and upper >= max(body * 2.0, span * 0.55) and lower <= span * 0.18:
        out.append({"name": "shooting_star" if close_pos <= 0.45 else "inverted_hammer_candidate",
                    "type": "potential_reversal", "strength": "needs_location"})
    if body_pct <= 0.30 and upper >= span * 0.25 and lower >= span * 0.25:
        out.append({"name": "spinning_top", "type": "indecision", "strength": "shape_only"})

    if previous:
        po, pc = _num(previous.get("open")), _num(previous.get("close"))
        prev_body = abs(pc - po)
        engulf = min(o, c) <= min(po, pc) and max(o, c) >= max(po, pc)
        if engulf and body > prev_body and ((c > o and pc < po) or (c < o and pc > po)):
            out.append({"name": "bullish_engulfing" if c > o else "bearish_engulfing",
                        "type": "potential_reversal", "strength": "needs_location"})
    return out


def _pivots(values: list[float], left: int, right: int, kind: str) -> list[dict]:
    found = []
    for i in range(left, len(values) - right):
        window = values[i-left:i+right+1]
        v = values[i]
        if kind == "high" and v == max(window) and window.count(v) == 1:
            found.append({"index": i, "price": v})
        elif kind == "low" and v == min(window) and window.count(v) == 1:
            found.append({"index": i, "price": v})
    return found


def _line_fit(pivots: list[dict], current_index: int, tolerance_pct: float) -> dict | None:
    if len(pivots) < 2:
        return None
    best = None
    for a in range(len(pivots) - 1):
        for b in range(a + 1, len(pivots)):
            p1, p2 = pivots[a], pivots[b]
            dx = p2["index"] - p1["index"]
            if dx <= 0:
                continue
            slope = (p2["price"] - p1["price"]) / dx
            intercept = p1["price"] - slope * p1["index"]
            touches = []
            for p in pivots:
                projected = slope * p["index"] + intercept
                if abs(p["price"] - projected) / max(abs(p["price"]), 1e-12) * 100 <= tolerance_pct:
                    touches.append(p["index"])
            if len(touches) < 2:
                continue
            candidate = {"slope": slope, "intercept": intercept, "touches": touches,
                         "touch_count": len(touches), "value_now": slope * current_index + intercept}
            if best is None or candidate["touch_count"] > best["touch_count"]:
                best = candidate
    return best


def analyze_price_action(rows: list[dict], cfg: dict | None = None) -> dict:
    """Analyze OHLCV history; input must contain closed candles in chronological order."""
    cfg = cfg or {}
    if len(rows) < 30:
        return {"ready": False, "reason": "at_least_30_closed_candles_required"}
    rows = rows[-300:]
    highs = [_num(r.get("high")) for r in rows]
    lows = [_num(r.get("low")) for r in rows]
    closes = [_num(r.get("close")) for r in rows]
    current = len(rows) - 1
    left = int(cfg.get("swing_left", 3))
    right = int(cfg.get("swing_right", 3))
    sh = _pivots(highs, left, right, "high")
    sl = _pivots(lows, left, right, "low")
    # Exclude pivots that have not yet been confirmed by right-hand candles.
    sh = [p for p in sh if p["index"] <= current - right]
    sl = [p for p in sl if p["index"] <= current - right]

    structure = "unknown"
    if len(sh) >= 2 and len(sl) >= 2:
        hh = sh[-1]["price"] > sh[-2]["price"]
        hl = sl[-1]["price"] > sl[-2]["price"]
        lh = sh[-1]["price"] < sh[-2]["price"]
        ll = sl[-1]["price"] < sl[-2]["price"]
        if hh and hl:
            structure = "uptrend"
        elif lh and ll:
            structure = "downtrend"
        elif not hh and not ll and (hl or lh):
            structure = "range_or_transition"

    prev_high = sh[-1]["price"] if sh else None
    prev_low = sl[-1]["price"] if sl else None
    close = closes[-1]
    bos = "bullish" if prev_high is not None and close > prev_high else (
        "bearish" if prev_low is not None and close < prev_low else None)
    prior_close = closes[-2]
    choch = None
    if structure == "downtrend" and bos == "bullish":
        choch = "bullish"
    elif structure == "uptrend" and bos == "bearish":
        choch = "bearish"

    candle_now = rows[-1]
    candle_prev = rows[-2]
    candles = candle_pattern(candle_now, candle_prev)
    support = sl[-5:]
    resistance = sh[-5:]
    tolerance = float(cfg.get("trendline_tolerance_pct", 0.25))
    support_line = _line_fit(sl[-8:], current, tolerance)
    resistance_line = _line_fit(sh[-8:], current, tolerance)

    third_touch = None
    for name, line in (("support", support_line), ("resistance", resistance_line)):
        if line and line["touch_count"] >= 3:
            level = line["value_now"]
            near = abs(close - level) / max(abs(level), 1e-12) * 100 <= float(cfg.get("touch_zone_pct", 0.35))
            if near:
                third_touch = {"line": name, "touch_count": line["touch_count"],
                               "level": level, "confirmation_required": True}

    # Fibonacci zone from the latest confirmed opposite swing pair.
    fib = None
    if sh and sl:
        high_p, low_p = sh[-1], sl[-1]
        if low_p["index"] < high_p["index"]:
            lo, hi, direction = low_p["price"], high_p["price"], "up_swing"
        else:
            lo, hi, direction = low_p["price"], high_p["price"], "down_swing"
        span = hi - lo
        if span > 0:
            fib = {"swing": direction, "levels": {
                str(level): (hi - span * level if direction == "up_swing" else lo + span * level)
                for level in (0.382, 0.5, 0.618, 0.786)
            }}

    # Heuristic range/spike classification from recent true ranges and net displacement.
    ranges = [max(_num(r.get("high")) - _num(r.get("low")), 0.0) for r in rows[-21:-1]]
    avg_range = sum(ranges) / max(len(ranges), 1)
    last_range = max(highs[-1] - lows[-1], 0.0)
    spike = avg_range > 0 and last_range >= avg_range * float(cfg.get("spike_range_multiple", 2.2))
    recent = closes[-20:]
    drift = abs(recent[-1] - recent[0]) / max(sum(recent) / len(recent), 1e-12) * 100
    range_pct = (max(highs[-20:]) - min(lows[-20:])) / max(sum(recent) / len(recent), 1e-12) * 100
    regime = "spike" if spike else ("range" if drift < 1.0 and range_pct < 3.0 else structure)

    # Basic compression/breakout candidates; no pattern is actionable without close confirmation.
    pattern_candidates = []
    if len(sh) >= 2 and len(sl) >= 2:
        h_slope = (sh[-1]["price"] - sh[-2]["price"]) / max(sh[-1]["index"] - sh[-2]["index"], 1)
        l_slope = (sl[-1]["price"] - sl[-2]["price"]) / max(sl[-1]["index"] - sl[-2]["index"], 1)
        if h_slope < 0 and l_slope > 0:
            pattern_candidates.append("symmetrical_triangle_candidate")
        elif h_slope < 0 and abs(l_slope) <= abs(h_slope) * 0.35:
            pattern_candidates.append("descending_triangle_candidate")
        elif l_slope > 0 and abs(h_slope) <= abs(l_slope) * 0.35:
            pattern_candidates.append("ascending_triangle_candidate")
        elif h_slope < 0 and l_slope < 0:
            pattern_candidates.append("falling_channel_or_flag_candidate")
        elif h_slope > 0 and l_slope > 0:
            pattern_candidates.append("rising_channel_or_flag_candidate")

    # Head-and-shoulders candidate from three confirmed peaks.
    if len(sh) >= 3:
        a, b, c = sh[-3:]
        shoulder_tol = float(cfg.get("shoulder_tolerance_pct", 2.0)) / 100
        if b["price"] > a["price"] and b["price"] > c["price"] and abs(a["price"]-c["price"]) / max(a["price"], c["price"]) <= shoulder_tol:
            pattern_candidates.append("head_and_shoulders_candidate")
        if b["price"] < a["price"] and b["price"] < c["price"] and abs(a["price"]-c["price"]) / max(a["price"], c["price"]) <= shoulder_tol:
            pattern_candidates.append("inverse_head_and_shoulders_candidate")

    return {
        "ready": True,
        "structure": structure,
        "regime": regime,
        "bos": bos,
        "choch": choch,
        "candles": candles,
        "swings": {"highs": sh[-8:], "lows": sl[-8:]},
        "support_levels": [p["price"] for p in support],
        "resistance_levels": [p["price"] for p in resistance],
        "trendlines": {"support": support_line, "resistance": resistance_line},
        "third_touch": third_touch,
        "fibonacci": fib,
        "pattern_candidates": pattern_candidates,
        "confirmation": "All candidates require a subsequent closed-candle confirmation; detections are heuristic, not guaranteed chart patterns."
    }
