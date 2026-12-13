"""Simulated capability status, never live authorization or execution intent."""

from dataclasses import dataclass, field
from typing import Literal

from backend.time_us import Instant


@dataclass(frozen=True, slots=True)
class Scope:
    exchange: str
    account: str
    portfolio: str
    bot: str
    credential_id: str  # opaque identifier only, never a key

    def __post_init__(self):
        _identifiers(self.exchange, self.account, self.portfolio, self.bot, self.credential_id)


def _identifiers(*values: str) -> None:
    if any(not isinstance(v, str) or not v or v.strip() != v for v in values):
        raise ValueError("invalid capability identifier")


@dataclass(frozen=True, slots=True)
class Action:
    kind: Literal["asset", "product"]
    target: str
    operation: str

    def __post_init__(self):
        if self.kind not in ("asset", "product"):
            raise ValueError("invalid action kind")
        _identifiers(self.target, self.operation)


@dataclass(frozen=True, slots=True)
class Grant:
    allowed: bool
    observed: Instant
    expires: Instant
    max_units: int | None = None


    def __post_init__(self):
        if type(self.allowed) is not bool or not isinstance(self.observed, Instant) or not isinstance(self.expires, Instant):
            raise ValueError("invalid evidence")
        _limit(self.max_units)
        if self.expires <= self.observed:
            raise ValueError("invalid evidence window")


@dataclass(frozen=True, slots=True)
class Status:
    reason: str
    max_units: int | None = None
    source: Literal["simulated"] = field(default="simulated", init=False)

    @property
    def available(self) -> bool:
        return self.reason == "permitted"


class PaperProfile:
    def __init__(self, scope, catalog, supported, grants):
        if not isinstance(scope, Scope):
            raise ValueError("invalid scope")
        self._scope = scope
        self.catalog = frozenset(catalog)
        self.supported = frozenset(supported)
        self._grants = self._validated(grants)
        self._disabled: set[Action] = set()
        self._limits: dict[Action, int] = {}
        self._revision = 0

    def check(self, scope: Scope, action: Action, now: Instant) -> Status:
        if scope != self._scope:
            return Status("scope_mismatch")
        if action not in self.catalog:
            return Status("venue_unsupported")
        if action not in self.supported:
            return Status("adapter_unsupported")
        grant = self._grants.get(action)
        if grant is None or now < grant.observed:
            return Status("unknown")
        if now >= grant.expires:
            return Status("stale")
        if not grant.allowed:
            return Status("exchange_restricted")
        if action in self._disabled:
            return Status("locally_disabled")
        caps = (grant.max_units, self._limits.get(action))
        return Status("permitted", min((v for v in caps if v is not None), default=None))

    def set_limit(self, action: Action, units: int | None) -> None:
        if action not in self.catalog:
            raise ValueError("unknown action")
        _limit(units)
        if units is None:
            self._limits.pop(action, None)
        else:
            self._limits[action] = units

    def set_disabled(self, action: Action, disabled: bool) -> None:
        if type(disabled) is not bool or action not in self.catalog:
            raise ValueError("invalid local restriction")
        if disabled:
            self._disabled.add(action)
        else:
            self._disabled.discard(action)

    def refresh(self, scope: Scope, revision: int, grants: dict[Action, Grant]) -> None:
        """Replace the complete evidence snapshot; missing grants become unknown."""
        if scope != self._scope or type(revision) is not int or revision <= self._revision:
            raise ValueError("wrong scope or obsolete snapshot")
        self._grants = self._validated(grants)
        self._revision = revision

    def _validated(self, grants):
        snapshot = dict(grants)
        if any(not isinstance(k, Action) or k not in self.catalog or not isinstance(v, Grant)
               for k, v in snapshot.items()):
            raise ValueError("invalid grant snapshot")
        return snapshot


def _limit(units: int | None) -> None:
    if units is not None and (type(units) is not int or units <= 0):
        raise ValueError("expected positive integer units")
