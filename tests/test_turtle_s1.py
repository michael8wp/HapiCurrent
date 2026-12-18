"""Turtle System 1 plugin: indicators, outcomes, skip filter, runner channel exit and no lookahead. Offline."""

import unittest
from decimal import Decimal

from backend import backtest_runner as br
from strategies import strategy001 as s001
from strategies import turtle_s1 as t1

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


def winner_then_breakout():
    """Flat, a breakout that trends and exits on the channel above its entry, flat again, a new breakout."""
    closes = [1.0] * 50
    closes += [1.0 + 0.01 * (i + 1) for i in range(15)]        # breakout and trend to 1.15
    closes += [1.15 - 0.01 * (i + 1) for i in range(15)]       # fall back to 1.00 (channel exit above entry)
    closes += [1.0] * 25
    closes += [1.05]                                           # new breakout
    return closes


def loser_then_breakout():
    """Flat, a breakout that fails through the 2N stop, flat lower, a new breakout."""
    closes = [1.0] * 60
    closes += [1.01, 0.95]
    closes += [0.95] * 42
    closes += [1.0]
    return closes


def evaluate_last(closes, params=None):
    candles = tuples_from_closes(closes)
    merged = dict(P)
    merged.update(params or {})
    return t1.evaluate_entry_core(candles, candles[-1][0] + STEP, merged)


def to_candles(tuples):
    return [br.Candle(t, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c))) for t, o, h, l, c in tuples]


class ParameterTests(unittest.TestCase):
    def test_defaults_are_the_source_rules(self):
        p = t1.normalize_params(None)
        self.assertEqual(p["timeframe"], "1d")
        self.assertEqual((p["entry_lookback"], p["exit_lookback"], p["atr_period"]), (20, 10, 20))
        self.assertEqual(p["stop_atr_multiple"], 2.0)
        self.assertTrue(p["skip_after_winner"])

    def test_rejects_bad_values(self):
        for bad in ({"timeframe": "3m"}, {"max_signal_age_candles": 3}, {"input_window": 10}, {"nope": 1},
                    {"stop_atr_multiple": 0}):
            with self.assertRaises(ValueError):
                t1.normalize_params(bad)

    def test_configuration_revision_tracks_timeframe_not_identity(self):
        a = t1.configuration_revision({"timeframe": "1h"})
        b = t1.configuration_revision({"timeframe": "4h"})
        self.assertNotEqual(a, b)
        self.assertEqual(a, t1.configuration_revision({"timeframe": "1h", "entry_lookback": 20}))
        self.assertTrue(a.startswith("cfg1-"))
        self.assertEqual(t1.manifest_for({"timeframe": "1h"})["strategy_version"],
                         t1.manifest_for({"timeframe": "4h"})["strategy_version"])

    def test_signal_id_formula_is_the_shared_one(self):
        kwargs = dict(strategy_id=t1.STRATEGY_ID, strategy_version="1", symbol="XRP-USD", timeframe="4h",
                      origin_candle_open=14400, side="BUY")
        self.assertEqual(t1.make_signal_id(**kwargs), s001.make_signal_id(**kwargs))

    def test_manifest_passes_runner_validation(self):
        for tf in ("15m", "1h", "4h", "1d"):
            m = br.validate_manifest(t1.manifest_for({"timeframe": tf}))
            self.assertEqual(m["primary_timeframe"], tf)
            self.assertEqual(m["exits"]["trailing_stop"]["type"], "channel")
            self.assertTrue(m["exits"]["target"]["none"])


class IndicatorTests(unittest.TestCase):
    def test_wilder_atr_matches_runner_atr(self):
        closes = [1.0 + 0.03 * ((i * 7) % 11 - 5) / 5 for i in range(80)]
        tuples = tuples_from_closes(closes)
        ours = t1.wilder_atr(tuples, 20)
        theirs = br.atr(to_candles(tuples), 20)
        self.assertIsNone(ours[19])
        self.assertAlmostEqual(ours[-1], float(theirs), places=9)

    def test_wilder_atr_seed(self):
        tuples = [(0, 1, 1, 1, 1), (1, 1, 2, 1, 1.5), (2, 1.5, 2, 1, 1.5), (3, 1.5, 1.6, 1.4, 1.5)]
        out = t1.wilder_atr(tuples, 2)
        self.assertAlmostEqual(out[2], 1.0)
        self.assertAlmostEqual(out[3], (1.0 * 1 + 0.2) / 2)

    def test_channels_exclude_the_current_candle(self):
        tuples = [(i, 1.0, 1.0 + i, 1.0 - i / 100, 1.0) for i in range(5)]
        self.assertEqual(t1.prior_high(tuples, 4, 3), 4.0)
        self.assertEqual(t1.prior_low(tuples, 4, 3), 0.97)
        self.assertIsNone(t1.prior_high(tuples, 2, 3))


