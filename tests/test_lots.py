import unittest
from fractions import Fraction

from backend.lots import CostMethod, Lot, take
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

    def test_take_orders_by_method_and_conserves_exact_basis(self):
        early = self.lot(lot_id=('stream', 2, 0), units=2, acquired_us=Instant(5), basis=Fraction(2))
        late = self.lot(lot_id=('stream', 3, 0), units=2, acquired_us=Instant(1), basis=Fraction(7))
        rows = (early, late)  # acquisition time, not journal order, decides FIFO
        expected = {CostMethod.FIFO: ([(3, 2, 7)], [(2, 2, 2)]),
                    CostMethod.LIFO: ([(2, 2, 2)], [(3, 2, 7)]),
                    CostMethod.AVERAGE: ([(3, 2, Fraction(9, 2))], [(2, 2, Fraction(9, 2))])}
        for method, (taken_rows, kept_rows) in expected.items():
            with self.subTest(method=method):
                taken, kept = take(rows, 2, method)
                self.assertEqual([(l.lot_id[1], l.units, l.basis) for l in taken], taken_rows)
                self.assertEqual([(l.lot_id[1], l.units, l.basis) for l in kept], kept_rows)
                self.assertEqual(sum(l.basis for l in taken + kept), 9)
        taken, kept = take(rows, 3, CostMethod.AVERAGE)
        self.assertEqual(([l.basis for l in taken], [l.basis for l in kept]),
                         ([Fraction(9, 2), Fraction(9, 4)], [Fraction(9, 4)]))
        unknown = (early, self.lot(lot_id=('stream', 4, 0), basis=None, basis_asset=None))
        taken, kept = take(unknown, 4, CostMethod.AVERAGE)
        self.assertEqual([l.basis for l in taken], [None, Fraction(1)])  # unknown pool keeps per-lot basis
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            take(rows, 1, None)
        self.assertEqual(take((early,), 1, None)[0][0].units, 1)
        for units in (0, 5, True):
            with self.subTest(units=units), self.assertRaises(ValueError):
                take(rows, units, CostMethod.FIFO)
