"""Pure paper base-fee projection. Does not place holds or authorize orders."""
from collections.abc import Iterable
from dataclasses import dataclass
from math import ceil

from backend.market_evidence import VenueProfile, base_sell_fee_bound, fee_estimate


@dataclass(frozen=True, slots=True, kw_only=True)
class BaseSellBudget:
    profile: VenueProfile
    principal: int
    fees: int
    fills_left: int

    @property
    def total(self) -> int:
        return self.principal + self.fees


def plan_base_sell(*, profile: VenueProfile, principal: int, max_fills: int,
                   position_units: int, other_principal: int, other_fees: int,
                   free_units: int) -> BaseSellBudget:
    """Position is gross of pending exits. Owner free is already net of all existing holds.

    Assumes one percentage charge per positive fill, no minimum or alternate asset.
    A caller must be able to enforce max_fills, not estimate it from order size.
    """
    if any(type(n) is not int or n < 0 for n in (position_units, other_principal, other_fees, free_units)):
        raise ValueError('nonnegative integer inventory required')
    fees = base_sell_fee_bound(profile, principal, max_charges=max_fills)
    if other_principal + other_fees + principal + fees > position_units:
        raise ValueError('insufficient position headroom')
    if principal + fees > free_units:
        raise ValueError('insufficient free inventory')
    return BaseSellBudget(profile=profile, principal=principal, fees=fees, fills_left=min(max_fills, principal))

@dataclass(frozen=True, slots=True, kw_only=True)
class SellCharge:
    execution: str
    profile: VenueProfile
    role: str
    units: int
    asset: str
    fee: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SellProjection:
    remaining: BaseSellBudget
    paid: int
    released: int


def replay_sell(initial: BaseSellBudget, fills: Iterable[SellCharge], *, cancel: bool = False) -> SellProjection:
    """Replay one order's complete fill history. Release is cumulative, never a posting delta.

    Reject any partial that would leave an open residual without a fill slot.
    Never assume that cancellation, another charge or a new fee profile is authorized.
    """
    profile = initial.profile
    units, slots = initial.principal, initial.fills_left
    if (type(cancel) is not bool or type(initial.fees) is not int or
            initial.fees != base_sell_fee_bound(profile, units, max_charges=slots) or slots > units):
        raise ValueError('invalid initial reserve')
    seen = set()
    paid = 0
    fees = initial.fees
    for fill in fills:
        if not units:
            raise ValueError('terminal order')
        if type(fill.execution) is not str or not fill.execution.strip() or fill.execution in seen:
            raise ValueError('missing or duplicate execution')
        seen.add(fill.execution)
        if fill.profile != profile:
            raise ValueError('fee profile changed')
        if fill.asset != profile.base:
            raise ValueError('fee asset changed')
        if type(fill.units) is not int or not 0 < fill.units <= units:
            raise ValueError('invalid fill quantity')
        # Percentage on base: apply the rate directly to integer atoms, then round once.
        estimate = fee_estimate(profile, 0, fill.role, base_quantity=fill.units)
        if estimate.amount is None or type(fill.fee) is not int or fill.fee != ceil(estimate.amount):
            raise ValueError('fee does not match profile')
        units -= fill.units
        slots = min(slots - 1, units)
        if units and not slots:
            raise ValueError('fill limit leaves an uncovered remainder')
        next_fees = base_sell_fee_bound(profile, units, max_charges=slots) if units else 0
        if fill.fee + next_fees > fees:
            raise ValueError('fee reserve exhausted')
        fees = next_fees
        paid += fill.fee
    released = initial.fees - paid - fees
    if cancel:
        if not units:
            raise ValueError('terminal order')
        released += units + fees
        units = fees = slots = 0
    return SellProjection(
        remaining=BaseSellBudget(profile=profile, principal=units, fees=fees, fills_left=slots),
        paid=paid, released=released)
