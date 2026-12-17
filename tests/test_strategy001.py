"""Strategy001 plugin: indicators, outcomes, exits, runner profit-only check and no lookahead. Offline."""

import unittest
from decimal import Decimal

from backend import backtest_runner as br
from backend import strategy as legacy
from strategies import strategy001 as s001

STEP = 300


def tuples_from_closes(closes, start=0, green=True):
    """Plain candle tuples; each candle opens at the previous close."""
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(((start + i) * STEP, o, max(o, c) * 1.001, min(o, c) * 0.999, c))
        prev = c
    return out


def down_then_up(n_down=300, n_up=120):
    closes = [2.0 - 0.002 * i for i in range(n_down)]
    base = closes[-1]
    closes += [base + 0.004 * (i + 1) for i in range(n_up)]
    return closes


def first_entry(candles):
    """Scan decision points; return (index, result) of the first signal or no_setup."""
    for end in range(s001.INPUT_WINDOW, len(candles) + 1):
        window = candles[:end]
        res = s001.evaluate_entry_core(window, window[-1][0] + STEP)
        if res["outcome"] in ("signal", "no_setup"):
            return end - 1, res
    return None, None


class IndicatorTests(unittest.TestCase):
    def test_ema_seeded_with_simple_average(self):
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        out = s001.ema_talib(values, 3)
        self.assertEqual(out[:2], [None, None])
        self.assertAlmostEqual(out[2], 2.0)
        self.assertAlmostEqual(out[3], 2.0 + 0.5 * (4.0 - 2.0))
        self.assertAlmostEqual(out[4], 3.0 + 0.5 * (5.0 - 3.0))

    def test_ema_too_short(self):
        self.assertEqual(s001.ema_talib([1.0, 2.0], 3), [None, None])

    def test_heikin_ashi(self):
        candles = [(0, 1.0, 3.0, 0.5, 2.0), (300, 2.0, 4.0, 1.0, 3.0)]
        ha_open, ha_close = s001.heikin_ashi(candles)
        self.assertAlmostEqual(ha_open[0], 1.5)
        self.assertAlmostEqual(ha_close[0], 1.625)
        self.assertAlmostEqual(ha_open[1], (1.5 + 1.625) / 2)
        self.assertAlmostEqual(ha_close[1], 2.5)

    def test_cross_definitions(self):
        self.assertTrue(s001.crossed_above(1.0, 2.0, 1.0, 1.5))   # equal before, above now
        self.assertFalse(s001.crossed_above(2.0, 3.0, 1.0, 1.5))  # already above
        self.assertTrue(s001.crossed_below(2.0, 1.0, 1.5, 1.5))
        self.assertFalse(s001.crossed_below(1.0, 0.5, 1.5, 1.5))

    def test_signal_id_matches_shared_formula(self):
        ours = s001.make_signal_id(strategy_id=s001.STRATEGY_ID, strategy_version="1", symbol="XRP-USD",
                                   timeframe="5m", origin_candle_open=1761309000, side="BUY")
        theirs = legacy.signal_id(strategy_id=s001.STRATEGY_ID, strategy_version="1", symbol="XRP-USD",
                                  timeframe="5m", origin_candle_time=1761309000, side="BUY")
        self.assertEqual(ours, theirs)


