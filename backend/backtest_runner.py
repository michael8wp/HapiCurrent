"""Backtest runner for strategy plugins (provisional internal representation).

The plugin interface comes first and the engine supplies the data and the execution context,
matching the planned strategy plugin contract:

- A plugin declares its identity, timeframes, warmup and rules in a manifest (a plain dict here;
  the manifest format is not decided yet, so this dict shape is provisional and easy to change).
- The engine calls `evaluate_entry` at each decision point with only closed candles of the declared
  timeframes, and calls `evaluate_exit` while a position is open. Plugins never size orders,
  never see balances and keep no private state between calls.
- Outcomes stay distinct: signal, no_signal, no_setup, stale, incomplete.

Stepping: decision points are closes of the primary timeframe. A decision at time T sees only
candles of any timeframe whose close time is <= T, so there is no lookahead. An entry signal at T
is filled at the open of the next primary candle (assumption, configurable via fill_timing).

Exits are checked on each primary candle after entry, in a deterministic priority order
(manifest "exits.priority", default below). Price exits (stop, trailing stop, target) are checked
against the candle's high/low; if the candle opens beyond the level, the open is used. Close-based
exits (invalidation, signal exit) and the time stop are decided at the candle close and filled at
that close. When a stop and a target are both touched in one candle, the stop wins unless the
priority says otherwise: the intrabar path is unknown, so the worse case is assumed. When the stop and
the trailing stop are both touched, the higher of the two levels fills, because a falling price reaches
it first. A trailing stop is either a percent below the highest close/high since entry, or a channel
exit at the lowest low of the last N primary candles (exits.trailing_stop.type = "channel").

PnL uses exact Decimal math from the candle prices as decimal text. Fees are a fraction per side.

The hardcoded Donchian strategy is wrapped by DonchianControlPlugin, which calls
backend.strategy.evaluate_xrp_long_breakout_outcome unchanged. It declares no exits, so its PnL is
reported as unavailable.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.position_projection import PositionProjection, PositionStep, position_steps
from backend.risk import StopPolicy

CONTRACT_VERSION = 1  # plugin contract version this runner supports; a manifest without it is read as 1
TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
OUTCOMES = ("signal", "no_signal", "no_setup", "stale", "incomplete")
SIGNAL_KINDS = ("entry",)  # supported signal kinds; a missing kind means "entry"
RESERVED_SIGNAL_KINDS = ("target_position",)  # named for later, not supported yet


class SignalKindError(ValueError):
    """A signal names a kind this runner does not support."""


def check_signal_kind(kind: str) -> str:
    """Return the kind if supported; refuse reserved and unknown kinds with distinct errors."""
    if kind in SIGNAL_KINDS:
        return kind
    if kind in RESERVED_SIGNAL_KINDS:
        raise SignalKindError(f"signal kind {kind!r} is reserved but not supported yet")
    raise SignalKindError(f"unknown signal kind {kind!r}: supported kinds are {list(SIGNAL_KINDS)}")

# Exit reasons follow the journal's exit reason set: invalidation, signal_exit, stop, target,
# timed_out, manual, external_signal, interference, unfilled. The runner produces the first five
# plus "trailing_stop" (recorded as stop with a detail) and "end_of_data".
DEFAULT_EXIT_PRIORITY = ("stop", "trailing_stop", "invalidation", "target", "signal_exit", "timed_out")


# ---------------------------------------------------------------------------------------------
# Plugin interface (provisional)
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Candle:
    time: int  # open time, epoch seconds UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(0)


@dataclass(frozen=True)
class EntrySignal:
    signal_id: str
    strategy_id: str
    strategy_version: str
    symbol: str
    timeframe: str
    side: str
    origin_candle_open: int
    signal_time: int
    entry_price: float | None = None
    kind: str = "entry"

    def __post_init__(self) -> None:
        check_signal_kind(self.kind)


@dataclass(frozen=True)
class EntryEvaluation:
    outcome: str
    signal: EntrySignal | None = None


@dataclass(frozen=True)
class PositionView:
    """Read-only view of the open position, rebuilt by the engine from the entry and later candles."""
    signal: EntrySignal
    entry_time: int
    entry_price: Decimal
    candles_held: int
    highest_high: Decimal
    highest_close: Decimal
    state: dict = field(default_factory=dict)  # engine-computed values the manifest's rules refer to


@dataclass(frozen=True)
class ExitDecision:
    """What the plugin says about its own close-based exits at this candle close."""
    invalidation: bool = False
    signal_exit: bool = False
    detail: str = ""


class StrategyPlugin(Protocol):
    manifest: dict

    def evaluate_entry(self, candles: dict[str, list[Candle]], evaluated_at: int,
                       params: dict) -> EntryEvaluation: ...

    def evaluate_exit(self, candles: dict[str, list[Candle]], evaluated_at: int, params: dict,
                      position: PositionView) -> ExitDecision: ...


# ---------------------------------------------------------------------------------------------
# Data feeds (additive, contract_version 1)
# ---------------------------------------------------------------------------------------------

FEED_KINDS = ("candles",)  # later kinds may include funding or book_summary
TRADED = "traded"  # a feed's symbol: the symbol this run is bound to
SYMBOL_PATTERNS = {"usd_spot": lambda s: s.endswith("-USD")}  # "USD spot pairs"


@dataclass(frozen=True)
class FeedKey:
    """Identifies one data feed: which symbol, which timeframe, and which kind of data."""
    symbol: str
    timeframe: str
    kind: str = "candles"


class PluginInputs(dict):
    """What a plugin receives for one evaluation.

    Behaves as the timeframe-keyed dict of closed candles of the traded symbol that plugins get
    today. In addition, every declared feed is available under its FeedKey, companion symbols
    included, and symbol is the traded symbol this run is bound to.
    """

    def __init__(self, by_timeframe: dict, symbol: str, feeds: dict | None = None):
        super().__init__(by_timeframe)
        self.symbol = symbol
        self.feeds = dict(feeds or {})

    def feed(self, timeframe: str, symbol: str = TRADED, kind: str = "candles") -> list:
        """Closed rows of one declared feed; symbol TRADED means the bound traded symbol."""
        key = FeedKey(self.symbol if symbol == TRADED else symbol, timeframe, kind)
        if key not in self.feeds:
            raise KeyError(f"feed {key} was not supplied to this plugin")
        return self.feeds[key]


def _symbol_allowed(rule, symbol: str) -> bool:
    if isinstance(rule, list):
        return symbol in rule
    return bool(SYMBOL_PATTERNS[rule](symbol))


def validate_feeds(manifest: dict) -> None:
    """Check the optional symbols rule and companion feeds list.

    market.symbols: the symbol rule, a non-empty list of symbols or a pattern name ("usd_spot").
    Absent: no restriction. A separate top-level "symbols" field is refused, so there is one source of truth.
    feeds: a list of {symbol, timeframe, kind}; symbol defaults to "traded", kind to "candles".
    Absent: the traded symbol on its declared timeframes, candles.
    """
    if "symbols" in manifest:
        raise ManifestError("top-level symbols is not used: declare the symbol rule as market.symbols")
    market = manifest.get("market")
    if market is not None and not isinstance(market, dict):
        raise ManifestError(f"market must be a mapping, got {market!r}")
    if market is not None and "symbols" in market:
        rule = market["symbols"]
        ok_list = isinstance(rule, list) and rule and all(isinstance(s, str) and s for s in rule)
        ok_pattern = isinstance(rule, str) and rule in SYMBOL_PATTERNS
        if not (ok_list or ok_pattern):
            raise ManifestError(f"market.symbols must be a non-empty list of symbols or one of "
                                f"{sorted(SYMBOL_PATTERNS)}, got {rule!r}")
    feeds = manifest.get("feeds")
    if feeds is None:
        return
    if not isinstance(feeds, list):
        raise ManifestError("feeds must be a list of feed declarations")
    for feed in feeds:
        if not isinstance(feed, dict):
            raise ManifestError(f"feed declaration must be a mapping, got {feed!r}")
        unknown = set(feed) - {"symbol", "timeframe", "kind"}
        if unknown:
            raise ManifestError(f"unknown feed fields {sorted(unknown)}")
        kind = feed.get("kind", "candles")
        if kind not in FEED_KINDS:
            raise ManifestError(f"unknown feed kind {kind!r}: supported kinds are {list(FEED_KINDS)}")
        tf = feed.get("timeframe")
        if tf not in TIMEFRAME_SECONDS:
            raise ManifestError(f"unknown feed timeframe {tf!r}")
        sym = feed.get("symbol", TRADED)
        if not isinstance(sym, str) or not sym:
            raise ManifestError(f"feed symbol must be a non-empty string, got {sym!r}")


def resolve_feeds(manifest: dict, symbol: str) -> list[FeedKey]:
    """The feeds a run on symbol must supply: the traded symbol's declared timeframes plus companions."""
    keys = [FeedKey(symbol, manifest["primary_timeframe"])]
    keys += [FeedKey(symbol, tf) for tf in manifest.get("informative_timeframes", [])]
    for feed in manifest.get("feeds") or []:
        sym = feed.get("symbol", TRADED)
        key = FeedKey(symbol if sym == TRADED else sym, feed["timeframe"], feed.get("kind", "candles"))
        if key not in keys:
            keys.append(key)
    return keys


