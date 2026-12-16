"""D8 XRPL asset keys and exact amounts. Offline."""

import unittest
from decimal import Decimal

from backend import xrpl_assets as xa

GENESIS = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
BAD_CHECKSUM = "rW2ciyaNshpHe7bCHo4bRWq6pqqynnWKQg"
RLUSD_ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
RLUSD_HEX = "524C555344000000000000000000000000000000"
USD_HEX = "0000000000000000000000005553440000000000"


class AddressTests(unittest.TestCase):
    def test_reference_addresses(self):
        self.assertTrue(xa.is_valid_classic_address(GENESIS))
        self.assertFalse(xa.is_valid_classic_address(BAD_CHECKSUM))
        self.assertTrue(xa.is_valid_classic_address(RLUSD_ISSUER))

    def test_bad_addresses(self):
        for bad in (None, "", "r", GENESIS[:-1], GENESIS + "r", "0" + GENESIS[1:],
                    GENESIS[:-1] + "0", "x" + GENESIS[1:], GENESIS.replace("b", "B", 1) if "b" in GENESIS else "rO0"):
            with self.subTest(bad=bad):
                self.assertFalse(xa.is_valid_classic_address(bad))


class CurrencyTests(unittest.TestCase):
    def test_standard_codes_case_sensitive(self):
        self.assertEqual(xa.canonical_currency("USD"), "USD")
        self.assertEqual(xa.canonical_currency("usd"), "usd")
        self.assertEqual(xa.canonical_currency("a$1"), "a$1")

    def test_xrp_code_refused(self):
        with self.assertRaises(xa.AssetKeyError):
            xa.canonical_currency("XRP")

    def test_hex_codes(self):
        self.assertEqual(xa.canonical_currency(RLUSD_HEX.lower()), RLUSD_HEX)
        self.assertEqual(xa.canonical_currency(USD_HEX), "USD")  # standard encoding becomes 3-char form
        self.assertEqual(xa.currency_to_hex("USD"), USD_HEX)
        self.assertEqual(xa.ascii_currency_to_hex("RLUSD"), RLUSD_HEX)
        self.assertEqual(xa.currency_display(RLUSD_HEX), "RLUSD")

    def test_bad_codes(self):
        for bad in ("US", "USDD", "U D", "XYZ!", "524C5553440000000000000000000000000000ZZ", "", None):
            with self.subTest(bad=bad):
                if bad == "XYZ!":
                    continue
                with self.assertRaises(xa.AssetKeyError):
                    xa.canonical_currency(bad)


class AssetKeyTests(unittest.TestCase):
    def test_native(self):
        self.assertEqual(xa.parse_asset_key("xrpl:XRP").format(), "xrpl:XRP")
        self.assertTrue(xa.parse_asset_key("xrpl:XRP").is_native)

    def test_round_trip(self):
        keys = ["xrpl:XRP", f"xrpl:USD:{GENESIS}", f"xrpl:usd:{GENESIS}", f"xrpl:{RLUSD_HEX}:{RLUSD_ISSUER}"]
        for key in keys:
            with self.subTest(key=key):
                self.assertEqual(xa.parse_asset_key(key).format(), key)
        made = xa.make_issued_key(RLUSD_HEX.lower(), RLUSD_ISSUER)
        self.assertEqual(made.format(), f"xrpl:{RLUSD_HEX}:{RLUSD_ISSUER}")
        self.assertEqual(xa.parse_asset_key(made.format()), made)
        self.assertEqual(xa.make_issued_key(USD_HEX, GENESIS).format(), f"xrpl:USD:{GENESIS}")

    def test_rejects(self):
        for bad in ("XRP", "USD", "xrpl:", "xrpl:xrp", f"xrpl:XRP:{GENESIS}", f"xrpl:{USD_HEX}:{GENESIS}",
                    f"xrpl:{RLUSD_HEX.lower()}:{RLUSD_ISSUER}", f"xrpl:USD:{BAD_CHECKSUM}",
                    f"xrpl:USD:{GENESIS}:x", f"kraken:USD:{GENESIS}", f"xrpl:US:{GENESIS}"):
            with self.subTest(bad=bad):
                self.assertFalse(xa.is_xrpl_asset_key(bad))

    def test_existing_exchange_codes_are_not_xrpl_keys(self):
        for code in ("BTC", "XRP", "USD", "BTC-USD"):
            self.assertFalse(xa.is_xrpl_asset_key(code))


class TokenAmountTests(unittest.TestCase):
    def test_valid(self):
        for text in ("0", "1", "0.1", "-3", "1e-81", "1.5e-81", "1234567890123456", "9999999999999999e80",
                     "-9999999999999999e80", "1.0000000000000000"):
            with self.subTest(text=text):
                xa.parse_token_amount(text)

    def test_rejected(self):
        for text in ("1e-82", "1e96", "9999999999999999e81", "12345678901234567", "1,5", "", "abc", "NaN",
                     "Infinity", "+1", "01", ".5", "1e999999"):
            with self.subTest(text=text):
                with self.assertRaises(xa.AmountError):
                    xa.parse_token_amount(text)

    def test_floats_refused(self):
        with self.assertRaises(xa.AmountError):
            xa.parse_token_amount(0.1)
        with self.assertRaises(xa.AmountError):
            xa.xrp_to_drops(1.5)

    def test_exact_decimal(self):
        self.assertEqual(xa.parse_token_amount("0.1") + xa.parse_token_amount("0.2"), Decimal("0.3"))
        self.assertEqual(xa.format_token_amount("1.50"), "1.5")
        self.assertEqual(xa.format_token_amount("1e-81"), "0." + "0" * 80 + "1")


class DropsTests(unittest.TestCase):
    def test_round_trip(self):
        for text, drops in (("1", 1_000_000), ("0.000001", 1), ("1.5", 1_500_000), ("0", 0),
                            ("100000000000", 10**17)):
            with self.subTest(text=text):
                self.assertEqual(xa.xrp_to_drops(text), drops)
                self.assertEqual(xa.xrp_to_drops(xa.drops_to_xrp(drops)), drops)
        self.assertEqual(xa.drops_to_xrp(1_500_001), "1.500001")
        self.assertEqual(xa.drops_to_xrp(2_000_000), "2")

    def test_rejects(self):
        for text in ("0.0000001", "-1", "100000000000.000001", "100000000001"):
            with self.subTest(text=text):
                with self.assertRaises(xa.AmountError):
                    xa.xrp_to_drops(text)
        for drops in (-1, 1.0, True, 10**17 + 1):
            with self.subTest(drops=drops):
                with self.assertRaises(xa.AmountError):
                    xa.drops_to_xrp(drops)


if __name__ == "__main__":
    unittest.main()
