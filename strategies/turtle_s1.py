"""Turtle System 1 as a strategy plugin: 20-candle breakout, long only, single unit.

Reimplemented from the published Turtle rules (Curtis Faith, "The Original Turtle Trading Rules",
2003; the system of Richard Dennis and William Eckhardt). No code is copied from anywhere; the
manifest carries the attribution. Written rules: strategies/turtle_s1_spec.md.

The source system trades daily candles. Here the candle timeframe is a configuration parameter
(15m, 1h, 4h or 1d) and every lookback is counted in candles of that timeframe. Running the same
rules on another timeframe is a configuration revision, not a new strategy version; the
configuration revision is carried beside the signal ID and the signal ID formula is unchanged.

Plugin shape: plain data in, plain data out. The core functions (evaluate_entry_core and
evaluate_exit_core) take a list of closed candles of the configured timeframe as plain tuples
(open time in epoch seconds, open, high, low, close), the evaluation time in epoch seconds and a
params dict, and return plain dicts. They keep no state between calls, change no globals and do no
I/O, so the same contract can later be written in a language-neutral interface and implemented in
other languages. TurtleS1Plugin only adapts the core to the backtest runner's current dataclasses.

Division of work:
- The plugin decides entries (breakout and the optional skip-after-winner filter).
- The engine owns every exit level: the 2N stop (stop_loss type atr) and the 10-candle channel exit
  (trailing_stop type channel), both checked intrabar against the candle low. evaluate_exit_core
  therefore never raises an exit; the declared invalidation coincides with the 2N stop.

Indicator notes:
- N is Wilder's average true range over atr_period candles: the first value is the simple average
  of the first atr_period true ranges, then N = ((period - 1) * previous N + TR) / period. This is the
  source formula N = (19 * PDN + TR) / 20 for period 20, and it matches backend.backtest_runner.atr.
- Every evaluation uses a fixed input window of the latest input_window closed candles, so N's seed
  starts at the same relative place on every call and replays are reproducible.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Sequence

STRATEGY_ID = "turtle-s1-donchian-breakout-long"
STRATEGY_VERSION = "1"
SYMBOL = "XRP-USD"
SOURCE_TIMEFRAME = "1d"
TIMEFRAME_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
MAX_SIGNAL_AGE_HARD_CAP = 2
DEFAULT_PARAMS = {
    "timeframe": SOURCE_TIMEFRAME,
    "entry_lookback": 20,
    "exit_lookback": 10,
    "atr_period": 20,
    "stop_atr_multiple": 2,
    "skip_after_winner": True,
    "input_window": 100,
    "max_signal_age_candles": 1,
}

# A candle as plain data: (open time epoch seconds UTC, open, high, low, close).
CandleTuple = tuple[int, float, float, float, float]


# ---------------------------------------------------------------------------------------------
# Parameters and configuration revision
# ---------------------------------------------------------------------------------------------

def normalize_params(params: dict | None) -> dict:
    merged = dict(DEFAULT_PARAMS)
    merged.update(params or {})
    unknown = set(merged) - set(DEFAULT_PARAMS)
    if unknown:
        raise ValueError(f"unknown parameters: {sorted(unknown)}")
    if merged["timeframe"] not in TIMEFRAME_SECONDS:
        raise ValueError(f"timeframe must be one of {sorted(TIMEFRAME_SECONDS)}")
    for key in ("entry_lookback", "exit_lookback", "atr_period", "input_window", "max_signal_age_candles"):
        merged[key] = int(merged[key])
        if merged[key] < 1:
            raise ValueError(f"{key} must be at least 1")
    merged["stop_atr_multiple"] = float(merged["stop_atr_multiple"])
    if merged["stop_atr_multiple"] <= 0:
        raise ValueError("stop_atr_multiple must be above 0")
    merged["skip_after_winner"] = bool(merged["skip_after_winner"])
    if merged["max_signal_age_candles"] > MAX_SIGNAL_AGE_HARD_CAP:
        raise ValueError("max_signal_age_candles must be 1 or 2")
    need = max(merged["entry_lookback"] + 2, merged["exit_lookback"] + 1, merged["atr_period"] + 2)
    if merged["input_window"] < need:
        raise ValueError(f"input_window must be at least {need} candles")
    return merged


def configuration_revision(params: dict | None) -> str:
    """Short hash of the full effective configuration. Recorded beside the signal ID."""
    p = normalize_params(params)
    canonical = json.dumps(p, sort_keys=True, separators=(",", ":"))
    return "cfg1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def make_signal_id(*, strategy_id: str, strategy_version: str, symbol: str, timeframe: str,
                   origin_candle_open: int, side: str) -> str:
    """The project's signal ID formula (same for every plugin)."""
    canonical = "|".join(["sig1", strategy_id, strategy_version, symbol, timeframe, str(int(origin_candle_open)), side])
    return "sig1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------------------------
