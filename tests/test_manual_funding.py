import unittest
from dataclasses import replace

from backend.allocations import AssetAllocation, BotShare
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.manual_funding import FundingRequest, FundingState, Initiator, check_funding
from backend.time_us import Instant


class ManualFundingTests(unittest.TestCase):
    def setUp(self):
        self.now = Instant(100)
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-ref')
        self.action = Action('asset', 'ZUSD', 'allocate')
        grant = Grant(True, self.now, Instant(200), 10)
        self.profile = PaperProfile(self.scope, {self.action}, {self.action}, {self.action: grant})
        holding = AssetAllocation('ZUSD', 2, 5, 7, (BotShare('other', 11, 3),))
        self.state = FundingState('parent', 'book', self.scope, holding)
        self.request = FundingRequest('parent', 'book', 'bot', 'ZUSD', 2, 5)

    def check(self, *, actor=Initiator.MANUAL_USER, state=None, now=None, **changes):
        return check_funding(replace(self.request, **changes), state or self.state,
                             self.profile, now or self.now, initiator=actor)

    def test_only_manual_initiation_even_for_first_deposit(self):
        self.assertTrue(self.check().available)
        for actor in (Initiator.BOT, Initiator.SCHEDULER, 'manual_user', True, None):
            self.assertEqual(self.check(actor=actor).reason, 'manual_user_required')

    def test_request_must_match_selected_book_bot_and_holding(self):
        for field, value in [('account_id', 'foreign'), ('book_id', 'comparison'),
                             ('bot_id', 'other'), ('asset', 'USD')]:
            with self.subTest(field=field):
                self.assertEqual(self.check(**{field: value}).reason, 'scope_mismatch')
        for scale in (3, 2.0, True):
            self.assertEqual(self.check(decimal_places=scale).reason, 'scale_mismatch')
        for invalid in ('', 'two books'):
            state = replace(self.state, book_id=invalid)
            self.assertFalse(self.check(state=state, book_id=invalid).available)

    def test_profile_must_match_current_binding(self):
        for field in ('portfolio', 'exchange', 'credential_id', 'account', 'bot'):
            state = replace(self.state, scope=replace(self.scope, **{field: 'foreign'}))
            result = self.check(state=state)
            self.assertFalse(result.available)
            self.assertIsNone(result.revision)

    def test_grant_rechecked_after_preview(self):
        self.assertTrue(self.check().available)
        self.assertEqual(self.check(now=Instant(200)).reason, 'stale')
        self.profile.set_limit(self.action, 4)
        self.assertEqual(self.check().reason, 'unit_limit')
        self.profile.refresh(self.scope, 1, {self.action: Grant(False, self.now, Instant(200))})
        self.assertEqual(self.check().reason, 'exchange_restricted')
        self.profile.refresh(self.scope, 2, {})
        self.assertEqual(self.check().reason, 'unknown')

    def test_new_reservations_exclude_even_one_unit_of_another_balance(self):
        self.assertTrue(self.check().available)
        self.assertEqual(self.check(units=6).reason, 'insufficient_free_units')
        holding = replace(self.state.holding, parent_free_units=4, parent_reserved_units=8)
        state = replace(self.state, holding=holding)
        self.assertEqual(self.check(state=state).reason, 'insufficient_free_units')
        self.assertTrue(self.check(state=state, units=4).available)
        self.assertEqual((state.holding.parent_free_units, state.holding.parent_reserved_units), (4, 8))
        for units in (0, -1, True, 1.0):
            with self.assertRaises(ValueError):
                self.check(units=units)
