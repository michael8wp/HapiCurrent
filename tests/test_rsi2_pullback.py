"""Connors RSI(2) pullback plugin: indicators, outcomes, exits, runner integration and no lookahead. Offline."""

import unittest
from decimal import Decimal

from backend import backtest_runner as br
from strategies import rsi2_pullback as r2
from strategies import strategy001 as s001

STEP = 3600  # tests run the plugin on 1h candles
P = {"timeframe": "1h"}


def tuples_from_closes(closes, start=0, step=STEP):
    """Plain candle tuples; each candle opens at the previous close, wicks 0.1% beyond the body."""
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(((start + i) * step, o, max(o, c) * 1.001, min(o, c) * 0.999, c))
        prev = c
    return out


def uptrend(n=230, start=1.0, slope=0.002):
    return [start + slope * i for i in range(n)]


def to_candles(tuples):
    return [br.Candle(t, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c))) for t, o, h, l, c in tuples]


def evaluate_last(closes, params=None):
    candles = tuples_from_closes(closes)
    merged = dict(P)
    merged.update(params or {})
    return r2.evaluate_entry_core(candles, candles[-1][0] + STEP, merged)


class ParameterTests(unittest.TestCase):
    def test_defaults_are_the_source_rules(self):
        p = r2.normalize_params(None)
        self.assertEqual((p["timeframe"], p["rsi_period"], p["trend_sma"], p["exit_sma"]), ("1d", 2, 200, 5))
        self.assertEqual(p["rsi_entry_below"], 10.0)
        self.assertGreaterEqual(p["input_window"], 200)

    def test_rejects_bad_values(self):
        for bad in ({"timeframe": "3m"}, {"max_signal_age_candles": 3}, {"input_window": 150}, {"nope": 1},
                    {"rsi_entry_below": 0}, {"max_hold_candles": 0}):
            with self.assertRaises(ValueError):
                r2.normalize_params(bad)

    def test_configuration_revision(self):
        a = r2.configuration_revision({"timeframe": "1h"})
        self.assertNotEqual(a, r2.configuration_revision({"timeframe": "4h"}))
        self.assertNotEqual(a, r2.configuration_revision({"timeframe": "1h", "rsi_entry_below": 5}))
        self.assertEqual(a, r2.configuration_revision({"timeframe": "1h", "rsi_entry_below": 10}))
        self.assertTrue(a.startswith("cfg1-"))

    def test_signal_id_formula_is_the_shared_one(self):
        kwargs = dict(strategy_id=r2.STRATEGY_ID, strategy_version="1", symbol="XRP-USD", timeframe="1h",
                      origin_candle_open=3600, side="BUY")
        self.assertEqual(r2.make_signal_id(**kwargs), s001.make_signal_id(**kwargs))

    def test_manifest_passes_runner_validation(self):
        for tf in ("15m", "1h", "4h", "1d"):
            m = br.validate_manifest(r2.manifest_for({"timeframe": tf}))
            self.assertEqual(m["exits"]["max_hold"]["candles"], 10)
            self.assertTrue(m["exits"]["stop_loss"]["none"])
            self.assertFalse(m["exits"]["signal_exit"]["profit_only"])
        m = r2.manifest_for({"invalidation_below_trend_sma": False, "max_hold_candles": None})
        self.assertTrue(m["exits"]["invalidation"]["none"])
        self.assertTrue(m["exits"]["max_hold"]["none"])


class IndicatorTests(unittest.TestCase):
    def test_sma(self):
        self.assertAlmostEqual(r2.sma_last([1, 2, 3, 4, 5], 2), 4.5)
        self.assertIsNone(r2.sma_last([1, 2], 3))

    def test_wilder_rsi_by_hand(self):
        closes = [10.0, 11.0, 10.5, 10.0, 12.0]
        out = r2.wilder_rsi(closes, 2)
        self.assertEqual(out[:2], [None, None])
        # changes +1, -0.5 -> gain 0.5, loss 0.25 -> RSI 66.67
        self.assertAlmostEqual(out[2], 100 - 100 / (1 + 2))
        # change -0.5 -> gain 0.25, loss 0.375
        self.assertAlmostEqual(out[3], 100 - 100 / (1 + 0.25 / 0.375))
        # change +2 -> gain 1.125, loss 0.1875
        self.assertAlmostEqual(out[4], 100 - 100 / (1 + 1.125 / 0.1875))

    def test_rsi_edges(self):
        self.assertEqual(r2.wilder_rsi([1.0, 2.0, 3.0, 4.0], 2)[-1], 100.0)
        self.assertEqual(r2.wilder_rsi([1.0, 1.0, 1.0], 2)[-1], 50.0)
        self.assertLess(r2.wilder_rsi([4.0, 3.0, 2.0, 1.0], 2)[-1], 1e-9)