def bind_series(series: dict, symbol: str, needed: list[FeedKey]) -> dict:
    """Map supplied data onto feed keys. Plain timeframe keys mean the traded symbol's candles."""
    bound = {}
    for key, value in series.items():
        if isinstance(key, FeedKey):
            bound[key] = value
        elif isinstance(key, str):
            bound[FeedKey(symbol, key)] = value
        else:
            raise ValueError(f"series keys must be timeframes or FeedKey, got {key!r}")
    for key in needed:
        if key not in bound:
            if key.symbol != symbol:
                raise ValueError(f"missing companion feed {key.symbol} {key.timeframe} {key.kind}: "
                                 "the manifest declares it, but no data was supplied for it")
            if key.kind != "candles" or key.timeframe == needed[0].timeframe:
                raise ValueError(f"missing feed {key.symbol} {key.timeframe} {key.kind}")
    return bound


# ---------------------------------------------------------------------------------------------
# Scaling plan (declared now, executed later; additive, contract_version 1)
# ---------------------------------------------------------------------------------------------

SCALING_MODES = ("none", "scale_in")
SCALING_DIRECTIONS = ("adverse", "favorable")
SCALING_REFERENCES = ("previous_fill", "first_fill")
SCALING_UNITS = ("percent", "atr")
MAX_SCALING_LEGS = 10  # upper bound for a declared plan; the risk caps still apply when legs are executed
SCALING_NOT_EXECUTED = "scaling declared but not executed: the runner trades single entries only"
_SCALE_IN_FIELDS = {"mode", "max_legs", "trigger", "leg_weights", "status"}
_TRIGGER_FIELDS = {"direction", "reference", "unit", "value"}


