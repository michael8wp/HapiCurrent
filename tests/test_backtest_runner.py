"""Backtest runner for strategy plugins. Synthetic candles plus the Donchian control adapter. Offline."""

import unittest
from decimal import Decimal

from backend import backtest_runner as br


def candle(i, o, h, l, c, step=300):
    return br.Candle(i * step, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c)))


class ScriptedPlugin:
    """Enters on the candles listed in entries; exits by rules given in the constructor."""

    def __init__(self, entries=(), exits=None, invalidation_at=(), signal_exit_at=(), trigger_kind="event",
                 invalidation_declared=True):
        self.entries = set(entries)
        self.invalidation_at = set(invalidation_at)
        self.signal_exit_at = set(signal_exit_at)
        exits = dict(exits or {})
        if invalidation_declared:
            exits.setdefault("invalidation", {"rule": "scripted"})
        self.manifest = {
            "strategy_id": "scripted", "strategy_version": "1", "primary_timeframe": "5m",
            "entry": {"trigger_kind": trigger_kind}, "exits": exits,
        }

    def evaluate_entry(self, candles, evaluated_at, params):
        index = evaluated_at // 300 - 1
        if index in self.entries:
            return br.EntryEvaluation("signal", br.EntrySignal(
                f"sig-{index}", "scripted", "1", "XRP-USD", "5m", "BUY", index * 300, evaluated_at,
                float(candles["5m"][-1].close)))
        return br.EntryEvaluation("no_signal")

    def evaluate_exit(self, candles, evaluated_at, params, position):
        index = evaluated_at // 300 - 1
        return br.ExitDecision(index in self.invalidation_at, index in self.signal_exit_at)


def series_of(rows):
    return {"5m": br.Series("5m", [candle(i, *row) for i, row in enumerate(rows)])}


FLAT = (100, 100, 100, 100)


class ManifestTests(unittest.TestCase):
    def test_missing_invalidation_is_malformed(self):
        plugin = ScriptedPlugin(invalidation_declared=False)
        with self.assertRaises(br.ManifestError):
            br.run_backtest(plugin, series_of([FLAT]), symbol="XRP-USD")

    def test_control_flag_allows_replay(self):
        plugin = br.DonchianControlPlugin()
        self.assertTrue(plugin.manifest["control_replay_without_invalidation"])
        br.validate_manifest(plugin.manifest)


