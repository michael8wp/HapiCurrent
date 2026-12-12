import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import run
from run import app


class AppTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_root_serves_spa_shell(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("HapiCurrent", response.text)
        self.assertIn('id="app-shell"', response.text)

    def test_versioned_health_endpoint(self):
        response = self.client.get("/api/v1/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_market_websocket_accepts_symbol_subscription(self):
        with patch("run.stream_coinbase_ticker", AsyncMock()):
            with self.client.websocket_connect("/ws/v1") as websocket:
                websocket.send_json({
                    "type": "subscribe",
                    "channel": "market.ticker",
                    "exchange": "coinbase",
                    "symbol": "BTC-USD",
                    "timeframe": "1m",
                })
                message = websocket.receive_json()
                self.assertEqual(message["type"], "subscription.ack")
                self.assertEqual(message["data"]["symbol"], "BTC-USD")
                self.assertEqual(message["data"]["timeframe"], "1m")

    def test_ticker_subscription_rejects_non_string_timeframes(self):
        with self.client.websocket_connect("/ws/v1") as websocket:
            websocket.send_json({
                "type": "subscribe",
                "channel": "market.ticker",
                "exchange": "coinbase",
                "symbol": "BTC-USD",
                "timeframe": [],
            })
            response = websocket.receive_json()
            self.assertEqual(response["type"], "subscription.error")

    def test_unsubscribe_cancels_the_upstream_ticker_task(self):
        started = threading.Event()
        cancelled = threading.Event()

        async def blocked_feed(symbol, output):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        feed = AsyncMock(side_effect=blocked_feed)
        subscription = {
            "channel": "market.ticker",
            "exchange": "coinbase",
            "symbol": "BTC-USD",
            "timeframe": "1m",
        }
        with patch("run.stream_coinbase_ticker", feed):
            with self.client.websocket_connect("/ws/v1") as websocket:
                websocket.send_json({"type": "subscribe", **subscription})
                self.assertEqual(websocket.receive_json()["type"], "subscription.ack")
                self.assertTrue(started.wait(timeout=2))
                websocket.send_json({"type": "unsubscribe", **subscription})
                response = websocket.receive_json()
                self.assertFalse(response["data"]["subscribed"])
            self.assertTrue(cancelled.wait(timeout=2))
            feed.assert_awaited_once()

    def test_paper_portfolio_route_reports_unconfigured_state_explicitly(self):
        response = self.client.get("/api/v1/portfolio/paper")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "mode": "paper", "status": "unconfigured", "snapshot": None,
        })

    def test_risk_route_requires_explicit_policy_and_context(self):
        response = self.client.post("/api/v1/risk/evaluate", json={})
        self.assertEqual(response.status_code, 422)

    def test_strategy_route_rejects_unregistered_strategy(self):
        response = self.client.post("/api/v1/strategy/evaluate", json={
            "strategy_id": "unknown", "symbol": "XRP-USD",
            "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
        })
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "strategy_unavailable")

    def test_risk_route_returns_pure_explicit_evaluation(self):
        response = self.client.post("/api/v1/risk/evaluate", json={
            "request": {
                "signal": {"strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                    "side": "BUY", "timestamp": "2026-12-07T12:00:00Z", "timeframe": "5m"},
                "quote_currency": "USD", "portfolio_equity": "1000",
                "reference_price": "1.00", "stop_price": "0.90",
                "requested_quantity": "100", "quote_time": "2026-12-07T12:00:00Z",
            },
            "policy": {
                "allowed_symbols": ["XRP-USD"], "per_trade_risk_fraction": "0.03",
                "max_position_exposure_fraction": "0.25", "max_total_exposure_fraction": "0.50",
                "max_open_positions_per_strategy": 1, "max_open_positions_per_account": 2,
                "entry_fee_rate": "0.004", "exit_fee_rate": "0.004",
                "entry_slippage_rate": "0.0005", "stop_slippage_rate": "0.001",
                "stop_cost_multiple": "3", "max_quote_age_seconds": "5",
            },
            "context": {
                "available_cash": "1000", "current_symbol_exposure": "0", "total_exposure": "0",
                "open_positions_for_strategy": 0, "open_positions_for_account": 0,
                "current_position_quantity": "0", "pending_entry_for_symbol": False,
                "unreserved_quantity": "0", "quantity_step": "0.01",
                "minimum_quantity": "0.01", "dust_threshold": "0.001",
            },
            "evaluated_at": "2026-12-07T12:00:01Z",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "approved")
        self.assertEqual(response.json()["approved_quantity"], "100")

    def test_strategy_route_returns_explicit_no_signal_with_coinbase_source(self):
        calls = []

        async def candles(symbol, timeframe, limit):
            calls.append((symbol, timeframe, limit))
            return []

        def evaluator(**kwargs):
            self.assertEqual(kwargs["symbol"], "XRP-USD")
            return None

        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: candles
        app.dependency_overrides[run.get_strategy_evaluator] = lambda: evaluator
        try:
            response = self.client.post("/api/v1/strategy/evaluate", json={
                "strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
            })
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "no_signal")
        self.assertEqual(response.json()["data_source"], "coinbase")
        self.assertEqual({timeframe for _, timeframe, _ in calls}, {"5m", "1h", "4h"})

    def test_strategy_response_marks_missing_history_incomplete(self):
        async def candles(*_args):
            return []

        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: candles
        app.dependency_overrides[run.get_strategy_evaluator] = lambda: lambda **_kwargs: None
        try:
            response = self.client.post("/api/v1/strategy/evaluate", json={
                "strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
            })
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freshness"], "incomplete")
        self.assertIsNone(response.json()["data_as_of"])

    def test_strategy_response_marks_old_five_minute_history_stale(self):
        async def candles(_symbol, timeframe, _limit):
            if timeframe == "5m":
                return [{"time": 1796641200, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
            return []

        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: candles
        app.dependency_overrides[run.get_strategy_evaluator] = lambda: lambda **_kwargs: None
        try:
            response = self.client.post("/api/v1/strategy/evaluate", json={
                "strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
            })
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["freshness"], "stale")
        self.assertIsNotNone(response.json()["data_as_of"])

    def test_strategy_route_reports_missing_service_explicitly(self):
        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: None
        try:
            response = self.client.post("/api/v1/strategy/evaluate", json={
                "strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
            })
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "strategy_service_unavailable")

    def test_strategy_route_reports_provider_failure_as_502(self):
        async def failed_fetch(*args):
            raise RuntimeError("upstream unavailable")

        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: failed_fetch
        try:
            response = self.client.post("/api/v1/strategy/evaluate", json={
                "strategy_id": run.STRATEGY_ID, "symbol": "XRP-USD",
                "evaluated_at": "2026-12-07T12:00:00Z", "max_data_age_seconds": 300,
            })
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "market_data_unavailable")

    def test_configured_portfolio_route_returns_only_paper_snapshot(self):
        from contracts import PaperPortfolioSnapshot
        state = run.PaperPortfolioState()
        state.replace_snapshot(PaperPortfolioSnapshot(
            mode="paper", as_of="2026-12-07T12:00:00Z", cash_balances=[], positions=[],
        ))
        app.dependency_overrides[run.get_paper_portfolio_state] = lambda: state
        try:
            response = self.client.get("/api/v1/portfolio/paper")
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "configured")
        self.assertEqual(response.json()["snapshot"]["mode"], "paper")

    def test_ticker_subscription_starts_only_the_selected_public_feed(self):
        feed = AsyncMock()
        with patch("run.stream_coinbase_ticker", feed, create=True):
            with self.client.websocket_connect("/ws/v1") as websocket:
                websocket.send_json({
                    "type": "subscribe",
                    "channel": "market.ticker",
                    "exchange": "coinbase",
                    "symbol": "ETH-USD",
                    "timeframe": "5m",
                })
                acknowledgement = websocket.receive_json()
                self.assertEqual(acknowledgement["type"], "subscription.ack")
            feed.assert_called_once()
            self.assertEqual(feed.call_args.args[0], "ETH-USD")


if __name__ == "__main__":
    unittest.main()