def _positive_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def scaling_plan(manifest: dict) -> dict | None:
    """The manifest's reentry.scaling value, or None when absent."""
    reentry = manifest.get("reentry")
    return reentry.get("scaling") if isinstance(reentry, dict) else None


def validate_scaling(manifest: dict) -> None:
    """Check reentry.scaling.

    Absent, the string "none", a string starting with "none " (older descriptive text), or
    a mapping with mode "none" mean no scaling. A scale_in plan is
    {"mode": "scale_in", "max_legs": int >= 2, "trigger": {"direction": adverse|favorable,
     "reference": previous_fill|first_fill, "unit": percent|atr, "value": > 0},
     "leg_weights": "equal" or a list of max_legs positive numbers, optional "status": text}.
    """
    plan = scaling_plan(manifest)
    if plan is None:
        return
    if isinstance(plan, str):
        if plan == "none" or plan.startswith("none "):
            return
        raise ManifestError(f"reentry.scaling text must be 'none', got {plan!r}")
    if not isinstance(plan, dict):
        raise ManifestError(f"reentry.scaling must be 'none' or a mapping, got {plan!r}")
    mode = plan.get("mode")
    if mode not in SCALING_MODES:
        raise ManifestError(f"reentry.scaling mode must be one of {list(SCALING_MODES)}, got {mode!r}")
    if mode == "none":
        if set(plan) - {"mode"}:
            raise ManifestError("reentry.scaling mode none takes no other fields")
        return
    unknown = set(plan) - _SCALE_IN_FIELDS
    if unknown:
        raise ManifestError(f"unknown reentry.scaling fields {sorted(unknown)}")
    legs = plan.get("max_legs")
    if isinstance(legs, bool) or not isinstance(legs, int) or not 2 <= legs <= MAX_SCALING_LEGS:
        raise ManifestError(f"reentry.scaling max_legs must be an integer from 2 to {MAX_SCALING_LEGS}, got {legs!r}")
    trigger = plan.get("trigger")
    if not isinstance(trigger, dict):
        raise ManifestError("reentry.scaling scale_in needs a trigger mapping")
    unknown = set(trigger) - _TRIGGER_FIELDS
    if unknown:
        raise ManifestError(f"unknown reentry.scaling trigger fields {sorted(unknown)}")
    for field, allowed in (("direction", SCALING_DIRECTIONS), ("reference", SCALING_REFERENCES), ("unit", SCALING_UNITS)):
        if trigger.get(field) not in allowed:
            raise ManifestError(f"reentry.scaling trigger {field} must be one of {list(allowed)}, "
                                f"got {trigger.get(field)!r}")
    if not _positive_number(trigger.get("value")):
        raise ManifestError(f"reentry.scaling trigger value must be a positive number, got {trigger.get('value')!r}")
    weights = plan.get("leg_weights", "equal")
    if weights != "equal":
        if not (isinstance(weights, list) and len(weights) == legs and all(_positive_number(w) for w in weights)):
            raise ManifestError("reentry.scaling leg_weights must be 'equal' or a list of max_legs positive numbers")
    if "status" in plan and not isinstance(plan["status"], str):
        raise ManifestError("reentry.scaling status must be text")


def scaling_execution_note(manifest: dict) -> str | None:
    """A note when a scale_in plan is declared; the runner does not execute adds yet."""
    plan = scaling_plan(manifest)
    if isinstance(plan, dict) and plan.get("mode") == "scale_in":
        return SCALING_NOT_EXECUTED
    return None


class ManifestError(ValueError):
    pass


def validate_manifest(manifest: dict) -> dict:
    """Check what the runner needs to run safely. A plugin without declared invalidation is malformed,
    unless the manifest marks itself as a control replay of a strategy that is being retired."""
    contract = manifest.get("contract_version", CONTRACT_VERSION)
    if isinstance(contract, bool) or not isinstance(contract, int) or contract < 1:
        raise ManifestError(f"contract_version must be a positive integer, got {contract!r}")
    if contract > CONTRACT_VERSION:
        raise ManifestError(f"unsupported contract_version {contract}: this runner supports contract_version "
                            f"{CONTRACT_VERSION}")
    for key in ("strategy_id", "strategy_version", "primary_timeframe"):
        if not manifest.get(key):
            raise ManifestError(f"manifest is missing {key}")
    if manifest["primary_timeframe"] not in TIMEFRAME_SECONDS:
        raise ManifestError("unknown primary_timeframe")
    for tf in manifest.get("informative_timeframes", []):
        if tf not in TIMEFRAME_SECONDS:
            raise ManifestError(f"unknown informative timeframe {tf}")
    if manifest.get("evaluate_on", "close") != "close":
        raise ManifestError("only evaluate_on 'close' is supported")
    if manifest.get("entry", {}).get("trigger_kind", "event") not in ("event", "state"):
        raise ManifestError("entry.trigger_kind must be event or state")
    exits = manifest.get("exits")
    if exits is None:
        raise ManifestError("manifest is missing exits")
    if not exits.get("invalidation") and not manifest.get("control_replay_without_invalidation"):
        raise ManifestError("plugin without a declared invalidation is malformed")
    priority = exits.get("priority", DEFAULT_EXIT_PRIORITY)
    if any(p not in DEFAULT_EXIT_PRIORITY for p in priority):
        raise ManifestError("unknown exit kind in exits.priority")
    validate_feeds(manifest)
    validate_scaling(manifest)
    return manifest