class EntryTests(unittest.TestCase):
    def test_incomplete_below_input_window(self):
        candles = tuples_from_closes([1.0] * 299)
        self.assertEqual(s001.evaluate_entry_core(candles, candles[-1][0] + STEP)["outcome"], "incomplete")

    def test_stale_when_latest_closed_candle_missing(self):
        candles = tuples_from_closes([1.0] * 300)
        self.assertEqual(s001.evaluate_entry_core(candles, candles[-1][0] + 2 * STEP)["outcome"], "stale")
        self.assertEqual(s001.evaluate_entry_core(candles, candles[-1][0] + 2 * STEP,
                                                  {"max_signal_age_candles": 2})["outcome"], "no_signal")

    def test_max_age_hard_cap(self):
        candles = tuples_from_closes([1.0] * 300)
        with self.assertRaises(ValueError):
            s001.evaluate_entry_core(candles, candles[-1][0] + STEP, {"max_signal_age_candles": 3})

    def test_unclosed_candle_refused(self):
        candles = tuples_from_closes([1.0] * 300)
        with self.assertRaises(ValueError):
            s001.evaluate_entry_core(candles, candles[-1][0] + STEP - 1)

    def test_gap_inside_window_is_incomplete(self):
        candles = tuples_from_closes([1.0] * 301)
        del candles[150]
        self.assertEqual(s001.evaluate_entry_core(candles, candles[-1][0] + STEP)["outcome"], "incomplete")

    def test_cross_up_gives_signal_on_the_cross_candle_only(self):
        candles = tuples_from_closes(down_then_up())
        index, res = first_entry(candles)
        self.assertIsNotNone(index)
        self.assertEqual(res["outcome"], "signal")
        sig = res["signal"]
        self.assertEqual(sig["origin_candle_open"], candles[index][0])
        self.assertEqual(sig["signal_time"], candles[index][0] + STEP)
        self.assertEqual(sig["strategy_id"], "freqtrade-strategy001-ema-cross-ha-long")
        nxt = candles[:index + 2]
        self.assertEqual(s001.evaluate_entry_core(nxt, nxt[-1][0] + STEP)["outcome"], "no_signal")

    def test_red_heikin_ashi_gives_no_setup(self):
        candles = tuples_from_closes(down_then_up())
        index, _ = first_entry(candles)
        t, o, h, l, c = candles[index]
        # Same close (so the same EMAs and the same cross) but a long lower wick drags ha_close down.
        candles[index] = (t, c, c, c * 0.5, c)
        res = s001.evaluate_entry_core(candles[:index + 1], t + STEP)
        self.assertEqual(res["outcome"], "no_setup")

    def test_uses_only_the_fixed_window(self):
        candles = tuples_from_closes(down_then_up())
        index, res = first_entry(candles)
        longer = tuples_from_closes([5.0] * 50, start=-50) + candles[:index + 1]
        self.assertEqual(s001.evaluate_entry_core(longer, candles[index][0] + STEP), res)


class ExitTests(unittest.TestCase):
    def test_invalidation_when_fast_crosses_back_below(self):
        closes = [1.0 + 0.002 * i for i in range(300)] + [1.6 - 0.01 * i for i in range(60)]
        candles = tuples_from_closes(closes)
        fired = [end for end in range(300, len(candles) + 1)
                 if s001.evaluate_exit_core(candles[:end], candles[end - 1][0] + STEP)["invalidation"]]
        self.assertEqual(len(fired), 1)

    def test_exit_with_incomplete_inputs_raises_nothing(self):
        candles = tuples_from_closes([1.0] * 10)
        res = s001.evaluate_exit_core(candles, candles[-1][0] + STEP)
        self.assertEqual((res["invalidation"], res["signal_exit"]), (False, False))


class ManifestTests(unittest.TestCase):
    def test_manifest_valid_and_matches_spec(self):
        m = br.validate_manifest(s001.Strategy001Plugin().manifest)
        self.assertEqual(m["strategy_id"], "freqtrade-strategy001-ema-cross-ha-long")
        self.assertEqual(m["strategy_version"], "1")
        self.assertEqual(m["input_windows"], {"5m": 300})
        self.assertEqual(m["max_signal_age_candles"], 1)
        self.assertEqual([(s["after_candles"], s["pct"]) for s in m["exits"]["target"]["schedule"]],
                         [(0, 5), (4, 4), (6, 3), (12, 1)])
        self.assertEqual(m["exits"]["stop_loss"], {"type": "percent", "pct": 10, "origin": "source"})
        self.assertTrue(m["exits"]["signal_exit"]["profit_only"])
        self.assertEqual(m["exits"]["invalidation"]["chosen"], "A")

    def test_undeclared_signal_exit_is_not_raised(self):
        closes = [1.0 + 0.002 * i for i in range(300)]
        candles = [br.Candle(t, *(Decimal(str(v)) for v in (o, h, l, c))) for t, o, h, l, c in tuples_from_closes(closes)]
        plugin = s001.Strategy001Plugin()
        plugin.manifest["exits"].pop("signal_exit")
        view = None
        original = s001.evaluate_exit_core
        s001.evaluate_exit_core = lambda *a, **k: {"invalidation": False, "signal_exit": True, "detail": "x"}
        try:
            self.assertFalse(plugin.evaluate_exit({"5m": candles}, candles[-1].time + STEP, {}, view).signal_exit)
            self.assertTrue(s001.Strategy001Plugin().evaluate_exit({"5m": candles}, candles[-1].time + STEP, {},
                                                                   view).signal_exit)
        finally:
            s001.evaluate_exit_core = original

    def test_plugin_copies_manifest(self):
        a = s001.Strategy001Plugin()
        a.manifest["exits"].pop("target")
        self.assertIn("target", s001.Strategy001Plugin().manifest["exits"])


