import unittest

import pandas as pd

from backtest import simulate_price_action_period


def candles(count, minutes, start="2026-01-01T00:00:00Z"):
    times = pd.date_range(start=start, periods=count, freq=f"{minutes}min")
    rows = []
    for i, stamp in enumerate(times):
        # A smooth, non-breakout path: sufficient history but no confirmed PA entry.
        close = 100.0 + i * 0.015 + (0.12 if i % 4 == 0 else 0.0)
        rows.append({
            "time": stamp,
            "open": close - 0.01,
            "high": close + 0.08,
            "low": close - 0.08,
            "close": close,
            "volume": 1000.0,
            "ATR": 0.16,
        })
    return pd.DataFrame(rows)


class PriceActionBacktestTests(unittest.TestCase):
    def setUp(self):
        self.df15 = candles(160, 15)
        self.df1h = candles(80, 60)
        self.df5m = candles(480, 5)
        self.df4h = candles(40, 240)
        self.cfg = {
            "risk": {
                "capital_usdt": 250,
                "risk_per_trade_pct": 1.0,
                "planning_max_leverage": 1.0,
            },
            "backtest": {"max_holding_hours": 24},
            "price_action_strategy": {
                "swing_left": 3,
                "swing_right": 3,
                "retest_tolerance_atr": 0.30,
                "break_max_age_bars": 12,
                "order_block_lookback": 8,
                "stop_buffer_atr": 0.15,
                "risk_reward_ratio": 2.0,
                "veto_opposed_4h": True,
            },
        }

    def run_replay(self, df15):
        return simulate_price_action_period(
            "FUTURES", df15, self.df1h, self.df5m, self.df4h,
            self.cfg, 40, 120, 0.06, 0.02, []
        )

    def test_replay_handles_closed_multi_timeframe_data(self):
        trades = self.run_replay(self.df15)
        self.assertIsInstance(trades, list)

    def test_future_candles_do_not_change_earlier_replay(self):
        baseline = self.run_replay(self.df15)
        changed = self.df15.copy()
        changed.loc[120:, ["open", "high", "low", "close"]] *= 4.0
        self.assertEqual(baseline, self.run_replay(changed))


if __name__ == "__main__":
    unittest.main()
