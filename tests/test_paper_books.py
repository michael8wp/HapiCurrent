import unittest

from pydantic import ValidationError

import contracts


class PaperBookOpeningTests(unittest.TestCase):
    def test_empty_book_requires_explicit_opening_balances(self):
        ids = dict(account_id="parent", book_id="manual", command_id="open-1")
        with self.assertRaises(ValidationError):
            contracts.OpenPaperBook.model_validate(ids)
        book = contracts.OpenPaperBook.model_validate(dict(ids, opening_balances=[]))
        self.assertEqual(book.opening_balances, ())

    def test_funding_round_trips_as_exact_decimal_text(self):
        amount = "10000000000000000.00000001"
        book = contracts.OpenPaperBook(
            account_id="parent", book_id="manual", command_id="open-1",
            opening_balances=[dict(asset="XRP", amount=amount, decimal_places=8)],
        )
        self.assertEqual(book.model_dump(mode="json")["opening_balances"][0]["amount"], amount)
        self.assertEqual(contracts.OpenPaperBook.model_validate_json(book.model_dump_json()), book)

    def test_rejects_invalid_funding_without_rounding_or_merging(self):
        usd = dict(asset="USD", amount="1.00", decimal_places=2)
        for rows in ([[dict(usd, amount=x)] for x in ("1.001", 1.1, "-1", "NaN")] + [[usd, usd]]):
            with self.subTest(rows=rows), self.assertRaises(ValidationError):
                contracts.OpenPaperBook(account_id="parent", book_id="manual",
                                        command_id="open-1", opening_balances=rows)
