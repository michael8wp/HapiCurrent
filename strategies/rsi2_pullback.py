"""Connors RSI(2) pullback as a strategy plugin: buy a short dip inside a long uptrend, long only.

Reimplemented from the published rules (Larry Connors and Cesar Alvarez, "Short Term Trading
Strategies That Work", 2008; summarized by StockCharts ChartSchool, "RSI(2)"). No code is copied from
anywhere; the manifest carries the attribution. Written rules: strategies/rsi2_pullback_spec.md.

The source trades daily candles. Here the candle timeframe is a configuration parameter (15m, 1h, 4h
or 1d) and every lookback is counted in candles of that timeframe. Running the same rules on another
timeframe is a configuration revision, not a new strategy version; the configuration revision is
carried beside the signal ID and the signal ID formula is unchanged.

Plugin shape: plain data in, plain data out. The core functions (evaluate_entry_core and
evaluate_exit_core) take a list of closed candles of the configured timeframe as plain tuples
(open time in epoch seconds, open, high, low, close), the evaluation time in epoch seconds and a
params dict, and return plain dicts. They keep no state between calls, change no globals and do no
I/O, so the same contract can later be written in a language-neutral interface and implemented in
other languages. RSI2PullbackPlugin only adapts the core to the backtest runner's current dataclasses.

Division of work:
- The plugin decides entries (uptrend filter plus RSI dip) and the two close-based exits: the signal
  exit (close above the short SMA: the bounce happened, the edge is spent) and the invalidation
  (close below the long SMA: the uptrend the thesis relies on is gone).
- The engine owns the max hold (time stop). There is no price stop and no profit target.

Indicator notes:
- SMA(n) is the plain average of the last n closes, the current candle included.
- RSI is Wilder's: the first average gain and loss are simple averages of the first rsi_period
  close-to-close changes in the window, then avg = ((period - 1) * avg + current) / period.
  RSI = 100 - 100 / (1 + avg_gain / avg_loss); 100 when avg_loss is 0, and 50 when both are 0.
- Every evaluation uses a fixed input window of the latest input_window closed candles, so the RSI
  seed starts at the same relative place on every call and replays are reproducible.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Sequence

STRATEGY_ID = "connors-rsi2-pullback-long"
STRATEGY_VERSION = "1"
SYMBOL = "XRP-USD"
SOURCE_TIMEFRAME = "1d"
TIMEFRAME_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
MAX_SIGNAL_AGE_HARD_CAP = 2
DEFAULT_PARAMS = {
    "timeframe": SOURCE_TIMEFRAME,
    "rsi_period": 2,
    "rsi_entry_below": 10.0,
    "trend_sma": 200,
    "exit_sma": 5,
    "invalidation_below_trend_sma": True,
    "max_hold_candles": 10,
    "input_window": 210,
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
    for key in ("rsi_period", "trend_sma", "exit_sma", "input_window", "max_signal_age_candles"):
        merged[key] = int(merged[key])
        if merged[key] < 1:
            raise ValueError(f"{key} must be at least 1")
    merged["max_hold_candles"] = None if merged["max_hold_candles"] is None else int(merged["max_hold_candles"])
    if merged["max_hold_candles"] is not None and merged["max_hold_candles"] < 1:
        raise ValueError("max_hold_candles must be at least 1, or None for no time stop")
    merged["rsi_entry_below"] = float(merged["rsi_entry_below"])
    if not 0 < merged["rsi_entry_below"] < 100:
        raise ValueError("rsi_entry_below must be between 0 and 100")
    merged["invalidation_below_trend_sma"] = bool(merged["invalidation_below_trend_sma"])
    if merged["max_signal_age_candles"] > MAX_SIGNAL_AGE_HARD_CAP:
        raise ValueError("max_signal_age_candles must be 1 or 2")
    need = max(merged["trend_sma"], merged["exit_sma"], merged["rsi_period"] + 2)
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

def sma_last(values: Sequence[float], period: int) -> float | None:
    """Average of the last period values, or None when there are fewer."""
    if period < 1 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def wilder_rsi(closes: Sequence[float], period: int) -> list[float | None]:
    """Wilder RSI per close. Index i is defined once period changes exist (i >= period)."""
    out: list[float | None] = [None] * len(closes)
    if period < 1 or len(closes) <= period:
        return out
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gain = sum(max(c, 0.0) for c in changes[:period]) / period
    loss = sum(max(-c, 0.0) for c in changes[:period]) / period

    def value(g: float, l: float) -> float:
        if l == 0:
            return 50.0 if g == 0 else 100.0
        return 100.0 - 100.0 / (1.0 + g / l)

    out[period] = value(gain, loss)
    for i in range(period + 1, len(closes)):
        c = changes[i - 1]
        gain = (gain * (period - 1) + max(c, 0.0)) / period
        loss = (loss * (period - 1) + max(-c, 0.0)) / period
        out[i] = value(gain, loss)
    return out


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
            return "incomplete"  # a gap inside the fixed window: averages and RSI would be wrong
    return None


def indicators(window: Sequence[CandleTuple], p: dict) -> dict:
    closes = [c[4] for c in window]
    return {"close": closes[-1], "rsi": wilder_rsi(closes, p["rsi_period"])[-1],
            "trend_sma": sma_last(closes, p["trend_sma"]), "exit_sma": sma_last(closes, p["exit_sma"])}


# ---------------------------------------------------------------------------------------------
# Core plugin calls (plain data in, plain data out)
# ---------------------------------------------------------------------------------------------

def evaluate_entry_core(candles: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Entry evaluation at a close of the configured timeframe.

    Returns {"outcome": signal/no_signal/no_setup/stale/incomplete, "signal": dict or None,
    "detail": str}. no_signal: RSI not below the threshold. no_setup: RSI dipped but the close is
    not above the trend SMA (no uptrend to pull back in).
    """
    p = normalize_params(params)
    window = list(candles[-p["input_window"]:])
    status = _window_status(window, evaluated_at, p)
    if status is not None:
        return {"outcome": status, "signal": None, "detail": f"inputs {status}"}
    ind = indicators(window, p)
    if not ind["rsi"] < p["rsi_entry_below"]:
        return {"outcome": "no_signal", "signal": None, "detail": "RSI not below the entry threshold"}
    if not ind["close"] > ind["trend_sma"]:
        return {"outcome": "no_setup", "signal": None, "detail": "RSI dip, but close not above the trend SMA"}
    timeframe = p["timeframe"]
    origin = window[-1][0]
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
        "entry_price": ind["close"],  # indicative only: the signal candle close
        "rsi_at_signal": ind["rsi"],
        "trend_sma_at_signal": ind["trend_sma"],
    }
    return {"outcome": "signal", "signal": signal, "detail": "RSI dip above the trend SMA"}


