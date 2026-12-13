"""Exact domain instants, independent of host time_t and calendar limits."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _integer(value: int) -> int:
    if type(value) is not int:
        raise TypeError("expected a plain integer timestamp")
    return value


@dataclass(frozen=True, slots=True, order=True)
class Instant:
    """A UTC instant in signed 64-bit Unix microseconds, not a duration."""

    unix_us: int

    def __post_init__(self) -> None:
        if not -(1 << 63) <= _integer(self.unix_us) < (1 << 63):
            raise OverflowError("Unix microseconds outside signed i64 range")

    @classmethod
    def from_seconds(cls, seconds: int) -> "Instant":
        return cls(_integer(seconds) * 1_000_000)

    @classmethod
    def from_milliseconds(cls, milliseconds: int) -> "Instant":
        return cls(_integer(milliseconds) * 1_000)

    @classmethod
    def from_nanoseconds(cls, nanoseconds: int) -> "Instant":
        unix_us, remainder = divmod(_integer(nanoseconds), 1_000)
        if remainder:
            raise ValueError("sub-microsecond precision would be lost")
        return cls(unix_us)

    @classmethod
    def from_datetime(cls, value: datetime) -> "Instant":
        if value.utcoffset() is None:
            raise ValueError("a timezone-aware datetime is required")
        delta = value - _EPOCH
        return cls((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds)

    def to_wire(self) -> str:
        return str(self.unix_us)

    @classmethod
    def from_wire(cls, value: str) -> "Instant":
        if not isinstance(value, str):
            raise TypeError("wire timestamp must be a string")
        if len(value) > 20 or not value.isascii():
            raise ValueError("invalid Unix microseconds")
        instant = cls(int(value))
        if instant.to_wire() != value:
            raise ValueError("noncanonical Unix microseconds")
        return instant

    def to_datetime(self) -> datetime:
        """Return UTC or raise OverflowError outside Python's calendar range."""
        return _EPOCH + timedelta(microseconds=self.unix_us)
