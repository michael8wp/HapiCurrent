"""Freqtrade Strategy001 as a strategy plugin: EMA20/50 cross with Heikin-Ashi confirmation, long only.

Reimplemented from the written rules in strategies/strategy001_spec.md. No code from the original
GPL-3.0 file is copied; the manifest carries the attribution.

Plugin shape: plain data in, plain data out. The core functions (evaluate_entry_core and
evaluate_exit_core) take a list of closed 5m candles as plain tuples (open time in epoch seconds,
open, high, low, close), the evaluation time in epoch seconds and a params dict, and return plain
dicts. They keep no state between calls, change no globals and do no I/O, so the same contract can
later be written in a language-neutral interface and implemented in other languages.
Strategy001Plugin only adapts the core to the backtest runner's current dataclasses.

Indicator notes:
- EMA uses TA-Lib-style seeding: the first value is the simple average of the first <period> closes,
  then value = previous + 2 / (period + 1) * (close - previous). Pure Python; TA-Lib is not needed.
- Heikin-Ashi: ha_close = (open + high + low + close) / 4; the first ha_open = (open + close) / 2;
  each later ha_open = (previous ha_open + previous ha_close) / 2. No unstable-period trimming.
- Every evaluation uses a fixed input window of the latest 300 closed 5m candles, so the indicator
  seeding starts at the same relative place on every call and replays are reproducible.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Sequence

STRATEGY_ID = "freqtrade-strategy001-ema-cross-ha-long"
STRATEGY_VERSION = "1"
SYMBOL = "XRP-USD"
TIMEFRAME = "5m"
STEP_SECONDS = 300
INPUT_WINDOW = 300  # warmup and fixed input window, closed 5m candles
MAX_SIGNAL_AGE_HARD_CAP = 2
DEFAULT_PARAMS = {"ema_fast": 20, "ema_mid": 50, "ema_slow": 100, "max_signal_age_candles": 1}

# A candle as plain data: (open time epoch seconds UTC, open, high, low, close).
CandleTuple = tuple[int, float, float, float, float]

MANIFEST = {
    "manifest_version": "draft-0",
    "contract_version": 1,
    "strategy_id": STRATEGY_ID,
    "strategy_version": STRATEGY_VERSION,
    "identity": {
        "name": "Freqtrade Strategy001 (EMA20/50 cross with Heikin-Ashi confirmation)",
        "family": "momentum_ma_cross",
        "thesis": "A fast average crossing above a medium one, confirmed by a green smoothed candle above "
                  "the fast average, starts a short-term up-move.",
    },
    "market": {"symbols": [SYMBOL], "type": "spot", "direction": "long_only"},
    "primary_timeframe": TIMEFRAME,
    "informative_timeframes": [],
    "derived_series": [{"name": "heikin_ashi", "source": TIMEFRAME, "origin": "source"}],
    "warmup": {TIMEFRAME: INPUT_WINDOW},
    "input_windows": {TIMEFRAME: INPUT_WINDOW},
    "evaluate_on": "close",
    "parameters": dict(DEFAULT_PARAMS),
    "entry": {
        "trigger_kind": "event",
        "rule": "crossed_above(ema20, ema50) and ha_close > ema20 and ha_open < ha_close",
        "origin": "source",
    },
    "max_signal_age_candles": DEFAULT_PARAMS["max_signal_age_candles"],
    "exits": {
        "invalidation": {"chosen": "A", "rule": "crossed_below(ema20, ema50)", "checked_on": "5m_close"},
        "stop_loss": {"type": "percent", "pct": 10, "origin": "source"},
        "target": {
            "schedule": [
                {"after_candles": 0, "pct": 5},
                {"after_candles": 4, "pct": 4},
                {"after_candles": 6, "pct": 3},
                {"after_candles": 12, "pct": 1},
            ],
            "level": "gross",
            "touch": "inclusive",
            "origin": "source",
            "mapping": "adapted: minutes 0/20/30/60 to 5m candles",
        },
        "signal_exit": {
            "rule": "crossed_above(ema50, ema100) and ha_close < ema20 and ha_open > ha_close",
            "profit_only": True,
            "profit_check": "runner-owned: fee-inclusive net return at the latest closed 5m close, strictly above 0",
            "origin": "source",
        },
        "trailing_stop": {"none": True, "reason": "trailing_stop = False in source", "origin": "source"},
        "max_hold": {"none": True, "reason": "no time limit in source", "origin": "source"},
        "priority": ["stop", "trailing_stop", "invalidation", "target", "signal_exit", "timed_out"],
    },
    "risk_hints": {"stop_distance_pct": 10, "sizing": "undecided"},
    "evaluation": {"fill_assumption": "next_open"},
    "reentry": {"scaling": "none", "cooldown": "none", "requires_new_signal": True},
    "attribution": {
        "author": "Gerald Lonlas; freqtrade contributors",
        "license": "GPL-3.0",
        "source": "https://github.com/freqtrade/freqtrade-strategies/blob/main/user_data/strategies/Strategy001.py",
        "code_reuse": "reimplemented_from_rules",
        "retrieved": "2026-12-15",
    },
    "visibility": "private",
}


# ---------------------------------------------------------------------------------------------
# Pure indicator helpers
# ---------------------------------------------------------------------------------------------

def ema_talib(values: Sequence[float], period: int) -> list[float | None]:
    """EMA seeded with the simple average of the first <period> values (TA-Lib default style).

    Positions before period - 1 are None, like TA-Lib's leading NaNs.
    """
    out: list[float | None] = [None] * len(values)
    if period < 1 or len(values) < period:
        return out
    k = 2.0 / (period + 1)
    value = sum(values[:period]) / period
    out[period - 1] = value
    for i in range(period, len(values)):
        value = value + k * (values[i] - value)
        out[i] = value
    return out


def heikin_ashi(candles: Sequence[CandleTuple]) -> tuple[list[float], list[float]]:
    """Heikin-Ashi open and close series built from the given candles only."""
    ha_open: list[float] = []
    ha_close: list[float] = []
    for i, (_, o, h, l, c) in enumerate(candles):
        hc = (o + h + l + c) / 4.0
        ho = (o + c) / 2.0 if i == 0 else (ha_open[-1] + ha_close[-1]) / 2.0
        ha_open.append(ho)
        ha_close.append(hc)
    return ha_open, ha_close


def crossed_above(a_prev: float, a_now: float, b_prev: float, b_now: float) -> bool:
    """a > b on this candle and a <= b on the previous candle."""
    return a_now > b_now and a_prev <= b_prev


def crossed_below(a_prev: float, a_now: float, b_prev: float, b_now: float) -> bool:
    """a < b on this candle and a >= b on the previous candle."""
    return a_now < b_now and a_prev >= b_prev


def make_signal_id(*, strategy_id: str, strategy_version: str, symbol: str, timeframe: str,
                   origin_candle_open: int, side: str) -> str:
    canonical = "|".join(["sig1", strategy_id, strategy_version, symbol, timeframe, str(int(origin_candle_open)), side])
    return "sig1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _params(params: dict | None) -> dict:
    merged = dict(DEFAULT_PARAMS)
    merged.update(params or {})
    age = int(merged["max_signal_age_candles"])
    if age < 1 or age > MAX_SIGNAL_AGE_HARD_CAP:
        raise ValueError("max_signal_age_candles must be 1 or 2")
    merged["max_signal_age_candles"] = age
    return merged


def _window_status(candles: Sequence[CandleTuple], evaluated_at: int, max_age: int) -> str | None:
    """Return 'incomplete' or 'stale' when the inputs cannot be trusted, else None."""
    if len(candles) < INPUT_WINDOW:
        return "incomplete"
    latest_expected_open = (int(evaluated_at) // STEP_SECONDS) * STEP_SECONDS - STEP_SECONDS
    last_open = candles[-1][0]
    if last_open > latest_expected_open:
        raise ValueError("a candle that is not closed at evaluated_at was passed in")
    age = (latest_expected_open - last_open) // STEP_SECONDS
    if age >= max_age:
        return "stale"
    for left, right in zip(candles, candles[1:]):
        if right[0] - left[0] != STEP_SECONDS:
            return "incomplete"  # a gap inside the fixed window: indicators would be wrong, fail closed
    return None


# ---------------------------------------------------------------------------------------------
# Core plugin calls (plain data in, plain data out)
# ---------------------------------------------------------------------------------------------

def evaluate_entry_core(candles_5m: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Entry evaluation at a 5m close.

    Returns {"outcome": one of signal/no_signal/no_setup/stale/incomplete, "signal": dict or None}.
    """
    p = _params(params)
    window = list(candles_5m[-INPUT_WINDOW:])
    status = _window_status(window, evaluated_at, p["max_signal_age_candles"])
    if status is not None:
        return {"outcome": status, "signal": None}
    closes = [c[4] for c in window]
    fast = ema_talib(closes, int(p["ema_fast"]))
    mid = ema_talib(closes, int(p["ema_mid"]))
    if not crossed_above(fast[-2], fast[-1], mid[-2], mid[-1]):
        return {"outcome": "no_signal", "signal": None}
    ha_open, ha_close = heikin_ashi(window)
    if not (ha_close[-1] > fast[-1] and ha_open[-1] < ha_close[-1]):
        return {"outcome": "no_setup", "signal": None}
    origin = window[-1][0]
    signal = {
        "signal_id": make_signal_id(strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION, symbol=SYMBOL,
                                    timeframe=TIMEFRAME, origin_candle_open=origin, side="BUY"),
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "symbol": SYMBOL,
        "timeframe": TIMEFRAME,
        "side": "BUY",
        "origin_candle_open": origin,
        "signal_time": origin + STEP_SECONDS,
        "entry_price": window[-1][4],  # indicative only: the signal candle close
    }
    return {"outcome": "signal", "signal": signal}


