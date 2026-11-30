import unittest

import main
import backtest


def config():
    return {
        "risk": {
            "capital_usdt": 250,
            "risk_per_trade_pct": 1.0,
            "atr_stop_multiplier": 1.5,
            "risk_reward_ratio": 2.0,
            "planning_max_leverage": 1.0,
        }
    }


def result(tf, direction, market="FUTURES"):
    return {
        "market": market,
        "symbol": "BTC/USDT",
        "timeframe": tf,
        "direction": direction,
        "signal": "BUY" if direction == "LONG" else ("SHORT" if direction == "SHORT" else "WAIT"),
        "price": 100.0,
        "candle_open": 99.0 if direction == "LONG" else 101.0,
        "indicators": {
            "atr": 2.0,
            "vwap20": 99.0 if direction == "LONG" else 101.0,
        },
        "trade_plan": {"entry": 100.0},
    }


class CoreTests(unittest.TestCase):
    def test_timeframe_conversion(self):
        self.assertEqual(main.timeframe_ms("5m"), 300_000)
        self.assertEqual(main.timeframe_ms("1h"), 3_600_000)

    def test_invalid_timeframe_rejected(self):
        with self.assertRaises(ValueError):
            main.timeframe_ms("0m")

    def test_risk_plan_respects_one_percent_risk(self):
        plan = main.build_trade_plan("LONG", "FUTURES", 100.0, 2.0, config())
        self.assertEqual(plan["risk_amount_usdt"], 2.5)
        self.assertEqual(plan["stop_loss"], 97.0)
        self.assertEqual(plan["take_profit"], 106.0)
        self.assertLessEqual(plan["estimated_position_value_usdt"], 250.0)

    def test_spot_short_does_not_create_trade_plan(self):
        plan = main.build_trade_plan("SHORT", "SPOT", 100.0, 2.0, config())
        self.assertIsNone(plan["entry"])

    def test_15m_must_align_with_1h(self):
        rows = [result("1h", "LONG"), result("15m", "SHORT")]
        filtered = main.apply_multi_timeframe_filter(rows, config())
        entry = next(x for x in filtered if x["timeframe"] == "15m")
        self.assertEqual(entry["signal"], "WAIT")
        self.assertIn("blocked", entry["filter_reason"])

    def test_5m_must_align_with_both_higher_frames(self):
        rows = [
            result("1h", "LONG"),
            result("15m", "LONG"),
            result("5m", "SHORT"),
        ]
        filtered = main.apply_multi_timeframe_filter(rows, config())
        entry = next(x for x in filtered if x["timeframe"] == "5m")
        self.assertEqual(entry["signal"], "WAIT")

    def test_1h_is_context_only_but_keeps_direction_for_alignment(self):
        rows = [result("1h", "LONG"), result("15m", "LONG")]
        filtered = main.apply_multi_timeframe_filter(rows, config())
        one_hour = next(x for x in filtered if x["timeframe"] == "1h")
        fifteen = next(x for x in filtered if x["timeframe"] == "15m")
        self.assertEqual(one_hour["direction"], "LONG")
        self.assertEqual(one_hour["signal"], "CONTEXT_ONLY")
        self.assertIsNone(one_hour["trade_plan"]["entry"])
        self.assertEqual(fifteen["signal"], "BUY")

    def test_4h_context_can_veto_opposing_15m_entry(self):
        cfg = config()
        cfg["entry_filters"] = {"block_if_4h_opposed": True}
        rows = [
            result("1h", "LONG"),
            result("15m", "LONG"),
            result("4h", "SHORT"),
        ]
        filtered = main.apply_multi_timeframe_filter(rows, cfg)
        entry = next(x for x in filtered if x["timeframe"] == "15m")
        self.assertEqual(entry["signal"], "WAIT")
        self.assertIn("4h context opposes", entry["filter_reason"])

    def test_vwap_filter_blocks_long_below_vwap(self):
        cfg = config()
        cfg["entry_filters"] = {"require_vwap_alignment": True}
        rows = [result("1h", "LONG"), result("15m", "LONG")]
        rows = [result("1h", "LONG"), result("15m", "LONG")]
        next(x for x in rows if x["timeframe"] == "15m")["indicators"]["vwap20"] = 101.0
        filtered = main.apply_multi_timeframe_filter(rows, cfg)
        entry = next(x for x in filtered if x["timeframe"] == "15m")
        self.assertEqual(entry["signal"], "WAIT")
        self.assertIn("VWAP", entry["filter_reason"])

    def test_candle_confirmation_blocks_red_long_signal(self):
        cfg = config()
        cfg["entry_filters"] = {"require_candle_confirmation": True}
        rows = [result("1h", "LONG"), result("15m", "LONG")]
        next(x for x in rows if x["timeframe"] == "15m")["candle_open"] = 101.0
        filtered = main.apply_multi_timeframe_filter(rows, cfg)
        entry = next(x for x in filtered if x["timeframe"] == "15m")
        self.assertEqual(entry["signal"], "WAIT")
        self.assertIn("candle confirmation", entry["filter_reason"])

    def test_4h_is_context_only(self):
        rows = [result("4h", "LONG")]
        filtered = main.apply_multi_timeframe_filter(rows, config())
        self.assertEqual(filtered[0]["signal"], "CONTEXT_ONLY")
        self.assertIsNone(filtered[0]["trade_plan"]["entry"])

    def test_trade_plan_all_in_risk_stays_within_one_percent_budget(self):
        import main
        cfg = main.load_config()
        plan = main.build_trade_plan("LONG", "FUTURES", 100, 2, cfg)
        self.assertLessEqual(
            plan["estimated_all_in_risk_usdt"],
            plan["risk_amount_usdt"] + 1e-6
        )
        self.assertTrue(plan["risk_estimate_includes_fees_and_slippage"])

    def test_news_risk_filter_flags_recent_timestamped_high_impact_headlines(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        results = [{"timeframe": "15m", "signal": "BUY"}]
        news = [{"title": "FOMC rate decision announced", "published_at": "2026-11-30T10:30:00+00:00"}]
        main.apply_news_risk_filter(results, news, {"news": {"risk_window_hours": 3}}, now)
        self.assertTrue(results[0]["news_risk_flag"])

    def test_news_risk_filter_ignores_old_or_undated_headlines(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        for news in (
            [{"title": "FOMC rate decision", "published_at": "2026-11-30T07:00:00+00:00"}],
            [{"title": "FOMC rate decision"}]
        ):
            results = [{"timeframe": "15m", "signal": "BUY"}]
            main.apply_news_risk_filter(results, news, {"news": {"risk_window_hours": 3}}, now)
            self.assertFalse(results[0]["news_risk_flag"])


    def test_news_risk_filter_matches_single_word_keywords_at_word_boundaries(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        results = [{"timeframe": "15m", "signal": "BUY"}]
        news = [{"title": "Major exchange hack reported", "published_at": "2026-11-30T11:00:00+00:00"}]
        main.apply_news_risk_filter(results, news, {"news": {"risk_window_hours": 3}}, now)
        self.assertTrue(results[0]["news_risk_flag"])

        results = [{"timeframe": "15m", "signal": "BUY"}]
        news = [{"title": "Hacker community publishes a guide", "published_at": "2026-11-30T11:00:00+00:00"}]
        main.apply_news_risk_filter(results, news, {"news": {"risk_window_hours": 3}}, now)
        self.assertFalse(results[0]["news_risk_flag"])

    def test_single_enabled_strategy_cannot_receive_high_quality_grade(self):
        rows = [
            {"profile": "regime_aware", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "1h", "direction": "LONG"},
            {"profile": "regime_aware", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "4h", "direction": "LONG"},
            {"profile": "regime_aware", "market": "FUTURES", "symbol": "BTC/USDT",
             "timeframe": "15m", "direction": "LONG", "price": 101.0, "candle_open": 100.0,
             "indicators": {"vwap20": 100.0},
             "strategy_votes": {"enabled": 1, "bullish": 1, "bearish": 0}}
        ]
        graded = main.label_signal_quality(rows)
        entry = next(x for x in graded if x["timeframe"] == "15m")
        self.assertEqual(entry["signal_quality"], "MEDIUM")
        self.assertLess(entry["signal_quality_score"], 75)

    def test_telegram_alerts_use_one_profile_quality_gate_and_deduplicate(self):
        cfg = {
            "telegram": {
                "alert_profile": "regime_aware",
                "minimum_signal_quality": "MEDIUM",
                "paper_only": True,
                "max_alerts_per_run": 10,
            }
        }
        def item(profile, symbol, quality="MEDIUM", signal="BUY"):
            return {
                "profile": profile, "market": "FUTURES", "symbol": symbol,
                "timeframe": "15m", "signal": signal, "signal_quality": quality,
                "signal_quality_score": 60, "candle_time": "2026-11-30T12:00:00+00:00",
                "news_risk_flag": False, "trade_plan": {"entry": 100},
            }
        rows = [
            item("balanced", "BTC/USDT"),
            item("regime_aware", "BTC/USDT", "LOW"),
            item("regime_aware", "ETH/USDT", "MEDIUM"),
            {**item("regime_aware", "ETH/USDT", "MEDIUM"), "timeframe": "5m"},
            item("regime_aware", "ETH/USDT", "MEDIUM"),
            item("regime_aware", "SOL/USDT", "HIGH", "SHORT"),
        ]
        from datetime import datetime, timezone
        now = datetime(2026, 11, 30, 12, 19, tzinfo=timezone.utc)
        selected = main.select_telegram_alerts(rows, cfg, now=now)
        self.assertEqual([(x["symbol"], x["signal"], x["timeframe"]) for x in selected],
                         [("ETH/USDT", "BUY", "15m"), ("SOL/USDT", "SHORT", "15m")])

    def test_telegram_alerts_expire_after_freshness_window(self):
        from datetime import datetime, timezone
        cfg = {"telegram": {
            "alert_profile": "regime_aware",
            "minimum_signal_quality": "MEDIUM",
            "max_alerts_per_run": 10,
            "max_signal_age_minutes": 5,
        }}
        item = {
            "profile": "regime_aware", "market": "FUTURES", "symbol": "BTC/USDT",
            "timeframe": "15m", "signal": "BUY", "signal_quality": "MEDIUM",
            "signal_quality_score": 60, "candle_time": "2026-11-30T12:00:00+00:00",
            "news_risk_flag": False, "trade_plan": {"entry": 100},
        }
        fresh_now = datetime(2026, 11, 30, 12, 19, tzinfo=timezone.utc)
        stale_now = datetime(2026, 11, 30, 12, 20, tzinfo=timezone.utc)
        self.assertEqual(len(main.select_telegram_alerts([item], cfg, now=fresh_now)), 1)
        self.assertEqual(len(main.select_telegram_alerts([item], cfg, now=stale_now)), 0)

    def test_telegram_alerts_fail_closed_when_candle_timestamp_missing(self):
        from datetime import datetime, timezone
        cfg = {"telegram": {
            "alert_profile": "regime_aware",
            "minimum_signal_quality": "MEDIUM",
            "max_signal_age_minutes": 5,
        }}
        item = {
            "profile": "regime_aware", "market": "FUTURES", "symbol": "BTC/USDT",
            "timeframe": "15m", "signal": "BUY", "signal_quality": "MEDIUM",
            "trade_plan": {"entry": 100}, "news_risk_flag": False,
        }
        now = datetime(2026, 11, 30, 12, 19, tzinfo=timezone.utc)
        self.assertEqual(main.select_telegram_alerts([item], cfg, now=now), [])


    def test_http_400_candle_symbol_is_classified_as_unsupported(self):
        class FakeResponse:
            status_code = 400

        error = main.requests.HTTPError("bad symbol")
        error.response = FakeResponse()
        self.assertTrue(main.is_unsupported_market_symbol_error(error))

    def test_http_500_is_not_classified_as_unsupported_symbol(self):
        class FakeResponse:
            status_code = 500

        error = main.requests.HTTPError("server error")
        error.response = FakeResponse()
        self.assertFalse(main.is_unsupported_market_symbol_error(error))

    def test_non_http_error_is_not_classified_as_unsupported_symbol(self):
        self.assertFalse(main.is_unsupported_market_symbol_error(ValueError("bad data")))


    def test_portfolio_quantity_rejects_values_below_recorded_precision(self):
        self.assertEqual(backtest.portfolio_quantity_for_limits(1, 1e12, 100, 100), 0.0)
        self.assertGreater(backtest.portfolio_quantity_for_limits(1, 10, 100, 100), 0.0)


    def test_regime_aware_profile_requires_two_votes_and_full_confirmation(self):
        profiles = dict(main.strategy_profiles(main.load_config()))
        cfg = profiles["regime_aware"]
        self.assertEqual(cfg["scanner"]["min_strategy_votes"], 2)
        self.assertTrue(cfg["entry_filters"]["require_vwap_alignment"])
        self.assertTrue(cfg["entry_filters"]["require_candle_confirmation"])
        self.assertTrue(cfg["entry_filters"]["block_if_4h_opposed"])

    def test_regime_aware_vote_requirement_never_exceeds_active_strategies(self):
        profiles = dict(main.strategy_profiles(main.load_config()))
        cfg = profiles["regime_aware"]
        self.assertEqual(main.required_strategy_votes(cfg, 2), 2)
        self.assertEqual(main.required_strategy_votes(cfg, 1), 1)
        self.assertEqual(main.required_strategy_votes(cfg, 0), 1)

    def test_non_regime_profiles_keep_configured_vote_requirement(self):
        cfg = {"profile": {"id": "strict"}, "scanner": {"min_strategy_votes": 2}}
        self.assertEqual(main.required_strategy_votes(cfg, 1), 2)

if __name__ == "__main__":
    unittest.main()
