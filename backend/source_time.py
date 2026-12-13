"""Lossless provider evidence. Parse JSON fractional tokens with parse_float=str."""

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from backend.clocks import WallSample
from backend.time_us import Instant

_SECONDS = re.compile(r"(-?(?:0|[1-9][0-9]{0,12}))(?:\.([0-9]+))?")
_UTC = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?Z")


@dataclass(frozen=True, slots=True)
class SourceTime:
    raw: str
    encoding: str
    fraction_digits: int = field(init=False)
    _sample: WallSample | None = field(init=False, repr=False)

    @classmethod
    def seconds(cls, token: str) -> "SourceTime":
        return cls(token, "seconds")

    @classmethod
    def utc(cls, token: str) -> "SourceTime":
        return cls(token, "utc")

    def __post_init__(self) -> None:
        if not isinstance(self.raw, str) or len(self.raw) > 128:
            raise ValueError("bounded source timestamp text required")
        pattern = {"seconds": _SECONDS, "utc": _UTC}.get(self.encoding)
        match = pattern.fullmatch(self.raw) if pattern else None
        if not match:
            raise ValueError("invalid provider timestamp")
        whole, fraction = match.groups(default="")
        object.__setattr__(self, "fraction_digits", len(fraction))
        ns = int(fraction[:9].ljust(9, "0"))
        if self.encoding == "utc":
            dt = datetime.fromisoformat(whole).replace(tzinfo=timezone.utc)
            ns += Instant.from_datetime(dt).unix_us * 1000
        else:
            ns += abs(int(whole)) * 1_000_000_000
            if whole.startswith("-"):
                ns = -ns
        # Never present a rounded provider time as an exact instant.
        sample = None if fraction[9:].strip("0") else WallSample.from_epoch_ns(ns)
        object.__setattr__(self, "_sample", sample)

    def to_wire(self) -> dict[str, str]:
        return {"encoding": self.encoding, "raw": self.raw}

    @classmethod
    def from_wire(cls, value: dict) -> "SourceTime":
        if not isinstance(value, dict) or set(value) != {"encoding", "raw"}:
            raise ValueError("invalid source timestamp evidence")
        return cls(value["raw"], value["encoding"])

    @property
    def sample(self) -> WallSample | None:
        return self._sample

    def exact(self) -> WallSample:
        if self._sample is None:
            raise ValueError("source has sub-nanosecond precision")
        return self._sample
