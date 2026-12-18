"""Offline tests for the Coinbase client_order_id reconciliation reader. No network."""

import unittest
from datetime import datetime, timezone
from decimal import Decimal

from backend import coinbase_reconcile as cr

SUBMITTED_AT = datetime(2026, 12, 15, 20, 0, 0, tzinfo=timezone.utc)


def order(order_id, client_order_id, *, product="XRP-USD", side="BUY", created="2026-12-15T20:00:01.123456789Z",
          base=None, quote=None, price="1.0000"):
    body = {"limit_price": price, "post_only": True}
    if base is not None:
        body["base_size"] = base
    if quote is not None:
        body["quote_size"] = quote
    return {
        "order_id": order_id, "product_id": product, "user_id": "u",
        "order_configuration": {"limit_limit_gtc": body}, "side": side,
        "client_order_id": client_order_id, "status": "OPEN", "time_in_force": "GOOD_UNTIL_CANCELLED",
        "created_time": created, "filled_size": "0", "size_in_quote": quote is not None,
        "order_type": "LIMIT", "product_type": "SPOT",
    }


def page(orders, has_next=False, cursor=""):
    return {"orders": orders, "has_next": has_next, "cursor": cursor}


class CursorPages:
    """Serves pages keyed by the cursor that requests them, like List Orders."""

    def __init__(self, pages):
        self.pages = pages  # dict cursor -> page or exception
        self.calls = []

    def __call__(self, cursor):
        self.calls.append(cursor)
        item = self.pages[cursor]
        if isinstance(item, Exception):
            raise item
        return item


def submitted(**kw):
    args = dict(client_order_id="hc-1", product_id="XRP-USD", side="BUY", submitted_at=SUBMITTED_AT, base_size="1")
    args.update(kw)
    return cr.SubmittedOrder(**args)


class ReconcileTests(unittest.TestCase):
    def test_exact_match_on_later_page(self):
        fetch = CursorPages({
            None: page([order("a", "other")], True, "c1"),
            "c1": page([order("b", "hc-1")], True, "c2"),
            "c2": page([order("c", "x")]),
        })
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.EXACT_MATCH)
        self.assertEqual(result.exact_matches[0]["order_id"], "b")
        self.assertEqual(fetch.calls, [None, "c1", "c2"])
        self.assertEqual(result.pages_read, 3)
        self.assertTrue(result.scan_complete)
        self.assertFalse(result.needs_human_review)

    def test_exact_match_found_even_if_later_page_fails(self):
        fetch = CursorPages({None: page([order("b", "hc-1")], True, "c1"), "c1": RuntimeError("boom")})
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.EXACT_MATCH)
        self.assertFalse(result.scan_complete)
        self.assertIn("scan incomplete", result.notes[0])

    def test_duplicate_client_order_id_is_anomaly(self):
        fetch = CursorPages({
            None: page([order("b", "hc-1")], True, "c1"),
            "c1": page([order("d", "hc-1")]),
        })
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.EXACT_MATCH_ANOMALY)
        self.assertEqual(len(result.exact_matches), 2)
        self.assertTrue(result.needs_human_review)
        self.assertIn("different order_ids", result.reason)

    def test_candidates_require_review(self):
        fetch = CursorPages({None: page([
            order("b", "someone-else", base="1.0"),
            order("c", "x", base="2"),                      # wrong size
            order("d", "x", base="1", side="SELL"),         # wrong side
            order("e", "x", base="1", product="BTC-USD"),   # wrong product
            order("f", "x", base="1", created="2026-12-15T22:00:00Z"),  # outside window
        ])})
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.CANDIDATES)
        self.assertEqual([o["order_id"] for o in result.candidates], ["b"])
        self.assertTrue(result.needs_human_review)

    def test_quote_size_and_cross_size_decimal_comparison(self):
        fetch = CursorPages({None: page([order("q", "x", quote="1.00")])})
        self.assertEqual(cr.reconcile(submitted(base_size=None, quote_size="1"), fetch).status, cr.CANDIDATES)
        fetch = CursorPages({None: page([order("q", "x", base="0.5", price="2.0")])})
        self.assertEqual(cr.reconcile(submitted(base_size=None, quote_size="1.0"), fetch).status, cr.CANDIDATES)
        fetch = CursorPages({None: page([order("q", "x", quote="1.0001")])})
        self.assertEqual(cr.reconcile(submitted(base_size=None, quote_size=Decimal("1")), fetch).status,
                         cr.NONE_AFTER_FULL_SCAN)

    def test_float_sizes_are_not_compared(self):
        fetch = CursorPages({None: page([order("q", "x", base=1.0)])})
        result = cr.reconcile(submitted(base_size="1"), fetch)
        self.assertEqual(result.status, cr.NONE_AFTER_FULL_SCAN)
        self.assertTrue(any("not comparable" in n for n in result.notes))

    def test_none_after_full_scan(self):
        fetch = CursorPages({None: page([order("a", "other", base="3")])})
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.NONE_AFTER_FULL_SCAN)
        self.assertTrue(result.scan_complete)

    def test_page_error_without_match_is_incomplete(self):
        fetch = CursorPages({None: page([order("a", "other")], True, "c1"), "c1": TimeoutError("t")})
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.SCAN_INCOMPLETE)
        self.assertEqual(result.pages_read, 1)

    def test_repeated_cursor_is_incomplete(self):
        fetch = CursorPages({None: page([order("a", "x")], True, "c1"), "c1": page([order("b", "y")], True, "c1")})
        result = cr.reconcile(submitted(), fetch)
        self.assertEqual(result.status, cr.SCAN_INCOMPLETE)
        self.assertIn("cursor repeated", result.reason)
        self.assertEqual(result.pages_read, 2)

    def test_page_cap_is_incomplete(self):
        class Endless:
            n = 0

            def __call__(self, cursor):
                Endless.n += 1
                return page([order(str(Endless.n), "x")], True, f"c{Endless.n}")

        result = cr.reconcile(submitted(), Endless(), max_pages=3)
        self.assertEqual(result.status, cr.SCAN_INCOMPLETE)
        self.assertEqual(result.pages_read, 3)
        self.assertIn("page cap", result.reason)

    def test_malformed_pages(self):
        for bad in (["not", "a", "dict"], {"orders": "x"}, {"orders": [], "has_next": "yes"},
                    {"orders": [], "has_next": True, "cursor": ""}):
            with self.subTest(bad=bad):
                result = cr.reconcile(submitted(), CursorPages({None: bad}))
                self.assertEqual(result.status, cr.SCAN_INCOMPLETE)

    def test_summary_and_input_checks(self):
        result = cr.reconcile(submitted(), CursorPages({None: page([order("b", "hc-1")])}))
        self.assertEqual(result.summary()["exact_match_order_ids"], ["b"])
        with self.assertRaises(ValueError):
            cr.reconcile(submitted(submitted_at=datetime(2026, 12, 15)), CursorPages({}))
        with self.assertRaises(ValueError):
            cr.reconcile(submitted(), CursorPages({}), max_pages=0)

    def test_parse_time_nanoseconds(self):
        parsed = cr.parse_time("2026-12-15T20:00:01.123456789Z")
        self.assertEqual(parsed, datetime(2026, 12, 15, 20, 0, 1, 123456, tzinfo=timezone.utc))
        self.assertIsNone(cr.parse_time("2026-12-15T20:00:01"))
        self.assertIsNone(cr.parse_time(None))


if __name__ == "__main__":
    unittest.main()
