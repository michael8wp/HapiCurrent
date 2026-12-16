"""D8 trusted-issuer list. Temporary files only."""

import sqlite3
import unittest
from contextlib import closing
from tempfile import TemporaryDirectory

from backend.xrpl_trusted_issuers import TrustedIssuerStore

ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
OTHER = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
RLUSD = "xrpl:524C555344000000000000000000000000000000:" + ISSUER
OTHER_TOKEN = "xrpl:USD:" + ISSUER


class TrustedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ticks = iter(range(100, 1000))
        self.store = TrustedIssuerStore(self.tmp.name + "/trusted.sqlite3", clock=lambda: float(next(self.ticks)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_remove_history(self):
        self.assertEqual(self.store.is_trusted(RLUSD).reason, "not_trusted")
        self.store.add(ISSUER, "ripple", "manual")
        check = self.store.is_trusted(RLUSD)
        self.assertTrue(check.trusted)
        self.assertEqual(check.matched, ISSUER)
        self.assertTrue(self.store.is_trusted(OTHER_TOKEN).trusted)
        self.store.remove(ISSUER, "changed mind")
        self.assertEqual(self.store.is_trusted(RLUSD).reason, "removed")
        self.store.add(RLUSD, "only this token")
        check = self.store.is_trusted(RLUSD)
        self.assertTrue(check.trusted)
        self.assertEqual(check.matched, RLUSD)
        self.assertFalse(self.store.is_trusted(OTHER_TOKEN).trusted)
        history = self.store.history()
        self.assertEqual([r["action"] for r in history], ["add", "remove", "add"])
        self.assertEqual([r["recorded_at"] for r in history], [100.0, 101.0, 102.0])
        self.assertEqual([r["revision"] for r in self.store.history(ISSUER)], [1, 2])
        self.assertEqual([r["target"] for r in self.store.current()], [RLUSD])

    def test_duplicate_and_invalid_changes(self):
        with self.assertRaises(ValueError):
            self.store.remove(ISSUER)
        self.store.add(ISSUER)
        with self.assertRaises(ValueError):
            self.store.add(ISSUER)
        for bad in ("xrpl:XRP", "BTC", "rW2ciyaNshpHe7bCHo4bRWq6pqqynnWKQg"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.add(bad)

    def test_checks_for_native_and_invalid(self):
        self.assertEqual(self.store.is_trusted("xrpl:XRP").reason, "not_applicable")
        self.assertFalse(self.store.is_trusted("XRP").trusted)
        self.assertTrue(self.store.is_trusted("XRP").reason.startswith("invalid_asset_key"))
        self.assertFalse(self.store.is_trusted("xrpl:USD:" + OTHER).trusted)

    def test_append_only(self):
        self.store.add(ISSUER)
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("UPDATE trusted_issuers SET note='x'")
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DELETE FROM trusted_issuers")
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("INSERT INTO trusted_issuers (target, issuer, revision, action, note, source, recorded_at) "
                           "VALUES (?, ?, 5, 'add', '', 'manual', 1)", (ISSUER, ISSUER))

    def test_persists_across_reopen(self):
        self.store.add(ISSUER)
        again = TrustedIssuerStore(self.store.path)
        self.assertTrue(again.is_trusted(RLUSD).trusted)


if __name__ == "__main__":
    unittest.main()