class EntryTests(unittest.TestCase):
    def test_incomplete_stale_gap_and_unclosed(self):
        short = tuples_from_closes(uptrend(150))
        self.assertEqual(r2.evaluate_entry_core(short, short[-1][0] + STEP, P)["outcome"], "incomplete")
        full = tuples_from_closes(uptrend(230))
        self.assertEqual(r2.evaluate_entry_core(full, full[-1][0] + 2 * STEP, P)["outcome"], "stale")
        gap = full[:100] + [(t + STEP, o, h, l, c) for t, o, h, l, c in full[100:]]
        self.assertEqual(r2.evaluate_entry_core(gap, gap[-1][0] + STEP, P)["outcome"], "incomplete")
        with self.assertRaises(ValueError):
            r2.evaluate_entry_core(full, full[-1][0] + STEP - 1, P)

    def test_dip_in_uptrend_signals(self):
        closes = uptrend() + [1.44, 1.42]
        res = evaluate_last(closes)
        self.assertEqual(res["outcome"], "signal")
        s = res["signal"]
        self.assertLess(s["rsi_at_signal"], 10)
        self.assertEqual(s["timeframe"], "1h")
        self.assertEqual(s["configuration_revision"], r2.configuration_revision(P))
        self.assertEqual(s["signal_time"], s["origin_candle_open"] + STEP)

    def test_no_dip_is_no_signal(self):
        self.assertEqual(evaluate_last(uptrend())["outcome"], "no_signal")

    def test_dip_below_trend_sma_is_no_setup(self):
        closes = [2.0 - 0.002 * i for i in range(230)] + [1.5, 1.48]
        self.assertEqual(evaluate_last(closes)["outcome"], "no_setup")

    def test_threshold_variant(self):
        closes = uptrend() + [1.433]  # a mild dip
        rsi = r2.wilder_rsi(closes, 2)[-1]
        self.assertTrue(5 < rsi < 10, rsi)
        self.assertEqual(evaluate_last(closes, {"rsi_entry_below": 10})["outcome"], "signal")
        self.assertEqual(evaluate_last(closes, {"rsi_entry_below": 5})["outcome"], "no_signal")


class ExitTests(unittest.TestCase):
    def test_signal_exit_on_close_above_exit_sma(self):
        candles = tuples_from_closes(uptrend() + [1.44, 1.42, 1.47])
        res = r2.evaluate_exit_core(candles, candles[-1][0] + STEP, P)
        self.assertTrue(res["signal_exit"])
        self.assertFalse(res["invalidation"])

    def test_invalidation_on_close_below_trend_sma(self):
        candles = tuples_from_closes(uptrend() + [1.0])
        res = r2.evaluate_exit_core(candles, candles[-1][0] + STEP, P)
        self.assertTrue(res["invalidation"])
        off = r2.evaluate_exit_core(candles, candles[-1][0] + STEP, dict(P, invalidation_below_trend_sma=False))
        self.assertFalse(off["invalidation"])


class RunnerTests(unittest.TestCase):
    def series(self, closes):
        return {"1h": br.Series("1h", to_candles(tuples_from_closes(closes)))}

    def test_dip_and_bounce_round_trip(self):
        closes = uptrend() + [1.44, 1.42, 1.43, 1.47, 1.48]
        res = br.run_backtest(r2.RSI2PullbackPlugin(P), self.series(closes), symbol="XRP-USD", fee_rate="0.001")
        trade = res["trades"][0]
        self.assertEqual(trade["exit_reason"], "signal_exit")
        self.assertEqual(trade["entry_price"], "1.42")   # next open = signal close in this synthetic series
        self.assertEqual(trade["exit_price"], "1.47")

    def test_max_hold_exit(self):
        closes = uptrend() + [1.44, 1.42] + [1.42 - 0.0001 * i for i in range(1, 15)]
        res = br.run_backtest(r2.RSI2PullbackPlugin(dict(P, max_hold_candles=3)), self.series(closes),
                              symbol="XRP-USD")
        self.assertEqual(res["trades"][0]["exit_reason"], "timed_out")
        self.assertEqual(res["trades"][0]["candles_held"], 3)

    def test_engine_stop_precedes_rsi_invalidation_only_in_risk_run(self):
        closes = uptrend() + [1.44, 1.42, 1.0, 1.0, 1.0, 1.6]
        res = br.run_backtest(r2.RSI2PullbackPlugin(P), self.series(closes),
                              symbol="XRP-USD", apply_risk_stop=True)
        self.assertTrue(res["pnl"]["assumptions"]["apply_risk_stop"])
        self.assertEqual(res["trades"][0]["exit_reason"], "stop")

    def test_invalidation_exit_and_variant_without_it(self):
        closes = uptrend() + [1.44, 1.42, 1.0, 1.0, 1.0, 1.6]
        res = br.run_backtest(r2.RSI2PullbackPlugin(P), self.series(closes), symbol="XRP-USD")
        self.assertEqual(res["trades"][0]["exit_reason"], "invalidation")
        res = br.run_backtest(r2.RSI2PullbackPlugin(dict(P, invalidation_below_trend_sma=False)),
                              self.series(closes), symbol="XRP-USD")
        self.assertEqual(res["trades"][0]["exit_reason"], "signal_exit")

    def test_no_lookahead(self):
        closes = uptrend() + [1.44, 1.42, 1.47, 1.40, 1.38, 1.45, 1.46, 1.30, 1.50] * 3
        full = br.run_backtest(r2.RSI2PullbackPlugin(P), self.series(closes), symbol="XRP-USD")["evaluations"]
        for cut in (211, 235, 245, len(closes) - 2):
            part = br.run_backtest(r2.RSI2PullbackPlugin(P), self.series(closes[:cut]), symbol="XRP-USD")["evaluations"]
            self.assertEqual(part, full[:len(part)])


if __name__ == "__main__":
    unittest.main()
