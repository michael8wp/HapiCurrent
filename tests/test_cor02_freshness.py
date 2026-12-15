"""COR-02 multi-timeframe freshness and signal time. Diagnostic preview only; fixture candles."""

from datetime import datetime, timedelta, timezone
import unittest

import run
from fastapi.testclient import TestClient

import test_breakout_strategy as b
import test_risk_evaluation as r
from backend.risk import evaluate_risk
from backend.strategy import evaluate_xrp_long_breakout, evaluate_xrp_long_breakout_outcome
from contracts import StrategyEvaluationRequest


def shifted(rows, seconds):
    return [row.model_copy(update={"time": row.time - seconds}) for row in rows]


class MultiTimeframeFreshnessTests(unittest.TestCase):
    def route(self, c5, c1h, c4h, evaluated_at=b.AS_OF, max_age=60):
        async def fetch(symbol, timeframe, count):
            return {"5m": c5, "1h": c1h, "4h": c4h}[timeframe]
        app = run.create_app()
        app.dependency_overrides[run.get_market_candle_fetcher] = lambda: fetch
        with TestClient(app) as client:
            data = StrategyEvaluationRequest(strategy_id=run.STRATEGY_ID, symbol="XRP-USD",
                                             evaluated_at=evaluated_at, max_data_age_seconds=max_age)
            response = client.post("/api/v1/strategy/evaluate", json=data.model_dump(mode="json"))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def outcome(self, c5, c1h, c4h, evaluated_at=b.AS_OF, max_age=60):
        return evaluate_xrp_long_breakout_outcome(
            symbol="XRP-USD", candles_5m=c5, candles_1h=c1h, candles_4h=c4h,
            evaluated_at=evaluated_at, max_data_age_seconds=max_age)

    def test_fresh_fixture_gives_signal(self):
        body = self.route(b.candles_5m(), b.candles_1h(), b.candles_4h())
        self.assertEqual((body["status"], body["freshness"], body["outcome"]), ("signal", "current", "signal"))

    def test_probe_case_old_hourly_and_four_hour_histories_are_stale(self):
        # Research probe: fresh 5m candles, 1h and 4h histories shifted back one day.
        # Before COR-02: freshness current and a BUY signal.
        body = self.route(b.candles_5m(), shifted(b.candles_1h(), 86400), shifted(b.candles_4h(), 86400))
        self.assertEqual((body["status"], body["freshness"], body["outcome"], body["signal"]),
                         ("no_signal", "stale", "stale", None))
        signal, outcome = self.outcome(b.candles_5m(), shifted(b.candles_1h(), 86400), shifted(b.candles_4h(), 86400))
        self.assertEqual((signal, outcome), (None, "stale"))
        self.assertIsNone(evaluate_xrp_long_breakout(
            symbol="XRP-USD", candles_5m=b.candles_5m(), candles_1h=shifted(b.candles_1h(), 86400),
            candles_4h=shifted(b.candles_4h(), 86400), evaluated_at=b.AS_OF, max_data_age_seconds=60))

    def test_each_higher_timeframe_is_checked_independently(self):
        for name, c1h, c4h in (("1h", shifted(b.candles_1h(), 3600), b.candles_4h()),
                               ("4h", b.candles_1h(), shifted(b.candles_4h(), 14400))):
            with self.subTest(missing=name):
                body = self.route(b.candles_5m(), c1h, c4h)
                self.assertEqual((body["freshness"], body["outcome"], body["signal"]), ("stale", "stale", None))

    def test_missing_latest_five_minute_candle_is_stale_even_within_max_age(self):
        # Evaluated 5 minutes after the fixture time with max age 1 hour: the 12:00 5m candle is missing.
        later = b.AS_OF + timedelta(minutes=5)
        body = self.route(b.candles_5m(), b.candles_1h(), b.candles_4h(), evaluated_at=later, max_age=3600)
        self.assertEqual((body["freshness"], body["signal"]), ("stale", None))

    def test_higher_timeframe_current_within_its_own_bucket(self):
        # 12:03: the 12:00 5m candle is the latest expected; 1h and 4h expectations are unchanged.
        body = self.route(b.candles_5m(), b.candles_1h(), b.candles_4h(),
                          evaluated_at=b.AS_OF + timedelta(minutes=3), max_age=300)
        self.assertEqual(body["freshness"], "current")

    def test_incomplete_history_is_distinct_from_stale(self):
        body = self.route(b.candles_5m()[-30:], b.candles_1h(), b.candles_4h())
        self.assertEqual((body["status"], body["freshness"], body["outcome"]), ("no_signal", "incomplete", "incomplete"))
        self.assertEqual(self.outcome(b.candles_5m()[-30:], b.candles_1h(), b.candles_4h())[1], "incomplete")

    def test_no_setup_and_valid_no_signal_are_distinct(self):
        no_breakout = self.route(b.candles_5m(breakout=False), b.candles_1h(), b.candles_4h())
        self.assertEqual((no_breakout["status"], no_breakout["freshness"], no_breakout["outcome"]),
                         ("no_signal", "current", "no_signal"))
        gated = self.route(b.candles_5m(), b.candles_1h(rising=False), b.candles_4h())
        self.assertEqual((gated["status"], gated["freshness"], gated["outcome"]),
                         ("no_signal", "current", "no_setup"))
        trend = self.route(b.candles_5m(), b.candles_1h(), b.candles_4h(rising=False))
        self.assertEqual(trend["outcome"], "no_setup")


class SignalTimeTests(unittest.TestCase):
    def decide(self, **signal_update):
        signal = r.make_request().signal.model_copy(update=signal_update)
        return evaluate_risk(r.make_request(signal=signal), r.make_policy(), r.make_context(), evaluated_at=r.NOW)

    def test_future_signal_is_rejected(self):
        for delta in (timedelta(microseconds=1), timedelta(days=1)):
            with self.subTest(delta=delta):
                result = self.decide(timestamp=r.NOW + delta)
                self.assertEqual((result.status, result.approved_quantity, result.reason_codes),
                                 ("rejected", None, ["FUTURE_SIGNAL"]))

    def test_signal_at_evaluation_time_is_accepted(self):
        self.assertEqual(self.decide(timestamp=r.NOW).status, "approved")

    def test_past_signal_is_not_rejected_as_future(self):
        # Not FUTURE_SIGNAL; since the 2026-12-15 signal age rule a day-old signal is STALE_SIGNAL.
        result = self.decide(timestamp=r.NOW - timedelta(days=1))
        self.assertEqual((result.status, result.reason_codes), ("rejected", ["STALE_SIGNAL"]))

    def test_future_sell_signal_is_rejected_too(self):
        result = self.decide(side="SELL", timestamp=r.NOW + timedelta(minutes=1))
        self.assertIn("FUTURE_SIGNAL", result.reason_codes)


if __name__ == "__main__":
    unittest.main()
