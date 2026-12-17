"""Read-only position view; not a lot basis, balance or authorization to add."""
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

from backend.performance import TradeFill


@dataclass(frozen=True, slots=True)
class PositionProjection:
    position_id: str
    base_units: int
    average_entry: Fraction | None  # quote per whole base, excluding fees
    fills: tuple[TradeFill, ...]


def project_position(position_id: str, fills: Iterable[TradeFill]) -> PositionProjection:
    """Caller supplies one position's fills in journal order, not timestamp order."""
    if not isinstance(position_id, str) or not position_id.strip():
        raise ValueError('position ID required')
    unique: dict[str, TradeFill] = {}
    scope = None
    for fill in fills:
        key = (fill.account_id, fill.book_id, fill.bot_id, fill.base, fill.quote,
               fill.base_places, fill.quote_places)
        if scope is not None and key != scope:
            raise ValueError('position owner, pair or precision changed')
        scope = key
        if unique.setdefault(fill.execution_id, fill) != fill:
            raise ValueError('conflicting execution ID')
    if not unique:
        raise ValueError('at least one fill required')
    rows = tuple(unique.values())
    # Gross execution weights keep fees out of the price. Only posted base fees
    # change held units. A reduction removes the same proportion of both weights.
    units = 0
    weight = spent = Fraction(0)
    for index, fill in enumerate(rows):
        if index and units == 0:
            raise ValueError('a closed position cannot be reused')
        fee = fill.fee_in(fill.base)
        if fill.side == 'buy':
            if fee >= fill.base_units:
                raise ValueError('buy must deliver positive base units')
            units += fill.base_units - fee
            weight += fill.base_units
            spent += fill.quote_units
        else:
            remaining = units - fill.base_units - fee
            if remaining < 0:
                raise ValueError('sell exceeds position')
            retained = Fraction(remaining, units)
            weight *= retained
            spent *= retained
            units = remaining

    first = rows[0]
    price = spent / weight * Fraction(10**first.base_places, 10**first.quote_places) if units else None
    return PositionProjection(position_id, units, price, rows)
