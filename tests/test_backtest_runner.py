"""Backtest runner for strategy plugins. Synthetic candles plus the Donchian control adapter. Offline."""

import dataclasses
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
    def test_window_cannot_fill_or_mark_using_later_candles(self):
        plugin = ScriptedPlugin(entries=[1])
        rows = [FLAT, FLAT, (101, 104, 100, 103), (999, 999, 999, 999)]
        for timing in ('next_open', 'signal_close'):
            for end, count in ((600, 2), (900, 3)):
                with self.subTest(timing=timing, end=end):
                    bounded = br.run_backtest(plugin, series_of(rows), symbol='XRP-USD', end=end, fill_timing=timing)
                    prefix = br.run_backtest(plugin, series_of(rows[:count]), symbol='XRP-USD', fill_timing=timing)
                    self.assertEqual(bounded, prefix)

    def test_default_stop_uses_fill_not_signal_close(self):
        rows = [FLAT, FLAT, (120, 120, 110, 115), (115, 115, 108, 110), FLAT]
        for rule in ({}, {"stop_loss": {"none": True}}):
            plugin = ScriptedPlugin(entries=[1], exits=rule)
            trades = br.run_backtest(plugin, series_of(rows), symbol="XRP-USD", apply_risk_stop=True)["trades"]
            self.assertEqual(len(trades), 1)
            trade = trades[0]
            self.assertEqual(trade["exit_reason"], "stop")
            self.assertEqual(Decimal(trade["exit_price"]), Decimal("108"))

    def test_engine_stop_policy_is_replayable_and_declared_stop_wins(self):
        from backend.risk import StopPolicy
        rows = [FLAT, FLAT, FLAT, (100, 100, 84, 99), FLAT]
        for exits, price in (({}, "85"), ({"stop_loss": {"pct": 5}}, "95")):
            result = br.run_backtest(ScriptedPlugin(entries=[1], exits=exits), series_of(rows),
                                     symbol="XRP-USD", apply_risk_stop=True, stop_policy=StopPolicy(Decimal("15")))
            self.assertEqual(Decimal(result["trades"][0]["exit_price"]), Decimal(price))
            self.assertEqual(result["pnl"]["assumptions"]["default_stop_pct"], "15")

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


class ContractVersionTests(unittest.TestCase):
    def manifest(self, **extra):
        plugin = ScriptedPlugin()
        plugin.manifest.update(extra)
        return plugin.manifest

    def test_absent_contract_version_is_read_as_1(self):
        manifest = self.manifest()
        self.assertNotIn("contract_version", manifest)
        self.assertIs(br.validate_manifest(manifest), manifest)

    def test_contract_version_1_is_accepted(self):
        br.validate_manifest(self.manifest(contract_version=1))

    def test_unknown_higher_contract_version_is_refused(self):
        with self.assertRaises(br.ManifestError) as caught:
            br.validate_manifest(self.manifest(contract_version=2))
        self.assertIn("unsupported contract_version 2", str(caught.exception))

    def test_non_integer_contract_version_is_refused(self):
        for bad in ("1", 1.0, True, 0):
            with self.subTest(bad=bad), self.assertRaises(br.ManifestError):
                br.validate_manifest(self.manifest(contract_version=bad))

    def test_strategy_plugins_declare_contract_version_1(self):
        from strategies import rsi2_pullback, strategy001, turtle_s1
        for manifest in (strategy001.MANIFEST, turtle_s1.MANIFEST, rsi2_pullback.MANIFEST):
            with self.subTest(strategy=manifest["strategy_id"]):
                self.assertEqual(manifest["contract_version"], 1)
                br.validate_manifest(manifest)


