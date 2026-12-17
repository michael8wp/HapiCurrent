"""Read-only position view; not a lot basis, balance or authorization to add."""
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction

from backend.performance import TradeFill


@dataclass(frozen=True, slots=True)
class PositionProjection:
    position_id: str
    base_units: int
    average_entry: Fraction | None  # quote per whole base, excluding fees
    fills: tuple[TradeFill, ...]


@dataclass(frozen=True, slots=True)
class PositionStep:
    fill: TradeFill
    base_units: int
    average_entry: Fraction | None


def position_steps(fills: Iterable[TradeFill]) -> Iterator[PositionStep]:
    """One exact checkpoint per distinct execution in caller-supplied journal order."""
    unique: dict[str, TradeFill] = {}
    scope = None
    units = 0
    weight = spent = Fraction(0)
    for fill in fills:
        if fill.execution_id in unique:
            if unique[fill.execution_id] != fill:
                raise ValueError('conflicting execution ID')
            continue
        if unique and units == 0:
            raise ValueError('a closed position cannot be reused')
        unique[fill.execution_id] = fill
        key = (fill.account_id, fill.book_id, fill.bot_id, fill.base, fill.quote,
               fill.base_places, fill.quote_places)
        if scope is not None and key != scope:
            raise ValueError('position owner, pair or precision changed')
        scope = key
        # Gross prices exclude fees. A reduction removes equal proportions
        # of weight and spend, leaving the entry price unchanged.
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

        scale = Fraction(10**fill.base_places, 10**fill.quote_places)
        yield PositionStep(fill, units, spent / weight * scale if units else None)


def project_position(position_id: str, fills: Iterable[TradeFill]) -> PositionProjection:
    """Caller supplies one position's fills in journal order, not timestamp order."""
    if not isinstance(position_id, str) or not position_id.strip():
        raise ValueError('position ID required')
    rows = []
    last = None
    for step in position_steps(fills):
        rows.append(step.fill)
        last = step
    if last is None:
        raise ValueError('at least one fill required')
    return PositionProjection(position_id, last.base_units, last.average_entry, tuple(rows))