def evaluate_exit_core(candles_5m: Sequence[CandleTuple], evaluated_at: int, params: dict | None = None) -> dict:
    """Close-based exits at a 5m close while a position is open.

    Returns {"invalidation": bool, "signal_exit": bool, "detail": str}. The signal exit is the raw
    source condition; the profit-only condition is checked by the runner, not here. Stop and target
    levels are also the runner's job.
    """
    p = _params(params)
    window = list(candles_5m[-INPUT_WINDOW:])
    status = _window_status(window, evaluated_at, p["max_signal_age_candles"])
    if status is not None:
        return {"invalidation": False, "signal_exit": False, "detail": f"inputs {status}"}
    closes = [c[4] for c in window]
    fast = ema_talib(closes, int(p["ema_fast"]))
    mid = ema_talib(closes, int(p["ema_mid"]))
    slow = ema_talib(closes, int(p["ema_slow"]))
    invalidation = crossed_below(fast[-2], fast[-1], mid[-2], mid[-1])
    signal_exit = False
    if crossed_above(mid[-2], mid[-1], slow[-2], slow[-1]):
        ha_open, ha_close = heikin_ashi(window)
        signal_exit = ha_close[-1] < fast[-1] and ha_open[-1] > ha_close[-1]
    details = []
    if invalidation:
        details.append("A: ema20 crossed below ema50")
    if signal_exit:
        details.append("ema50 crossed above ema100 with red Heikin-Ashi candle below ema20")
    return {"invalidation": invalidation, "signal_exit": signal_exit, "detail": "; ".join(details)}