class ExitTests(unittest.TestCase):
    def test_entry_fills_next_open_and_target(self):
        rows = [FLAT, FLAT, (100, 100, 100, 100), (101, 106, 100, 105), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"pct": 5}})
        result = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")
        trade = result["trades"][0]
        self.assertEqual(trade["entry_time"], 600)
        self.assertEqual(trade["entry_price"], "100")
        self.assertEqual(trade["exit_reason"], "target")
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("105"))
        self.assertEqual(Decimal(trade["gross_return"]), Decimal("0.05"))

    def test_stop_wins_when_stop_and_target_touch_same_candle(self):
        rows = [FLAT, FLAT, FLAT, (100, 106, 97, 100), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"pct": 5}, "stop_loss": {"pct": 2}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("98"))

    def test_gap_through_stop_fills_at_open(self):
        rows = [FLAT, FLAT, FLAT, (95, 96, 94, 95), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"stop_loss": {"pct": 2}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("95"))

    def test_priority_override(self):
        rows = [FLAT, FLAT, FLAT, (100, 106, 97, 100), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"pct": 5}, "stop_loss": {"pct": 2},
                                                    "priority": ["target", "stop"]})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "target")

    def test_invalidation_and_signal_exit_at_close(self):
        rows = [FLAT, FLAT, FLAT, (100, 101, 99, 99), FLAT]
        plugin = ScriptedPlugin(entries=[1], invalidation_at=[3])
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "invalidation")
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("99"))
        plugin = ScriptedPlugin(entries=[1], signal_exit_at=[3], exits={"signal_exit": {"rule": "scripted"}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "signal_exit")

    def test_time_stop(self):
        rows = [FLAT] * 8
        plugin = ScriptedPlugin(entries=[1], exits={"max_hold": {"candles": 3}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "timed_out")
        self.assertEqual(trade["candles_held"], 3)

    def test_time_relaxing_target(self):
        rows = [FLAT, FLAT, (100, 103, 100, 102), (102, 103, 101.5, 102), (102, 102, 100.5, 101), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"schedule": [
            {"after_candles": 0, "pct": 5}, {"after_candles": 2, "pct": 1}]}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "target")
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("102"))  # opens above the relaxed 101 target

    def test_trailing_stop(self):
        rows = [FLAT, FLAT, FLAT, (100, 110, 100, 110), (110, 110, 104, 105), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"trailing_stop": {"pct": 5}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertEqual(trade["exit_detail"], "trailing_stop")
        self.assertEqual(Decimal(trade["exit_price"]), Decimal("104.5"))

    def test_atr_stop(self):
        rows = [(100, 101, 99, 100)] * 20 + [FLAT, FLAT, (100, 100, 90, 91), FLAT]
        plugin = ScriptedPlugin(entries=[20], exits={"stop_loss": {"type": "atr", "period": 14, "multiple": 2}})
        trade = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertAlmostEqual(float(trade["exit_price"]), 96.2857, places=3)  # ATR about 1.857, entry 100

    def test_fees(self):
        rows = [FLAT, FLAT, FLAT, (100, 106, 100, 105), FLAT]
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"pct": 5}})
        result = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD", fee_rate="0.001")
        trade = result["trades"][0]
        expected = (Decimal("105") * Decimal("0.999")) / (Decimal("100") * Decimal("1.001")) - 1
        self.assertEqual(Decimal(trade["net_return"]), expected)
        self.assertEqual(result["pnl"]["trade_count"], 1)

    def test_no_exits_means_pnl_unavailable(self):
        plugin = ScriptedPlugin(entries=[1], exits={}, invalidation_declared=True)
        plugin.manifest["exits"] = {"invalidation": None}
        plugin.manifest["control_replay_without_invalidation"] = True
        result = br.run_backtest(plugin, series_of([FLAT] * 4), symbol="XRP-USD")
        self.assertFalse(result["pnl"]["available"])
        self.assertEqual(result["trades"], [])

    def test_no_lookahead_in_inputs(self):
        seen = []

        class Spy(ScriptedPlugin):
            def evaluate_entry(self, candles, evaluated_at, params):
                seen.append((evaluated_at, max(c.time + 300 for c in candles["5m"])))
                return super().evaluate_entry(candles, evaluated_at, params)

        br.run_backtest(Spy(), series_of([FLAT] * 5), symbol="XRP-USD")
        self.assertTrue(all(latest_close <= t for t, latest_close in seen))


class DataTests(unittest.TestCase):
    def test_resample_requires_complete_buckets(self):
        rows = [candle(i, 1, 2, 0.5, 1.5) for i in range(12)]
        hourly = br.resample(rows, "5m", "1h")
        self.assertEqual(len(hourly), 1)
        self.assertEqual(hourly[0].high, Decimal("2"))
        self.assertEqual(br.resample(rows[:11], "5m", "1h"), [])


class CompareTests(unittest.TestCase):
    def test_match_and_difference(self):
        plugin = ScriptedPlugin(entries=[1], exits={"target": {"pct": 5}})
        rows = [FLAT, FLAT, FLAT, (101, 106, 100, 105), FLAT]
        result = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD")
        baseline = {"metadata": dict(result["metadata"]), "signals": list(result["signals"]),
                    "evaluations": [list(r) for r in result["evaluations"]]}
        self.assertTrue(br.compare_with_baseline(result, baseline)["match"])
        baseline["evaluations"][0][1] = "no_setup"
        comparison = br.compare_with_baseline(result, baseline)
        self.assertFalse(comparison["match"])
        self.assertIn("evaluations", comparison["differences"])
        baseline["signals"] = []
        self.assertIn("signals", br.compare_with_baseline(result, baseline)["differences"])


if __name__ == "__main__":
    unittest.main()
