"""Simulated capability status, never live authorization or execution intent."""

from dataclasses import dataclass, field, replace
from typing import Literal
from threading import RLock
from collections.abc import Mapping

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
class Unresolved:
    """Time-bounded explanation, never a positive or negative grant."""
    reason: Literal["unknown", "not_applicable", "not_exposed"]
    observed: Instant
    expires: Instant

    def __post_init__(self):
        if self.reason not in ("unknown", "not_applicable", "not_exposed"):
            raise ValueError("invalid unresolved evidence")
        if not isinstance(self.observed, Instant) or not isinstance(self.expires, Instant):
            raise ValueError("invalid evidence timestamps")
        if self.expires <= self.observed:
            raise ValueError("invalid evidence window")


@dataclass(frozen=True, slots=True)
class Status:
    reason: str
    max_units: int | None = None
    evidence_state: Literal["unknown", "stale", "denied", "granted", "unsupported",
                            "not_applicable", "not_exposed"] = "unknown"
    observed: Instant | None = None
    expires: Instant | None = None
    revision: int | None = None
    source: Literal["simulated"] = field(default="simulated", init=False)

    @property
    def available(self) -> bool:
        return self.reason == "permitted" and self.evidence_state == "granted"


class PaperProfile:
    def __init__(self, scope, catalog, supported, grants):
        if not isinstance(scope, Scope):
            raise ValueError("invalid scope")
        self._policy_lock = RLock()
        self._scope = scope
        self.catalog = frozenset(catalog)
        self.supported = frozenset(supported)
        self._grants = self._validated(grants)
        self._disabled: set[Action] = set()
        self._limits: dict[Action, int] = {}
        self._revision = 0

    def stable_policy(self):
        """Serialize a local write with policy changes until commit or rollback."""
        return self._policy_lock

    def check(self, scope: Scope, action: Action, now: Instant) -> Status:
        with self._policy_lock:
            if scope != self._scope:
                return Status("scope_mismatch")
            if action not in self.catalog:
                return Status("venue_unsupported", evidence_state="unsupported", revision=self._revision)
            if action not in self.supported:
                return Status("adapter_unsupported", evidence_state="unsupported", revision=self._revision)
            grant = self._grants.get(action)
            if grant is None:
                return Status("unknown", revision=self._revision)
            status = Status("unknown", observed=grant.observed, expires=grant.expires, revision=self._revision)
            if now < grant.observed:
                return status
            if now >= grant.expires:
                return replace(status, reason="stale", evidence_state="stale")
            if isinstance(grant, Unresolved):
                return replace(status, reason=grant.reason, evidence_state=grant.reason)
            if not grant.allowed:
                return replace(status, reason="exchange_restricted", evidence_state="denied")
            if action in self._disabled:
                return replace(status, reason="locally_disabled", evidence_state="granted")
            caps = (grant.max_units, self._limits.get(action))
            return replace(status, reason="permitted", evidence_state="granted",
                           max_units=min((v for v in caps if v is not None), default=None))

    def set_limit(self, action: Action, units: int | None) -> None:
        with self._policy_lock:
            if action not in self.catalog:
                raise ValueError("unknown action")
            _limit(units)
            if units is None:
                self._limits.pop(action, None)
            else:
                self._limits[action] = units

    def set_disabled(self, action: Action, disabled: bool) -> None:
        with self._policy_lock:
            if type(disabled) is not bool or action not in self.catalog:
                raise ValueError("invalid local restriction")
            if disabled:
                self._disabled.add(action)
            else:
                self._disabled.discard(action)

    def refresh(self, scope: Scope, revision: int, grants: Mapping[Action, Grant | Unresolved]) -> None:
        with self._policy_lock:
            """Replace the complete evidence snapshot; missing grants become unknown."""
            if scope != self._scope or type(revision) is not int or revision <= self._revision:
                raise ValueError("wrong scope or obsolete snapshot")
            self._grants = self._validated(grants)
            self._revision = revision

    def _validated(self, grants):
        snapshot = dict(grants)
        if any(not isinstance(k, Action) or k not in self.catalog or not isinstance(v, (Grant, Unresolved))
               for k, v in snapshot.items()):
            raise ValueError("invalid grant snapshot")
        return snapshot


def _limit(units: int | None) -> None:
    if units is not None and (type(units) is not int or units <= 0):
        raise ValueError("expected positive integer units")
