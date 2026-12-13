import unittest
from dataclasses import replace


from backend import capabilities as cap
from backend.time_us import Instant


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        self.scope = cap.Scope("example", "account", "portfolio", "bot", "key-ref")
        self.buy = cap.Action("product", "BTC-USD", "limit.buy")
        self.asset = cap.Action("asset", "USD", "allocate")
        self.extra = cap.Action("product", "BTC-USD", "example.special")
        self.grant = cap.Grant(True, Instant(10), Instant(20))
        self.catalog = {self.buy, self.asset, self.extra}
        self.profile = cap.PaperProfile(self.scope, self.catalog, {self.buy, self.asset},
                                        {self.buy: self.grant, self.extra: self.grant})

    def test_inherit_but_do_not_expand_catalog_or_adapter(self):
        result = self.profile.check(self.scope, self.buy, Instant(10))
        self.assertTrue(result.available)
        self.assertEqual(result.source, "simulated")
        self.assertEqual(self.profile.check(self.scope, self.extra, Instant(11)).reason,
                         "adapter_unsupported")
        absent = replace(self.buy, operation="market.buy")
        self.assertEqual(self.profile.check(self.scope, absent, Instant(11)).reason,
                         "venue_unsupported")

    def test_scope_partial_grants_and_expiry_fail_closed(self):
        for field in ("exchange", "account", "portfolio", "bot", "credential_id"):
            other = replace(self.scope, **{field: "other"})
            self.assertFalse(self.profile.check(other, self.buy, Instant(11)).available)
        self.assertEqual(self.profile.check(self.scope, self.asset, Instant(11)).reason, "unknown")
        self.assertTrue(self.profile.check(self.scope, self.buy, Instant(19)).available)
        self.assertEqual(self.profile.check(self.scope, self.buy, Instant(20)).reason, "stale")
        self.assertFalse(self.profile.check(self.scope, self.buy, Instant(9)).available)

    def test_refresh_revocation_recovery_and_local_override(self):
        now = Instant(12)
        self.profile.refresh(self.scope, 1, {self.buy: replace(self.grant, allowed=False),
                                             self.asset: self.grant})
        self.assertEqual(self.profile.check(self.scope, self.buy, now).reason, "exchange_restricted")
        self.assertTrue(self.profile.check(self.scope, self.asset, now).available)
        self.profile.set_disabled(self.asset, True)
        self.profile.refresh(self.scope, 2, {self.buy: self.grant, self.asset: self.grant})
        self.assertTrue(self.profile.check(self.scope, self.buy, now).available)
        self.assertRaises(ValueError, self.profile.set_disabled, self.asset, "false")
        self.assertEqual(self.profile.check(self.scope, self.asset, now).reason, "locally_disabled")
        self.profile.set_disabled(self.asset, False)
        self.assertTrue(self.profile.check(self.scope, self.asset, now).available)
        self.profile.refresh(self.scope, 3, {self.buy: self.grant})
        self.assertEqual(self.profile.check(self.scope, self.asset, now).reason, "unknown")
        with self.assertRaises(ValueError):
            self.profile.refresh(self.scope, 2, {self.asset: self.grant})
        self.assertFalse(self.profile.check(self.scope, self.asset, now).available)

    def test_malformed_evidence_cannot_create_permission(self):
        self.assertRaises(ValueError, cap.Grant, "false", Instant(1), Instant(2))
        self.assertRaises(ValueError, cap.Grant, True, Instant(2), Instant(2))
        self.assertRaises(ValueError, cap.Action, "unknown", "USD", "allocate")
        with self.assertRaises(ValueError):
            replace(self.scope, bot="")
        self.assertRaises(ValueError, self.profile.refresh, self.scope, 1, {self.buy: True})
        with self.assertRaises(ValueError):
            self.profile.refresh(replace(self.scope, account="other"), 1, {})

    def test_effective_limit_is_always_the_stricter_cap(self):
        def limit():
            return self.profile.check(self.scope, self.buy, Instant(11)).max_units
        self.profile.refresh(self.scope, 1, {self.buy: replace(self.grant, max_units=100)})
        self.profile.set_limit(self.buy, 120)
        self.assertEqual(limit(), 100)
        self.profile.set_limit(self.buy, 30)
        self.assertRaises(ValueError, self.profile.set_limit, self.buy, 0)
        self.assertEqual(limit(), 30)
        self.profile.refresh(self.scope, 2, {self.buy: replace(self.grant, max_units=20)})
        self.assertEqual(limit(), 20)
        self.profile.set_limit(self.buy, None)
        self.assertEqual(limit(), 20)
