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


    def test_signal_quality_matches_live_confluence_formula(self):
        from unittest.mock import patch
        cfg = {
            "strategies": {
                "ema_rsi_macd": {"enabled": True},
                "breakout_volume": {"enabled": True},
            },
            "regime_routing": {"enabled": False},
        }
        row = {"close": 110.0, "open": 100.0, "VWAP20": 100.0, "ATR": 1.0, "ADX": 30.0}
        previous = dict(row)
        with patch.object(backtest.agent, "strategy_vote", return_value=(1, "long")):
            quality = backtest.signal_quality_at(row, previous, cfg, "LONG", "LONG", "LONG")
        self.assertEqual(quality["score"], 90)
        self.assertEqual(quality["grade"], "HIGH")
        self.assertEqual(quality["enabled"], 2)

    def test_single_enabled_strategy_is_capped_below_high_quality(self):
        from unittest.mock import patch
        cfg = {
            "strategies": {"ema_rsi_macd": {"enabled": True}},
            "regime_routing": {"enabled": False},
        }
        row = {"close": 110.0, "open": 100.0, "VWAP20": 100.0, "ATR": 1.0, "ADX": 30.0}
        with patch.object(backtest.agent, "strategy_vote", return_value=(1, "long")):
            quality = backtest.signal_quality_at(row, row, cfg, "LONG", "LONG", "LONG")
        self.assertEqual(quality["score"], 74)
        self.assertEqual(quality["grade"], "MEDIUM")

    def test_portfolio_simulator_enforces_same_asset_and_concurrent_position_caps(self):
        cfg = {
            "risk": {
                "capital_usdt": 100, "risk_per_trade_pct": 1,
                "daily_loss_limit_pct": 3, "planning_max_leverage": 1,
            },
            "backtest": {"portfolio": {
                "max_concurrent_positions": 3,
                "max_open_risk_pct": 3,
                "max_gross_exposure_pct": 100,
            }},
        }
        def trade(symbol, market, entry, exit, pnl=0.5):
            return {
                "profile": "regime_aware", "symbol": symbol, "market": market,
                "direction": "LONG", "signal_quality": "MEDIUM", "signal_quality_score": 60,
                "entry_time": entry, "exit_time": exit, "entry_price": 20.0,
                "exit_price": 20.5, "quantity": 1.0, "actual_initial_risk_usdt": 1.0,
                "gross_pnl_usdt": pnl + 0.2, "estimated_fees_usdt": 0.2,
                "funding_fee_usdt": 0.0, "net_pnl_usdt": pnl,
                "r_multiple": pnl, "exit_reason": "TARGET", "holding_hours": 1.0,
            }
        rows = [
            trade("BTC/USDT", "SPOT", "2026-01-01T09:00:00+00:00", "2026-01-01T10:00:00+00:00"),
            trade("BTC/USDT", "FUTURES", "2026-01-01T09:05:00+00:00", "2026-01-01T10:00:00+00:00"),
            trade("ETH/USDT", "SPOT", "2026-01-01T09:05:00+00:00", "2026-01-01T10:00:00+00:00"),
            trade("SOL/USDT", "SPOT", "2026-01-01T09:05:00+00:00", "2026-01-01T10:00:00+00:00"),
            trade("BNB/USDT", "SPOT", "2026-01-01T09:05:00+00:00", "2026-01-01T10:00:00+00:00"),
        ]
        result = backtest.simulate_portfolio(rows, cfg)
        self.assertEqual(result["metrics"]["accepted_trades"], 3)
        self.assertEqual(result["metrics"]["skipped"]["same_asset_already_open"], 1)
        self.assertEqual(result["metrics"]["skipped"]["max_concurrent_positions"], 1)
        self.assertEqual(result["metrics"]["max_concurrent_positions_seen"], 3)

    def test_portfolio_simulator_applies_shared_daily_loss_limit(self):
        cfg = {
            "risk": {
                "capital_usdt": 100, "risk_per_trade_pct": 1,
                "daily_loss_limit_pct": 3, "planning_max_leverage": 1,
            },
            "backtest": {"portfolio": {
                "max_concurrent_positions": 3,
                "max_open_risk_pct": 3,
                "max_gross_exposure_pct": 100,
            }},
        }
        rows = []
        for hour in range(9, 13):
            rows.append({
                "profile": "regime_aware", "symbol": f"COIN{hour}/USDT", "market": "FUTURES",
                "direction": "SHORT", "signal_quality": "MEDIUM", "signal_quality_score": 60,
                "entry_time": f"2026-01-01T{hour:02d}:00:00+00:00",
                "exit_time": f"2026-01-01T{hour:02d}:30:00+00:00",
                "entry_price": 20.0, "exit_price": 21.0, "quantity": 1.0,
                "actual_initial_risk_usdt": 1.0, "gross_pnl_usdt": -1.4,
                "estimated_fees_usdt": 0.2, "funding_fee_usdt": 0.0,
                "net_pnl_usdt": -1.2, "r_multiple": -1.2,
                "exit_reason": "STOP", "holding_hours": 0.5,
            })
        result = backtest.simulate_portfolio(rows, cfg)
        self.assertEqual(result["metrics"]["accepted_trades"], 3)
        self.assertEqual(result["metrics"]["skipped"]["daily_loss_limit"], 1)
        self.assertLess(result["metrics"]["ending_equity_usdt"], 100)


if __name__ == "__main__":
    unittest.main()