class EntryTests(unittest.TestCase):
    def test_incomplete_and_stale_and_gap(self):
        short = tuples_from_closes([1.0] * 50)
        self.assertEqual(t1.evaluate_entry_core(short, short[-1][0] + STEP, P)["outcome"], "incomplete")
        full = tuples_from_closes([1.0] * 120)
        self.assertEqual(t1.evaluate_entry_core(full, full[-1][0] + 2 * STEP, P)["outcome"], "stale")
        gap = full[:60] + [(t + STEP, o, h, l, c) for t, o, h, l, c in full[60:]]
        self.assertEqual(t1.evaluate_entry_core(gap, gap[-1][0] + STEP, P)["outcome"], "incomplete")

    def test_unclosed_candle_is_refused(self):
        full = tuples_from_closes([1.0] * 120)
        with self.assertRaises(ValueError):
            t1.evaluate_entry_core(full, full[-1][0] + STEP - 1, P)

    def test_fresh_breakout_signals_and_continuation_does_not(self):
        closes = [1.0] * 110 + [1.05]
        res = evaluate_last(closes)
        self.assertEqual(res["outcome"], "signal")
        s = res["signal"]
        self.assertEqual(s["timeframe"], "1h")
        self.assertEqual(s["configuration_revision"], t1.configuration_revision(P))
        self.assertAlmostEqual(s["breakout_level"], 1.001)
        self.assertEqual(s["signal_time"], s["origin_candle_open"] + STEP)
        self.assertEqual(evaluate_last(closes + [1.06])["outcome"], "no_signal")
        self.assertEqual(evaluate_last([1.0] * 111)["outcome"], "no_signal")

    def test_skip_filter_after_winning_breakout(self):
        closes = winner_then_breakout()
        on = evaluate_last(closes, {"skip_after_winner": True})
        off = evaluate_last(closes, {"skip_after_winner": False})
        self.assertEqual(on["outcome"], "no_setup")
        self.assertEqual(on["last_breakout"]["result"], "winner")
        self.assertEqual(off["outcome"], "signal")

    def test_filter_takes_breakout_after_losing_breakout(self):
        res = evaluate_last(loser_then_breakout(), {"skip_after_winner": True})
        self.assertEqual(res["last_breakout"]["result"], "loser")
        self.assertEqual(res["outcome"], "signal")

    def test_filter_with_no_earlier_breakout_takes_the_trade(self):
        res = evaluate_last([1.0] * 110 + [1.05], {"skip_after_winner": True})
        self.assertEqual(res["last_breakout"]["result"], "none")
        self.assertEqual(res["outcome"], "signal")

    def test_no_lookahead(self):
        """Through the runner: decisions made on a truncated series match the same decisions on the full one."""
        closes = winner_then_breakout() + [1.07, 1.02, 0.99] * 5 + loser_then_breakout()[40:]
        rows = to_candles(tuples_from_closes(closes))
        plugin = t1.TurtleS1Plugin({"timeframe": "1h", "skip_after_winner": True})
        full = br.run_backtest(plugin, {"1h": br.Series("1h", rows)}, symbol="XRP-USD")["evaluations"]
        for cut in (101, 120, 150, len(rows) - 5):
            part = br.run_backtest(plugin, {"1h": br.Series("1h", rows[:cut])}, symbol="XRP-USD")["evaluations"]
            self.assertEqual(part, full[:len(part)])
        candles = tuples_from_closes(closes)
        with self.assertRaises(ValueError):
            t1.evaluate_entry_core(candles, candles[-2][0] + STEP, P)

    def test_exit_core_never_raises_an_exit(self):
        candles = tuples_from_closes([1.0] * 120)
        res = t1.evaluate_exit_core(candles, candles[-1][0] + STEP, P)
        self.assertEqual((res["invalidation"], res["signal_exit"]), (False, False))


class _FixedEntryPlugin:
    """Signals once at a given decision time; exits come from the manifest only."""

    def __init__(self, signal_at, exits):
        self.signal_at = signal_at
        self.manifest = {"strategy_id": "fixed", "strategy_version": "1", "primary_timeframe": "1h",
                         "entry": {"trigger_kind": "event"}, "exits": exits}

    def evaluate_entry(self, candles, evaluated_at, params):
        if evaluated_at != self.signal_at:
            return br.EntryEvaluation("no_signal")
        return br.EntryEvaluation("signal", br.EntrySignal("s1", "fixed", "1", "XRP-USD", "1h", "BUY",
                                                           evaluated_at - STEP, evaluated_at))

    def evaluate_exit(self, candles, evaluated_at, params, position):
        return br.ExitDecision()


def candle(i, o, h, l, c):
    return br.Candle(i * STEP, Decimal(o), Decimal(h), Decimal(l), Decimal(c))


