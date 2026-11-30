import unittest

from price_action import analyze_price_action, candle_pattern


class PriceActionTests(unittest.TestCase):
    def test_bullish_engulfing_is_detected(self):
        previous = {"open": 105, "high": 106, "low": 99, "close": 100}
        current = {"open": 99, "high": 108, "low": 98, "close": 107}
        names = {x["name"] for x in candle_pattern(current, previous)}
        self.assertIn("bullish_engulfing", names)

    def test_doji_is_detected(self):
        row = {"open": 100, "high": 105, "low": 95, "close": 100.2}
        names = {x["name"] for x in candle_pattern(row)}
        self.assertIn("doji", names)

    def test_insufficient_history_fails_closed(self):
        self.assertFalse(analyze_price_action([{"open": 1}] * 10)["ready"])

    def test_price_action_report_has_structure_and_levels(self):
        rows = []
        price = 100.0
        for i in range(100):
            # Deterministic oscillating trend gives the swing detector pivots.
            price = 100 + i * 0.12 + (3 if i % 12 < 6 else -3)
            rows.append({
                "open": price - 0.3, "high": price + 1.0,
                "low": price - 1.0, "close": price,
                "volume": 1000
            })
        result = analyze_price_action(rows)
        self.assertTrue(result["ready"])
        self.assertIn("structure", result)
        self.assertIn("candles", result)
        self.assertIn("fibonacci", result)
        self.assertIn("trendlines", result)


if __name__ == "__main__":
    unittest.main()
