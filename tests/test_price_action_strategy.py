import unittest

import pandas as pd

from price_action_strategy import evaluate_price_action_setup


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
