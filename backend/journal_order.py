"""Journal ordering metadata; no allocation, persistence or financial effects."""

from collections.abc import Iterable
from dataclasses import dataclass

from backend.clocks import WallSample
from backend.source_time import SourceTime
from backend.time_us import Instant


@dataclass(frozen=True, slots=True)
class JournalEvent:
    stream_id: str
    sequence: int
    command_id: str
    received_time_us: Instant
    processed_time_us: Instant
    exchange_time_us: Instant | None = None
    provider_cursor: str | None = None
    received_remainder_ns: int | None = None
    processed_remainder_ns: int | None = None
    exchange_remainder_ns: int | None = None
    exchange_source: SourceTime | None = None

    def __post_init__(self) -> None:
        if type(self.sequence) is not int or not 1 <= self.sequence < 2**63:
            raise ValueError("sequence must be a positive signed i64")
        for name in (self.stream_id, self.command_id):
            if not isinstance(name, str) or not name or any(c.isspace() for c in name):
                raise ValueError("invalid journal identifier")
        if self.provider_cursor is not None and not isinstance(self.provider_cursor, str):
            raise ValueError("provider cursor must be opaque text")
        for value in (self.received_time_us, self.processed_time_us):
            if not isinstance(value, Instant):
                raise ValueError("receipt and processing require instants")
        if self.exchange_time_us is not None and not isinstance(self.exchange_time_us, Instant):
            raise ValueError("invalid exchange instant")

        if self.exchange_source is not None:
            if not isinstance(self.exchange_source, SourceTime):
                raise ValueError("invalid exchange evidence")
            sample = self.exchange_source.sample
            expected = (sample.instant, sample.remainder_ns) if sample else (None, None)
            supplied = (self.exchange_time_us, self.exchange_remainder_ns)
            if supplied != (None, None) and supplied != expected:
                raise ValueError("exchange time conflicts with source evidence")
            if supplied == (None, None):
                object.__setattr__(self, "exchange_time_us", expected[0])
                object.__setattr__(self, "exchange_remainder_ns", expected[1])
        for instant, remainder in ((self.received_time_us, self.received_remainder_ns),
                                   (self.processed_time_us, self.processed_remainder_ns),
                                   (self.exchange_time_us, self.exchange_remainder_ns)):
            if remainder is not None:
                if instant is None:
                    raise ValueError("remainder without instant")
                WallSample(instant, remainder)

    def received_sample(self) -> WallSample:
        if self.received_remainder_ns is None:
            raise ValueError("unknown receipt precision")
        return WallSample(self.received_time_us, self.received_remainder_ns)

    def processed_sample(self) -> WallSample:
        if self.processed_remainder_ns is None:
            raise ValueError("unknown processing precision")
        return WallSample(self.processed_time_us, self.processed_remainder_ns)

    def posting_keys(self, count: int) -> tuple[tuple[str, int, int], ...]:
        """Assign positions in original posting order, never by asset or timestamp."""
        if type(count) is not int or count < 0:
            raise ValueError("invalid posting count")
        return tuple((self.stream_id, self.sequence, index) for index in range(count))


def replay_order(events: Iterable[JournalEvent]) -> tuple[JournalEvent, ...]:
    """Validate a contiguous slice, which can start after a checkpoint."""
    ordered = tuple(sorted(events, key=lambda event: event.sequence))
    for previous, current in zip(ordered, ordered[1:]):
        if previous.stream_id != current.stream_id:
            raise ValueError("cannot order different journal streams")
        if current.sequence != previous.sequence + 1:
            raise ValueError("duplicate or missing journal sequence")
    return ordered