# Pure indicator helpers
# ---------------------------------------------------------------------------------------------

def wilder_atr(candles: Sequence[CandleTuple], period: int) -> list[float | None]:
    """Wilder ATR per candle. Index i is defined once period true ranges exist (i >= period)."""
    out: list[float | None] = [None] * len(candles)
    if period < 1 or len(candles) <= period:
        return out
    trs: list[float] = [0.0]
    for i in range(1, len(candles)):
        high, low, prev_close = candles[i][2], candles[i][3], candles[i - 1][4]
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    value = sum(trs[1:period + 1]) / period
    out[period] = value
    for i in range(period + 1, len(candles)):
        value = (value * (period - 1) + trs[i]) / period
        out[i] = value
    return out


def prior_high(candles: Sequence[CandleTuple], i: int, lookback: int) -> float | None:
    """Highest high of the lookback candles before candle i (candle i itself excluded)."""
    if i < lookback:
        return None
    return max(c[2] for c in candles[i - lookback:i])


def prior_low(candles: Sequence[CandleTuple], i: int, lookback: int) -> float | None:
    """Lowest low of the lookback candles before candle i (candle i itself excluded)."""
    if i < lookback:
        return None
    return min(c[3] for c in candles[i - lookback:i])


def closes_above_channel(candles: Sequence[CandleTuple], i: int, lookback: int) -> bool:
    level = prior_high(candles, i, lookback)
    return level is not None and candles[i][4] > level


def is_breakout_event(candles: Sequence[CandleTuple], i: int, lookback: int) -> bool:
    """Candle i closes above the prior channel high and candle i - 1 did not close above its own."""
    if i - 1 < lookback:
        return False
    return closes_above_channel(candles, i, lookback) and not closes_above_channel(candles, i - 1, lookback)


def simulate_breakout(candles: Sequence[CandleTuple], j: int, n_value: float, p: dict) -> dict:
    """Follow the hypothetical single-unit trade from the breakout at candle j to its exit.

    Same rules as the engine: entry at the open of candle j + 1, 2N stop and channel exit checked
    intrabar from the entry candle on; when both are touched in one candle the higher level fills.
    Winner means the exit price is above the entry price (gross, before fees).
    """
    entry = candles[j + 1][1]
    stop = entry - p["stop_atr_multiple"] * n_value
    for k in range(j + 1, len(candles)):
        _, o, _, low, _ = candles[k]
        fills = []
        if low <= stop:
            fills.append(o if o < stop else stop)
        trail = prior_low(candles, k, p["exit_lookback"])
        if trail is not None and low <= trail:
            fills.append(o if o < trail else trail)
        if fills:
            price = max(fills)
            return {"result": "winner" if price > entry else "loser", "breakout_open": candles[j][0],
                    "entry_price": entry, "exit_price": price, "exit_open": candles[k][0]}
    return {"result": "unresolved", "breakout_open": candles[j][0], "entry_price": entry}


def last_breakout_result(candles: Sequence[CandleTuple], p: dict, atr: list[float | None] | None = None) -> dict:
    """Result of the most recent breakout before the latest candle, whether or not it was traded.

    Searches only the given window. "none" when no earlier breakout is inside the window.
    """
    lookback = p["entry_lookback"]
    atr = atr if atr is not None else wilder_atr(candles, p["atr_period"])
    last = len(candles) - 1
    for j in range(last - 1, lookback, -1):
        if is_breakout_event(candles, j, lookback):
            if atr[j] is None:
                return {"result": "unknown", "breakout_open": candles[j][0], "reason": "N not available"}
            return simulate_breakout(candles, j, atr[j], p)
    return {"result": "none"}


