import unittest
from dataclasses import replace
from itertools import permutations

from backend.journal_order import JournalEvent, replay_order
from backend.time_us import Instant


class JournalOrderingTests(unittest.TestCase):
    def test_replay_uses_sequence_not_time_command_or_provider(self):
        first = JournalEvent(stream_id="book-a", sequence=1, command_id="z",
                             received_time_us=Instant(10), processed_time_us=Instant(10),
                             exchange_time_us=Instant(11), provider_cursor="99")
        tied = replace(first, sequence=2, command_id="a", provider_cursor="4")
        earlier = replace(tied, sequence=3, received_time_us=Instant(-2),
                          processed_time_us=Instant(-1), exchange_time_us=None)
        expected = (first, tied, earlier)
        for shuffled in permutations(expected):
            actual = replay_order(shuffled)
            self.assertEqual(actual, expected)
            self.assertIsNone(actual[-1].exchange_time_us)

    def test_rejects_duplicate_missing_or_incomparable_positions(self):
        item = JournalEvent("a", 5, "cmd", Instant(0), Instant(0))
        for other in (replace(item, command_id="other"), replace(item, sequence=7),
                      replace(item, sequence=6, stream_id="b")):
            with self.subTest(other=other), self.assertRaises(ValueError):
                replay_order([item, other])
        self.assertEqual(replay_order([]), ())
        self.assertEqual(replay_order([item]), (item,))

    def test_invalid_provenance_is_not_coerced(self):
        item = JournalEvent("a", 1, "cmd", Instant(0), Instant(0))
        for field, value in (("sequence", True), ("sequence", 0), ("sequence", 2**63),
                             ("stream_id", ""), ("command_id", "a b"), ("provider_cursor", 1),
                             ("received_time_us", None), ("processed_time_us", 1),
                             ("exchange_time_us", False)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(item, **{field: value})

    def test_postings_keep_transaction_local_order(self):
        item = JournalEvent("parent", 5, "cmd", Instant(0), Instant(0))
        self.assertEqual(item.posting_keys(2), (("parent", 5, 0), ("parent", 5, 1)))
        self.assertEqual(replace(item, sequence=6).posting_keys(1), (("parent", 6, 0),))
        for bad in (True, -1):
            self.assertRaises(ValueError, item.posting_keys, bad)
