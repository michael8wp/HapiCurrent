import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.clocks import ManualClock, WallSample
from backend.paper_books import BookRegistry
from backend.time_us import Instant
from contracts import OpenPaperBook


def opening(account="a", book="main", command="open", rows=()):
    return OpenPaperBook.model_validate(dict(
        account_id=account, book_id=book, command_id=command,
        opening_balances=[dict(asset=a, amount=q, decimal_places=s) for a, q, s in rows],
    ))


class BookRegistryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clock = ManualClock(WallSample(Instant(-1)))
        self.books = BookRegistry(self.root, self.clock, {"USD": 2, "XRP": 8})

    def test_empty_is_configured_without_a_fake_transaction(self):
        self.assertIsNone(self.books.snapshot("a", "main"))
        result = self.books.open(opening())
        self.assertEqual(self.books.snapshot("a", "main"), result)
        self.assertEqual(result.event.received_time_us, Instant(-1))
        self.assertEqual(result.balances, ())
        self.assertIsNone(result.transaction)
        self.assertEqual(self.books.data_root, self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_funded_projection_is_exact_and_scoped(self):
        a = self.books.open(opening(rows=(("XRP", "1E-8", 8),
                                         ("USD", "123456789012345678901234567890.01", 2))))
        b = self.books.open(opening(account="b", rows=(("USD", "2", 2),)))
        c = self.books.open(opening(book="other", command="second"))
        self.assertEqual([p.units for p in a.balances], [1, 12345678901234567890123456789001])
        self.assertEqual([p.units for p in b.balances], [200])
        self.assertEqual(c.balances, ())
        self.assertEqual(len({x.event.stream_id for x in (a, b, c)}), 3)
        self.assertIs(self.books.snapshot("a", "main"), a)
        assert a.transaction is not None
        for held, equity in zip(a.balances, a.transaction.postings[1::2]):
            self.assertEqual(equity.ledger_account, "opening-equity")
            self.assertEqual((held.asset, held.units), (equity.asset, -equity.units))

    def test_unsupported_precision_or_asset_leaves_no_partial_book(self):
        for row in (("USD", "1", 3), ("XYZ", "1", 2), ("USD", "1e128", 2)):
            request = opening(rows=(("XRP", "1", 8), row))
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.books.open(request)
            self.assertIsNone(self.books.snapshot("a", "main"))

    def test_retry_returns_original_and_conflicts_cannot_overwrite(self):
        request = opening(rows=(("USD", "2.00", 2),))
        original = self.books.open(request)
        self.clock.set_wall(WallSample(Instant(71)))
        self.assertIs(self.books.open(OpenPaperBook.model_validate_json(request.model_dump_json())), original)
        for conflict in (opening(), opening(book="different"), opening(command="again")):
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                self.books.open(conflict)
        self.assertIs(self.books.snapshot("a", "main"), original)
        self.assertIsNone(self.books.snapshot("a", "different"))

    def test_snapshot_serializes_without_float_or_timestamp_loss(self):
        result = self.books.open(opening(rows=(("USD", "9007199254740993.01", 2),)))
        self.assertEqual(result.to_wire(), {
            "mode": "paper", "account_id": "a", "book_id": "main",
            "sequence": "1", "as_of_us": "-1", "as_of_remainder_ns": 0,
            "balances": [{"asset": "USD", "decimal_places": 2, "units": "900719925474099301"}],
        })
