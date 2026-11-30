import unittest

import backtest


class BacktestCoreTests(unittest.TestCase):
    def test_long_stop_wins_if_stop_and_target_touch_same_bar(self):
        price, reason = backtest.resolve_bar_exit(
            "LONG", high=110, low=90, stop=95, target=105
        )
        self.assertEqual(price, 95)
        self.assertEqual(reason, "STOP")

    def test_short_stop_wins_if_stop_and_target_touch_same_bar(self):
        price, reason = backtest.resolve_bar_exit(
            "SHORT", high=110, low=90, stop=105, target=95
        )
        self.assertEqual(price, 105)
        self.assertEqual(reason, "STOP")

    def test_long_target_exit(self):
        price, reason = backtest.resolve_bar_exit(
            "LONG", high=106, low=99, stop=95, target=105
        )
        self.assertEqual(price, 105)
        self.assertEqual(reason, "TARGET")

    def test_short_target_exit(self):
        price, reason = backtest.resolve_bar_exit(
            "SHORT", high=101, low=94, stop=105, target=95
        )
        self.assertEqual(price, 95)
        self.assertEqual(reason, "TARGET")

    def test_no_exit_when_bar_does_not_touch_levels(self):
        price, reason = backtest.resolve_bar_exit(
            "LONG", high=103, low=97, stop=95, target=105
        )
        self.assertIsNone(price)
        self.assertIsNone(reason)

    def test_hour_mapping_uses_latest_fully_closed_hour(self):
        hour_opens = [0, 3_600_000, 7_200_000]
        fifteen_opens = [3_600_000, 5_400_000, 7_200_000]
        self.assertEqual(
            backtest.map_closed_hour_index(hour_opens, fifteen_opens, 0), 0
        )
        self.assertEqual(
            backtest.map_closed_hour_index(hour_opens, fifteen_opens, 1), 0
        )
        self.assertEqual(
            backtest.map_closed_hour_index(hour_opens, fifteen_opens, 2), 1
        )

    def test_metrics_handle_empty_trade_list(self):
        metrics = backtest.summarize_trades([])
        self.assertEqual(metrics["trades"], 0)
        self.assertIsNone(metrics["win_rate_pct"])
        self.assertIsNone(metrics["expectancy_r"])


if __name__ == "__main__":
    unittest.main()
