import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

from backend.exchange_evidence import normalize

FIXTURES = Path(__file__).parent / "fixtures" / "exchanges"


def raw(name):
    return (FIXTURES / (name + ".json")).read_text(encoding="utf-8")


def changed(name, mutate):
    data = json.loads(raw(name), parse_float=str)
    mutate(data["payload"])
    return json.dumps(data)


class ExchangeNormalization(unittest.TestCase):
    def test_market_identity_is_not_a_venue_identifier(self):
        cb = normalize(raw("coinbase_product"))
        kr = normalize(raw("kraken_product"))
        self.assertEqual(cb.pair, ("BTC", "USD"))
        self.assertEqual(cb.pair, kr.pair)
        self.assertNotEqual(cb.family, kr.family)
        self.assertEqual((cb.instrument, kr.instrument), ("BTC-USD", "XXBTZUSD"))
        a, b = cb.rows[0], kr.rows[0]
        self.assertEqual((a["price_step"], b["price_step"]), ("0.01", "0.1"))
        self.assertEqual((b["minimum_base"], b["minimum_cost"]), ("0.00006", "0.5"))
        self.assertNotIn("minimum_cost", a)
        self.assertEqual(a["minimum_quote"], "1")
        self.assertEqual(b["aliases"], ["XBTUSD", "XBT/USD"])
        self.assertNotIn("BTC-USDC", a.get("aliases", []))
        self.assertEqual(b["lot_decimals"], 8)
        self.assertNotIn("base_step", b)

    def test_product_flags_are_not_grants(self):
        sample = changed("coinbase_product", lambda p: p.update(post_only=True, limit_only=True))
        self.assertIs(normalize(sample).rows[0]["flags"]["post_only"], True)
        for changes in (dict(product_id="BTC-USDC"), dict(base_currency_id="ETH"),
                        dict(post_only="false"), dict(price_increment="0"), dict(product_type="FUTURE")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                normalize(changed("coinbase_product", lambda p: p.update(changes)))
        with self.assertRaises(ValueError):
            normalize(raw("kraken_product").replace("XXBTZUSD", "UNLISTED"))

    def test_depth_is_bounded_not_inferred_liquidity(self):
        cb, kr = (normalize(raw(v + "_book")) for v in ("coinbase", "kraken"))
        for page in (cb, kr):
            self.assertEqual(page.depth_limit, 5)
            self.assertEqual(len(page.rows), 10)
            self.assertEqual({r["side"] for r in page.rows}, {"bid", "ask"})
        self.assertIsNone(kr.snapshot_time)
        self.assertIsNotNone(cb.snapshot_time)
        self.assertIsNone(cb.rows[0]["level_time"])
        self.assertEqual(kr.rows[0]["level_time"]["raw"], "1797127083")
        partial = changed("coinbase_book", lambda p: p["pricebook"].update(asks=[]))
        self.assertEqual({r["side"] for r in normalize(partial).rows}, {"bid"})
        with self.assertRaises(ValueError):
            normalize(raw("kraken_book").replace("count=5", "count=2"))
        with self.assertRaises(ValueError):
            normalize(raw("coinbase_book").replace("BTC-USD", "ETH-USD"))

    def test_prints_keep_native_side_cursor_and_exact_time(self):
        kr = normalize(raw("kraken_trades"))
        self.assertEqual(kr.cursor, "1797127086209908736")
        self.assertEqual(kr.rows[0]["trade_id"], "121409349")
        self.assertEqual(kr.rows[0]["time"]["remainder_ns"], 200)
        self.assertEqual(kr.rows[0]["native_side"], "b")
        cb = normalize(raw("coinbase_trades"))
        self.assertEqual(cb.rows[0]["native_side"], "BUY")
        self.assertEqual(cb.rows[0]["time"]["raw"], "2026-12-13T01:57:56.088608Z")
        with self.assertRaises(ValueError):
            normalize(raw("kraken_trades").replace("XXBTZUSD", "XETHZUSD"))

    def test_running_bar_is_not_a_closed_bar(self):
        k = normalize(raw("kraken_candles"))
        self.assertEqual(k.rows[-1]["closed"], False)
        self.assertTrue(all(r["closed"] for r in k.rows[:-1]))
        self.assertEqual(k.rows[-1]["start_us"], "1797127080000000")
        self.assertIsNone(normalize(raw("coinbase_candles")).rows[0]["closed"])
        with self.assertRaises(ValueError):
            normalize(raw("kraken_candles").replace("interval=1", "interval=5"))
        with self.assertRaises(ValueError):
            normalize(raw("kraken_candles").replace('"uncommitted_start_s": 1797127080',
                                                   '"uncommitted_start_s": 0'))

    def test_credit_and_missing_holds_do_not_invent_funds(self):
        cb = normalize(raw("coinbase_accounts"))
        self.assertEqual(cb.rows[0]["available"], "100")
        self.assertEqual(cb.rows[0]["held"], "0")
        self.assertIsNone(cb.rows[0]["balance"])
        def adjust(p):
            wallet = p["result"]["ZUSD"]
            del wallet["hold_trade"]
            wallet.update(credit="8.25", credit_used="2")
        kr = normalize(changed("kraken_balances", adjust))
        usd = next(r for r in kr.rows if r["asset"] == "ZUSD")
        self.assertEqual((usd["balance"], usd["credit"], usd["credit_used"]), ("25435.21", "8.25", "2"))
        for key in ("held", "available", "portfolio_id", "account_id"):
            self.assertIsNone(usd[key])
        with self.assertRaises(ValueError):
            normalize(changed("coinbase_accounts", lambda p: p["accounts"][0]["hold"].update(currency="ETH")))

    def test_execution_identity_is_not_order_identity(self):
        page = normalize(raw("kraken_fills"))
        a, b = page.rows
        self.assertNotEqual(a["execution_id"], b["execution_id"])
        self.assertEqual(a["order_id"], b["order_id"])
        self.assertEqual(a["fee"], "0.00000")
        self.assertEqual(a["liquidity"], "maker")
        cb = normalize(raw("coinbase_fills"))
        self.assertEqual(cb.rows[0]["fee"], "0.3841596147024")
        self.assertIsNone(cb.rows[0]["fee_asset"])
        self.assertIsNone(cb.rows[1]["liquidity"])
        self.assertEqual(cb.rows[1]["time"]["remainder_ns"], 957)
        def quote_size(p):
            p["fills"][0].update(size_in_quote=True, commission=None)
        fill = normalize(changed("coinbase_fills", quote_size)).rows[0]
        self.assertEqual(fill["size_unit"], "quote")
        self.assertIsNone(fill["fee"])
        with self.assertRaises(ValueError):
            normalize(changed("coinbase_fills", lambda p: p["fills"].append(p["fills"][0])))

    def test_permissions_are_only_source_evidence(self):
        page = normalize(raw("kraken_permissions"))
        self.assertEqual(page.kind, "documentation_example")
        self.assertIn("modify-trades", page.rows[0]["native_permissions"])
        self.assertNotIn("allowed", page.rows[0])
        missing = normalize(changed("kraken_permissions", lambda p: p["result"].clear()))
        self.assertIsNone(missing.rows[0]["native_permissions"])
        with self.assertRaises(ValueError):
            normalize(raw("kraken_permissions").replace("documentation_example", "public_observation"))
        with self.assertRaises(ValueError):
            normalize(raw("coinbase_accounts").replace("api-sandbox", "api"))

    def test_bad_provider_data_cannot_silently_change_meaning(self):
        cases = [raw("kraken_product").replace('"error":[]', '"error":["bad"]'),
                 raw("coinbase_product").replace('"BTC-USD"', '"BTC-USD", "product_id":"BTC-USD"', 1),
                 changed("kraken_product", lambda p: p["result"]["XXBTZUSD"].update(costmin="-1")),
                 changed("coinbase_product", lambda p: p.update(base_min_size="99999999999999")),
                 changed("coinbase_book", lambda p: p["pricebook"]["bids"][0].update(size="NaN")),
                 changed("coinbase_candles", lambda p: p["candles"][0].update(high="1")),
                 raw("kraken_trades").replace("XBTUSD", "ETHUSD"),
                 raw("coinbase_product").replace("BTC-USD", "BTC-USD?token=not-retained", 1)]
        for i, invalid in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(ValueError):
                normalize(invalid)

    def test_candidate_sqlite_fields_keep_every_fixture_lossless(self):
        paths = sorted(FIXTURES.glob("*.json"))
        self.assertEqual(len(paths), 13)
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("""CREATE TABLE observations (
                family TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL,
                source TEXT NOT NULL, example_path TEXT, observed_us INTEGER NOT NULL,
                instrument TEXT, pair TEXT, cursor TEXT, depth_limit INTEGER,
                snapshot_time TEXT, rows_json TEXT NOT NULL)""")
            for path in paths:
                page = normalize(path.read_text(encoding="utf-8"))
                self.assertTrue(page.rows)
                db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", page.storage())
            for path, row in zip(paths, db.execute("SELECT * FROM observations ORDER BY rowid"), strict=True):
                page = normalize(path.read_text(encoding="utf-8"))
                self.assertEqual(page.storage(), row)
                self.assertEqual(tuple(json.loads(row[-1])), page.rows)
                self.assertIsInstance(row[5], int)
                self.assertEqual(row[0:3], (page.family, page.kind, page.topic))
                self.assertEqual(row[8], page.cursor)
                self.assertEqual(json.loads(row[10]), page.snapshot_time)
                self.assertEqual(row[6], page.instrument)
                self.assertEqual(json.loads(row[7]), list(page.pair) if page.pair else None)

    def test_native_bar_order_and_missing_minutes_are_explicit(self):
        for name in ("coinbase_candles", "kraken_candles"):
            page = normalize(raw(name))
            starts = [int(r["start_us"]) for r in page.rows]
            self.assertEqual(starts, sorted(starts))
            self.assertEqual(page.gap_starts_us, ())
        gapped = changed("coinbase_candles", lambda p: p["candles"].pop(1))
        self.assertEqual(normalize(gapped).gap_starts_us, ("1797126960000000",))
        with self.assertRaises(ValueError):
            normalize(changed("coinbase_candles", lambda p: p["candles"].append(p["candles"][0])))
