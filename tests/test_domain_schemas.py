import json
import unittest

from backend.market_data import normalize_coinbase_candles, normalize_coinbase_products
from backend.market_stream import normalize_ticker_message
from contracts import (
    CandleSeries,
    MarketCandle,
    MarketProduct,
    MarketTickerEvent,
    PaperBalance,
    PaperPortfolioSnapshot,
    PaperPosition,
    RiskEvaluationRequest,
    RiskEvaluationResult,
    StrategySignal,
)


class PublicMarketSchemaTests(unittest.TestCase):
    def test_product_and_candle_models_match_normalized_public_payloads(self):
        product_data = normalize_coinbase_products(
            [{
                "id": "BTC-USD",
                "base_currency": "BTC",
                "quote_currency": "USD",
                "display_name": "BTC/USD",
                "status": "online",
            }],
            "USD",
        )[0]
        product = MarketProduct.model_validate(product_data)
        self.assertEqual(json.loads(product.model_dump_json()), product_data)

        candle_data = normalize_coinbase_candles([[60, 9, 11, 10, 10.5, 2]], "1m")[0]
        candle = MarketCandle.model_validate(candle_data)
        self.assertIs(type(candle.time), int)
        self.assertEqual(candle.time, 60)
        series = CandleSeries(
            exchange="coinbase",
            symbol="BTC-USD",
            timeframe="1m",
            candles=[candle],
        )
        self.assertEqual(series.model_dump(mode="json")["candles"][0], candle_data)
        self.assertEqual(json.loads(series.model_dump_json())["timeframe"], "1m")

    def test_ticker_model_matches_the_live_stream_envelope(self):
        event = normalize_ticker_message(
            {
                "type": "ticker",
                "product_id": "BTC-USD",
                "price": "100.25",
                "last_size": "0.01",
                "best_bid": "100.20",
                "best_ask": "100.30",
                "side": "buy",
                "time": "2026-12-07T12:00:00Z",
                "trade_id": "123",
                "sequence": "456",
            },
            "BTC-USD",
        )
        self.assertIsNotNone(event)
        ticker = MarketTickerEvent.model_validate(event)
        serialized = json.loads(ticker.model_dump_json())
        self.assertEqual(serialized["type"], "market.ticker")
        self.assertEqual(serialized["data"]["symbol"], "BTC-USD")
        self.assertEqual(serialized["data"]["price"], 100.25)
        self.assertEqual(serialized["data"]["time"], "2026-12-07T12:00:00Z")

    def test_market_candle_rejects_inconsistent_ohlc_values(self):
        with self.assertRaises(ValueError):
            MarketCandle(time=60, open=10, high=9, low=8, close=9, volume=1)


class TradingDomainSchemaTests(unittest.TestCase):
    def test_strategy_signal_uses_side_and_entry_price_names(self):
        signal = StrategySignal(
            strategy_id="momentum-example",
            symbol="BTC-USD",
            side="BUY",
            timestamp="2026-12-07T12:00:00Z",
            timeframe="1h",
            entry_price=100.25,
        )
        payload = json.loads(signal.model_dump_json())
        self.assertEqual(payload["side"], "BUY")
        self.assertEqual(payload["entry_price"], 100.25)
        self.assertNotIn("action", payload)
        self.assertNotIn("entry_px", payload)

    def test_strategy_signal_rejects_legacy_action_and_entry_px_fields(self):
        with self.assertRaises(ValueError):
            StrategySignal.model_validate({
                "strategy_id": "momentum-example",
                "symbol": "BTC-USD",
                "side": "BUY",
                "action": "BUY",
                "entry_px": 100.25,
                "timestamp": "2026-12-07T12:00:00Z",
                "timeframe": "1h",
            })

    def test_paper_portfolio_rejects_live_mode(self):
        with self.assertRaises(ValueError):
            PaperPortfolioSnapshot.model_validate({
                "mode": "live",
                "as_of": "2026-12-07T12:00:00Z",
                "cash_balances": [],
                "positions": [],
            })

    def test_risk_request_makes_price_units_and_quantity_explicit(self):
        signal = StrategySignal(
            strategy_id="momentum-example",
            symbol="BTC-USD",
            side="BUY",
            timestamp="2026-12-07T12:00:00Z",
            timeframe="1h",
            entry_price=100.25,
        )
        request = RiskEvaluationRequest(
            signal=signal,
            quote_currency="USD",
            portfolio_equity=1000,
            requested_quantity=0.2,
        )
        payload = json.loads(request.model_dump_json())
        self.assertEqual(payload["requested_quantity"], "0.2")
        self.assertEqual(payload["quote_currency"], "USD")
        self.assertEqual(payload["signal"]["entry_price"], 100.25)

        with self.assertRaises(ValueError):
            RiskEvaluationRequest(
                signal=signal,
                quote_currency="USD",
                portfolio_equity=1000,
                requested_quantity=-0.2,
            )

    def test_risk_result_and_paper_portfolio_round_trip_as_json(self):
        result = RiskEvaluationResult(
            status="approved",
            approved_quantity=0.2,
            reasons=[],
        )
        self.assertEqual(json.loads(result.model_dump_json())["approved_quantity"], "0.2")

        snapshot = PaperPortfolioSnapshot(
            mode="paper",
            as_of="2026-12-07T12:00:00Z",
            cash_balances=[PaperBalance(asset="USD", available=980, locked=0)],
            positions=[PaperPosition(
                symbol="BTC-USD",
                base_quantity=0.2,
                average_entry_price=100,
                mark_price=None,
                unrealized_pnl=None,
            )],
            valuation_currency="USD",
            total_equity=None,
        )
        payload = json.loads(snapshot.model_dump_json())
        self.assertEqual(payload["mode"], "paper")
        self.assertEqual(payload["cash_balances"][0]["asset"], "USD")
        self.assertEqual(payload["positions"][0]["base_quantity"], 0.2)
        self.assertIsNone(payload["total_equity"])


if __name__ == "__main__":
    unittest.main()
