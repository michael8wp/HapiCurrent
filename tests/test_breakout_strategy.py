from datetime import datetime, timezone
import unittest

from backend.strategy import evaluate_xrp_long_breakout
from contracts import MarketCandle


AS_OF = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
AS_OF_SECONDS = int(AS_OF.timestamp())


def candles_5m(*, breakout=True):
    rows = []
    start = AS_OF_SECONDS - 61 * 300
    for index in range(61):
        close = 101.0 if breakout and index == 60 else 100.0
        high = 101.1 if breakout and index == 60 else 100.3
        rows.append(MarketCandle(
            time=start + index * 300,
            open=100.0,
            high=high,
            low=99.7,
            close=close,
            volume=1.0,
        ))
    return rows


def candles_1h(*, rising=True):
    start = AS_OF_SECONDS - 25 * 3600
    return [
        MarketCandle(
            time=start + index * 3600,
            open=100.0 + index * (0.1 if rising else 0.0),
            high=100.2 + index * (0.1 if rising else 0.0),
            low=99.8 + index * (0.1 if rising else 0.0),
            close=100.1 + index * (0.1 if rising else 0.0),
            volume=1.0,
        )
        for index in range(25)
    ]


def candles_4h(*, rising=True):
    start = AS_OF_SECONDS - 61 * 4 * 3600
    return [
        MarketCandle(
            time=start + index * 4 * 3600,
            open=100.0 + index * (0.2 if rising else 0.0),
            high=100.3 + index * (0.2 if rising else 0.0),
            low=99.7 + index * (0.2 if rising else 0.0),
            close=100.1 + index * (0.2 if rising else 0.0),
            volume=1.0,
        )
        for index in range(61)
    ]


class XrpLongBreakoutStrategyTests(unittest.TestCase):
    def test_emits_buy_for_closed_donchian_breakout_with_regime_and_er_gates(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m(),
            candles_1h=candles_1h(),
            candles_4h=candles_4h(),
            evaluated_at=AS_OF,
            max_data_age_seconds=300,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.strategy_id, "xrp-donchian48-er24-long-v1")
        self.assertEqual(result.side, "BUY")
        self.assertEqual(result.timeframe, "5m")
        self.assertEqual(result.timestamp, AS_OF)
        self.assertAlmostEqual(result.entry_price, 101.0)

    def test_returns_no_signal_without_a_breakout(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m(breakout=False),
            candles_1h=candles_1h(),
            candles_4h=candles_4h(),
            evaluated_at=AS_OF,
            max_data_age_seconds=300,
        )
        self.assertIsNone(result)

    def test_returns_no_signal_when_last_closed_bar_is_stale(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m(),
            candles_1h=candles_1h(),
            candles_4h=candles_4h(),
            evaluated_at=datetime.fromtimestamp(AS_OF_SECONDS + 301, tz=timezone.utc),
            max_data_age_seconds=300,
        )
        self.assertIsNone(result)

    def test_returns_no_signal_when_warmup_history_is_insufficient(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m()[:-1],
            candles_1h=candles_1h(),
            candles_4h=candles_4h(),
            evaluated_at=AS_OF,
            max_data_age_seconds=300,
        )
        self.assertIsNone(result)

    def test_returns_no_signal_when_hourly_efficiency_ratio_is_below_threshold(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m(),
            candles_1h=candles_1h(rising=False),
            candles_4h=candles_4h(),
            evaluated_at=AS_OF,
            max_data_age_seconds=300,
        )
        self.assertIsNone(result)

    def test_returns_no_signal_without_strict_four_hour_uptrend(self):
        result = evaluate_xrp_long_breakout(
            symbol="XRP-USD",
            candles_5m=candles_5m(),
            candles_1h=candles_1h(),
            candles_4h=candles_4h(rising=False),
            evaluated_at=AS_OF,
            max_data_age_seconds=300,
        )
        self.assertIsNone(result)

    def test_rejects_gapped_five_minute_history(self):
        bars = candles_5m()
        with self.assertRaisesRegex(ValueError, "timeframe gaps"):
            evaluate_xrp_long_breakout(
                symbol="XRP-USD",
                candles_5m=bars[:20] + bars[21:],
                candles_1h=candles_1h(),
                candles_4h=candles_4h(),
                evaluated_at=AS_OF,
                max_data_age_seconds=300,
            )

    def test_rejects_unsupported_product(self):
        with self.assertRaisesRegex(ValueError, "only supports XRP-USD"):
            evaluate_xrp_long_breakout(
                symbol="BTC-USD",
                candles_5m=candles_5m(),
                candles_1h=candles_1h(),
                candles_4h=candles_4h(),
                evaluated_at=AS_OF,
                max_data_age_seconds=300,
            )


if __name__ == "__main__":
    unittest.main()
