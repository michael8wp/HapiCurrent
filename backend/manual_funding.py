"""Side-effect-free paper funding checks, not authentication or posting authority."""

from dataclasses import dataclass
from enum import Enum
import re

from backend.allocations import AssetAllocation
from backend.capabilities import PaperProfile, Scope, Status
from backend.paper_profiles import allocation_status
from backend.time_us import Instant


class Initiator(Enum):
    MANUAL_USER = 'manual_user'
    BOT = 'bot'
    SCHEDULER = 'scheduler'


@dataclass(frozen=True, slots=True)
class FundingRequest:
    account_id: str
    book_id: str
    bot_id: str
    asset: str
    decimal_places: int
    units: int


@dataclass(frozen=True, slots=True)
class ReturnRequest:
    """Manual return of a bot's free units to parent free; held units never move."""
    account_id: str
    book_id: str
    bot_id: str
    asset: str
    decimal_places: int
    units: int


@dataclass(frozen=True, slots=True)
class FundingState:
    """Core-selected book, bound bot scope and current holding, never request data."""
    account_id: str
    book_id: str
    scope: Scope
    holding: AssetAllocation


def check_funding(request: FundingRequest, state: FundingState, profile: PaperProfile,
                  now: Instant, *, initiator: Initiator) -> Status:
    """Core supplies the actor independently of the request; never cache this decision."""
    if initiator is not Initiator.MANUAL_USER:
        return Status('manual_user_required')
    requested = (request.account_id, request.book_id, request.bot_id, request.asset)
    selected = (state.account_id, state.book_id, state.scope.bot, state.holding.asset)
    if any(type(key) is not str or not re.fullmatch(r'\S+', key) for key in requested):
        return Status('scope_mismatch')
    if requested != selected:
        return Status('scope_mismatch')
    if type(request.decimal_places) is not int or request.decimal_places != state.holding.decimal_places:
        return Status('scale_mismatch')
    return allocation_status(profile, state.scope, now, parent_account=state.account_id,
                             holding=state.holding, units=request.units)


def check_return(request: ReturnRequest, state: FundingState, *, initiator: Initiator) -> str | None:
    """No grant is required: revocation must not trap a bot's free units. Returns a reason or None."""
    if initiator is not Initiator.MANUAL_USER:
        return 'manual_user_required'
    requested = (request.account_id, request.book_id, request.bot_id, request.asset)
    selected = (state.account_id, state.book_id, state.scope.bot, state.holding.asset)
    if any(type(key) is not str or not re.fullmatch(r'\S+', key) for key in requested):
        return 'scope_mismatch'
    if requested != selected or state.scope.account != state.account_id:
        return 'scope_mismatch'
    if type(request.decimal_places) is not int or request.decimal_places != state.holding.decimal_places:
        return 'scale_mismatch'
    if type(request.units) is not int or request.units <= 0:
        raise ValueError('expected positive integer units')
    free = next((bot.free_units for bot in state.holding.bots if bot.bot_id == request.bot_id), 0)
    return 'insufficient_free_units' if request.units > free else None
