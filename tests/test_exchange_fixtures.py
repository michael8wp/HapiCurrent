import json
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).parent / "fixtures" / "exchanges"


def samples():
    return {p.stem: json.loads(p.read_text(encoding="utf-8"), parse_float=Decimal)
            for p in ROOT.glob("*.json")}


class ExchangeFixtures(unittest.TestCase):
    def test_public_coverage_and_provenance(self):
        rows = samples()
        public = {k for k, f in rows.items() if f["kind"] == "public_observation"}
        self.assertEqual(public, {f"{v}_{topic}" for v in ("coinbase", "kraken")
                                  for topic in ("product", "book", "trades", "candles")})
        for key, f in rows.items():
            with self.subTest(key=key):
                coinbase = key.startswith("coinbase_")
                self.assertEqual(f["family"], "coinbase_advanced_trade" if coinbase else "kraken_spot")
                u = urlsplit(f["source"])
                self.assertEqual(u.scheme, "https")
                self.assertTrue(0 < int(f["observed_us"]) < 2**63)
                self.assertIsInstance(f["observed_us"], str)
                if key in public:
                    self.assertEqual(u.netloc, "api.coinbase.com" if coinbase else "api.kraken.com")
                    self.assertTrue(u.path.startswith("/api/v3/brokerage/market/" if coinbase else "/0/public/"))
                    self.assertIn("BTC-USD" if coinbase else "XBTUSD", f["source"])
                    if not coinbase:
                        self.assertEqual(f["payload"]["error"], [])

    def test_market_evidence_keeps_native_units_and_identifiers(self):
        p = {k: v["payload"] for k, v in samples().items()}
        self.assertEqual(p["coinbase_product"]["product_id"], "BTC-USD")
        pair = p["kraken_product"]["result"]["XXBTZUSD"]
        self.assertEqual((pair["altname"], pair["wsname"]), ("XBTUSD", "XBT/USD"))
        cb = p["coinbase_book"]["pricebook"]
        self.assertEqual(cb["product_id"], "BTC-USD")
        self.assertTrue(cb["time"])
        for book in (cb, p["kraken_book"]["result"]["XXBTZUSD"]):
            for side in ("asks", "bids"):
                self.assertEqual(len(book[side]), 5)
                for level in book[side]:
                    price, qty = (level["price"], level["size"]) if book is cb else level[:2]
                    for value in (price, qty):
                        self.assertIsInstance(value, str)
                        self.assertGreater(Decimal(value), 0)
        self.assertEqual({t["product_id"] for t in p["coinbase_trades"]["trades"]}, {"BTC-USD"})
        trades = p["kraken_trades"]["result"]
        self.assertIsInstance(trades["last"], str)
        self.assertTrue(any(t[2].as_tuple().exponent < -6 for t in trades["XXBTZUSD"]))

    def test_candle_coverage_marks_unfinished_tail(self):
        rows = samples()
        c = rows["coinbase_candles"]["payload"]["candles"]
        self.assertGreater(len(c), 1)
        self.assertTrue(all(isinstance(bar["start"], str) for bar in c))
        k = rows["kraken_candles"]
        bars = k["payload"]["result"]["XXBTZUSD"]
        self.assertGreater(len(bars), 1)
        self.assertEqual(k.get("uncommitted_start_s"), bars[-1][0])
        self.assertLessEqual(bars[-1][0], int(k["observed_us"]) // 1_000_000)

    def test_nonpublic_shapes_are_examples_not_grants(self):
        rows = samples()
        kinds = {k: v["kind"] for k, v in rows.items() if v["kind"] != "public_observation"}
        self.assertEqual(kinds, {"coinbase_accounts": "sandbox_mock", "coinbase_fills": "sandbox_mock",
                                 "kraken_balances": "documentation_example", "kraken_fills": "documentation_example",
                                 "kraken_permissions": "documentation_example"})
        for key, kind in kinds.items():
            source = urlsplit(rows[key]["source"])
            if kind == "sandbox_mock":
                self.assertEqual(source.netloc, "api-sandbox.coinbase.com")
            else:
                self.assertEqual(source.netloc, "docs.kraken.com")
                self.assertTrue(rows[key]["example_path"].startswith("/private/"))
        payload = {k: v["payload"] for k, v in rows.items()}
        self.assertIn("hold", payload["coinbase_accounts"]["accounts"][0])
        self.assertIn("commission", payload["coinbase_fills"]["fills"][0])
        self.assertIn("hold_trade", payload["kraken_balances"]["result"]["XXBT"])
        self.assertEqual(set(payload["kraken_permissions"]["result"]), {"permissions"})
        trades = payload["kraken_fills"]["result"]["trades"]
        self.assertGreater(len(trades), 1)
        self.assertEqual(len({f["ordertxid"] for f in trades.values()}), 1)
        self.assertEqual(len({f["trade_id"] for f in trades.values()}), len(trades))