class ScriptedSignalExit:
    """Enters at candle 0, raises a signal exit at candle 2."""

    def __init__(self):
        self.manifest = {"strategy_id": "scripted", "strategy_version": "1", "primary_timeframe": "5m",
                         "entry": {"trigger_kind": "event"},
                         "exits": {"invalidation": {"rule": "scripted"}, "signal_exit": {"profit_only": True},
                                   "trailing_stop": {"none": True}, "max_hold": {"none": True}}}

    def evaluate_entry(self, candles, evaluated_at, params):
        if evaluated_at == STEP:
            return br.EntryEvaluation("signal", br.EntrySignal("sig-0", "scripted", "1", "XRP-USD", "5m", "BUY",
                                                               0, STEP, 100.0))
        return br.EntryEvaluation("no_signal")

    def evaluate_exit(self, candles, evaluated_at, params, position):
        return br.ExitDecision(False, evaluated_at == 3 * STEP, "scripted")


def series(rows):
    return {"5m": br.Series("5m", [br.Candle(i * STEP, *(Decimal(str(v)) for v in r)) for i, r in enumerate(rows)])}


class RunnerProfitOnlyTests(unittest.TestCase):
    rows = [(100, 100, 100, 100), (100, 100, 100, 100), (100, 101, 100, 100.5), (100, 100, 100, 100)]

    def test_signal_exit_fires_when_net_in_profit(self):
        res = br.run_backtest(ScriptedSignalExit(), series(self.rows), symbol="XRP-USD", fee_rate="0")
        self.assertEqual(res["trades"][0]["exit_reason"], "signal_exit")
        self.assertEqual(res["pnl"]["signal_exit_suppressed_not_in_profit"], 0)

    def test_signal_exit_suppressed_when_fees_eat_the_profit(self):
        res = br.run_backtest(ScriptedSignalExit(), series(self.rows), symbol="XRP-USD", fee_rate="0.003")
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["pnl"]["open_at_end"]["exit_reason"], "end_of_data")
        self.assertEqual(res["pnl"]["signal_exit_raised"], 1)
        self.assertEqual(res["pnl"]["signal_exit_suppressed_not_in_profit"], 1)


class NoLookaheadTests(unittest.TestCase):
    def test_truncated_data_gives_the_same_earlier_results(self):
        closes = down_then_up(300, 150) + [2.0 - 0.005 * i for i in range(150)] + [1.3 + 0.004 * i for i in range(150)]
        rows = [(o, h, l, c) for _, o, h, l, c in tuples_from_closes(closes)]
        full = br.run_backtest(s001.Strategy001Plugin(), series(rows), symbol="XRP-USD", fee_rate="0.001")
        cut = 520
        part = br.run_backtest(s001.Strategy001Plugin(), series(rows[:cut]), symbol="XRP-USD", fee_rate="0.001")
        self.assertGreater(full["metadata"]["signal_count"], 0)
        self.assertEqual(full["evaluations"][:cut], part["evaluations"])
        closed_before = [t for t in full["trades"] if t["exit_time"] <= cut * STEP]
        self.assertEqual(closed_before, [t for t in part["trades"] if t["exit_reason"] != "end_of_data"])


if __name__ == "__main__":
    unittest.main()