# ---------------------------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------------------------

def read_candles_csv(path: Path, time_col: str = "time_utc") -> list[Candle]:
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            t = row.get(time_col, row.get("time"))
            rows.append(Candle(int(t), Decimal(row["open"]), Decimal(row["high"]), Decimal(row["low"]),
                               Decimal(row["close"]), Decimal(row.get("volume") or "0")))
    rows.sort(key=lambda c: c.time)
    return rows


def resample(candles: list[Candle], source: str, target: str) -> list[Candle]:
    """Build complete target candles from source candles, aligned to UTC multiples of the target."""
    src, dst = TIMEFRAME_SECONDS[source], TIMEFRAME_SECONDS[target]
    if dst % src:
        raise ValueError("target timeframe must be a multiple of the source")
    need = dst // src
    buckets: dict[int, list[Candle]] = {}
    for c in candles:
        buckets.setdefault(c.time - c.time % dst, []).append(c)
    out = []
    for start in sorted(buckets):
        parts = sorted(buckets[start], key=lambda c: c.time)
        if len(parts) != need or parts[0].time != start or parts[-1].time != start + dst - src:
            continue
        out.append(Candle(start, parts[0].open, max(p.high for p in parts), min(p.low for p in parts),
                          parts[-1].close, sum((p.volume for p in parts), Decimal(0))))
    return out


class Series:
    def __init__(self, timeframe: str, candles: list[Candle]):
        self.timeframe = timeframe
        self.seconds = TIMEFRAME_SECONDS[timeframe]
        self.candles = list(candles)
        self.close_times = [c.time + self.seconds for c in self.candles]

    def closed_until(self, t: int, limit: int | None = None) -> list[Candle]:
        end = bisect.bisect_right(self.close_times, t)
        start = 0 if limit is None else max(0, end - limit)
        return self.candles[start:end]


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------------
# Exit levels
# ---------------------------------------------------------------------------------------------

