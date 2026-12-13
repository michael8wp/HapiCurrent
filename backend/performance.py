"""Paper trade fills, cost policy and P&L reporting. Simulation reporting, not tax guidance.

Amounts are exact: integer atomic units and Fraction basis/P&L in quote atomic units.
Unknown fees, basis, currencies or marks yield None, never zero.
"""

from dataclasses import dataclass
from fractions import Fraction
import re

from backend.lots import CostMethod, Lot, pooled_basis
from backend.time_us import Instant

__all__ = ['CostMethod', 'CostPolicy', 'Mark', 'Position', 'TradeFill', 'report']


def _id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r'\S+', value) is not None


def _asset(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[A-Z0-9]+', value) is not None


def _units(value, *, zero=False) -> bool:
    return type(value) is int and (0 if zero else 1) <= value < 10**128


@dataclass(frozen=True, slots=True)
class CostPolicy:
    """The one workspace-wide method for every book and bot; locked by the first trade in any book."""
    method: CostMethod
    revision: int
    locked: bool


@dataclass(frozen=True, slots=True)
class TradeFill:
    """One paper execution for an owner's free units. EX-04 is the intended producer.

    bot_id None means the parent book. fee_units None is a missing fee; fee_asset None with a
    nonzero fee is an unknown currency. Zero is a known fee in any currency.
    """
    account_id: str
    book_id: str
    bot_id: str | None
    execution_id: str
    side: str
    base: str
    base_places: int
    base_units: int
    quote: str
    quote_places: int
    quote_units: int
    fee_units: int | None
    fee_asset: str | None
    executed_us: Instant
    executed_remainder_ns: int | None = None

    def __post_init__(self) -> None:
        if not all(_id(v) for v in (self.account_id, self.book_id, self.execution_id)):
            raise ValueError('invalid trade identifier')
        if self.bot_id is not None and not _id(self.bot_id):
            raise ValueError('invalid trade identifier')
        if self.side not in ('buy', 'sell'):
            raise ValueError('invalid trade side')
        if not _asset(self.base) or not _asset(self.quote) or self.base == self.quote:
            raise ValueError('invalid trade pair')
        for places in (self.base_places, self.quote_places):
            if type(places) is not int or places < 0:
                raise ValueError('invalid trade precision')
        if not _units(self.base_units) or not _units(self.quote_units):
            raise ValueError('invalid trade units')
        if self.fee_units is not None and not _units(self.fee_units, zero=True):
            raise ValueError('invalid fee units')
        if self.fee_asset is not None and not _asset(self.fee_asset):
            raise ValueError('invalid fee asset')
        if not isinstance(self.executed_us, Instant):
            raise ValueError('invalid execution instant')
        remainder = self.executed_remainder_ns
        if remainder is not None and (type(remainder) is not int or not 0 <= remainder < 1000):
            raise ValueError('invalid execution remainder')

    @property
    def fee_known(self) -> bool:
        return self.fee_units == 0 or (self.fee_units is not None and self.fee_asset in (self.base, self.quote))

    def fee_in(self, asset: str) -> int:
        """Posted fee in one leg's asset; unknown-currency and missing fees post nothing."""
        return self.fee_units if self.fee_known and self.fee_units and self.fee_asset == asset else 0


@dataclass(frozen=True, slots=True)
class Mark:
    """Explicit dated price: whole quote units per whole base unit."""
    base: str
    quote: str
    price: Fraction
    observed: Instant

    @classmethod
    def parse(cls, base: str, quote: str, price: str, observed: Instant) -> 'Mark':
        if type(price) is not str or not re.fullmatch(r'[0-9]{1,64}(?:\.[0-9]{1,64})?', price):
            raise ValueError('expected plain decimal text')
        return cls(base, quote, Fraction(price), observed)

    def __post_init__(self) -> None:
        if not _asset(self.base) or not _asset(self.quote) or self.base == self.quote:
            raise ValueError('invalid mark pair')
        if type(self.price) is not Fraction or self.price <= 0:
            raise ValueError('invalid mark price')
        if not isinstance(self.observed, Instant):
            raise ValueError('invalid mark instant')


@dataclass(frozen=True, slots=True)
class Position:
    """owner None is the parent. Basis and P&L are Fractions of quote atomic units or None."""
    owner: str | None
    asset: str
    quote: str
    units: int
    basis: Fraction | None
    realized: Fraction | None
    unrealized: Fraction | None
    reason: str | None


def _owner(ledger: str) -> tuple[bool, str | None]:
    if ledger in ('available', 'reserved'):
        return True, None
    kind, _, bot = ledger.partition(':')
    return kind in ('bot', 'held'), bot or None


def report(lots: dict, realized: list, scales: dict, *, quote: str, marks, as_of: Instant,
           max_age_us: int) -> tuple[Position, ...]:
    """Realized from recorded disposals; unrealized only from a fresh explicit mark."""
    if not _asset(quote):
        raise ValueError('invalid valuation asset')
    if not isinstance(as_of, Instant):
        raise ValueError('expected an explicit as-of instant')
    if type(max_age_us) is not int or max_age_us < 0:
        raise ValueError('invalid mark age')
    prices = {}
    for mark in marks:
        if not isinstance(mark, Mark) or (mark.base, mark.quote) in prices:
            raise ValueError('expected one mark per pair')
        prices[(mark.base, mark.quote)] = mark
    held: dict[tuple, list[Lot]] = {}
    for (ledger, asset), rows in lots.items():
        owned, owner = _owner(ledger)
        if owned and asset != quote:
            held.setdefault((owner, asset), []).extend(rows)
    gains: dict[tuple, Fraction | None] = {}
    for owner, asset, pair_quote, value in realized:
        if pair_quote == quote:
            key = (owner, asset)
            previous = gains.get(key, Fraction(0))
            gains[key] = None if previous is None or value is None else previous + value
            held.setdefault(key, [])
    result = []
    for (owner, asset), rows in sorted(held.items(), key=lambda item: (item[0][0] or '', item[0][1])):
        units = sum(lot.units for lot in rows)
        basis, basis_asset = pooled_basis(rows) if rows else (Fraction(0), quote)
        unrealized, reason = None, None
        mark = prices.get((asset, quote))
        if basis is None:
            reason = 'unknown_basis'
        elif basis_asset != quote:
            basis, reason = None, 'basis_currency_mismatch'
        elif not rows:
            unrealized = Fraction(0)
        elif mark is None or quote not in scales:
            reason = 'mark_missing'
        elif mark.observed > as_of:
            reason = 'mark_future'
        elif as_of.unix_us - mark.observed.unix_us > max_age_us:
            reason = 'mark_stale'
        else:
            value = Fraction(units) * mark.price * 10**scales[quote] / 10**rows[0].decimal_places
            unrealized = value - basis
        result.append(Position(owner, asset, quote, units, basis, gains.get((owner, asset), Fraction(0)),
                               unrealized, reason))
    return tuple(result)