class RunnerChannelExitTests(unittest.TestCase):
    INVALIDATION = {"coincides_with": "stop_loss"}

    def test_channel_exit_at_the_prior_low(self):
        rows = [candle(i, "1.0", "1.01", "0.99", "1.0") for i in range(3)]
        rows += [candle(3, "1.0", "1.10", "1.0", "1.08"), candle(4, "1.08", "1.12", "1.05", "1.10"),
                 candle(5, "1.10", "1.11", "0.98", "1.0")]
        exits = {"invalidation": self.INVALIDATION, "trailing_stop": {"type": "channel", "lookback_candles": 2}}
        res = br.run_backtest(_FixedEntryPlugin(3 * STEP, exits), {"1h": br.Series("1h", rows)}, symbol="XRP-USD")
        trade = res["trades"][0]
        self.assertEqual(trade["entry_price"], "1.0")
        self.assertEqual(trade["exit_price"], "1.0")   # lowest low of candles 3 and 4 is 1.0
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertTrue(trade["exit_detail"].startswith("trailing_stop: channel"))

    def test_channel_needs_a_full_lookback(self):
        rows = [candle(0, "1.0", "1.0", "1.0", "1.0"), candle(1, "1.0", "1.0", "0.5", "1.0")]
        exits = {"invalidation": self.INVALIDATION, "trailing_stop": {"type": "channel", "lookback_candles": 5}}
        res = br.run_backtest(_FixedEntryPlugin(STEP, exits), {"1h": br.Series("1h", rows)}, symbol="XRP-USD")
        self.assertEqual(res["trades"], [])
        self.assertEqual(res["pnl"]["open_at_end"]["exit_reason"], "end_of_data")

    def test_higher_protective_level_fills_first(self):
        # Entry at the open of candle 3 (1.0). Percent stop 0.90 sits below the channel low 0.95, so on
        # candle 4's fall both are touched and the higher one, the channel exit, fills.
        rows = [candle(i, "1.0", "1.0", "0.95", "1.0") for i in range(3)]
        rows += [candle(3, "1.0", "1.0", "1.0", "1.0"), candle(4, "1.0", "1.0", "0.80", "0.85")]
        exits = {"invalidation": self.INVALIDATION, "stop_loss": {"type": "percent", "pct": 10},
                 "trailing_stop": {"type": "channel", "lookback_candles": 2}}
        res = br.run_backtest(_FixedEntryPlugin(3 * STEP, exits), {"1h": br.Series("1h", rows)}, symbol="XRP-USD")
        trade = res["trades"][0]
        self.assertEqual(trade["exit_price"], "0.95")
        self.assertTrue(trade["exit_detail"].startswith("trailing_stop"))

    def test_gap_through_both_levels_uses_open_and_priority(self):
        rows = [candle(i, "1.0", "1.0", "0.95", "1.0") for i in range(3)]
        rows += [candle(3, "1.0", "1.0", "1.0", "1.0"), candle(4, "0.70", "0.75", "0.65", "0.70")]
        exits = {"invalidation": self.INVALIDATION, "stop_loss": {"type": "percent", "pct": 10},
                 "trailing_stop": {"type": "channel", "lookback_candles": 2}}
        res = br.run_backtest(_FixedEntryPlugin(3 * STEP, exits), {"1h": br.Series("1h", rows)}, symbol="XRP-USD")
        trade = res["trades"][0]
        self.assertEqual(trade["exit_price"], "0.70")
        self.assertEqual(trade["exit_detail"], "stop")


class ResampleTests(unittest.TestCase):
    def test_partial_buckets_are_dropped_and_alignment_is_utc(self):
        five = [br.Candle(t, Decimal(1), Decimal(2), Decimal("0.5"), Decimal(1)) for t in range(1800, 3 * 3600, 300)]
        hourly = br.resample(five, "5m", "1h")
        self.assertEqual([c.time for c in hourly], [3600, 7200])
        self.assertTrue(all(c.time % 3600 == 0 for c in hourly))


class EndToEndTests(unittest.TestCase):
    def test_runner_with_turtle_plugin(self):
        closes = loser_then_breakout() + [1.0 + 0.01 * i for i in range(1, 30)] + [1.25 - 0.02 * i for i in range(1, 15)]
        rows = to_candles(tuples_from_closes(closes))
        plugin = t1.TurtleS1Plugin({"timeframe": "1h", "skip_after_winner": False})
        res = br.run_backtest(plugin, {"1h": br.Series("1h", rows)}, symbol="XRP-USD", fee_rate="0.001")
        self.assertGreaterEqual(res["metadata"]["outcome_counts"]["signal"], 1)
        self.assertGreaterEqual(len(res["trades"]), 1)
        trade = res["trades"][-1]
        self.assertTrue(trade["exit_detail"].startswith("trailing_stop: channel"))
        self.assertGreater(Decimal(trade["net_return"]), 0)


if __name__ == "__main__":
    unittest.main()
