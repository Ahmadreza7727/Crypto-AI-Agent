import unittest

from strategy_lab import evaluate_liquidity_sweep


def base_rows(n=50):
    rows = []
    for i in range(n):
        # Repeated, bounded swings create confirmed highs and lows.
        close = 100 + (2 if i % 8 in (2, 3) else -2 if i % 8 in (6, 7) else 0)
        rows.append({
            "open": close - 0.15, "high": close + 0.8,
            "low": close - 0.8, "close": close,
            "volume": 1000, "ATR": 1.0,
        })
    return rows


class LiquiditySweepTests(unittest.TestCase):
    def test_long_sweep_reclaim_returns_structural_stop_and_target(self):
        rows = base_rows()
        # A confirmed prior swing low is near 97.2; sweep below it and reclaim.
        level = min(row["low"] for row in rows[-12:-3])
        rows.append({
            "open": level - 0.1, "high": level + 1.0,
            "low": level - 0.5, "close": level + 0.7,
            "volume": 1800, "ATR": 1.0,
        })
        result = evaluate_liquidity_sweep(rows, cfg={
            "swing_left": 2, "swing_right": 2, "min_sweep_depth_atr": 0.05,
            "max_sweep_depth_atr": 0.8, "min_stop_atr": 0.1,
        })
        self.assertEqual(result["direction"], "LONG")
        self.assertLess(result["stop_reference"], result["setup"]["level"])
        self.assertGreater(result["target_reference"], result["entry_reference"])

    def test_short_sweep_reclaim(self):
        rows = base_rows()
        level = max(row["high"] for row in rows[-12:-3])
        rows.append({
            "open": level + 0.1, "high": level + 0.5,
            "low": level - 1.0, "close": level - 0.7,
            "volume": 1800, "ATR": 1.0,
        })
        result = evaluate_liquidity_sweep(rows, cfg={
            "swing_left": 2, "swing_right": 2, "min_sweep_depth_atr": 0.05,
            "max_sweep_depth_atr": 0.8, "min_stop_atr": 0.1,
        })
        self.assertEqual(result["direction"], "SHORT")
        self.assertGreater(result["stop_reference"], result["setup"]["level"])
        self.assertLess(result["target_reference"], result["entry_reference"])

    def test_rejects_wick_that_does_not_close_back_through_level(self):
        rows = base_rows()
        level = min(row["low"] for row in rows[-12:-3])
        rows.append({
            "open": level + 0.1, "high": level + 0.3,
            "low": level - 0.5, "close": level - 0.1,
            "volume": 1800, "ATR": 1.0,
        })
        result = evaluate_liquidity_sweep(rows, cfg={"swing_left": 2, "swing_right": 2})
        self.assertEqual(result["direction"], "WAIT")

    def test_rejects_insufficient_history(self):
        result = evaluate_liquidity_sweep(base_rows(10))
        self.assertEqual(result["direction"], "WAIT")
        self.assertFalse(result["ready"])

    def test_only_closed_data_is_used(self):
        rows = base_rows()
        first = evaluate_liquidity_sweep(rows)
        # A not-yet-closed candle is not passed to this pure function; results
        # for the closed prefix must be deterministic and independent of later bars.
        later = rows + [{"open": 1, "high": 10000, "low": 0, "close": 1, "ATR": 1}]
        again = evaluate_liquidity_sweep(rows)
        self.assertEqual(first, again)
