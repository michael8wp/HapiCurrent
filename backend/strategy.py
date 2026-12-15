"""Deterministic, signal-only XRP breakout candidate adapted from Imhotep research.

This is an unvalidated paper-preview strategy. It does not place orders, manage a
portfolio, or apply risk policy. The caller must supply closed public candles.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Literal, Sequence

from contracts import MarketCandle, StrategySignal

STRATEGY_ID = "xrp-donchian48-er24-long-v1"
STRATEGY_VERSION = "1"  # version of this hardcoded strategy's logic; part of every signal ID
# Signal age limit in candles of the signal's own timeframe (Kryso 2026-12-15, strict, hard cap 2).
# Age = number of candles of the signal's timeframe that closed after the signal timestamp: 0 from the
# signal until the next candle of that timeframe closes, 1 after it closes, and so on. Strict: max N
# means usable for exactly N candles, i.e. accepted only while age < N (default 1: only age 0).
DEFAULT_MAX_SIGNAL_AGE_CANDLES = 1
MAX_SIGNAL_AGE_CANDLES_CAP = 2
SIGNAL_MAX_AGE_CANDLES = {STRATEGY_ID: DEFAULT_MAX_SIGNAL_AGE_CANDLES}


def check_max_signal_age_candles(value) -> int:
    """A declared maximum signal age: an integer from 1 to the hard cap of 2 candles."""
    if type(value) is not int or not 1 <= value <= MAX_SIGNAL_AGE_CANDLES_CAP:
        raise ValueError("max signal age must be an integer from 1 to 2 candles")
    return value


def max_signal_age_candles(strategy_id: str) -> int:
    """The maximum signal age declared by a strategy, or the default of 1 candle."""
    return check_max_signal_age_candles(SIGNAL_MAX_AGE_CANDLES.get(strategy_id, DEFAULT_MAX_SIGNAL_AGE_CANDLES))


def signal_id(*, strategy_id: str, strategy_version: str, symbol: str, timeframe: str, origin_candle_time: int,
              side: str) -> str:
    """Stable signal ID anchored to the originating signal, never to the evaluation time.

    Canonical string `sig1|<strategy_id>|<strategy_version>|<symbol>|<timeframe>|<origin candle open,
    UTC epoch seconds>|<side>`, hashed with SHA-256. Format: `sig1-` followed by the first 32 hex
    digits of the hash. The same setup re-evaluated while valid gives the same ID.
    """
    canonical = "|".join(["sig1", strategy_id, strategy_version, symbol, timeframe, str(int(origin_candle_time)), side])
    return "sig1-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
DONCHIAN_BARS = 48
ER_HOURS = 24
ATR_PERIOD = 14
ATR_BAND_PCT = (0.30, 9.0)
ER_MIN = 0.30
STOP_PCT = 2.0
TARGET_PCT = 2.5
MAX_HOLD_MINUTES = 360


def _closed_candles(
    candles: Sequence[MarketCandle], *, seconds: int, evaluated_at: datetime
) -> list[MarketCandle]:
    if any(left.time >= right.time for left, right in zip(candles, candles[1:])):
        raise ValueError("candles must be ordered by unique ascending timestamps")
    if any(candle.time % seconds for candle in candles):
        raise ValueError("candle timestamps must align to their UTC timeframe")
    if any(candle.time > evaluated_at.timestamp() for candle in candles):
        raise ValueError("candle timestamps cannot be later than evaluated_at")
    return [candle for candle in candles if candle.time + seconds <= evaluated_at.timestamp()]


def _require_contiguous(candles: Sequence[MarketCandle], *, seconds: int) -> None:
    if any(right.time - left.time != seconds for left, right in zip(candles, candles[1:])):
        raise ValueError("strategy candle history must not contain timeframe gaps")


def _ema(values: Sequence[float], period: int) -> list[float]:
    alpha = 2.0 / (period + 1)
    result: list[float] = []
    current: float | None = None
    for value in values:
        current = value if current is None else current + alpha * (value - current)
        result.append(current)
    return result


def _atr14_percent(candles: Sequence[MarketCandle]) -> float | None:
    atr: float | None = None
    for index in range(1, len(candles)):
        candle = candles[index]
        previous_close = candles[index - 1].close
        true_range = max(
            candle.high - candle.low,
            abs(candle.high - previous_close),
            abs(candle.low - previous_close),
        )
        atr = true_range if atr is None else atr + (true_range - atr) / ATR_PERIOD
    if len(candles) <= ATR_PERIOD or atr is None or candles[-1].close <= 0:
        return None
    return 100.0 * atr / candles[-1].close


def _hourly_er24(candles: Sequence[MarketCandle]) -> float | None:
    if len(candles) < ER_HOURS + 1:
        return None
    closes = [candle.close for candle in candles[-(ER_HOURS + 1):]]
    path = sum(abs(right - left) for left, right in zip(closes, closes[1:]))
    return abs(closes[-1] - closes[0]) / path if path else 0.0


def _strict_4h_up(candles: Sequence[MarketCandle]) -> bool:
    # Match Imhotep's research feature: require 61 completed 4h bars, then
    # close > seeded EMA50 and MACD(12,26) > its seeded EMA9 signal.
    if len(candles) <= 60:
        return False
    closes = [candle.close for candle in candles]
    fast = _ema(closes, 12)
    slow = _ema(closes, 26)
    macd = [left - right for left, right in zip(fast, slow)]
    signal = _ema(macd, 9)
    return closes[-1] > _ema(closes, 50)[-1] and macd[-1] > signal[-1]


DataOutcome = Literal["signal", "no_signal", "no_setup", "stale", "incomplete"]
TIMEFRAMES = (("5m", 300), ("1h", 3600), ("4h", 14400))
TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def expected_closed_end(evaluated_at: datetime, seconds: int) -> int:
    """Close time (epoch seconds) of the latest candle of this timeframe that has closed by evaluated_at."""
    return int(evaluated_at.timestamp() // seconds) * seconds


def stale_timeframes(
    *,
    candles_5m: Sequence[MarketCandle],
    candles_1h: Sequence[MarketCandle],
    candles_4h: Sequence[MarketCandle],
    evaluated_at: datetime,
    max_data_age_seconds: int,
) -> list[str]:
    """Timeframes whose latest expected closed candle is missing or older than allowed (COR-02).

    Each timeframe is checked independently against the decision time. A timeframe is stale when its
    latest closed candle does not end at the latest expected close: the expected candle is missing or
    not yet published (fail closed, no grace period). The 5m candle is also stale when its close is
    older than max_data_age_seconds, the existing preview freshness limit.
    """
    stale = []
    for (name, seconds), candles in zip(TIMEFRAMES, (candles_5m, candles_1h, candles_4h)):
        closed = [c for c in candles if c.time + seconds <= evaluated_at.timestamp()]
        if not closed:
            continue  # no closed candle at all is reported as incomplete, not stale
        latest_end = closed[-1].time + seconds
        if latest_end != expected_closed_end(evaluated_at, seconds):
            stale.append(name)
        elif name == "5m" and evaluated_at.timestamp() - latest_end > max_data_age_seconds:
            stale.append(name)
    return stale


def evaluate_xrp_long_breakout(
    *,
    symbol: str,
    candles_5m: Sequence[MarketCandle],
    candles_1h: Sequence[MarketCandle],
    candles_4h: Sequence[MarketCandle],
    evaluated_at: datetime,
    max_data_age_seconds: int,
) -> StrategySignal | None:
    """Return BUY on the latest closed 5m N48 Donchian breakout, else None."""
    return evaluate_xrp_long_breakout_outcome(
        symbol=symbol, candles_5m=candles_5m, candles_1h=candles_1h, candles_4h=candles_4h,
        evaluated_at=evaluated_at, max_data_age_seconds=max_data_age_seconds,
    )[0]


def evaluate_xrp_long_breakout_outcome(
    *,
    symbol: str,
    candles_5m: Sequence[MarketCandle],
    candles_1h: Sequence[MarketCandle],
    candles_4h: Sequence[MarketCandle],
    evaluated_at: datetime,
    max_data_age_seconds: int,
) -> tuple[StrategySignal | None, DataOutcome]:
    """Return (signal, outcome) for the latest closed 5m N48 Donchian breakout (COR-02).

    Outcomes stay distinct: "signal"; "stale" when any timeframe lacks its latest expected closed
    candle; "incomplete" when warm-up history is short; "no_setup" when the breakout happens but a
    volatility, hourly efficiency or 4h trend gate blocks it; "no_signal" when there is no breakout.
    Only "signal" carries a signal.

    Required data are explicit. Incomplete latest bars are ignored; malformed,
    misaligned, or gapped histories raise ValueError. Warmup shortages produce
    no signal. All supplied timestamps and evaluation time are UTC epoch-based.
    """
    if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
        raise ValueError("evaluated_at must include a timezone")
    if not isinstance(max_data_age_seconds, int) or max_data_age_seconds < 1:
        raise ValueError("max_data_age_seconds must be a positive integer")
    if symbol != "XRP-USD":
        raise ValueError("strategy only supports XRP-USD")

    bars5 = _closed_candles(candles_5m, seconds=300, evaluated_at=evaluated_at)
    bars1h = _closed_candles(candles_1h, seconds=3600, evaluated_at=evaluated_at)
    bars4h = _closed_candles(candles_4h, seconds=14400, evaluated_at=evaluated_at)
    _require_contiguous(bars5, seconds=300)
    _require_contiguous(bars1h, seconds=3600)
    _require_contiguous(bars4h, seconds=14400)
    if not bars5 or not bars1h or not bars4h:
        return None, "incomplete"
    if stale_timeframes(candles_5m=bars5, candles_1h=bars1h, candles_4h=bars4h, evaluated_at=evaluated_at,
                        max_data_age_seconds=max_data_age_seconds):
        return None, "stale"
    if len(bars5) < 61 or len(bars1h) < 25 or len(bars4h) < 61:
        return None, "incomplete"

    latest5 = bars5[-1]
    last_closed_at = latest5.time + 300
    bars1h = [candle for candle in bars1h if candle.time + 3600 <= last_closed_at]
    bars4h = [candle for candle in bars4h if candle.time + 14400 <= last_closed_at]
    if len(bars1h) < 25 or len(bars4h) < 61:
        return None, "incomplete"

    channel = bars5[-(DONCHIAN_BARS + 1):-1]
    channel_high = max(candle.high for candle in channel)
    if not (latest5.close > channel_high and bars5[-2].close <= channel_high):
        return None, "no_signal"

    atr_pct = _atr14_percent(bars5)
    if atr_pct is None or not (ATR_BAND_PCT[0] <= atr_pct < ATR_BAND_PCT[1]):
        return None, "no_setup"
    er = _hourly_er24(bars1h)
    if er is None or er < ER_MIN or not _strict_4h_up(bars4h):
        return None, "no_setup"

    signal_time = datetime.fromtimestamp(latest5.time + 300, tz=timezone.utc)
    return StrategySignal(
        strategy_id=STRATEGY_ID,
        symbol=symbol,
        side="BUY",
        timestamp=signal_time,
        timeframe="5m",
        entry_price=latest5.close,
        signal_id=signal_id(strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION, symbol=symbol,
                            timeframe="5m", origin_candle_time=latest5.time, side="BUY"),
    ), "signal"