class SignalIdFormulaTests(unittest.TestCase):
    """Pins the frozen sig1 signal ID formula: a known input must keep producing this exact ID."""

    KNOWN = dict(strategy_id="freqtrade-strategy001-ema-cross-ha-long", strategy_version="1", symbol="XRP-USD",
                 timeframe="5m", origin_candle_open=1761309000, side="BUY")
    EXPECTED = "sig1-8c498d7dc696539046219fdf7169cff3"

    def test_sig1_known_input_gives_known_id(self):
        import hashlib
        canonical = "sig1|freqtrade-strategy001-ema-cross-ha-long|1|XRP-USD|5m|1761309000|BUY"
        self.assertEqual("sig1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32], self.EXPECTED)
        from strategies import rsi2_pullback, strategy001, turtle_s1
        for module in (strategy001, turtle_s1, rsi2_pullback):
            with self.subTest(module=module.__name__):
                self.assertEqual(module.make_signal_id(**self.KNOWN), self.EXPECTED)


class ConfigurationRevisionPinTests(unittest.TestCase):
    def test_known_configuration_revisions_are_unchanged(self):
        from strategies import rsi2_pullback, turtle_s1
        self.assertEqual(turtle_s1.configuration_revision({"timeframe": "1h"}), "cfg1-1150ca1d1ea2ab5e")
        self.assertEqual(rsi2_pullback.configuration_revision({"timeframe": "1h", "rsi_entry_below": 5}),
                         "cfg1-720c68467d241035")



class FeedTests(unittest.TestCase):
    def manifest(self, **extra):
        plugin = ScriptedPlugin(entries={1})
        plugin.manifest.update(extra)
        return plugin

    def rows(self, n=6):
        return [FLAT] * n

    def test_feed_key_fields(self):
        key = br.FeedKey("BTC-USD", "1h")
        self.assertEqual((key.symbol, key.timeframe, key.kind), ("BTC-USD", "1h", "candles"))
        self.assertEqual(dataclasses.astuple(br.FeedKey("BTC-USD", "1h", "book")), ("BTC-USD", "1h", "book"))

    def test_symbols_and_feeds_validation(self):
        for good in ({"market": {"symbols": ["XRP-USD"]}}, {"market": {"symbols": "usd_spot"}},
                     {"feeds": [{"symbol": "BTC-USD", "timeframe": "5m"}]},
                     {"feeds": [{"timeframe": "5m", "kind": "candles"}]}):
            with self.subTest(good=good):
                br.validate_manifest(self.manifest(**good).manifest)
        for bad in ({"symbols": ["XRP-USD"]}, {"market": {"symbols": []}}, {"market": {"symbols": "all_pairs"}},
                    {"market": {"symbols": "XRP-USD"}}, {"market": ["XRP-USD"]}, {"feeds": {}},
                    {"feeds": ["BTC-USD"]}, {"feeds": [{"timeframe": "2h"}]},
                    {"feeds": [{"timeframe": "5m", "symbol": ""}]}, {"feeds": [{"timeframe": "5m", "depth": 5}]}):
            with self.subTest(bad=bad), self.assertRaises(br.ManifestError):
                br.validate_manifest(self.manifest(**bad).manifest)

    def test_unknown_feed_kind_is_refused(self):
        with self.assertRaises(br.ManifestError) as caught:
            br.validate_manifest(self.manifest(feeds=[{"symbol": "BTC-USD", "timeframe": "5m", "kind": "funding"}]).manifest)
        self.assertIn("unknown feed kind 'funding'", str(caught.exception))

    def test_symbol_outside_rule_is_refused(self):
        with self.assertRaises(br.ManifestError) as caught:
            br.run_backtest(self.manifest(market={"symbols": ["XRP-USD"]}), series_of(self.rows()), symbol="BTC-USD")
        self.assertIn("outside the plugin's market.symbols rule", str(caught.exception))
        with self.assertRaises(br.ManifestError):
            br.run_backtest(self.manifest(market={"symbols": "usd_spot"}), series_of(self.rows()), symbol="XRP-BTC")
        br.run_backtest(self.manifest(market={"symbols": "usd_spot"}), series_of(self.rows()), symbol="BTC-USD")

    def test_default_feeds_keep_timeframe_keyed_inputs_and_add_bound_symbol(self):
        seen = []

        class Spy(ScriptedPlugin):
            def evaluate_entry(self, candles, evaluated_at, params):
                seen.append(candles)
                return super().evaluate_entry(candles, evaluated_at, params)

        plugin = Spy(entries={1})
        self.assertNotIn("feeds", plugin.manifest)
        br.run_backtest(plugin, series_of(self.rows()), symbol="XRP-USD")
        self.assertTrue(seen)
        for inputs in seen:
            self.assertIsInstance(inputs, dict)
            self.assertEqual(set(inputs), {"5m"})
            self.assertEqual(inputs.symbol, "XRP-USD")
            self.assertEqual(inputs.feed("5m"), inputs["5m"])
            self.assertEqual(set(inputs.feeds), {br.FeedKey("XRP-USD", "5m")})

    def test_companion_feed_is_supplied_closed_only(self):
        seen = []

        class Companion(ScriptedPlugin):
            def evaluate_entry(self, candles, evaluated_at, params):
                seen.append((evaluated_at, candles.feed("5m", symbol="BTC-USD")))
                return super().evaluate_entry(candles, evaluated_at, params)

        plugin = Companion(entries={1})
        plugin.manifest["feeds"] = [{"symbol": "BTC-USD", "timeframe": "5m", "kind": "candles"}]
        series = series_of(self.rows())
        series[br.FeedKey("BTC-USD", "5m")] = br.Series("5m", [candle(i, 50 + i, 50 + i, 50 + i, 50 + i) for i in range(6)])
        br.run_backtest(plugin, series, symbol="XRP-USD")
        self.assertTrue(seen)
        for evaluated_at, rows in seen:
            self.assertTrue(all(c.time + 300 <= evaluated_at for c in rows))
            self.assertTrue(all(c.close >= 50 for c in rows))
        self.assertEqual(len(seen[-1][1]), 6)

    def test_missing_companion_feed_errors_clearly(self):
        plugin = self.manifest(feeds=[{"symbol": "BTC-USD", "timeframe": "5m"}])
        with self.assertRaises(ValueError) as caught:
            br.run_backtest(plugin, series_of(self.rows()), symbol="XRP-USD")
        self.assertIn("missing companion feed BTC-USD 5m candles", str(caught.exception))

    def test_existing_plugins_use_bound_symbol_and_keep_lab_default(self):
        from strategies import rsi2_pullback, strategy001, turtle_s1
        for module in (strategy001, turtle_s1, rsi2_pullback):
            with self.subTest(strategy=module.STRATEGY_ID):
                self.assertEqual(module.MANIFEST["market"]["symbols"], ["XRP-USD"])
                self.assertNotIn("symbols", module.MANIFEST)
                self.assertNotIn("feeds", module.MANIFEST)


class BoundSymbolSignalTests(unittest.TestCase):
    def test_bound_symbol_changes_signal_symbol_consistently(self):
        from strategies import turtle_s1 as t1
        step = 3600
        rows = [br.Candle(i * step, Decimal(100), Decimal(101), Decimal(99), Decimal(100)) for i in range(320)]
        rows.append(br.Candle(320 * step, Decimal(100), Decimal(110), Decimal(100), Decimal(109)))
        now = 321 * step
        plugin = t1.TurtleS1Plugin({"timeframe": "1h"})
        plain = plugin.evaluate_entry({"1h": rows}, now, {})
        base = plugin.evaluate_entry(br.PluginInputs({"1h": rows}, "XRP-USD"), now, {})
        other = plugin.evaluate_entry(br.PluginInputs({"1h": rows}, "BTC-USD"), now, {})
        self.assertEqual(plain.outcome, "signal")
        self.assertEqual(base.signal, plain.signal)
        self.assertEqual(base.signal.symbol, "XRP-USD")
        self.assertEqual(other.signal.symbol, "BTC-USD")
        self.assertEqual(other.signal.signal_id, t1.make_signal_id(
            strategy_id=t1.STRATEGY_ID, strategy_version=t1.STRATEGY_VERSION, symbol="BTC-USD", timeframe="1h",
            origin_candle_open=other.signal.origin_candle_open, side="BUY"))
        self.assertNotEqual(base.signal.signal_id, other.signal.signal_id)


class SignalKindTests(unittest.TestCase):
    def signal(self, **extra):
        return br.EntrySignal("sig1-x", "scripted", "1", "XRP-USD", "5m", "BUY", 0, 300, **extra)

    def test_default_kind_is_entry(self):
        self.assertEqual(self.signal().kind, "entry")

    def test_explicit_entry_kind_is_accepted(self):
        self.assertEqual(self.signal(kind="entry").kind, "entry")

    def test_reserved_target_position_is_refused(self):
        with self.assertRaises(br.SignalKindError) as caught:
            self.signal(kind="target_position")
        self.assertIn("reserved but not supported yet", str(caught.exception))

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(br.SignalKindError) as caught:
            self.signal(kind="rebalance")
        self.assertIn("unknown signal kind 'rebalance'", str(caught.exception))
        self.assertNotIn("reserved", str(caught.exception))

    def test_existing_plugins_emit_entry_signals_with_unchanged_ids(self):
        from strategies import rsi2_pullback, strategy001, turtle_s1
        rows = [FLAT] * 3
        result = br.run_backtest(strategy001.Strategy001Plugin(), series_of(rows), symbol="XRP-USD")
        self.assertTrue(all("kind" not in s for s in result["signals"]))
        pinned = strategy001.make_signal_id(strategy_id="freqtrade-strategy001-ema-cross-ha-long", strategy_version="1",
                                            symbol="XRP-USD", timeframe="5m", origin_candle_open=1761309000, side="BUY")
        self.assertEqual(pinned, "sig1-8c498d7dc696539046219fdf7169cff3")
        for module in (strategy001, turtle_s1, rsi2_pullback):
            with self.subTest(strategy=module.STRATEGY_ID):
                self.assertEqual(module.make_signal_id(strategy_id="freqtrade-strategy001-ema-cross-ha-long",
                                                       strategy_version="1", symbol="XRP-USD", timeframe="5m",
                                                       origin_candle_open=1761309000, side="BUY"), pinned)



SCALE_IN = {"mode": "scale_in", "max_legs": 3,
            "trigger": {"direction": "adverse", "reference": "previous_fill", "unit": "percent", "value": 2.0},
            "leg_weights": "equal"}


class ScalingSchemaTests(unittest.TestCase):
    def manifest(self, scaling="__absent__"):
        plugin = ScriptedPlugin(entries={1})
        if scaling != "__absent__":
            plugin.manifest["reentry"] = {"scaling": scaling}
        return plugin

    def refused(self, scaling, text):
        with self.assertRaises(br.ManifestError) as caught:
            br.validate_manifest(self.manifest(scaling).manifest)
        self.assertIn(text, str(caught.exception))

    def test_valid_none_forms(self):
        for plan in ("__absent__", "none", "none (older descriptive text)", {"mode": "none"}):
            with self.subTest(plan=plan):
                br.validate_manifest(self.manifest(plan).manifest)
                self.assertIsNone(br.scaling_execution_note(self.manifest(plan).manifest))

    def test_valid_scale_in_forms(self):
        weighted = dict(SCALE_IN, leg_weights=[1, 1, 2])
        turtle = {"mode": "scale_in", "max_legs": 4,
                  "trigger": {"direction": "favorable", "reference": "previous_fill", "unit": "atr", "value": 0.5}}
        first = dict(SCALE_IN, trigger=dict(SCALE_IN["trigger"], reference="first_fill"))
        for plan in (SCALE_IN, weighted, turtle, first):
            with self.subTest(plan=plan):
                br.validate_manifest(self.manifest(plan).manifest)
                self.assertEqual(br.scaling_execution_note(self.manifest(plan).manifest), br.SCALING_NOT_EXECUTED)

    def test_bad_mode_is_refused(self):
        self.refused({"mode": "scale_out"}, "mode must be one of")
        self.refused({"max_legs": 3}, "mode must be one of")
        self.refused("pyramid", "must be 'none'")
        self.refused({"mode": "none", "max_legs": 3}, "takes no other fields")

    def test_bad_legs_are_refused(self):
        for legs in (1, 0, 11, 2.5, True, "3"):
            with self.subTest(legs=legs):
                self.refused(dict(SCALE_IN, max_legs=legs), "max_legs")
        self.refused(dict(SCALE_IN, leg_weights=[1, 1]), "leg_weights")
        self.refused(dict(SCALE_IN, leg_weights=[1, 0, 2]), "leg_weights")

    def test_bad_unit_direction_reference_or_value_is_refused(self):
        for field, bad in (("unit", "ticks"), ("direction", "up"), ("reference", "last_close"),
                           ("value", 0), ("value", -1), ("value", "2")):
            with self.subTest(field=field, bad=bad):
                self.refused(dict(SCALE_IN, trigger=dict(SCALE_IN["trigger"], **{field: bad})), f"trigger {field}")
        self.refused(dict(SCALE_IN, trigger="2%"), "trigger mapping")
        self.refused(dict(SCALE_IN, pyramids=True), "unknown reentry.scaling fields")

    def test_plugins_declared_plans_validate(self):
        from strategies import rsi2_pullback, strategy001, turtle_s1
        rsi = rsi2_pullback.MANIFEST["reentry"]["scaling"]
        self.assertEqual((rsi["mode"], rsi["max_legs"], rsi["trigger"]["direction"], rsi["trigger"]["unit"]),
                         ("scale_in", 3, "adverse", "percent"))
        turtle = turtle_s1.MANIFEST["reentry"]["scaling"]
        self.assertEqual((turtle["mode"], turtle["max_legs"], turtle["trigger"]["direction"],
                          turtle["trigger"]["unit"], turtle["trigger"]["value"]),
                         ("scale_in", 4, "favorable", "atr", 0.5))
        self.assertEqual(strategy001.MANIFEST["reentry"]["scaling"], "none")
        for manifest in (rsi2_pullback.MANIFEST, turtle_s1.MANIFEST, strategy001.MANIFEST):
            with self.subTest(strategy=manifest["strategy_id"]):
                br.validate_manifest(manifest)

    def test_declared_scaling_is_not_executed_and_results_are_unchanged(self):
        rows = [FLAT, (100, 101, 99, 100), (100, 106, 99, 105), (105, 106, 90, 95), (95, 96, 80, 85), FLAT]
        plain = self.manifest()
        plain.manifest["exits"]["target"] = {"pct": 3}
        declared = self.manifest(dict(SCALE_IN))
        declared.manifest["exits"]["target"] = {"pct": 3}
        a = br.run_backtest(plain, series_of(rows), symbol="XRP-USD")
        b = br.run_backtest(declared, series_of(rows), symbol="XRP-USD")
        self.assertNotIn("scaling", a["metadata"])
        self.assertEqual(b["metadata"].pop("scaling"), br.SCALING_NOT_EXECUTED)
        self.assertEqual(a, b)
        self.assertEqual(len(b["trades"]), 1)
