"""Injected domain clocks. Monotonic readings belong to one clock lifetime."""

import time
from dataclasses import dataclass
from typing import Protocol

from backend.time_us import Instant


@dataclass(frozen=True, slots=True)
class WallSample:
    instant: Instant
    remainder_ns: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.instant, Instant):
            raise TypeError("expected Instant")
        if type(self.remainder_ns) is not int or not 0 <= self.remainder_ns < 1000:
            raise ValueError("invalid nanosecond remainder")


class Clock(Protocol):
    def wall(self) -> WallSample: ...
    def monotonic_ns(self) -> int: ...


class SystemClock:
    def wall(self) -> WallSample:
        unix_us, remainder_ns = divmod(time.time_ns(), 1000)
        return WallSample(Instant(unix_us), remainder_ns)

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


def _duration(ns: int) -> int:
    if type(ns) is not int or ns < 0:
        raise ValueError("expected nonnegative integer nanoseconds")
    return ns


class Deadline:
    def __init__(self, clock: Clock, timeout_ns: int):
        self._clock = clock
        self._due_ns = clock.monotonic_ns() + _duration(timeout_ns)

    def expired(self) -> bool:
        return self._clock.monotonic_ns() >= self._due_ns


class ManualClock:
    """Test clock: moving elapsed time never implicitly changes UTC."""

    def __init__(self, wall: WallSample):
        self.set_wall(wall)
        self._elapsed_ns = 0

    def wall(self) -> WallSample:
        return self._wall

    def monotonic_ns(self) -> int:
        return self._elapsed_ns

    def set_wall(self, wall: WallSample) -> None:
        if not isinstance(wall, WallSample):
            raise TypeError("expected WallSample")
        self._wall = wall

    def advance_ns(self, delta_ns: int) -> None:
        self._elapsed_ns += _duration(delta_ns)


class ReplayClock:
    """Apply recorded samples in caller order, using run-relative elapsed offsets."""

    def __init__(self, initial: WallSample):
        self._clock = ManualClock(initial)

    def wall(self) -> WallSample:
        return self._clock.wall()

    def monotonic_ns(self) -> int:
        return self._clock.monotonic_ns()

    def apply(self, wall: WallSample, *, elapsed_ns: int) -> None:
        delta_ns = _duration(elapsed_ns) - self.monotonic_ns()
        if delta_ns < 0:
            raise ValueError("replay elapsed time cannot go backwards")
        self._clock.set_wall(wall)
        self._clock.advance_ns(delta_ns)
