"""Deterministic, signal-only XRP breakout candidate adapted from Imhotep research.

This is an unvalidated paper-preview strategy. It does not place orders, manage a
portfolio, or apply risk policy. The caller must supply closed public candles.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence

from contracts import MarketCandle, StrategySignal

STRATEGY_ID = "xrp-donchian48-er24-long-v1"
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


def evaluate_xrp_long_breakout(
    *,
    symbol: str,
    candles_5m: Sequence[MarketCandle],
    candles_1h: Sequence[MarketCandle],
    candles_4h: Sequence[MarketCandle],
    evaluated_at: datetime,
    max_data_age_seconds: int,
) -> StrategySignal | None:
    """Return BUY on the latest closed 5m N48 Donchian breakout, else None.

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
    if len(bars5) < 61 or len(bars1h) < 25 or len(bars4h) < 61:
        return None

    latest5 = bars5[-1]
    last_closed_at = latest5.time + 300
    if evaluated_at.timestamp() - last_closed_at > max_data_age_seconds:
        return None
    bars1h = [candle for candle in bars1h if candle.time + 3600 <= last_closed_at]
    bars4h = [candle for candle in bars4h if candle.time + 14400 <= last_closed_at]
    if len(bars1h) < 25 or len(bars4h) < 61:
        return None

    channel = bars5[-(DONCHIAN_BARS + 1):-1]
    channel_high = max(candle.high for candle in channel)
    if not (latest5.close > channel_high and bars5[-2].close <= channel_high):
        return None

    atr_pct = _atr14_percent(bars5)
    if atr_pct is None or not (ATR_BAND_PCT[0] <= atr_pct < ATR_BAND_PCT[1]):
        return None
    er = _hourly_er24(bars1h)
    if er is None or er < ER_MIN or not _strict_4h_up(bars4h):
        return None

    signal_time = datetime.fromtimestamp(latest5.time + 300, tz=timezone.utc)
    return StrategySignal(
        strategy_id=STRATEGY_ID,
        symbol=symbol,
        side="BUY",
        timestamp=signal_time,
        timeframe="5m",
        entry_price=latest5.close,
    )
