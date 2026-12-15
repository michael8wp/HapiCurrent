"""Side-effect-free hold checks; only the SQLite writer posts holds or releases."""

from collections.abc import Callable
from dataclasses import dataclass, replace
import re

from backend.allocations import AssetAllocation
from backend.capabilities import Action, PaperProfile, Status
from backend.manual_funding import FundingState
from backend.time_us import Instant


@dataclass(frozen=True, slots=True)
class HoldRequest:
    """Reserve a bot's own free units for a later order. Never moves funds between owners."""
    account_id: str
    book_id: str
    bot_id: str
    asset: str
    decimal_places: int
    units: int


@dataclass(frozen=True, slots=True)
class ReleaseRequest:
    """Return one whole, still-open hold to the same bot's free units."""
    account_id: str
    book_id: str
    bot_id: str
    hold_id: str


@dataclass(frozen=True, slots=True)
class ParentHoldRequest:
    """Reserve parent free units for manual trading. Never touches bot free or held units."""
    account_id: str
    book_id: str
    asset: str
    decimal_places: int
    units: int


@dataclass(frozen=True, slots=True)
class ParentReleaseRequest:
    """Return one whole, still-open parent hold to parent free units."""
    account_id: str
    book_id: str
    hold_id: str


RiskCheck = Callable[[HoldRequest | ParentHoldRequest, AssetAllocation, Instant], str | None]
"""Placeholder hook run inside the writer transaction with the re-read holding.

Must be pure: no network or file I/O and no database access. Return None to allow or a
reason to reject; the transaction then rolls back. EX-01 may replace it with order-intent risk.
"""


def check_parent_hold(request: ParentHoldRequest, holding: AssetAllocation) -> str | None:
    if type(request.asset) is not str or request.asset != holding.asset:
        return 'scope_mismatch'
    if type(request.decimal_places) is not int or request.decimal_places != holding.decimal_places:
        return 'scale_mismatch'
    if type(request.units) is not int or request.units <= 0:
        raise ValueError('expected positive integer units')
    if request.units > holding.parent_free_units:
        return 'insufficient_free_units'
    return None


def check_risk(risk: RiskCheck | None, request, holding: AssetAllocation, now: Instant) -> None:
    if risk is None:
        return
    reason = risk(request, holding, now)
    if reason is not None:
        raise ValueError(reason if isinstance(reason, str) and reason else 'risk_denied')


def check_hold(request: HoldRequest, state: FundingState, profile: PaperProfile,
               action: Action, now: Instant) -> Status:
    """Core supplies the bound scope, current holding and the order's action; never cache this."""
    requested = (request.account_id, request.book_id, request.bot_id, request.asset)
    selected = (state.account_id, state.book_id, state.scope.bot, state.holding.asset)
    if any(type(key) is not str or not re.fullmatch(r'\S+', key) for key in requested):
        return Status('scope_mismatch')
    if requested != selected or state.scope.account != state.account_id:
        return Status('scope_mismatch')
    if type(request.decimal_places) is not int or request.decimal_places != state.holding.decimal_places:
        return Status('scale_mismatch')
    if type(request.units) is not int or request.units <= 0:
        raise ValueError('expected positive integer units')
    status = profile.check(state.scope, action, now)
    if not status.available:
        return status
    free = next((bot.free_units for bot in state.holding.bots if bot.bot_id == request.bot_id), 0)
    if request.units > free:
        return replace(status, reason='insufficient_free_units', max_units=None)
    return status