# ---------------------------------------------------------------------------------------------
# Adapter for backend/backtest_runner.py
# ---------------------------------------------------------------------------------------------

def _tuples(candles) -> list[CandleTuple]:
    return [(c.time, float(c.open), float(c.high), float(c.low), float(c.close)) for c in candles]


class Strategy001Plugin:
    """Runner adapter. Holds only the manifest; every call is computed from its inputs."""

    def __init__(self, manifest: dict | None = None):
        self.manifest = copy.deepcopy(manifest if manifest is not None else MANIFEST)

    def evaluate_entry(self, candles, evaluated_at, params):
        from backend.backtest_runner import EntryEvaluation, EntrySignal
        result = evaluate_entry_core(_tuples(candles.get(TIMEFRAME, [])), evaluated_at, params)
        s = result["signal"]
        if s is None:
            return EntryEvaluation(result["outcome"], None)
        symbol = getattr(candles, "symbol", SYMBOL)  # the symbol the run is bound to, else the lab default
        signal_id = s["signal_id"] if symbol == SYMBOL else make_signal_id(
            strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION, symbol=symbol, timeframe=TIMEFRAME,
            origin_candle_open=s["origin_candle_open"], side=s["side"])
        return EntryEvaluation("signal", EntrySignal(
            signal_id, s["strategy_id"], s["strategy_version"], symbol, s["timeframe"], s["side"],
            s["origin_candle_open"], s["signal_time"], s["entry_price"]))

    def evaluate_exit(self, candles, evaluated_at, params, position):
        from backend.backtest_runner import ExitDecision
        result = evaluate_exit_core(_tuples(candles.get(TIMEFRAME, [])), evaluated_at, params)
        # Raise only the exits this manifest declares (lets exit-variant runs drop the signal exit).
        rule = self.manifest["exits"].get("signal_exit")
        signal_exit = result["signal_exit"] and bool(rule) and not rule.get("none")
        return ExitDecision(result["invalidation"], signal_exit, result["detail"])
