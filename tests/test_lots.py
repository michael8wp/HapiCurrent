import unittest
from fractions import Fraction

from backend.lots import Lot
from backend.time_us import Instant


class LotTests(unittest.TestCase):
    def lot(self, **changes):
        values = dict(lot_id=('stream', 1, 0), asset='XRP', decimal_places=6, units=3,
                      acquired_us=Instant(-1), acquired_remainder_ns=None,
                      basis=Fraction(10), basis_asset='USD')
        values.update(changes)
        return Lot(**values)

    def test_split_keeps_identity_time_and_exact_proportional_basis(self):
        lot = self.lot()
        moved, rest = lot.split(1)
        for part in (moved, rest):
            self.assertEqual((part.lot_id, part.acquired_us, part.acquired_remainder_ns),
                             (lot.lot_id, lot.acquired_us, None))
        self.assertEqual((moved.units, rest.units), (1, 2))
        self.assertEqual((moved.basis, rest.basis), (Fraction(10, 3), Fraction(20, 3)))
        self.assertEqual(moved.merge(rest), lot)
        self.assertEqual(lot.split(3), (lot, None))

    def test_unknown_basis_stays_unknown_not_zero(self):
        lot = self.lot(basis=None, basis_asset=None)
        moved, rest = lot.split(2)
        self.assertEqual((moved.basis, rest.basis), (None, None))
        self.assertEqual(rest.merge(moved), lot)

    def test_rejects_invalid_splits_lots_and_ambiguous_merges(self):
        lot = self.lot()
        for units in (0, 4, -1, True, 1.0):
            with self.subTest(units=units), self.assertRaises(ValueError):
                lot.split(units)
        for other in (self.lot(lot_id=('stream', 1, 2)), self.lot(acquired_us=Instant(0)),
                      self.lot(basis=None, basis_asset=None), self.lot(decimal_places=8)):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, 'ambiguous'):
                lot.merge(other)
        for bad in (dict(units=0), dict(basis=Fraction(-1)), dict(basis=1.5), dict(basis=None),
                    dict(basis_asset=None), dict(acquired_remainder_ns=1000), dict(lot_id=('stream', 0, 0)),
                    dict(lot_id=('stream', 1, -1)), dict(acquired_us=-1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.lot(**bad)
