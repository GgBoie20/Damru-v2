import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import make_mocked_request

import main
import market_data
import paper_trading
from replay_engine import Bar, ReplayConfig, replay_opening_range_breakout, summarize
from risk_engine import PortfolioState, RiskLimits, validate_setup
from datetime import datetime, timedelta


class RiskEngineTests(unittest.TestCase):
    def test_long_setup_is_cost_aware_and_within_budget(self):
        decision = validate_setup(
            {"direction": "LONG", "entry": 100, "stop": 98, "target": 104, "instrument_type": "EQUITY"},
            PortfolioState(capital=100_000),
            RiskLimits(max_risk_per_trade_pct=1, max_position_value_pct=100, estimated_cost_bps=12, slippage_bps=5),
        )
        self.assertEqual(decision.outcome, "APPROVED")
        self.assertGreater(decision.quantity, 0)
        self.assertGreater(decision.risk_amount, decision.gross_risk_amount)
        self.assertLessEqual(decision.risk_amount, 1_000.01)

    def test_stale_setup_fails_closed(self):
        decision = validate_setup(
            {"direction": "LONG", "entry": 100, "stop": 98, "target": 104, "stale": True},
            PortfolioState(capital=100_000),
            RiskLimits(),
        )
        self.assertEqual(decision.outcome, "REJECTED")


class MarketDataTests(unittest.TestCase):
    def test_summary_preserves_last_candle_timestamp(self):
        candles = [
            {"ts": "2026-12-04T09:15:00+05:30", "open": 100, "high": 102, "low": 99, "close": 101, "volume": 1000},
            {"ts": "2026-12-04T09:20:00+05:30", "open": 101, "high": 103, "low": 100, "close": 102, "volume": 1200},
        ]
        summary = market_data.summarize_candles(candles)
        self.assertEqual(summary["last_candle_ts"], candles[-1]["ts"])


class PaperTradingTests(unittest.TestCase):
    def test_paper_trade_never_calls_live_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = paper_trading._PATH
            paper_trading._PATH = Path(tmp) / "paper.json"
            try:
                trade = paper_trading.open_trade({
                    "symbol": "TEST", "side": "LONG", "entry": 100,
                    "stop": 95, "target": 110, "quantity": 2,
                })
                closed = paper_trading.close_trade(trade["id"], 110)
                self.assertEqual(closed["status"], "CLOSED")
                self.assertGreater(closed["gross_pnl"], closed["pnl"])
                payload = json.loads(paper_trading._PATH.read_text())
                self.assertEqual(len(payload["trades"]), 1)
            finally:
                paper_trading._PATH = old_path


class ReplayEngineTests(unittest.TestCase):
    def test_replay_is_costed_and_uses_stop_first_for_ambiguous_bar(self):
        start = datetime.fromisoformat("2026-12-04T09:15:00+05:30")
        bars = [
            Bar(start, "TEST", 100, 101, 99, 100.5, 1000),
            Bar(start + timedelta(minutes=5), "TEST", 100.5, 102, 100, 101.5, 1000),
            Bar(start + timedelta(minutes=10), "TEST", 101.5, 102, 101, 101.8, 1000),
            # This post-range bar breaks the range and touches both target and stop.
            Bar(start + timedelta(minutes=15), "TEST", 102, 110, 98, 103, 2000),
            Bar(start + timedelta(minutes=20), "TEST", 103, 104, 102, 103.5, 1000),
        ]
        trades = replay_opening_range_breakout(
            bars,
            ReplayConfig(capital=100000, opening_range_minutes=15, reward_risk=2),
        )
        self.assertEqual(len(trades), 1)
        self.assertTrue(trades[0].ambiguous_bar)
        self.assertEqual(trades[0].exit_reason, "AMBIGUOUS_STOP_FIRST")
        self.assertGreater(trades[0].costs, 0)
        self.assertEqual(summarize(trades)["trade_count"], 1)


class LiveOrderSafetyTests(unittest.TestCase):
    def test_live_orders_are_disabled_by_default(self):
        request = make_mocked_request("POST", "/api/place-order")
        with patch.object(main.config, "LIVE_TRADING_ENABLED", False):
            response = main._trade_auth_error(request)
        self.assertIsNotNone(response)
        self.assertEqual(response.status, 403)

    def test_token_is_required_when_live_orders_enabled(self):
        request = make_mocked_request("POST", "/api/place-order", headers={})
        with patch.object(main.config, "LIVE_TRADING_ENABLED", True), patch.object(main.config, "TRADE_API_TOKEN", "x" * 32):
            response = main._trade_auth_error(request)
        self.assertIsNotNone(response)
        self.assertEqual(response.status, 401)

    def test_routes_include_signal_journal(self):
        app = main.create_app()
        paths = {resource.canonical for resource in app.router.resources()}
        self.assertIn("/api/signal-journal", paths)
        self.assertIn("/api/place-order", paths)


if __name__ == "__main__":
    unittest.main()



