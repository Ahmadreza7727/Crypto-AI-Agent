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

    def test_three_profiles_keep_same_risk_budget(self):
        import main
        base = main.load_config()
        profiles = dict(main.strategy_profiles(base))
        self.assertEqual(set(profiles), {"strict", "balanced", "opportunity", "regime_aware"})
        risk_settings = [profiles[name]["risk"] for name in profiles]
        self.assertEqual(risk_settings[0], risk_settings[1])
        self.assertEqual(risk_settings[1], risk_settings[2])
        self.assertEqual(risk_settings[2], risk_settings[3])
        self.assertTrue(profiles["regime_aware"]["regime_routing"]["enabled"])

    def test_profiles_have_distinct_filter_strictness(self):
        import main
        profiles = dict(main.strategy_profiles(main.load_config()))
        self.assertEqual(profiles["strict"]["scanner"]["min_strategy_votes"], 2)
        self.assertTrue(profiles["strict"]["entry_filters"]["require_vwap_alignment"])
        self.assertFalse(profiles["balanced"]["entry_filters"]["require_vwap_alignment"])
        self.assertLess(
            profiles["opportunity"]["strategies"]["breakout_volume"]["volume_multiplier"],
            profiles["balanced"]["strategies"]["breakout_volume"]["volume_multiplier"]
        )


    def test_one_of_two_strategy_votes_cannot_be_high_quality(self):
        import main
        results = [
            {
                "profile": "balanced", "market": "FUTURES", "symbol": "BTC/USDT",
                "timeframe": "15m", "direction": "LONG", "price": 101,
                "candle_open": 100, "indicators": {"vwap20": 99},
                "strategy_votes": {"bullish": 1, "bearish": 0, "enabled": 2}
            },
            {"profile": "balanced", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "1h", "direction": "LONG"},
            {"profile": "balanced", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "4h", "direction": "LONG"}
        ]
        main.label_signal_quality(results)
        entry = next(x for x in results if x["timeframe"] == "15m")
        self.assertEqual(entry["signal_quality_score"], 70)
        self.assertEqual(entry["signal_quality"], "MEDIUM")

    def test_two_agreeing_strategy_votes_can_reach_high_quality(self):
        import main
        results = [
            {
                "profile": "strict", "market": "FUTURES", "symbol": "BTC/USDT",
                "timeframe": "15m", "direction": "LONG", "price": 101,
                "candle_open": 100, "indicators": {"vwap20": 99},
                "strategy_votes": {"bullish": 2, "bearish": 0, "enabled": 2}
            },
            {"profile": "strict", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "1h", "direction": "LONG"},
            {"profile": "strict", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "4h", "direction": "LONG"}
        ]
        main.label_signal_quality(results)
        entry = next(x for x in results if x["timeframe"] == "15m")
        self.assertEqual(entry["signal_quality_score"], 90)
        self.assertEqual(entry["signal_quality"], "HIGH")

    def test_live_regime_classifier_matches_backtest_regime_labels(self):
        import main
        routing = {"enabled": True, "adx_range_max": 18, "adx_trend_min": 25, "max_atr_pct": 2.5}
        self.assertEqual(main.classify_regime({"close": 100, "ATR": 1, "ADX": 30}, routing), "trending")
        self.assertEqual(main.classify_regime({"close": 100, "ATR": 1, "ADX": 12}, routing), "ranging")
        self.assertEqual(main.classify_regime({"close": 100, "ATR": 3, "ADX": 30}, routing), "high_volatility")

    def test_regime_classifier_identifies_trending_ranging_and_high_volatility(self):
        cfg = {"regime_routing": {"enabled": True, "adx_range_max": 18, "adx_trend_min": 25, "max_atr_pct": 2.5}}
        self.assertEqual(backtest.classify_market_regime({"close": 100, "ATR": 1, "ADX": 30}, cfg), "trending")
        self.assertEqual(backtest.classify_market_regime({"close": 100, "ATR": 1, "ADX": 12}, cfg), "ranging")
        self.assertEqual(backtest.classify_market_regime({"close": 100, "ATR": 3, "ADX": 30}, cfg), "high_volatility")

    def test_positive_funding_is_paid_by_longs_and_received_by_shorts(self):
        rates = [{"funding_time_ms": 200, "funding_rate": 0.001, "mark_price": 1000}]
        long_cost = backtest.funding_cost_for_trade("LONG", 2, 100, 300, rates)
        short_cost = backtest.funding_cost_for_trade("SHORT", 2, 100, 300, rates)
        self.assertAlmostEqual(long_cost, 2.0)
        self.assertAlmostEqual(short_cost, -2.0)

    def test_negative_funding_is_received_by_longs_and_paid_by_shorts(self):
        rates = [{"funding_time_ms": 200, "funding_rate": -0.001, "mark_price": 1000}]
        self.assertAlmostEqual(
            backtest.funding_cost_for_trade("LONG", 2, 100, 300, rates), -2.0
        )
        self.assertAlmostEqual(
            backtest.funding_cost_for_trade("SHORT", 2, 100, 300, rates), 2.0
        )

    def test_funding_only_applies_at_settlement_while_position_is_open(self):
        rates = [
            {"funding_time_ms": 100, "funding_rate": 0.001, "mark_price": 1000},
            {"funding_time_ms": 200, "funding_rate": 0.001, "mark_price": 1000},
            {"funding_time_ms": 300, "funding_rate": 0.001, "mark_price": 1000},
        ]
        # Entry boundary is excluded; exit boundary is included.
        self.assertAlmostEqual(
            backtest.funding_cost_for_trade("LONG", 1, 100, 300, rates), 2.0
        )

    def test_all_in_risk_includes_stop_distance_exit_slippage_and_round_trip_fees(self):
        risk = backtest.all_in_risk_per_unit(
            entry=100, stop=95, fee_rate=0.001, slippage=0.002
        )
        self.assertAlmostEqual(risk, 5 + 0.19 + 0.195)

    def test_profile_aggregate_sorts_and_labels_non_portfolio_scope(self):
        def trade(exit_time, pnl, r):
            return {"exit_time": exit_time, "net_pnl_usdt": pnl,
                "estimated_fees_usdt": 0.1, "funding_fee_usdt": 0.0,
                "r_multiple": r, "holding_hours": 1}
        reports = [
            {"profile": "balanced", "out_of_sample_trades": [
                trade("2026-01-02T00:00:00+00:00", -1, -1)]},
            {"profile": "balanced", "out_of_sample_trades": [
                trade("2026-01-01T00:00:00+00:00", 2, 2)]}
        ]
        aggregate = backtest.aggregate_profile_results(reports)[0]
        self.assertEqual(aggregate["trades"], 2)
        self.assertAlmostEqual(aggregate["net_pnl_usdt"], 1)
        self.assertIn("not combined portfolio", aggregate["scope"])


if __name__ == "__main__":
    unittest.main()
