import unittest
from dataclasses import replace
from pathlib import Path

from backend import capabilities as cap
from backend.exchange_evidence import normalize
from backend.time_us import Instant


class CapabilityEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.scope = cap.Scope("kraken_spot", "acct", "wallet", "bot", "key-ref")
        self.buy = cap.Action("product", "XXBTZUSD", "limit.buy")
        self.sell = replace(self.buy, operation="limit.sell")
        self.actions = {self.buy, self.sell}
        self.grant = cap.Grant(True, Instant(10), Instant(20), 50)
        self.profile = cap.PaperProfile(self.scope, self.actions, self.actions,
                                        {self.buy: self.grant})

    def test_denial_is_distinct_from_absence_and_expiration(self):
        self.profile.refresh(self.scope, 1, {self.buy: replace(self.grant, allowed=False, max_units=None)})
        for tick, state in ((9, "unknown"), (10, "denied"), (19, "denied"), (20, "stale")):
            status = self.profile.check(self.scope, self.buy, Instant(tick))
            self.assertFalse(status.available)
            self.assertEqual(status.evidence_state, state)
            self.assertEqual(status.source, "simulated")
            self.assertEqual(status.observed, Instant(10))
            self.assertEqual(status.expires, Instant(20))
            self.assertEqual(status.revision, 1)
        missing = self.profile.check(self.scope, self.sell, Instant(11))
        self.assertEqual(missing.evidence_state, "unknown")
        self.assertIsNone(missing.observed)
        self.assertIsNone(missing.expires)

    def test_local_restriction_does_not_rewrite_underlying_evidence(self):
        self.profile.set_disabled(self.buy, True)
        status = self.profile.check(self.scope, self.buy, Instant(11))
        self.assertEqual((status.evidence_state, status.reason), ("granted", "locally_disabled"))
        self.assertFalse(status.available)
        self.assertIsNone(status.max_units)
        self.profile.set_disabled(self.buy, False)
        self.assertEqual(self.profile.check(self.scope, self.buy, Instant(11)).max_units, 50)

    def test_inapplicable_and_unexposed_are_explicit_and_expire(self):
        for state in ("not_applicable", "not_exposed", "unknown"):
            evidence = cap.Unresolved(state, Instant(11), Instant(15))
            profile = cap.PaperProfile(self.scope, self.actions, self.actions, {self.buy: evidence})
            self.assertEqual(profile.check(self.scope, self.buy, Instant(10)).reason, "unknown")
            current = profile.check(self.scope, self.buy, Instant(11))
            self.assertEqual((current.reason, current.evidence_state), (state, state))
            self.assertFalse(current.available)
            self.assertEqual(profile.check(self.scope, self.buy, Instant(15)).reason, "stale")
            profile.refresh(self.scope, 1, {self.buy: self.grant})
            self.assertTrue(profile.check(self.scope, self.buy, Instant(16)).available)

    def test_support_scope_and_malformed_snapshots(self):
        profile = cap.PaperProfile(self.scope, self.actions, {self.buy}, {self.buy: self.grant})
        for action, reason in ((self.sell, "adapter_unsupported"),
                               (replace(self.buy, target="OTHER"), "venue_unsupported")):
            result = profile.check(self.scope, action, Instant(11))
            self.assertEqual((result.evidence_state, result.reason), ("unsupported", reason))
        other = profile.check(replace(self.scope, bot="another"), self.buy, Instant(11))
        self.assertIsNone(other.observed)
        self.assertIsNone(other.revision)
        self.assertFalse(other.available)
        with self.assertRaises(ValueError):
            cap.Unresolved("permitted", Instant(1), Instant(2))
        with self.assertRaises(ValueError):
            cap.Unresolved("not_exposed", Instant(1), Instant(1))

    def test_fixture_metadata_never_becomes_a_grant(self):
        fixtures = Path(__file__).parent / "fixtures" / "exchanges"
        for path in fixtures.glob("*.json"):
            evidence = normalize(path.read_text(encoding="utf8"))
            with self.subTest(name=path.stem), self.assertRaises(ValueError):
                self.profile.refresh(self.scope, 1, {self.buy: evidence})
            self.assertEqual(self.profile.check(self.scope, self.buy, Instant(11)).revision, 0)
        self.profile.refresh(self.scope, 1, {self.buy: cap.Unresolved("not_exposed", Instant(10), Instant(15))})
        self.assertFalse(self.profile.check(self.scope, self.buy, Instant(11)).available)
        self.profile.refresh(self.scope, 2, {})
        self.assertEqual(self.profile.check(self.scope, self.buy, Instant(11)).reason, "unknown")
