import unittest

import pandas as pd

from price_action_strategy import evaluate_price_action_setup, _find_break_retest


def trend_rows(direction="up", n=90):
    rows = []
    for i in range(n):
        base = 100 + i * 0.20 if direction == "up" else 140 - i * 0.20
        wave = [0.0, 1.2, 0.4, 1.8, 0.3, 1.5, 0.2, 1.0][i % 8]
        close = base + wave
        rows.append({"open": close - 0.2, "high": close + 0.6,
                     "low": close - 0.6, "close": close, "volume": 1000})
    return rows


class PriceActionStrategyTests(unittest.TestCase):

    def test_requires_decisive_break_and_retest_and_uses_retest_extreme(self):
        rows = []
        closes = [102, 104, 106, 108, 106, 103, 101, 99, 101, 103, 105, 107, 105, 103, 101] * 4
        for close in closes:
            rows.append({"open": close - 0.1, "high": close + 0.2,
                         "low": close - 0.2, "close": close,
                         "volume": 100.0, "ATR": 1.0})
        rows.extend([
            {"open": 107.8, "high": 109.4, "low": 107.5, "close": 109.2,
             "volume": 180.0, "ATR": 1.0},
            {"open": 108.3, "high": 108.5, "low": 107.8, "close": 108.2,
             "volume": 100.0, "ATR": 1.0},
            {"open": 108.3, "high": 110.2, "low": 108.1, "close": 110.0,
             "volume": 100.0, "ATR": 1.0},
        ])
        setup = _find_break_retest(rows, {
            "swing_left": 2, "swing_right": 2, "break_max_age_bars": 12,
            "retest_tolerance_atr": 0.30, "min_break_distance_atr": 0.10,
            "min_break_body_ratio": 0.45, "min_break_volume_ratio": 1.10,
        })
        self.assertIsNotNone(setup)
        self.assertEqual(setup["direction"], "LONG")
        self.assertAlmostEqual(setup["retest_extreme"], 107.8)
        self.assertGreaterEqual(setup["break_body_ratio"], 0.45)

    def test_waits_without_confirmed_history(self):
        result = evaluate_price_action_setup([], [])
        self.assertEqual(result["direction"], "WAIT")
        self.assertFalse(result["ready"])

    def test_accepts_pandas_dataframes(self):
        rows = trend_rows("up")
        result = evaluate_price_action_setup(
            pd.DataFrame(rows), pd.DataFrame(rows),
            pd.DataFrame(rows), pd.DataFrame(rows)
        )
        self.assertTrue(result["ready"])
        self.assertEqual(result["direction"], "WAIT")

    def test_waits_when_no_break_retest(self):
        rows = trend_rows("up")
        result = evaluate_price_action_setup(rows, rows)
        self.assertEqual(result["direction"], "WAIT")
        self.assertEqual(result["reason"], "no_confirmed_15m_break_retest")

    def test_waits_when_one_hour_structure_is_not_aligned(self):
        rows = trend_rows("up")
        result = evaluate_price_action_setup(rows, trend_rows("down"))
        self.assertEqual(result["direction"], "WAIT")
        self.assertIn(result["reason"], ("no_confirmed_15m_break_retest", "1h_structure_not_aligned"))



if __name__ == "__main__":
    unittest.main()