def _dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def atr(candles: list[Candle], period: int) -> Decimal | None:
    """Wilder ATR over closed candles."""
    if len(candles) <= period:
        return None
    trs = []
    for prev, cur in zip(candles, candles[1:]):
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    value = sum(trs[:period]) / period
    for tr in trs[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def stop_price(rule: dict, entry: Decimal, atr_at_entry: Decimal | None) -> Decimal | None:
    if not rule or rule.get("none"):
        return None
    kind = rule.get("type", "percent")
    if kind == "percent":
        return entry * (Decimal(1) - _dec(rule["pct"]) / Decimal(100))
    if kind == "atr":
        if atr_at_entry is None:
            return None
        return entry - _dec(rule.get("multiple", 2)) * atr_at_entry
    raise ManifestError(f"unknown stop type {kind}")


def target_pct_at(rule: dict, candles_held: int) -> Decimal | None:
    """Single target pct, or a time-relaxing schedule [{"after_candles": n, "pct": p}, ...]."""
    if not rule or rule.get("none"):
        return None
    if "schedule" in rule:
        pct = None
        for step in sorted(rule["schedule"], key=lambda s: s["after_candles"]):
            if candles_held >= step["after_candles"]:
                pct = _dec(step["pct"])
        return pct
    return _dec(rule["pct"])


# ---------------------------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------------------------

@dataclass
class Trade:
    signal_id: str
    entry_signal_time: int
    entry_time: int
    entry_price: Decimal
    exit_time: int | None = None
    exit_price: Decimal | None = None
    exit_reason: str | None = None
    exit_detail: str = ""
    candles_held: int = 0
    gross_return: Decimal | None = None
    net_return: Decimal | None = None

    def to_dict(self) -> dict:
        return {
            "signal_id": self.signal_id,
            "entry_signal_time": self.entry_signal_time,
            "entry_signal_time_utc": iso(self.entry_signal_time),
            "entry_time": self.entry_time,
            "entry_time_utc": iso(self.entry_time),
            "entry_price": str(self.entry_price),
            "exit_time": self.exit_time,
            "exit_time_utc": iso(self.exit_time) if self.exit_time is not None else None,
            "exit_price": str(self.exit_price) if self.exit_price is not None else None,
            "exit_reason": self.exit_reason,
            "exit_detail": self.exit_detail,
            "candles_held": self.candles_held,
            "gross_return": str(self.gross_return) if self.gross_return is not None else None,
            "net_return": str(self.net_return) if self.net_return is not None else None,
        }


def _declares_any_exit(exits: dict) -> bool:
    keys = ("stop_loss", "trailing_stop", "target", "signal_exit", "invalidation", "max_hold")
    return any(exits.get(k) and not (isinstance(exits.get(k), dict) and exits[k].get("none")) for k in keys)


def _plugin_inputs(series, bound, symbol, companions, limits, t) -> PluginInputs:
    by_timeframe = {tf: series[tf].closed_until(t, limits.get(tf)) for tf in series}
    feeds = {FeedKey(symbol, tf): rows for tf, rows in by_timeframe.items()}
    for key in companions:
        feeds[key] = bound[key].closed_until(t, limits.get(key.timeframe))
    return PluginInputs(by_timeframe, symbol, feeds)


def replay_position(recorded: PositionProjection) -> list[PositionStep]:
    """Lab replay of actual executions, not synthetic candle fills or a new trading decision."""
    trace = list(position_steps(recorded.fills))
    if not trace or (trace[-1].base_units, trace[-1].average_entry) != (recorded.base_units, recorded.average_entry):
        raise ValueError('recorded position disagrees with its execution history')
    return trace


def run_backtest(plugin: StrategyPlugin, series: dict, *, symbol: str, params: dict | None = None,
                 fee_rate: str | Decimal = "0", fill_timing: str = "next_open",
                 start: int | None = None, end: int | None = None, apply_risk_stop: bool = False,
                 stop_policy: StopPolicy = StopPolicy()) -> dict:
    manifest = validate_manifest(plugin.manifest)
    rule = (manifest.get("market") or {}).get("symbols")
    if rule is not None and not _symbol_allowed(rule, symbol):
        raise ManifestError(f"symbol {symbol} is outside the plugin's market.symbols rule {rule!r}")
    needed = resolve_feeds(manifest, symbol)
    bound = bind_series(series, symbol, needed)
    companions = [k for k in needed if k.symbol != symbol or k.kind != "candles"]
    series = {k.timeframe: s for k, s in bound.items() if k.symbol == symbol and k.kind == "candles"}
    params = dict(params or {})
    fee = _dec(fee_rate)
    primary_tf = manifest["primary_timeframe"]
    primary = series[primary_tf]
    step = primary.seconds
    limits = manifest.get("input_windows", {})
    exits = manifest["exits"]
    priority = list(exits.get("priority", DEFAULT_EXIT_PRIORITY))
    trigger_kind = manifest.get("entry", {}).get("trigger_kind", "event")
    trade_exits = _declares_any_exit(exits)

    evaluations = []
    counts = {name: 0 for name in OUTCOMES}
    signals: list[EntrySignal] = []
    seen_ids: set[str] = set()
    trades: list[Trade] = []
    open_trade: Trade | None = None
    position: dict = {}
    previous_outcome = None
    skipped_while_open = 0
    signal_exit_raised = 0
    signal_exit_suppressed = 0

    # Bound next-open fills and end marks as well as signal evaluations.
    candles = primary.candles if end is None else primary.closed_until(end)
    for index, candle in enumerate(candles):
        t = candle.time + step  # decision time: this primary candle just closed
        if start is not None and t < start:
            continue

        # 1. Manage an open position on this candle (only candles after the entry candle).
        if open_trade is not None and candle.time >= open_trade.entry_time:
            position["candles_held"] += 1
            fired: dict[str, tuple[Decimal, int, str]] = {}

            stop = position.get("stop")
            if stop is not None and candle.low <= stop:
                price = candle.open if candle.open < stop else stop
                fired["stop"] = (price, t, "stop")
            trail_rule = exits.get("trailing_stop")
            if trail_rule and not trail_rule.get("none"):
                trail_detail = "trailing_stop"
                if trail_rule.get("type", "percent") == "channel":
                    # Channel exit (Donchian style): the lowest low of the last N primary candles before
                    # this one. It follows the channel down as well as up unless ratchet is true.
                    lookback = int(trail_rule["lookback_candles"])
                    prior = candles[max(0, index - lookback):index]
                    level = min(c.low for c in prior) if len(prior) == lookback else None
                    if trail_rule.get("ratchet") and level is not None and position.get("trail") is not None:
                        level = max(level, position["trail"])
                    position["trail"] = level
                    trail_detail = f"trailing_stop: channel low of the last {lookback} candles"
                else:
                    basis = position["highest_close"] if trail_rule.get("basis", "close") == "close" else position["highest_high"]
                    level = basis * (Decimal(1) - _dec(trail_rule["pct"]) / Decimal(100))
                    if position.get("trail") is None or level > position["trail"]:
                        position["trail"] = level
                if position.get("trail") is not None and candle.low <= position["trail"]:
                    price = candle.open if candle.open < position["trail"] else position["trail"]
                    fired["trailing_stop"] = (price, t, trail_detail)
            if "stop" in fired and "trailing_stop" in fired and fired["stop"][0] != fired["trailing_stop"][0]:
                # Both are sell levels below the market. On the way down the higher one is reached first,
                # so it is the one that fills; equal prices (a gap through both) fall back to priority.
                del fired["stop" if fired["stop"][0] < fired["trailing_stop"][0] else "trailing_stop"]
            pct = target_pct_at(exits.get("target"), position["candles_held"])
            if pct is not None:
                level = open_trade.entry_price * (Decimal(1) + pct / Decimal(100))
                if candle.high >= level:
                    price = candle.open if candle.open > level else level
                    fired["target"] = (price, t, "target")

            view_candles = _plugin_inputs(series, bound, symbol, companions, limits, t)
            view = PositionView(position["signal"], open_trade.entry_time, open_trade.entry_price,
                                position["candles_held"], position["highest_high"], position["highest_close"],
                                dict(position.get("plugin_state", {})))
            decision = plugin.evaluate_exit(view_candles, t, params, view)
            if decision.invalidation:
                fired["invalidation"] = (candle.close, t, decision.detail or "invalidation")
            if decision.signal_exit:
                signal_exit_raised += 1
                signal_rule = exits.get("signal_exit") or {}
                # Profit-only signal exit, checked by the runner: the fee-inclusive net return at this
                # candle's close (where a signal exit fills) must be strictly above 0.
                net_at_close = (candle.close * (1 - fee)) / (open_trade.entry_price * (1 + fee)) - 1
                if signal_rule.get("profit_only") and not net_at_close > 0:
                    signal_exit_suppressed += 1
                else:
                    fired["signal_exit"] = (candle.close, t, decision.detail or "signal_exit")
            max_hold = exits.get("max_hold")
            if max_hold and not max_hold.get("none"):
                held_minutes = position["candles_held"] * step / 60
                if "candles" in max_hold and position["candles_held"] >= max_hold["candles"]:
                    fired["timed_out"] = (candle.close, t, "max_hold")
                elif "minutes" in max_hold and held_minutes >= max_hold["minutes"]:
                    fired["timed_out"] = (candle.close, t, "max_hold")

            # The trailing level used on this candle comes from earlier candles only; the extremes
            # are updated after the checks so the current candle cannot both raise and hit the trail.
            position["highest_high"] = max(position["highest_high"], candle.high)
            position["highest_close"] = max(position["highest_close"], candle.close)
            chosen = next((kind for kind in priority if kind in fired), None)
            if chosen is not None:
                price, exit_time, detail = fired[chosen]
                _close_trade(open_trade, exit_time, price, "stop" if chosen == "trailing_stop" else chosen,
                             detail, position["candles_held"], fee)
                trades.append(open_trade)
                open_trade = None
                position = {}

        # 2. Entry evaluation at this close.
        inputs = _plugin_inputs(series, bound, symbol, companions, limits, t)
        result = plugin.evaluate_entry(inputs, t, params)
        outcome = result.outcome
        counts[outcome] = counts.get(outcome, 0) + 1
        row = [t, outcome]
        if result.signal is not None:
            row.append(result.signal.signal_id)
            if result.signal.signal_id not in seen_ids or trigger_kind == "state":
                signals.append(result.signal)
            seen_ids.add(result.signal.signal_id)
        evaluations.append(row)

        # 3. Open a trade from a fresh signal when flat and exits are declared.
        if result.signal is not None and trade_exits:
            fresh = previous_outcome != "signal" or trigger_kind == "event"
            if open_trade is None and fresh:
                if fill_timing == "next_open":
                    if index + 1 < len(candles):
                        fill_candle = candles[index + 1]
                        entry_time, entry_price = fill_candle.time, fill_candle.open
                    else:
                        entry_time = None
                elif fill_timing == "signal_close":
                    entry_time, entry_price = t, candle.close
                else:
                    raise ValueError("fill_timing must be next_open or signal_close")
                if entry_time is not None:
                    atr_rule = exits.get("stop_loss") or {}
                    atr_value = None
                    if atr_rule.get("type") == "atr":
                        atr_value = atr(inputs[atr_rule.get("timeframe", primary_tf)], int(atr_rule.get("period", 14)))
                    stop = stop_policy.fallback_long_stop(entry_price, exits) if apply_risk_stop else None
                    if stop is None:
                        stop = stop_price(atr_rule, entry_price, atr_value)
                    elif "stop" not in priority:
                        priority.insert(0, "stop")
                    open_trade = Trade(result.signal.signal_id, t, entry_time, entry_price)
                    position = {"signal": result.signal, "candles_held": 0, "highest_high": entry_price,
                                "highest_close": entry_price, "plugin_state": {},
                                "stop": stop, "trail": None}
                    if fill_timing == "signal_close":
                        position["candles_held"] = 0
            elif open_trade is not None:
                skipped_while_open += 1
        previous_outcome = outcome

    open_at_end = None
    if open_trade is not None:
        last = candles[-1]
        _close_trade(open_trade, last.time + step, last.close, "end_of_data", "still open at end of data",
                     position["candles_held"], fee)
        open_at_end = open_trade.to_dict()

    pnl: dict
    if not trade_exits:
        pnl = {"available": False,
               "reason": "the strategy declares no exits (no invalidation, stop, target, signal exit or max hold), "
                         "so trades and PnL are not defined; no exit rules were invented"}
    else:
        closed = [tr for tr in trades]
        net = [tr.net_return for tr in closed]
        wins = [r for r in net if r > 0]
        losses = [r for r in net if r <= 0]
        equity = Decimal(1)
        peak = Decimal(1)
        max_dd = Decimal(0)
        for r in net:
            equity *= (Decimal(1) + r)
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / peak)
        gross_profit = sum(wins, Decimal(0))
        gross_loss = -sum(losses, Decimal(0))
        pnl = {
            "available": True,
            "assumptions": {
                "fill_timing": fill_timing,
                "fee_rate_per_side": str(fee),
                "apply_risk_stop": apply_risk_stop,
                "default_stop_pct": str(stop_policy.default_stop_pct) if apply_risk_stop else None,
                "price_exit_fill": "at the exit level, or at the candle open if it opens beyond the level",
                "close_exit_fill": "at the close of the candle where invalidation, signal exit or max hold fires",
                "signal_exit_profit_only": "when exits.signal_exit.profit_only is true, a signal exit counts only if "
                                           "the fee-inclusive net return at that candle close is strictly above 0",
                "same_candle_conflict": "resolved by exits.priority; default puts stop before target",
                "trailing_stop": "percent type: level from the highest close (or high) of earlier candles since entry; "
                                 "channel type: lowest low of the last N primary candles before the current one",
                "stop_and_trailing_same_candle": "when both protective levels are touched in one candle, the higher "
                                                 "fill price is used (it is reached first on the way down)",
                "position_size": "one full unit per trade, compounded in sequence",
            },
            "trade_count": len(closed),
            "win_rate": str(Decimal(len(wins)) / len(closed)) if closed else None,
            "expectancy_net": str(sum(net, Decimal(0)) / len(closed)) if closed else None,
            "profit_factor": str(gross_profit / gross_loss) if gross_loss else None,
            "total_return_compounded": str(equity - 1),
            "max_drawdown": str(max_dd),
            "exit_reason_counts": _count([tr.exit_reason for tr in closed]),
            "signals_skipped_while_in_position": skipped_while_open,
            "signal_exit_raised": signal_exit_raised,
            "signal_exit_suppressed_not_in_profit": signal_exit_suppressed,
            "open_at_end": open_at_end,
        }

    return {
        "metadata": {
            "strategy_id": manifest["strategy_id"],
            "strategy_version": str(manifest["strategy_version"]),
            "symbol": symbol,
            "primary_timeframe": primary_tf,
            "evaluation_count": len(evaluations),
            "outcome_counts": counts,
            "signal_count": sum(1 for row in evaluations if row[1] == "signal"),
            "unique_signal_ids": len({row[2] for row in evaluations if row[1] == "signal"}),
            **({"scaling": scaling_execution_note(manifest)} if scaling_execution_note(manifest) else {}),
        },
        "signals": [{
            "signal_id": s.signal_id, "strategy_id": s.strategy_id, "symbol": s.symbol, "timeframe": s.timeframe,
            "side": s.side, "origin_candle_open": s.origin_candle_open, "origin_candle_open_utc": iso(s.origin_candle_open),
            "signal_time": s.signal_time, "signal_time_utc": iso(s.signal_time), "entry_price": s.entry_price,
        } for s in signals],
        "evaluations": evaluations,
        "trades": [tr.to_dict() for tr in trades],
        "pnl": pnl,
    }


