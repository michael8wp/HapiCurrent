"""COR-02 follow-up (Kryso 2026-12-15): signal age limit in candles and stable signal IDs."""

from datetime import timedelta
from unittest import mock
import unittest

import test_breakout_strategy as b
import test_risk_evaluation as r
from backend import strategy
from backend.admission import DecisionRefs
from backend.orders import valid_id
from backend.risk import evaluate_risk
from backend.strategy import (STRATEGY_ID, check_max_signal_age_candles, evaluate_xrp_long_breakout,
                              max_signal_age_candles, signal_id)


def risk(signal_time, strategy_id="xrp-example", timeframe="1h", side="BUY"):
    signal = r.make_request().signal.model_copy(update={"timestamp": signal_time, "strategy_id": strategy_id,
                                                        "timeframe": timeframe, "side": side})
    return evaluate_risk(r.make_request(signal=signal), r.make_policy(), r.make_context(), evaluated_at=r.NOW)


def emit(evaluated_at=b.AS_OF, c5=None):
    return evaluate_xrp_long_breakout(symbol="XRP-USD", candles_5m=c5 or b.candles_5m(), candles_1h=b.candles_1h(),
                                      candles_4h=b.candles_4h(), evaluated_at=evaluated_at, max_data_age_seconds=300)


class SignalAgeTests(unittest.TestCase):
    def test_default_max_1_strict_allows_only_age_0_before_the_next_candle_closes(self):
        # Age = candles of the signal's timeframe (1h here) closed after the signal timestamp.
        self.assertEqual(max_signal_age_candles("xrp-example"), 1)
        self.assertEqual(max_signal_age_candles(STRATEGY_ID), 1)
        self.assertEqual(risk(r.NOW).status, "approved")  # age 0
        self.assertEqual(risk(r.NOW - timedelta(minutes=59)).reason_codes, ["STALE_SIGNAL"])  # 11:01 is age 1 at 12:00
        boundary = risk(r.NOW - timedelta(hours=1))  # age 1: the next candle has closed
        self.assertEqual((boundary.status, boundary.approved_quantity, boundary.reason_codes),
                         ("rejected", None, ["STALE_SIGNAL"]))
        old = risk(r.NOW - timedelta(hours=2))  # age 2
        self.assertEqual((old.status, old.approved_quantity, old.reason_codes), ("rejected", None, ["STALE_SIGNAL"]))

    def test_age_counts_candles_of_the_signals_own_timeframe(self):
        # Signal at 11:50, evaluated 12:00. Age on 5m: 2 (11:55 and 12:00 closes). Age on 1h: 1 (12:00 close).
        # With a declared max of 2 (strict), age 1 is accepted and age 2 is rejected.
        with mock.patch.dict(strategy.SIGNAL_MAX_AGE_CANDLES, {"wide": 2}):
            self.assertEqual(risk(r.NOW - timedelta(minutes=10), timeframe="5m", strategy_id="wide").reason_codes,
                             ["STALE_SIGNAL"])
            self.assertEqual(risk(r.NOW - timedelta(minutes=10), timeframe="1h", strategy_id="wide").status, "approved")

    def test_declared_max_2_strict_allows_ages_0_and_1_and_rejects_age_2(self):
        with mock.patch.dict(strategy.SIGNAL_MAX_AGE_CANDLES, {"wide": 2}):
            self.assertEqual(risk(r.NOW, strategy_id="wide").status, "approved")  # age 0
            self.assertEqual(risk(r.NOW - timedelta(hours=1), strategy_id="wide").status, "approved")  # age 1
            self.assertEqual(risk(r.NOW - timedelta(hours=2), strategy_id="wide").reason_codes,
                             ["STALE_SIGNAL"])  # age 2

    def test_declared_maximum_of_3_or_outside_1_to_2_is_a_validation_error(self):
        self.assertEqual(check_max_signal_age_candles(2), 2)
        for bad in (3, 4, 0, -1, 2.0, "2", True, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_max_signal_age_candles(bad)
        with mock.patch.dict(strategy.SIGNAL_MAX_AGE_CANDLES, {"bad": 3}):
            with self.assertRaises(ValueError):
                risk(r.NOW, strategy_id="bad")

    def test_stale_sell_signal_is_rejected_too(self):
        self.assertEqual(risk(r.NOW - timedelta(hours=2), side="SELL").reason_codes, ["STALE_SIGNAL"])

    def test_future_signal_still_rejected_as_future(self):
        self.assertEqual(risk(r.NOW + timedelta(hours=1)).reason_codes, ["FUTURE_SIGNAL"])


class SignalIdTests(unittest.TestCase):
    def test_strategy_signal_carries_id_usable_as_strategy_signal_id(self):
        signal = emit()
        self.assertIsNotNone(signal)
        self.assertRegex(signal.signal_id, r"^sig1-[0-9a-f]{32}$")
        self.assertTrue(valid_id(signal.signal_id))
        self.assertEqual(DecisionRefs(strategy_signal_id=signal.signal_id).strategy_signal_id, signal.signal_id)

    def test_same_setup_refires_with_same_id(self):
        first = emit()
        again = emit(evaluated_at=b.AS_OF + timedelta(minutes=2))
        self.assertEqual(first.signal_id, again.signal_id)
        self.assertEqual(first.signal_id, emit().signal_id)

    def test_id_is_anchored_to_origin_fields(self):
        base = dict(strategy_id=STRATEGY_ID, strategy_version="1", symbol="XRP-USD", timeframe="5m",
                    origin_candle_time=1000, side="BUY")
        origin = signal_id(**base)
        self.assertEqual(origin, signal_id(**base))
        for field, value in (("strategy_id", "other"), ("strategy_version", "2"), ("symbol", "BTC-USD"),
                             ("timeframe", "1h"), ("origin_candle_time", 1300), ("side", "SELL")):
            with self.subTest(field=field):
                self.assertNotEqual(origin, signal_id(**{**base, field: value}))
        self.assertEqual(emit().signal_id, signal_id(**{**base, "origin_candle_time": b.AS_OF_SECONDS - 300}))


if __name__ == "__main__":
    unittest.main()
