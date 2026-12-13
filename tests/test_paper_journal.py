import unittest


from backend.journal_order import JournalEvent
from backend.paper_journal import Posting, Transaction
from backend.time_us import Instant


class JournalTests(unittest.TestCase):
    def test_postings_balance_independently_per_asset_at_exact_precision(self):

        event = JournalEvent('parent', 1, 'open', Instant(1), Instant(2))
        units = 10**32 + 1
        cash = Posting('manual', 'USD', 2, units)
        equity = Posting('opening-equity', 'USD', 2, -units)
        coin = Posting('manual', 'XRP', 8, units)
        other = Posting('opening-equity', 'XRP', 8, -units)
        rows = (cash, equity, coin, other)
        self.assertEqual(Transaction(event, rows).postings, rows)
        for invalid in ((), (cash,), (cash, other), (cash, Posting('equity', 'USD', 2, 1-units)),
                        (cash, Posting('equity', 'USD', 3, -units))):
            with self.subTest(rows=invalid), self.assertRaises(ValueError):
                Transaction(event, invalid)

    def test_no_self_balancing_or_inexact_postings(self):
        event = JournalEvent('parent', 1, 'open', Instant(1), Instant(2))
        with self.assertRaises(ValueError):
            Transaction(event, (Posting('a', 'USD', 2, 1), Posting('a', 'USD', 2, -1)))
        for units in (0, True, 1.5):
            self.assertRaises(ValueError, Posting, 'manual', 'USD', 2, units)
        for asset, scale in (('usd', 2), ('USD', -1), ('USD', True)):
            self.assertRaises(ValueError, Posting, 'manual', asset, scale, 1)