def _window_status(candles: Sequence[CandleTuple], evaluated_at: int, p: dict) -> str | None:
    """Return 'incomplete' or 'stale' when the inputs cannot be trusted, else None."""
    step = TIMEFRAME_SECONDS[p["timeframe"]]
    if len(candles) < p["input_window"]:
        return "incomplete"
    latest_expected_open = (int(evaluated_at) // step) * step - step
    last_open = candles[-1][0]
    if last_open > latest_expected_open:
        raise ValueError("a candle that is not closed at evaluated_at was passed in")
    if (latest_expected_open - last_open) // step >= p["max_signal_age_candles"]:
        return "stale"
    for left, right in zip(candles, candles[1:]):
        if right[0] - left[0] != step:
            return "incomplete"  # a gap inside the fixed window: channels and N would be wrong
    return None


# ---------------------------------------------------------------------------------------------
# Core plugin calls (plain data in, plain data out)
# ---------------------------------------------------------------------------------------------

def evaluate_entry_core(candles: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Entry evaluation at a close of the configured timeframe.

    Returns {"outcome": signal/no_signal/no_setup/stale/incomplete, "signal": dict or None,
    "detail": str}. no_setup means a fresh breakout that the skip-after-winner filter skipped.
    """
    p = normalize_params(params)
    window = list(candles[-p["input_window"]:])
    status = _window_status(window, evaluated_at, p)
    if status is not None:
        return {"outcome": status, "signal": None, "detail": f"inputs {status}"}
    lookback = p["entry_lookback"]
    i = len(window) - 1
    if not closes_above_channel(window, i, lookback):
        return {"outcome": "no_signal", "signal": None, "detail": "close not above the prior channel high"}
    if closes_above_channel(window, i - 1, lookback):
        return {"outcome": "no_signal", "signal": None, "detail": "breakout already under way, not a fresh one"}
    atr = wilder_atr(window, p["atr_period"])
    last = last_breakout_result(window, p, atr)
    if p["skip_after_winner"] and last["result"] == "winner":
        return {"outcome": "no_setup", "signal": None,
                "detail": "breakout skipped: the last breakout would have been a winner", "last_breakout": last}
    timeframe = p["timeframe"]
    origin = window[i][0]
    signal = {
        "signal_id": make_signal_id(strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION, symbol=SYMBOL,
                                    timeframe=timeframe, origin_candle_open=origin, side="BUY"),
        "configuration_revision": configuration_revision(p),
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "symbol": SYMBOL,
        "timeframe": timeframe,
        "side": "BUY",
        "origin_candle_open": origin,
        "signal_time": origin + TIMEFRAME_SECONDS[timeframe],
        "entry_price": window[i][4],  # indicative only: the signal candle close
        "breakout_level": prior_high(window, i, lookback),
        "n_at_signal": atr[i],
    }
    return {"outcome": "signal", "signal": signal, "detail": "fresh close above the prior channel high",
            "last_breakout": last}


def evaluate_exit_core(candles: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Close-based exits while a position is open. Turtle S1 has none: its exits are price levels
    (2N stop and channel exit) that the engine checks intrabar. Returns the same shape as other plugins.
    """
    p = normalize_params(params)
    window = list(candles[-p["input_window"]:])
    status = _window_status(window, evaluated_at, p)
    detail = f"inputs {status}" if status is not None else ""
    return {"invalidation": False, "signal_exit": False, "detail": detail}


# ---------------------------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------------------------

def manifest_for(params: dict | None = None) -> dict:
    p = normalize_params(params)
    tf = p["timeframe"]
    window = p["input_window"]
    return {
        "manifest_version": "draft-0",
        "contract_version": 1,
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "configuration_revision": configuration_revision(p),
        "identity": {
            "name": "Turtle System 1 (20-candle breakout, 10-candle exit, 2N stop)",
            "family": "trend_following_breakout",
            "thesis": "A close above the highest high of the last 20 candles often starts a trend that runs far "
                      "enough to pay for many small failed breakouts; ride it until a 10-candle low.",
        },
        "market": {"symbols": [SYMBOL], "type": "spot", "direction": "long_only"},
        "primary_timeframe": tf,
        "source_timeframe": SOURCE_TIMEFRAME,
        "timeframe_mapping": "source" if tf == SOURCE_TIMEFRAME else "configuration revision: lookbacks kept in candles",
        "informative_timeframes": [],
        "warmup": {tf: window},
        "input_windows": {tf: window},
        "evaluate_on": "close",
        "parameters": dict(p),
        "entry": {
            "trigger_kind": "event",
            "rule": "close > highest_high(previous 20 candles) and previous close <= its own prior 20-candle high",
            "filter": {"skip_after_winner": p["skip_after_winner"],
                       "rule": "skip if the last breakout, traded or not, would have exited above its entry"},
            "origin": "adapted: source enters intrabar on a one-tick break of the 20-day high",
        },
        "max_signal_age_candles": p["max_signal_age_candles"],
        "exits": {
            "invalidation": {"coincides_with": "stop_loss", "rule": "price <= entry_price - 2N",
                             "checked_on": "intrabar", "origin": "adapted: the source 2N stop is the thesis-broken level"},
            "stop_loss": {"type": "atr", "multiple": p["stop_atr_multiple"], "period": p["atr_period"],
                          "timeframe": tf, "n_measured": "at the signal candle close", "origin": "source"},
            "trailing_stop": {"type": "channel", "lookback_candles": p["exit_lookback"], "basis": "low",
                              "ratchet": False, "origin": "source (10-day low exit)"},
            "target": {"none": True, "reason": "trend thesis: no profit target in source", "origin": "source"},
            "signal_exit": {"none": True, "reason": "the channel exit is the planned way out", "origin": "source"},
            "max_hold": {"none": True, "reason": "no time limit in source", "origin": "source"},
            "priority": ["stop", "trailing_stop", "invalidation", "target", "signal_exit", "timed_out"],
        },
        "risk_hints": {"stop_distance": "2N", "sizing": "undecided (source: 1% of equity per N per unit)"},
        "evaluation": {"fill_assumption": "next_open"},
        "reentry": {"scaling": {"mode": "scale_in", "max_legs": 4,
                                   "trigger": {"direction": "favorable", "reference": "previous_fill",
                                               "unit": "atr", "value": 0.5},
                                   "leg_weights": "equal",
                                   "status": "declared, not executed; classic Turtle pyramid (source)"},
                       "cooldown": "none",
                    "requires_new_signal": True},
        "attribution": {
            "author": "Richard Dennis and William Eckhardt (system); Curtis Faith (published rules)",
            "source": "The Original Turtle Trading Rules (Curtis Faith, 2003)",
            "code_reuse": "reimplemented_from_rules",
            "retrieved": "2026-12-16",
        },
        "visibility": "private",
    }


MANIFEST = manifest_for()


# ---------------------------------------------------------------------------------------------
# Adapter for backend/backtest_runner.py
# ---------------------------------------------------------------------------------------------

def _tuples(candles) -> list[CandleTuple]:
    return [(c.time, float(c.open), float(c.high), float(c.low), float(c.close)) for c in candles]


class TurtleS1Plugin:
    """Runner adapter. Holds only its configuration and manifest; every call is computed from inputs."""

    def __init__(self, params: dict | None = None):
        self.params = normalize_params(params)
        self.manifest = copy.deepcopy(manifest_for(self.params))

    def _merged(self, params: dict | None) -> dict:
        merged = dict(self.params)
        merged.update(params or {})
        return merged

    def evaluate_entry(self, candles, evaluated_at, params):
        from backend.backtest_runner import EntryEvaluation, EntrySignal
        p = self._merged(params)
        result = evaluate_entry_core(_tuples(candles.get(p["timeframe"], [])[-p["input_window"]:]), evaluated_at, p)
        s = result["signal"]
        if s is None:
            return EntryEvaluation(result["outcome"], None)
        symbol = getattr(candles, "symbol", SYMBOL)  # the symbol the run is bound to, else the lab default
        signal_id = s["signal_id"] if symbol == SYMBOL else make_signal_id(
            strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION, symbol=symbol, timeframe=s["timeframe"],
            origin_candle_open=s["origin_candle_open"], side=s["side"])
        return EntryEvaluation("signal", EntrySignal(
            signal_id, s["strategy_id"], s["strategy_version"], symbol, s["timeframe"], s["side"],
            s["origin_candle_open"], s["signal_time"], s["entry_price"]))

    def evaluate_exit(self, candles, evaluated_at, params, position):
        from backend.backtest_runner import ExitDecision
        p = self._merged(params)
        result = evaluate_exit_core(_tuples(candles.get(p["timeframe"], [])[-p["input_window"]:]), evaluated_at, p)
        return ExitDecision(result["invalidation"], result["signal_exit"], result["detail"])
