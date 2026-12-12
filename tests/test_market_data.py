import json
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from backend import market_data
from backend.market_data import GRANULARITY_SECONDS, normalize_coinbase_candles, validate_product_id
from run import app


class CoinbaseCandleTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_four_hour_candles_are_aggregated_from_hourly_provider_bars(self):
        from backend import market_data

        aggregate = getattr(market_data, "aggregate_candles", None)
        self.assertTrue(callable(aggregate), "4h aggregation helper is not implemented")
        hourly = [
            {"time": 0, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 4.0},
            {"time": 3600, "open": 1.5, "high": 3.0, "low": 1.0, "close": 2.5, "volume": 5.0},
            {"time": 14400, "open": 2.5, "high": 4.0, "low": 2.0, "close": 3.5, "volume": 6.0},
        ]
        result = aggregate(hourly, 14400)
        self.assertEqual(result, [
            {"time": 0, "open": 1.0, "high": 3.0, "low": 0.5, "close": 2.5, "volume": 9.0},
            {"time": 14400, "open": 2.5, "high": 4.0, "low": 2.0, "close": 3.5, "volume": 6.0},
        ])

    def test_supported_timeframe_granularity_is_defined(self):
        self.assertEqual(GRANULARITY_SECONDS["1m"], 60)
        self.assertEqual(GRANULARITY_SECONDS["4h"], 14400)
        self.assertEqual(GRANULARITY_SECONDS["1d"], 86400)

    def test_normalizes_coinbase_rows_to_ascending_chart_candles(self):
        rows = [[120, 8, 12, 10, 11, 3], [60, 7, 10, 8, 9, 2]]
        candles = normalize_coinbase_candles(rows, "1m")
        self.assertEqual([candle["time"] for candle in candles], [60, 120])
        self.assertEqual(candles[0], {
            "time": 60, "open": 8.0, "high": 10.0, "low": 7.0,
            "close": 9.0, "volume": 2.0,
        })

    def test_product_id_validation_rejects_path_injection(self):
        self.assertTrue(validate_product_id("BTC-USD"))
        self.assertFalse(validate_product_id("../accounts"))

    def test_product_catalog_contains_only_online_products_for_requested_quote(self):
        from backend import market_data

        normalize = getattr(market_data, "normalize_coinbase_products", None)
        self.assertTrue(callable(normalize), "Coinbase product catalog normalization is missing")
        rows = [
            {"id": "ETH-USD", "base_currency": "ETH", "quote_currency": "USD", "display_name": "ETH/USD", "status": "online"},
            {"id": "BTC-EUR", "base_currency": "BTC", "quote_currency": "EUR", "display_name": "BTC/EUR", "status": "online"},
            {"id": "DOGE-USD", "base_currency": "DOGE", "quote_currency": "USD", "display_name": "DOGE/USD", "status": "offline"},
            {"id": "BTC-USD", "base_currency": "BTC", "quote_currency": "USD", "display_name": "BTC/USD", "status": "online"},
            {"id": "../USD", "base_currency": "../", "quote_currency": "USD", "display_name": "invalid", "status": "online"},
        ]
        self.assertEqual(normalize(rows, "USD"), [
            {"id": "BTC-USD", "base_currency": "BTC", "quote_currency": "USD", "display_name": "BTC/USD", "status": "online"},
            {"id": "ETH-USD", "base_currency": "ETH", "quote_currency": "USD", "display_name": "ETH/USD", "status": "online"},
        ])

    def test_product_catalog_endpoint_returns_quote_filtered_products(self):
        expected = [{"id": "BTC-USD", "base_currency": "BTC", "quote_currency": "USD", "display_name": "BTC/USD", "status": "online"}]
        with patch("run.fetch_public_products", new=AsyncMock(return_value=expected)) as fetch:
            response = self.client.get("/api/v1/market/products?quote=usd")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["products"], expected)
        self.assertEqual(response.json()["quote_currency"], "USD")
        fetch.assert_awaited_once_with("USD")

    def test_product_catalog_endpoint_rejects_invalid_quote_currency(self):
        response = self.client.get("/api/v1/market/products?quote=../")
        self.assertEqual(response.status_code, 422)

    def test_candle_endpoint_returns_normalized_provider_data(self):
        expected = [{"time": 60, "open": 8.0, "high": 10.0, "low": 7.0, "close": 9.0, "volume": 2.0}]
        with patch("run.fetch_public_candles", new=AsyncMock(return_value=expected)) as fetch:
            response = self.client.get("/api/v1/market/BTC-USD/candles?timeframe=1m&limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["candles"], expected)
        fetch.assert_awaited_once_with("BTC-USD", "1m", 1)

    def test_candle_endpoint_rejects_unsupported_timeframe(self):
        response = self.client.get("/api/v1/market/BTC-USD/candles?timeframe=10m")
        self.assertEqual(response.status_code, 422)

    def test_candle_endpoint_rejects_invalid_product(self):
        response = self.client.get("/api/v1/market/BTC_USD/candles?timeframe=1m")
        self.assertEqual(response.status_code, 422)


class CoinbaseTradeRecoveryTests(unittest.TestCase):
    def test_trade_backfill_paginates_and_returns_only_missing_trades_in_time_order(self):
        class Response:
            def __init__(self, rows, after_cursor):
                self.payload = json.dumps(rows).encode("utf-8")
                self.headers = {"CB-AFTER": str(after_cursor)}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def read(self):
                return self.payload

        page_one = [
            {"trade_id": 108, "side": "buy", "size": "0.8", "price": "108", "time": "2026-12-07T12:00:08Z"},
            {"trade_id": 107, "side": "sell", "size": "0.7", "price": "107", "time": "2026-12-07T12:00:07Z"},
        ]
        page_two = [
            {"trade_id": 106, "side": "buy", "size": "0.6", "price": "106", "time": "2026-12-07T12:00:06Z"},
            {"trade_id": 105, "side": "sell", "size": "0.5", "price": "105", "time": "2026-12-07T12:00:05Z"},
            {"trade_id": 104, "side": "buy", "size": "0.4", "price": "104", "time": "2026-12-07T12:00:04Z"},
        ]
        with patch.object(market_data, "urlopen", side_effect=[Response(page_one, 107), Response(page_two, 104)]) as request:
            recovered = market_data._fetch_public_trades_since_sync("BTC-USD", 104, 108)

        self.assertEqual([trade["trade_id"] for trade in recovered], [105, 106, 107, 108])
        self.assertEqual(recovered[0]["price"], 105.0)
        self.assertEqual(request.call_count, 2)
        first_query = parse_qs(urlparse(request.call_args_list[0].args[0].full_url).query)
        second_query = parse_qs(urlparse(request.call_args_list[1].args[0].full_url).query)
        self.assertEqual(first_query["limit"], ["1000"])
        self.assertEqual(second_query["after"], ["107"])


if __name__ == "__main__":
    unittest.main()

