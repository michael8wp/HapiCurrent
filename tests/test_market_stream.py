import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from backend import market_stream


class CoinbaseTickerTests(unittest.TestCase):
    def test_ticker_message_becomes_scoped_frontend_event(self):
        raw = {
            "type": "ticker",
            "product_id": "BTC-USD",
            "price": "100.25",
            "last_size": "0.04",
            "best_bid": "100.20",
            "best_ask": "100.30",
            "side": "buy",
            "time": "2026-12-07T12:00:00.000Z",
            "trade_id": 123,
            "sequence": 77,
        }
        normalize = getattr(market_stream, "normalize_ticker_message", None)
        self.assertTrue(callable(normalize), "Coinbase ticker normalization is not implemented")
        self.assertEqual(normalize(raw, "BTC-USD"), {
            "type": "market.ticker",
            "data": {
                "exchange": "coinbase",
                "symbol": "BTC-USD",
                "price": 100.25,
                "last_size": 0.04,
                "best_bid": 100.2,
                "best_ask": 100.3,
                "side": "buy",
                "time": "2026-12-07T12:00:00.000Z",
                "trade_id": 123,
                "sequence": 77,
            },
        })

    def test_non_ticker_and_other_product_messages_are_ignored(self):
        normalize = getattr(market_stream, "normalize_ticker_message", None)
        self.assertTrue(callable(normalize), "Coinbase ticker normalization is not implemented")
        self.assertIsNone(normalize({"type": "heartbeat"}, "BTC-USD"))
        self.assertIsNone(normalize({"type": "ticker", "product_id": "ETH-USD"}, "BTC-USD"))
        self.assertIsNone(normalize({
            "type": "ticker", "product_id": "BTC-USD", "price": "nan", "time": "2026-12-07T12:00:00Z"
        }, "BTC-USD"))

    def test_subscription_only_requests_selected_product_ticker_and_heartbeat(self):
        make_message = getattr(market_stream, "subscription_message", None)
        self.assertTrue(callable(make_message), "Coinbase ticker subscription builder is not implemented")
        self.assertEqual(make_message("ETH-USD"), {
            "type": "subscribe",
            "product_ids": ["ETH-USD"],
            "channels": ["ticker", "heartbeat"],
        })


class FakeCoinbaseConnection:
    def __init__(self):
        self.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 21, "last_trade_id": 4},
            {
                "type": "ticker", "product_id": "BTC-USD", "price": "101.5", "last_size": "0.02",
                "best_bid": "101.4", "best_ask": "101.6", "side": "buy",
                "time": "2026-12-07T12:00:00Z", "trade_id": 5, "sequence": 22,
            },
        ]
        self.sent = None
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def send(self, message):
        self.sent = json.loads(message)

    async def recv(self):
        if self.messages:
            return json.dumps(self.messages.pop(0))
        await asyncio.Future()


class CoinbaseStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_queue_overflow_notifies_browser_with_dropped_ticker_identity(self):
        queue = market_stream.MarketEventQueue(maxsize=1)
        queue.set_subscription("market.ticker:coinbase:BTC-USD:1m")
        dropped = {
            "type": "market.ticker",
            "data": {
                "exchange": "coinbase", "symbol": "BTC-USD", "price": 100.0,
                "trade_id": 321, "sequence": 654,
            },
        }
        latest = {
            "type": "market.ticker",
            "data": {
                "exchange": "coinbase", "symbol": "BTC-USD", "price": 101.0,
                "trade_id": 322, "sequence": 655,
            },
        }
        market_stream._offer(queue, dropped)
        market_stream._offer(queue, latest)

        class CaptureSocket:
            def __init__(self):
                self.sent = []

            async def send_json(self, event):
                self.sent.append(event)

        socket = CaptureSocket()
        task = asyncio.create_task(market_stream.forward_market_events(socket, queue))
        try:
            for _ in range(100):
                if len(socket.sent) >= 2:
                    break
                await asyncio.sleep(0)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(socket.sent[0], latest)
        diagnostic = socket.sent[1]
        self.assertEqual(diagnostic["type"], "market.feed_status")
        self.assertEqual(diagnostic["data"]["status"], "degraded")
        self.assertEqual(diagnostic["data"]["local_queue_drop"], {
            "count": 1,
            "subscription_id": "market.ticker:coinbase:BTC-USD:1m",
            "last_dropped_event": {
                "type": "market.ticker", "exchange": "coinbase", "symbol": "BTC-USD",
                "trade_id": 321, "sequence": 654,
            },
        })

    async def test_public_ticker_stream_forwards_confirmed_selected_product(self):
        connection = FakeCoinbaseConnection()
        output = asyncio.Queue()
        with patch.object(market_stream.websockets, "connect", return_value=connection):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            events = [await asyncio.wait_for(output.get(), timeout=1) for _ in range(3)]
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(connection.sent, market_stream.subscription_message("BTC-USD"))
        self.assertEqual([event["type"] for event in events], [
            "market.feed_status", "market.feed_status", "market.ticker"
        ])
        self.assertEqual(events[1]["data"]["status"], "connected")
        self.assertEqual(events[2]["data"]["symbol"], "BTC-USD")
        self.assertEqual(events[2]["data"]["price"], 101.5)
        self.assertTrue(connection.closed)

    async def test_heartbeat_sequence_gap_recovers_missing_trades_from_public_history(self):
        connection = FakeCoinbaseConnection()
        connection.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 10, "last_trade_id": 100},
            {
                "type": "ticker", "product_id": "BTC-USD", "price": "101.5", "last_size": "0.02",
                "best_bid": "101.4", "best_ask": "101.6", "side": "buy",
                "time": "2026-12-07T12:00:00Z", "trade_id": 101, "sequence": 11,
            },
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 13, "last_trade_id": 102},
        ]
        missed_trade = {
            "exchange": "coinbase", "symbol": "BTC-USD", "price": 102.0, "last_size": 0.5,
            "best_bid": 101.9, "best_ask": 102.1, "side": "buy",
            "time": "2026-12-07T12:00:02Z", "trade_id": 102, "sequence": None,
        }
        output = asyncio.Queue()
        fetch = AsyncMock(return_value=[missed_trade])
        with patch.object(market_stream.websockets, "connect", return_value=connection), \
                patch.object(market_stream, "fetch_public_trades_since", fetch, create=True):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        events = []
        while not output.empty():
            events.append(output.get_nowait())
        recovered = [event for event in events if event["type"] == "market.trades_recovered"]
        self.assertEqual(len(recovered), 1)
        self.assertEqual([trade["trade_id"] for trade in recovered[0]["data"]["trades"]], [102])
        fetch.assert_awaited_once_with("BTC-USD", 101, 102)

    async def test_missing_heartbeat_marks_feed_stale_and_reconnects(self):
        connection = FakeCoinbaseConnection()
        connection.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
        ]
        output = asyncio.Queue()
        with patch.object(market_stream, "HEARTBEAT_TIMEOUT_SECONDS", 0.01), \
                patch.object(market_stream.websockets, "connect", return_value=connection):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            states = []
            messages = []
            while "reconnecting" not in states:
                event = await asyncio.wait_for(output.get(), timeout=1)
                if event["type"] == "market.feed_status":
                    states.append(event["data"]["status"])
                    messages.append(event["data"]["message"] or "")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertIn("stale", states)
        self.assertIn("reconnecting", states)
        self.assertNotIn("connected", states)
        self.assertTrue(any("No Coinbase heartbeat" in message for message in messages))

    async def test_unrecoverable_trade_gap_is_reported_without_claiming_recovery(self):
        connection = FakeCoinbaseConnection()
        connection.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 10, "last_trade_id": 100},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 12, "last_trade_id": 102},
        ]
        output = asyncio.Queue()
        with patch.object(market_stream.websockets, "connect", return_value=connection), \
                patch.object(market_stream, "fetch_public_trades_since", AsyncMock(return_value=[])):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        events = []
        while not output.empty():
            events.append(output.get_nowait())
        statuses = [event["data"] for event in events if event["type"] == "market.feed_status"]
        self.assertTrue(any(status["status"] == "error" and "data is incomplete" in status["message"]
                            for status in statuses))
        self.assertFalse(any(event["type"] == "market.trades_recovered" for event in events))
    async def test_sequence_gap_on_duplicate_ticker_is_checked_by_next_heartbeat(self):
        connection = FakeCoinbaseConnection()
        connection.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 10, "last_trade_id": 100},
            {
                "type": "ticker", "product_id": "BTC-USD", "price": "101.5", "last_size": "0.02",
                "best_bid": "101.4", "best_ask": "101.6", "side": "buy",
                "time": "2026-12-07T12:00:00Z", "trade_id": 100, "sequence": 12,
            },
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 13, "last_trade_id": 100},
        ]
        output = asyncio.Queue()
        with patch.object(market_stream.websockets, "connect", return_value=connection):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        statuses = []
        while not output.empty():
            event = output.get_nowait()
            if event["type"] == "market.feed_status":
                statuses.append(event["data"])
        self.assertTrue(any(status["status"] == "recovering" for status in statuses))
        self.assertTrue(any(status["status"] == "connected" and "heartbeat confirms" in (status.get("message") or "").lower()
                            for status in statuses))

    async def test_repeated_heartbeat_gap_does_not_spam_trade_history_retries(self):
        connection = FakeCoinbaseConnection()
        connection.messages = [
            {"type": "subscriptions", "channels": [{"name": "ticker", "product_ids": ["BTC-USD"]}]},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 10, "last_trade_id": 100},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 12, "last_trade_id": 102},
            {"type": "heartbeat", "product_id": "BTC-USD", "sequence": 13, "last_trade_id": 103},
        ]
        output = asyncio.Queue()
        fetch = AsyncMock(side_effect=RuntimeError("temporary history failure"))
        with patch.object(market_stream.websockets, "connect", return_value=connection), patch.object(market_stream, "fetch_public_trades_since", fetch):
            task = asyncio.create_task(market_stream.stream_coinbase_ticker("BTC-USD", output))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        fetch.assert_awaited_once_with("BTC-USD", 100, 102)
        statuses = []
        while not output.empty():
            event = output.get_nowait()
            if event["type"] == "market.feed_status":
                statuses.append(event["data"]["status"])
        self.assertIn("error", statuses)


