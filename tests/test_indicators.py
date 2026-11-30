import unittest

import pandas as pd

import main


class IndicatorSuiteTests(unittest.TestCase):
    def make_candles(self, count=260):
        rows = []
        previous = 100.0
        for i in range(count):
            close = 100 + i * 0.08 + ((i % 9) - 4) * 0.12
            rows.append({
                "time": pd.Timestamp("2025-01-01", tz="UTC") + pd.Timedelta(minutes=15 * i),
                "open": previous,
                "high": max(previous, close) + 0.35,
                "low": min(previous, close) - 0.35,
                "close": close,
                "volume": 1000 + (i % 7) * 25,
            })
            previous = close
        return pd.DataFrame(rows)

    def test_long_term_averages_and_confirmation_indicators_exist(self):
        df = main.calculate_indicators(self.make_candles())
        row = df.iloc[-1]
        for column in ("EMA20", "EMA50", "EMA100", "EMA200",
                       "SMA20", "SMA50", "SMA100", "SMA200",
                       "RSI", "MACD", "MACD_SIGNAL", "MACD_HIST",
                       "ATR", "ADX", "VWAP20", "RELATIVE_VOLUME20",
                       "OBV", "OBV_EMA20", "OBV_TREND"):
            self.assertIn(column, df.columns)
            self.assertTrue(pd.notna(row[column]), column)

    def test_indicator_snapshot_is_json_safe_and_explained(self):
        df = main.calculate_indicators(self.make_candles())
        snapshot = main.indicator_snapshot(df.iloc[-1])
        self.assertIn(snapshot["trend_stack"], ("bullish", "bearish", "mixed"))
        self.assertIn(snapshot["macd_momentum"], ("bullish", "bearish", "flat"))
        self.assertIn(snapshot["obv_trend"], ("rising", "falling", "flat"))
        self.assertGreater(snapshot["ema_200"], 0)
        self.assertGreater(snapshot["sma_200"], 0)


if __name__ == "__main__":
    unittest.main()