def evaluate_exit_core(candles: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Close-based exits at a close while a position is open.

    Returns {"invalidation": bool, "signal_exit": bool, "detail": str}. signal_exit: close above the
    exit SMA. invalidation (when enabled): close below the trend SMA. The max hold is the runner's job.
    """
    p = normalize_params(params)
    window = list(candles[-p["input_window"]:])
    status = _window_status(window, evaluated_at, p)
    if status is not None:
        return {"invalidation": False, "signal_exit": False, "detail": f"inputs {status}"}
    ind = indicators(window, p)
    signal_exit = ind["close"] > ind["exit_sma"]
    invalidation = p["invalidation_below_trend_sma"] and ind["close"] < ind["trend_sma"]
    details = []
    if invalidation:
        details.append("close below the trend SMA")
    if signal_exit:
        details.append("close above the exit SMA")
    return {"invalidation": invalidation, "signal_exit": signal_exit, "detail": "; ".join(details)}


# ---------------------------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------------------------

def manifest_for(params: dict | None = None) -> dict:
    p = normalize_params(params)
    tf = p["timeframe"]
    window = p["input_window"]
    hold = p["max_hold_candles"]
    invalidation = ({"rule": f"close < sma({p['trend_sma']})", "checked_on": f"{tf}_close",
                     "origin": "proposed: the uptrend the thesis relies on is gone"}
                    if p["invalidation_below_trend_sma"] else
                    {"none": True, "reason": "variant run without invalidation (the source has none)"})
    return {
        "manifest_version": "draft-0",
        "contract_version": 1,
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "configuration_revision": configuration_revision(p),
        "identity": {
            "name": "Connors RSI(2) pullback (close above SMA 200, RSI(2) dip, exit above SMA 5)",
            "family": "mean_reversion_pullback",
            "thesis": "In a long uptrend, a sharp short-term dip tends to snap back within a few candles; "
                      "buy the dip and sell the bounce.",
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
            "trigger_kind": "state",
            "rule": f"close > sma({p['trend_sma']}) and rsi_wilder({p['rsi_period']}) < {p['rsi_entry_below']:g}",
            "origin": "source",
        },
        "max_signal_age_candles": p["max_signal_age_candles"],
        "exits": {
            "invalidation": invalidation,
            "signal_exit": {"rule": f"close > sma({p['exit_sma']})", "profit_only": False, "origin": "source"},
            "max_hold": ({"candles": hold, "origin": "proposed time stop"} if hold is not None
                         else {"none": True, "reason": "variant run without a time stop (the source has none)"}),
            "stop_loss": {"none": True, "reason": "the source tests found price stops hurt this setup", "origin": "source"},
            "trailing_stop": {"none": True, "reason": "not a trend thesis", "origin": "source"},
            "target": {"none": True, "reason": "the signal exit is the profit-taking rule", "origin": "source"},
            "priority": ["stop", "trailing_stop", "invalidation", "target", "signal_exit", "timed_out"],
        },
        "risk_hints": {"stop_distance": "none in source", "sizing": "undecided"},
        "evaluation": {"fill_assumption": "next_open (source: at the signal close)"},
        "reentry": {"scaling": {"mode": "scale_in", "max_legs": 3,
                                   "trigger": {"direction": "adverse", "reference": "previous_fill",
                                               "unit": "percent", "value": 2.0},
                                   "leg_weights": "equal",
                                   "status": "declared, not executed; placeholder values pending backtest"},
                       "cooldown": "none",
                    "requires_new_signal": True},
        "attribution": {
            "author": "Larry Connors and Cesar Alvarez",
            "source": "Short Term Trading Strategies That Work (2008); StockCharts ChartSchool, RSI(2)",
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


class RSI2PullbackPlugin:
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
        exits = self.manifest["exits"]
        # Raise only the exits this manifest declares (lets variant runs drop one).
        signal_exit = result["signal_exit"] and not exits["signal_exit"].get("none")
        invalidation = result["invalidation"] and not exits["invalidation"].get("none")
        return ExitDecision(invalidation, signal_exit, result["detail"])
