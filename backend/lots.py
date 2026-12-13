"""Lot provenance for internal moves. Splitting a lot never realizes trading P&L."""

from dataclasses import dataclass, replace
from fractions import Fraction
import re

from backend.time_us import Instant


def _asset(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[A-Z0-9]+', value) is not None


@dataclass(frozen=True, slots=True)
class Lot:
    """Units keep their source posting key and acquisition time across internal moves.

    Basis is an exact rational amount of basis_asset; None means unknown, never zero.
    No cost method or lot selection policy is implied (PB-04, D2).
    """

    lot_id: tuple[str, int, int]
    asset: str
    decimal_places: int
    units: int
    acquired_us: Instant
    acquired_remainder_ns: int | None
    basis: Fraction | None = None
    basis_asset: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.lot_id, tuple) or len(self.lot_id) != 3:
            raise ValueError('invalid lot identity')
        stream, sequence, index = self.lot_id
        if (not isinstance(stream, str) or not re.fullmatch(r'\S+', stream) or type(sequence) is not int
                or not 1 <= sequence < 2**63 or type(index) is not int or index < 0):
            raise ValueError('invalid lot identity')
        if not _asset(self.asset) or type(self.decimal_places) is not int or self.decimal_places < 0:
            raise ValueError('invalid lot asset')
        if type(self.units) is not int or self.units <= 0:
            raise ValueError('invalid lot units')
        if not isinstance(self.acquired_us, Instant):
            raise ValueError('invalid acquisition instant')
        remainder = self.acquired_remainder_ns
        if remainder is not None and (type(remainder) is not int or not 0 <= remainder < 1000):
            raise ValueError('invalid acquisition remainder')
        if (self.basis is None) != (self.basis_asset is None):
            raise ValueError('basis requires its asset')
        if self.basis is not None and (type(self.basis) is not Fraction or self.basis < 0
                                       or not _asset(self.basis_asset)):
            raise ValueError('invalid lot basis')

    def split(self, units: int) -> tuple['Lot', 'Lot | None']:
        """Return the moved part and any remainder; basis divides exactly by units."""
        if type(units) is not int or not 0 < units <= self.units:
            raise ValueError('invalid lot split')
        if units == self.units:
            return self, None
        moved = None if self.basis is None else self.basis * units / self.units
        rest = None if self.basis is None else self.basis - moved
        return replace(self, units=units, basis=moved), replace(self, units=self.units - units, basis=rest)

    def merge(self, other: 'Lot') -> 'Lot':
        """Recombine parts of the same lot only; distinct lots stay distinct."""
        fields = ('lot_id', 'asset', 'decimal_places', 'acquired_us', 'acquired_remainder_ns', 'basis_asset')
        if not isinstance(other, Lot) or any(getattr(self, f) != getattr(other, f) for f in fields):
            raise ValueError('ambiguous lot merge')
        basis = None if self.basis is None else self.basis + other.basis
        return replace(self, units=self.units + other.units, basis=basis)