def _close_trade(trade: Trade, exit_time: int, price: Decimal, reason: str, detail: str, held: int,
                 fee: Decimal) -> None:
    trade.exit_time = exit_time
    trade.exit_price = price
    trade.exit_reason = reason
    trade.exit_detail = detail
    trade.candles_held = held
    trade.gross_return = price / trade.entry_price - 1
    trade.net_return = (price * (1 - fee)) / (trade.entry_price * (1 + fee)) - 1


def _count(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------------------------
# Baseline comparison
# ---------------------------------------------------------------------------------------------

def compare_with_baseline(result: dict, baseline: dict) -> dict:
    """Compare a runner result with a saved baseline (metadata, signals, evaluations)."""
    diffs: dict = {}
    base_signals = [(s["signal_id"], s["signal_time"], s["entry_price"]) for s in baseline["signals"]]
    run_signals = [(s["signal_id"], s["signal_time"], s["entry_price"]) for s in result["signals"]]
    if base_signals != run_signals:
        b, r = set(base_signals), set(run_signals)
        diffs["signals"] = {"missing_from_replay": sorted(b - r)[:50], "extra_in_replay": sorted(r - b)[:50],
                            "baseline_count": len(base_signals), "replay_count": len(run_signals)}
    base_evals = [tuple(row[:2]) for row in baseline["evaluations"]]
    run_evals = [tuple(row[:2]) for row in result["evaluations"]]
    if base_evals != run_evals:
        mismatch = [(x, y) for x, y in zip(base_evals, run_evals) if x != y]
        diffs["evaluations"] = {"baseline_count": len(base_evals), "replay_count": len(run_evals),
                                "first_mismatches": [{"baseline": x, "replay": y} for x, y in mismatch[:20]]}
    for key in ("outcome_counts", "signal_count", "strategy_id"):
        if baseline["metadata"].get(key) != result["metadata"].get(key):
            diffs.setdefault("metadata", {})[key] = {"baseline": baseline["metadata"].get(key),
                                                     "replay": result["metadata"].get(key)}
    return {"match": not diffs, "differences": diffs}


# ---------------------------------------------------------------------------------------------
# Donchian control adapter
# ---------------------------------------------------------------------------------------------

class DonchianControlPlugin:
    """Adapter that exposes the hardcoded Donchian strategy through the plugin interface.

    It calls backend.strategy.evaluate_xrp_long_breakout_outcome unchanged and applies the same
    freshness override as the app preview. It declares no exits: the hardcoded strategy is
    signal-only. control_replay_without_invalidation lets the runner replay it as a control even
    though a plugin without invalidation would be refused at load.
    """

    def __init__(self, max_data_age_seconds: int = 300):
        from backend import strategy
        self.strategy = strategy
        self.max_data_age_seconds = max_data_age_seconds
        self.manifest = {
            "manifest_version": "provisional-0",
            "strategy_id": strategy.STRATEGY_ID,
            "strategy_version": strategy.STRATEGY_VERSION,
            "primary_timeframe": "5m",
            "informative_timeframes": ["1h", "4h"],
            "evaluate_on": "close",
            "input_windows": {"5m": 300, "1h": 200, "4h": 100},
            "entry": {"trigger_kind": "event"},
            "max_signal_age_candles": 1,
            "exits": {},
            "control_replay_without_invalidation": True,
        }

    def _convert(self, candles: list[Candle]):
        from contracts import MarketCandle
        return [MarketCandle(time=c.time, open=float(c.open), high=float(c.high), low=float(c.low),
                             close=float(c.close), volume=float(c.volume)) for c in candles]

    def evaluate_entry(self, candles, evaluated_at, params) -> EntryEvaluation:
        s = self.strategy
        at = datetime.fromtimestamp(evaluated_at, timezone.utc)
        c5, c1, c4 = (self._convert(candles.get(tf, [])) for tf in ("5m", "1h", "4h"))
        signal, outcome = s.evaluate_xrp_long_breakout_outcome(
            symbol="XRP-USD", candles_5m=c5, candles_1h=c1, candles_4h=c4, evaluated_at=at,
            max_data_age_seconds=self.max_data_age_seconds)
        ts = at.timestamp()
        closed_5m = [c.time + 300 for c in c5 if c.time + 300 <= ts]
        closed_1h = [c.time + 3600 for c in c1 if c.time + 3600 <= ts]
        closed_4h = [c.time + 14400 for c in c4 if c.time + 14400 <= ts]
        stale = s.stale_timeframes(candles_5m=c5, candles_1h=c1, candles_4h=c4, evaluated_at=at,
                                   max_data_age_seconds=self.max_data_age_seconds)
        if not closed_5m:
            freshness = "incomplete"
        elif ts - max(closed_5m) > self.max_data_age_seconds or stale:
            freshness = "stale"
        elif len(closed_5m) < 61 or len(closed_1h) < 25 or len(closed_4h) < 61:
            freshness = "incomplete"
        else:
            freshness = "current"
        if freshness in ("stale", "incomplete"):
            return EntryEvaluation(freshness, None)
        if signal is None:
            return EntryEvaluation(outcome, None)
        origin = int(signal.timestamp.timestamp()) - 300
        return EntryEvaluation("signal", EntrySignal(
            signal.signal_id, signal.strategy_id, s.STRATEGY_VERSION, signal.symbol, signal.timeframe, signal.side,
            origin, int(signal.timestamp.timestamp()), signal.entry_price))

    def evaluate_exit(self, candles, evaluated_at, params, position) -> ExitDecision:
        return ExitDecision()


def load_coinbase_control_series(data_dir: Path) -> dict[str, Series]:
    """Same local data preparation as the baseline script: stored 5m and 1h files, 4h built from 1h."""
    five: dict[int, Candle] = {}
    for name in ("xrp_usd_5m_coinbase_old180d.csv", "xrp_usd_5m_coinbase_hist_180d.csv", "xrp_usd_5m_coinbase_60d.csv"):
        for c in read_candles_csv(data_dir / name, "time_utc"):
            five[c.time] = c
    hourly = {c.time: c for c in read_candles_csv(data_dir / FILE_1H_NAME, "time")}
    five_rows = [five[t] for t in sorted(five)]
    last_end = five_rows[-1].time + 300
    hour = max(hourly) + 3600
    built = {c.time: c for c in resample(five_rows, "5m", "1h")}
    while hour + 3600 <= last_end:
        if hour in built:
            hourly[hour] = built[hour]
        hour += 3600
    hourly_rows = [hourly[t] for t in sorted(hourly)]
    four = resample(hourly_rows, "1h", "4h")
    return {"5m": Series("5m", five_rows), "1h": Series("1h", hourly_rows), "4h": Series("4h", four)}


FILE_1H_NAME = "xrp_usd_hourly_coinbase_restored.csv"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Backtest the Donchian control through the plugin runner.")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--baseline", default=str(ROOT / "baselines" / "donchian_control_baseline_2026-12-15.json"))
    parser.add_argument("--out", help="optional path for the runner result JSON")
    args = parser.parse_args(argv)
    series = load_coinbase_control_series(Path(args.data_dir))
    result = run_backtest(DonchianControlPlugin(), series, symbol="XRP-USD")
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    comparison = compare_with_baseline(result, baseline)
    summary = {"metadata": result["metadata"], "pnl": result["pnl"], "comparison": comparison}
    print(json.dumps(summary, indent=1, default=str))
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=1, default=str) + "\n", encoding="utf-8", newline="\n")
    return 0 if comparison["match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
