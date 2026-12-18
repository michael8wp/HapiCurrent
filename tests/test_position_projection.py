import unittest
from dataclasses import replace
from fractions import Fraction

from backend.performance import TradeFill
from backend.position_projection import project_position
from backend.time_us import Instant


FIRST = TradeFill('account', 'book', 'bot', 'a', 'buy', 'XRP', 6, 1_000_000,
                  'USD', 2, 100, 1, 'USD', Instant(100))
SECOND = replace(FIRST, execution_id='b', base_units=2_000_000, quote_units=400, fee_units=None)


class PositionProjectionTests(unittest.TestCase):
    def test_partial_exit_then_add_and_flat_in_journal_order(self):
        sell = replace(FIRST, execution_id='s', side='sell', executed_us=Instant(50), quote_units=900)
        rows = [FIRST, SECOND, sell]
        self.assertEqual(project_position('p', rows).average_entry, Fraction(5, 3))
        rows.append(replace(FIRST, execution_id='c'))
        self.assertEqual(project_position('p', rows).average_entry, Fraction(13, 9))
        rows.append(replace(sell, execution_id='end', base_units=3_000_000))
        flat = project_position('p', rows + [sell])
        self.assertEqual(flat.base_units, 0)
        self.assertIsNone(flat.average_entry)
        with self.assertRaises(ValueError):
            project_position('p', rows + [replace(FIRST, execution_id='new')])
        with self.assertRaises(ValueError):
            project_position('p', [FIRST, replace(sell, base_units=1_000_001)])

    def test_base_fee_changes_units_not_entry_price(self):
        buy = replace(FIRST, fee_asset='XRP', fee_units=100)
        position = project_position('p', [buy])
        self.assertEqual(position.base_units, 999_900)
        self.assertEqual(position.average_entry, 1)
        sell = replace(buy, execution_id='sell', side='sell', base_units=999_800)
        self.assertEqual(project_position('p', [buy, sell]).base_units, 0)
        with self.assertRaises(ValueError):
            project_position('p', [replace(buy, fee_units=buy.base_units)])

    def test_replay_is_idempotent_but_conflicts_fail(self):
        self.assertEqual(project_position('p', [FIRST, SECOND, FIRST]), project_position('p', [FIRST, SECOND]))
        with self.assertRaises(ValueError):
            project_position('p', [FIRST, replace(FIRST, fee_units=2)])

    def test_positions_are_independent_and_scope_cannot_change(self):
        self.assertNotEqual(project_position('p', [FIRST]), project_position('q', [FIRST]))
        for field, value in [('account_id', 'other'), ('book_id', 'other'), ('bot_id', None),
                             ('base', 'BTC'), ('quote', 'EUR'), ('base_places', 3), ('quote_places', 4)]:
            with self.assertRaises(ValueError):
                project_position('p', [FIRST, replace(SECOND, **{field: value})])
        with self.assertRaises(ValueError):
            project_position(' ', [FIRST])
        with self.assertRaises(ValueError):
            project_position('p', [])

    def test_unequal_fills_use_exact_price_and_preserve_fee_evidence(self):
        position = project_position('p', [FIRST, SECOND])
        self.assertEqual(position.base_units, 3_000_000)
        self.assertEqual(position.average_entry, Fraction(5, 3))
        self.assertEqual(position.fills, (FIRST, SECOND))
