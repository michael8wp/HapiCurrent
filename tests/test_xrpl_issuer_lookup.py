"""D8 issuer lookup with fake network. Offline."""

import unittest

from backend.xrpl_issuer_lookup import (IssuerLookupService, XRPL_TESTNET_JSON_RPC, decode_domain)

ISSUER = "rMxCKbEDwqr76QuheSUMdEGf4B9xJ8m5De"
OTHER = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
NL = bytes([10])


def toml(*lines):
    return NL.join(line.encode() for line in lines) + NL


def rpc_with_domain(domain_hex):
    def rpc(url, payload):
        assert payload["params"][0]["ledger_index"] == "validated"
        data = {} if domain_hex is None else {"Domain": domain_hex}
        return {"result": {"status": "success", "account_data": data}}
    return rpc


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class LookupTests(unittest.TestCase):
    def service(self, rpc, get, **kw):
        return IssuerLookupService(rpc_call=rpc, https_get=get, **kw)

    def test_verified_by_accounts(self):
        body = toml('[[PRINCIPALS]]', 'name = "Ripple"', '[[ACCOUNTS]]', f'address = "{ISSUER}"')
        urls = []

        def get(url):
            urls.append(url)
            return 200, body
        result = self.service(rpc_with_domain(b"ripple.com".hex().upper()), get).lookup(ISSUER)
        self.assertTrue(result.verified)
        self.assertEqual(result.name, "Ripple")
        self.assertEqual(result.domain, "ripple.com")
        self.assertIsNone(result.error)
        self.assertEqual(urls, ["https://ripple.com/.well-known/xrp-ledger.toml"])

    def test_verified_by_currencies_issuer_name_falls_back_to_domain(self):
        body = toml('[[CURRENCIES]]', 'code = "RLUSD"', f'issuer = "{ISSUER}"')
        result = self.service(rpc_with_domain(b"ripple.com".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertTrue(result.verified)
        self.assertEqual(result.name, "ripple.com")

    def test_mismatch(self):
        body = toml('[[ACCOUNTS]]', f'address = "{OTHER}"')
        result = self.service(rpc_with_domain(b"ripple.com".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertFalse(result.verified)
        self.assertIn("does not list", result.error)

    def test_no_domain(self):
        result = self.service(rpc_with_domain(None), lambda u: (200, b"")).lookup(ISSUER)
        self.assertFalse(result.verified)
        self.assertEqual(result.error, "issuer account has no Domain field")

    def test_bad_domain_never_fetched(self):
        def get(url):
            raise AssertionError("must not fetch")
        result = self.service(rpc_with_domain(b"evil.com/../x".hex()), get).lookup(ISSUER)
        self.assertEqual(result.error, "Domain field is not a plain hostname")

    def test_fetch_failures(self):
        def boom(url):
            raise OSError("down")
        cases = ((boom, "toml fetch failed: OSError"), (lambda u: (404, b""), "HTTP 404"),
                 (lambda u: (200, b"not = [valid"), "not valid TOML"))
        for get, text in cases:
            with self.subTest(text=text):
                result = self.service(rpc_with_domain(b"ripple.com".hex()), get).lookup(ISSUER)
                self.assertFalse(result.verified)
                self.assertIn(text, result.error)

    def test_rpc_failures(self):
        def boom(url, payload):
            raise TimeoutError()
        result = self.service(boom, lambda u: (200, b"")).lookup(ISSUER)
        self.assertIn("account_info request failed", result.error)
        missing = lambda url, payload: {"result": {"status": "error", "error": "actNotFound"}}
        self.assertIn("actNotFound", self.service(missing, lambda u: (200, b"")).lookup(ISSUER).error)

    def test_domain_stored_as_https_url(self):
        body = toml('[[ACCOUNTS]]', f'address = "{ISSUER}"', 'name = "RLUSD"')
        result = self.service(rpc_with_domain(b"https://ripple.com/".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertTrue(result.verified)
        self.assertEqual(result.domain, "ripple.com")
        self.assertEqual(result.name, "RLUSD")
        result = self.service(rpc_with_domain(b"http://ripple.com/".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertEqual(result.error, "Domain field is not a plain hostname")

    def test_custom_issuers_and_tokens_sections(self):
        body = toml('[[ISSUERS]]', f'address = "{ISSUER}"', 'name = "RLUSD"', '[[TOKENS]]', f'issuer = "{ISSUER}"',
                    'name = "Ripple USD"')
        result = self.service(rpc_with_domain(b"https://ripple.com/".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertTrue(result.verified)
        self.assertEqual(result.name, "Ripple USD")
        body = toml('[[ISSUERS]]', f'address = "{OTHER}"')
        self.assertFalse(self.service(rpc_with_domain(b"ripple.com".hex()), lambda u: (200, body)).lookup(ISSUER).verified)

    def test_organization_name(self):
        body = toml('[ORGANIZATION]', 'name = "Ripple"', '[[PRINCIPALS]]', 'name = "Ops"', '[[ACCOUNTS]]',
                    f'address = "{ISSUER}"')
        result = self.service(rpc_with_domain(b"ripple.com".hex()), lambda u: (200, body)).lookup(ISSUER)
        self.assertEqual(result.name, "Ripple")

    def test_cache_ttl(self):
        clock = Clock()
        calls = []
        body = toml('[[ACCOUNTS]]', f'address = "{ISSUER}"')

        def get(url):
            calls.append(url)
            return 200, body
        svc = self.service(rpc_with_domain(b"ripple.com".hex()), get, clock=clock, ttl_seconds=100)
        svc.lookup(ISSUER)
        clock.now += 50
        svc.lookup(ISSUER)
        self.assertEqual(len(calls), 1)
        clock.now += 60
        svc.lookup(ISSUER)
        self.assertEqual(len(calls), 2)
        svc.lookup(ISSUER, refresh=True)
        self.assertEqual(len(calls), 3)

    def test_invalid_issuer_and_server(self):
        svc = self.service(rpc_with_domain(None), lambda u: (200, b""), server_url=XRPL_TESTNET_JSON_RPC)
        self.assertEqual(svc.server_url, XRPL_TESTNET_JSON_RPC)
        with self.assertRaises(ValueError):
            svc.lookup("rW2ciyaNshpHe7bCHo4bRWq6pqqynnWKQg")
        with self.assertRaises(ValueError):
            IssuerLookupService("http://insecure.example")

    def test_decode_domain(self):
        self.assertEqual(decode_domain("726970706C652E636F6D"), "ripple.com")
        self.assertIsNone(decode_domain(""))


if __name__ == "__main__":
    unittest.main()
