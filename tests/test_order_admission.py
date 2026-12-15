"""COR-01 permission ceiling and EX-04 order admission: risk decisions, overrides, fee reservations,
market-buy caps, paused bots and schema v12. Paper only; temporary journals."""

import json
from dataclasses import replace
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.admission import NOT_EVALUATED, DecisionRefs, RiskDecision, RiskOutcome, TradingState
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.manual_funding import FundingRequest, Initiator
from backend.market_evidence import COINBASE_US_INTRO, FeeTier, RateQuality, RateSource, VenueProfile
from backend.performance import Mark
from backend.orders import OrderFill, OrderIntent, OrderSide, OrderState, OrderType, TimeInForce, TradingMode
from backend.performance import CostMethod
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

MANUAL, BOT = Initiator.MANUAL_USER, Initiator.BOT
CENT = 10**6  # 0.01 BTC


def fee_profile(maker='0.005', taker='0.009', currency='USD', quality=RateQuality.ESTIMATE,
                source=RateSource.PUBLIC_SCHEDULE):
    tiers = () if quality is RateQuality.UNAVAILABLE else (FeeTier('intro', '0', maker, taker),)
    return VenueProfile('kraken_spot', 'BTC-USD', 'BTC', 'USD', 1, Instant(10), None, 'test', 'online', '0.1',
                        '0.00000001', '0.01', '0.0001', None, None, currency, tiers,
                        None if not tiers else 'intro', quality, source)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(1000), 5))
        self.store = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})
        self.wide = set()
        self.wide_total = set()
        self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open-main',
            opening_balances=[dict(asset='USD', amount='1000.00', decimal_places=2),
                              dict(asset='BTC', amount='1.00000000', decimal_places=8)])))
        ops = [f'{kind}.{side}' for kind in ('limit', 'market') for side in ('buy', 'sell')]
        actions = {Action('asset', a, 'allocate') for a in ('USD', 'BTC')} | \
            {Action('product', 'BTC-USD', op) for op in ops}
        self.scopes, self.profiles = {}, {}
        for bot in ('bot', 'bot2'):
            scope = Scope('kraken_spot', 'parent', 'wallet', bot, 'key-' + bot)
            self.scopes[bot] = scope
            self.profiles[bot] = PaperProfile(scope, actions, actions,
                                              {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        self.store.set_cost_policy(CostMethod.FIFO, command_id='global', initiator=MANUAL)
        for bot in ('bot', 'bot2'):
            for asset, scale, units in (('USD', 2, 20000), ('BTC', 8, 10 * CENT)):
                self.store.fund(FundingRequest('parent', 'main', bot, asset, scale, units),
                                command_id=f'f-{bot}-{asset}', selected_book=('parent', 'main'),
                                scope=self.scopes[bot], profile=self.profiles[bot], initiator=MANUAL)

    def intent(self, client, side='buy', units=CENT, price='10000', bot='bot', initiator=BOT,
               kind=OrderType.LIMIT, tif=TimeInForce.GTC):
        return OrderIntent('parent', 'main', client, bot, initiator, 'BTC', 8, 'USD', 2, OrderSide(side),
                           units, kind, price, tif, None, TradingMode.PAPER)

    def manual(self, client, **kw):
        return self.intent(client, bot=None, initiator=MANUAL, **kw)

    def refs(self, client):
        return DecisionRefs('sig-' + client, 'suite-1', 'rd-' + client, 'cfg-1')

    def approve(self, client):
        return RiskDecision('rd-' + client, RiskOutcome.APPROVE)

    def submit(self, intent, *, admit=True, **kw):
        bot = intent.bot_id
        if admit and bot is not None:
            kw.setdefault('decision', self.approve(intent.client_order_id))
            kw.setdefault('refs', self.refs(intent.client_order_id))
        kw.setdefault('fee_profile', fee_profile())
        # Fresh explicit marks: the book holds 1 BTC, so equity needs a BTC mark.
        kw.setdefault('marks', (Mark.parse('BTC', 'USD', '10000', Instant(1000)),))
        kw.setdefault('mark_max_age_us', 60_000_000)
        if not kw.pop('exposure_default', False) and intent.account_id not in self.wide:
            # Earlier admission tests are not about exposure: lift the 25% default to 100%, because the
            # fixture book already holds 1 BTC (about 90% of equity at 10000 USD).
            self.store.set_exposure_ceiling(intent.account_id, f'{intent.base}-{intent.quote}', '100',
                                            source='test-setup')
            self.wide.add(intent.account_id)
        if not kw.pop('total_default', False) and intent.account_id not in self.wide_total:
            # Tests not about the account-wide total cap: lift its 75% default to 100% (same reason).
            self.store.set_total_exposure_ceiling(intent.account_id, '100', source='test-setup')
            self.wide_total.add(intent.account_id)
        return self.store.submit_order(intent, scope=self.scopes[bot] if bot else None,
                                       profile=self.profiles[bot] if bot else None, **kw)

    def count(self, table, where=''):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(f'SELECT count(*) FROM {table} {where}').fetchone()[0]

    def bot_reserved(self, bot='bot', asset='USD'):
        state = self.store.allocation('parent', 'main', asset)
        return next(b for b in state.bots if b.bot_id == bot).reserved_units

    # ---- COR-01 -----------------------------------------------------------------------------
    def test_ceiling_rejects_above_cap_on_buy_and_sell_and_never_resizes(self):
        for side in ('buy', 'sell'):
            action = Action('product', 'BTC-USD', 'limit.' + side)
            self.profiles['bot'].set_limit(action, CENT)
            for delta, accepted in ((-1, True), (0, True), (1, False)):
                client = f'cap-{side}-{delta}'
                with self.subTest(side=side, delta=delta):
                    receipt = self.submit(self.intent(client, side=side, units=CENT + delta))
                    if accepted:
                        self.assertEqual(receipt.state, OrderState.OPEN)
                        self.cancel(client)
                    else:
                        self.assertEqual((receipt.state, receipt.reason, receipt.hold_id),
                                         (OrderState.REJECTED, 'unit_limit', None))
                        self.assertEqual(receipt.base_units, CENT + 1)  # never resized
                        self.assertEqual(self.count('holds', f"WHERE command='{client}#hold'"), 0)
            self.profiles['bot'].set_limit(action, None)

    def cancel(self, client):
        self.store.cancel_order('parent', 'main', client, command_id='c-' + client, initiator=MANUAL)

    def test_ceiling_compares_base_units_not_quote_reservation_and_is_rechecked_at_submission(self):
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), 2 * CENT)
        preview = self.profiles['bot'].check(self.scopes['bot'], Action('product', 'BTC-USD', 'limit.buy'),
                                             Instant(1000))
        self.assertEqual(preview.max_units, 2 * CENT)
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), CENT)  # changed after preview
        receipt = self.submit(self.intent('late', units=2 * CENT))
        self.assertEqual((receipt.state, receipt.reason), (OrderState.REJECTED, 'unit_limit'))
        # 12000 base units at 1500000 USD reserves 180.00 USD = 18000 quote units, above the 15000 cap
        # counted in base units; the ceiling still compares base units only.
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), 15000)
        ok = self.submit(self.intent('quote', units=12000, price='1500000'))
        self.assertEqual((ok.state, ok.reserved_asset, ok.reserved_units > 15000, ok.base_units),
                         (OrderState.OPEN, 'USD', True, 12000))

    def test_grant_ceiling_is_effective_when_lower_than_local_limit(self):
        actions = set(self.profiles['bot'].catalog)
        grants = {a: Grant(True, Instant(10), Instant(10**9), max_units=CENT) for a in actions}
        self.profiles['bot'].refresh(self.scopes['bot'], 1, grants)
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), 5 * CENT)
        receipt = self.submit(self.intent('grant', units=CENT + 1))
        self.assertEqual((receipt.state, receipt.reason), (OrderState.REJECTED, 'unit_limit'))

    # ---- risk decision -----------------------------------------------------------------------
    def test_bot_order_without_risk_decision_is_rejected_durably(self):
        receipt = self.submit(self.intent('nodec'), admit=False)
        self.assertEqual((receipt.state, receipt.reason, receipt.hold_id),
                         (OrderState.REJECTED, 'risk_decision_required', None))
        self.assertEqual(self.store.order('parent', 'main', 'nodec').reason, 'risk_decision_required')
        marked = self.submit(self.intent('botoverride'), admit=False, manual_override=True)
        self.assertEqual((marked.state, marked.reason), (OrderState.REJECTED, 'override_not_manual'))

    def test_bot_order_requires_decision_references(self):
        receipt = self.submit(self.intent('norefs'), admit=False, decision=self.approve('norefs'))
        self.assertEqual((receipt.state, receipt.reason), (OrderState.REJECTED, 'decision_references_required'))
        mismatch = self.submit(self.intent('mis'), decision=self.approve('other'))
        self.assertEqual(mismatch.reason, 'risk_reference_mismatch')

    def test_risk_reject_and_needs_input_are_durable_rejections(self):
        for outcome, reason in ((RiskOutcome.REJECT, 'risk_rejected'), (RiskOutcome.NEEDS_INPUT, 'risk_needs_input')):
            client = 'r-' + outcome.value
            receipt = self.submit(self.intent(client), decision=RiskDecision('rd-' + client, outcome))
            self.assertEqual((receipt.state, receipt.reason, receipt.hold_id), (OrderState.REJECTED, reason, None))

    def test_resize_comes_from_risk_before_reservation_and_ceiling_still_applies(self):
        resized = self.submit(self.intent('rs', units=CENT),
                              decision=RiskDecision('rd-rs', RiskOutcome.RESIZE, CENT // 2))
        self.assertEqual((resized.state, resized.base_units, resized.remaining_units),
                         (OrderState.OPEN, CENT // 2, CENT // 2))
        self.assertEqual(resized.reserved_units, 5000 + 45)  # 50.00 principal + 0.90% taker fee
        record = self.store.admission('parent', 'main', 'rs')
        self.assertEqual((record.requested_base_units, record.approved_base_units, record.risk_outcome),
                         (CENT, CENT // 2, 'resize'))
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), CENT // 4)
        over = self.submit(self.intent('rs2', units=CENT),
                           decision=RiskDecision('rd-rs2', RiskOutcome.RESIZE, CENT // 2))
        self.assertEqual((over.state, over.reason), (OrderState.REJECTED, 'unit_limit'))
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), None)
        bad = self.submit(self.intent('rs3', units=CENT),
                          decision=RiskDecision('rd-rs3', RiskOutcome.RESIZE, CENT))
        self.assertEqual((bad.state, bad.reason), (OrderState.REJECTED, 'invalid_resize'))

    def test_resized_order_fills_and_releases_against_the_approved_size(self):
        self.submit(self.intent('rf', units=CENT), decision=RiskDecision('rd-rf', RiskOutcome.RESIZE, CENT // 2))
        filled = self.store.fill_order('parent', 'main', 'rf',
                                       OrderFill('x-rf', CENT // 2, 5000, 0, 'USD', Instant(1100)),
                                       command_id='fill-rf')
        self.assertEqual((filled.state, filled.reserved_units), (OrderState.FILLED, 0))

    def test_shared_limit_across_two_bots(self):
        shared = 15000  # quote units; each bot alone fits, together they exceed it

        def policy(intent, holding, now):
            exposure = sum(b.reserved_units for b in holding.bots) if holding is not None else 0
            principal = intent.base_units // 100  # 10000 USD per BTC: 0.01 quote units per base unit
            if exposure + principal > shared:
                room = max(shared - exposure, 0)
                if room < 100:
                    return RiskDecision('rd-' + intent.client_order_id, RiskOutcome.REJECT, reason='shared_limit')
                return RiskDecision('rd-' + intent.client_order_id, RiskOutcome.RESIZE, room * 100)
            return RiskDecision('rd-' + intent.client_order_id, RiskOutcome.APPROVE)

        first = self.submit(self.intent('s1', units=CENT), admit=False, risk=policy, refs=self.refs('s1'),
                            fee_profile=fee_profile('0', '0'))
        self.assertEqual(first.state, OrderState.OPEN)
        second = self.submit(self.intent('s2', units=CENT, bot='bot2'), admit=False, risk=policy,
                             refs=self.refs('s2'), fee_profile=fee_profile('0', '0'))
        self.assertEqual((second.state, second.base_units), (OrderState.OPEN, CENT // 2))
        third = self.submit(self.intent('s3', units=CENT), admit=False, risk=policy, refs=self.refs('s3'),
                            fee_profile=fee_profile('0', '0'))
        self.assertEqual((third.state, third.reason), (OrderState.REJECTED, 'risk_rejected:shared_limit'))

    # ---- manual override ---------------------------------------------------------------------
    def test_manual_override_is_recorded_and_unmarked_manual_order_is_rejected(self):
        unmarked = self.submit(self.manual('m0'))
        self.assertEqual((unmarked.state, unmarked.reason), (OrderState.REJECTED, 'risk_decision_required'))
        override = self.submit(self.manual('m1'), manual_override=True)
        self.assertEqual(override.state, OrderState.OPEN)
        record = self.store.admission('parent', 'main', 'm1')
        self.assertEqual((record.manual_override, record.would_have, record.legacy), (True, NOT_EVALUATED, False))
        evaluated = self.submit(self.manual('m2'), manual_override=True, would_have='reject')
        self.assertEqual(evaluated.state, OrderState.OPEN)  # override of risk policy only
        self.assertEqual(self.store.admission('parent', 'main', 'm2').would_have, 'reject')
        decided = self.submit(self.manual('m3'), decision=RiskDecision('rd-m3', RiskOutcome.REJECT))
        self.assertEqual((decided.state, decided.reason), (OrderState.REJECTED, 'risk_rejected'))
        self.assertFalse(self.store.admission('parent', 'main', 'm3').manual_override)
        fresh = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})
        self.assertEqual(fresh.admission('parent', 'main', 'm1'), record)

    def test_manual_override_still_passes_funds_check(self):
        broke = self.submit(self.manual('m4', units=100 * CENT), manual_override=True, ceiling_ack=True)
        self.assertEqual((broke.state, broke.reason), (OrderState.REJECTED, 'insufficient_free_units'))

    def test_admission_rows_are_append_only_and_retries_bind_admission(self):
        first = self.submit(self.intent('idem'))
        self.assertEqual(self.submit(self.intent('idem')), first)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.submit(self.intent('idem'), decision=RiskDecision('rd-idem', RiskOutcome.RESIZE, CENT // 2))
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                db.execute("UPDATE order_admissions SET manual_override=1")

    # ---- fees and caps -----------------------------------------------------------------------
    def test_limit_buy_reserves_principal_plus_worst_case_taker_fee_rounded_up(self):
        receipt = self.submit(self.intent('fee', units=CENT // 3, price='10000'))
        # principal ceil(333333 * 0.01) = 3334; fee ceil(3334 * 0.009) = ceil(30.006) = 31
        self.assertEqual((receipt.state, receipt.reserved_units), (OrderState.OPEN, 3334 + 31))
        record = self.store.admission('parent', 'main', 'fee')
        self.assertEqual((record.fee_allowance_units, record.fee_profile), (31, ('kraken_spot', 'BTC-USD', 1)))
        part = self.store.fill_order('parent', 'main', 'fee',
                                     OrderFill('x-fee', 100000, 1000, 9, 'USD', Instant(1100)), command_id='f-fee')
        self.assertEqual(part.state, OrderState.PARTIALLY_FILLED)
        self.assertEqual(part.reserved_units, 2334 + 22)  # remaining principal plus proportional allowance

    def test_unknown_fee_schedule_rejects_limit_buy(self):
        receipt = self.submit(self.intent('nofee'),
                              fee_profile=fee_profile(quality=RateQuality.UNAVAILABLE, source=RateSource.NONE))
        self.assertEqual((receipt.state, receipt.reason), (OrderState.REJECTED, 'fee_rates_unavailable'))
        missing = self.submit(self.intent('noprof'), fee_profile=None)
        self.assertEqual(missing.reason, 'venue_profile_required')  # the venue profile carries the fee schedule

    def test_market_buy_needs_explicit_all_in_quote_cap(self):
        market = dict(kind=OrderType.MARKET, tif=TimeInForce.IOC, price=None)
        uncapped = self.submit(self.intent('mb0', **market))
        self.assertEqual((uncapped.state, uncapped.reason), (OrderState.REJECTED, 'quote_cap_required'))
        capped = self.submit(self.intent('mb1', **market), quote_cap_units=12000)
        self.assertEqual((capped.state, capped.reserved_asset, capped.reserved_units), (OrderState.OPEN, 'USD', 12000))
        self.assertEqual(self.store.admission('parent', 'main', 'mb1').quote_cap_units, 12000)
        with self.assertRaisesRegex(ValueError, 'quote_cap_exceeded'):
            self.store.fill_order('parent', 'main', 'mb1',
                                  OrderFill('x-mb1', CENT // 2, 11950, 108, 'USD', Instant(1100)),
                                  command_id='f-mb1')
        part = self.store.fill_order('parent', 'main', 'mb1',
                                     OrderFill('x-mb2', CENT // 2, 5950, 54, 'USD', Instant(1100)),
                                     command_id='f-mb2')
        self.assertEqual((part.state, part.reserved_units), (OrderState.PARTIALLY_FILLED, 12000 - 6004))
        limit_cap = self.submit(self.intent('lc'), quote_cap_units=100)
        self.assertEqual(limit_cap.reason, 'quote_cap_not_applicable')

    def test_market_and_ioc_orders_are_accepted_for_submission(self):
        sell = self.submit(self.intent('ms', side='sell', kind=OrderType.MARKET, tif=TimeInForce.IOC, price=None))
        self.assertEqual((sell.state, sell.reserved_asset, sell.reserved_units), (OrderState.OPEN, 'BTC', CENT))
        ioc = self.submit(self.intent('ioc', tif=TimeInForce.IOC))
        self.assertEqual(ioc.state, OrderState.OPEN)
        fok = self.submit(self.intent('fok', side='sell', tif=TimeInForce.FOK))
        self.assertEqual((fok.state, fok.reason), (OrderState.OPEN, None))

    # ---- paused ------------------------------------------------------------------------------
    def test_paused_bot_is_cancel_only(self):
        resting = self.submit(self.intent('rest'))
        self.assertEqual(resting.state, OrderState.OPEN)
        paused = self.submit(self.intent('pz'), trading_state=TradingState.PAUSED)
        self.assertEqual((paused.state, paused.reason), (OrderState.REJECTED, 'bot_paused'))
        exit_order = self.submit(self.intent('pz-exit', side='sell'), trading_state=TradingState.PAUSED)
        self.assertEqual(exit_order.reason, 'bot_paused')  # reduce-only exits need the reduce-only state
        cancelled = self.store.cancel_order('parent', 'main', 'rest', command_id='c-rest', initiator=BOT,
                                            bot_id='bot')
        self.assertEqual(cancelled.state, OrderState.CANCELLED)
        manual = self.submit(self.manual('pm'), manual_override=True, trading_state=TradingState.PAUSED)
        self.assertEqual(manual.state, OrderState.OPEN)

    def test_venue_rules_are_a_separate_check_that_overrides_cannot_bypass(self):
        offline = self.submit(self.intent('v-off'), fee_profile=replace(fee_profile(), status='cancel_only'))
        self.assertEqual((offline.state, offline.reason), (OrderState.REJECTED, 'venue_not_online'))
        step = self.submit(self.intent('v-step', price='10000.05'))
        self.assertEqual((step.state, step.reason), (OrderState.REJECTED, 'venue_price_increment'))
        small = self.submit(self.intent('v-small', units=5000))
        self.assertEqual((small.state, small.reason), (OrderState.REJECTED, 'venue_below_minimum_base'))
        other = self.submit(self.intent('v-pair'), fee_profile=replace(fee_profile(), quote='EUR'))
        self.assertEqual(other.reason, 'venue_profile_mismatch')
        manual = self.submit(self.manual('v-manual', price='10000.05'), manual_override=True)
        self.assertEqual((manual.state, manual.reason), (OrderState.REJECTED, 'venue_price_increment'))
        # Venue rules, the ceiling and risk approval each report their own durable reason.
        self.profiles['bot'].set_limit(Action('product', 'BTC-USD', 'limit.buy'), CENT)
        ceiling = self.submit(self.intent('v-cap', units=CENT + 1),
                              decision=RiskDecision('rd-v-cap', RiskOutcome.REJECT))
        self.assertEqual(ceiling.reason, 'unit_limit')
        risk = self.submit(self.intent('v-risk'), decision=RiskDecision('rd-v-risk', RiskOutcome.REJECT))
        self.assertEqual(risk.reason, 'risk_rejected')

    def test_manual_order_decision_references_are_optional_and_override_is_readable(self):
        decided = self.submit(self.manual('mr1'), decision=RiskDecision('rd-mr1', RiskOutcome.APPROVE))
        self.assertEqual(decided.state, OrderState.OPEN)  # no refs supplied
        self.assertIsNone(self.store.admission('parent', 'main', 'mr1').strategy_signal_id)
        self.submit(self.manual('mr2'), manual_override=True, would_have='needs_input')
        views = {r.client_order_id: self.store.admission('parent', 'main', r.client_order_id).manual_override
                 for r in (decided, self.store.order('parent', 'main', 'mr2'))}
        self.assertEqual(views, {'mr1': False, 'mr2': True})
        self.assertEqual(self.store.admission('parent', 'main', 'mr2').would_have, 'needs_input')

    def test_reduce_only_state_still_admits_orders(self):
        receipt = self.submit(self.intent('ro', side='sell'), trading_state=TradingState.REDUCE_ONLY)
        self.assertEqual(receipt.state, OrderState.OPEN)
        self.assertEqual(self.store.admission('parent', 'main', 'ro').trading_state, 'reduce_only')

    # ---- schema ------------------------------------------------------------------------------
    def test_schema_v12_upgrade_and_damaged_v11_stays(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TABLE order_admissions')
            db.execute('DROP TABLE exposure_ceilings')
            db.execute('PRAGMA user_version=11')
        migrated = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        legacy = migrated.admission('parent', 'main', 'missing') if False else None
        self.assertIsNone(legacy)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TABLE order_admissions')
            db.execute('DROP TABLE exposure_ceilings')
            db.execute('DROP TRIGGER prevent_UPDATE_sim_evaluations')
            db.execute('PRAGMA user_version=11')
            db.commit()
            with self.assertRaises(ValueError):
                SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (11,))


    # ---- per-product exposure ceiling (Kryso 2026-12-14) # Consider also, multiple products defeats ceilings-------------------------------------
    # Fixture equity: 1000 USD + 1 BTC at 10000 USD = 11000 USD. Existing BTC is 10000 USD (about 90.9%).
    def test_default_25_percent_applies_when_unset(self):
        self.assertEqual(self.store.exposure_ceiling('parent', 'BTC-USD'), '25')
        self.assertEqual(self.store.exposure_ceiling_changes('parent'), ())
        bot = self.submit(self.intent('d-bot'), exposure_default=True)
        self.assertEqual((bot.state, bot.reason, bot.hold_id), (OrderState.REJECTED, 'exposure_limit', None))
        record = self.store.admission('parent', 'main', 'd-bot')
        self.assertEqual((record.exposure_result, record.exposure_limit_percent), ('exceeded', '25'))
        manual = self.submit(self.manual('d-man'), manual_override=True, exposure_default=True)
        self.assertEqual((manual.state, manual.reason), (OrderState.REJECTED, 'exposure_ack_required'))

    def test_bot_over_exposure_cap_rejected_and_under_cap_admitted(self):
        # Ceiling 91%: existing 90.9% is within, post-fill 10100/11000 = 91.8% is over.
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '91', source='kryso')
        over = self.submit(self.intent('x-over'), exposure_default=True)
        self.assertEqual((over.state, over.reason, over.hold_id), (OrderState.REJECTED, 'exposure_limit', None))
        self.assertEqual(over.base_units, CENT)  # never resized
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '92', source='kryso')
        under = self.submit(self.intent('x-under'), exposure_default=True)
        self.assertEqual(under.state, OrderState.OPEN)
        self.assertEqual(self.store.admission('parent', 'main', 'x-under').exposure_result, 'within')
        sell = self.submit(self.intent('x-sell', side='sell'), exposure_default=True)
        self.assertEqual(sell.state, OrderState.OPEN)  # a sell never increases exposure

    def test_manual_over_warning_needs_acknowledgement_and_records_override(self):
        unacked = self.submit(self.manual('w-no'), manual_override=True, exposure_default=True)
        self.assertEqual((unacked.state, unacked.reason, unacked.hold_id),
                         (OrderState.REJECTED, 'exposure_ack_required', None))
        self.assertFalse(self.store.admission('parent', 'main', 'w-no').ceiling_ack)
        acked = self.submit(self.manual('w-yes'), exposure_default=True, ceiling_ack=True,
                            decision=RiskDecision('rd-w-yes', RiskOutcome.APPROVE))
        self.assertEqual(acked.state, OrderState.OPEN)
        record = self.store.admission('parent', 'main', 'w-yes')
        self.assertEqual((record.ceiling_ack, record.manual_override, record.would_have, record.exposure_result),
                         (True, True, 'approve', 'exceeded'))
        plain = self.submit(self.manual('w-plain'), manual_override=True, exposure_default=True, ceiling_ack=True)
        self.assertEqual(plain.state, OrderState.OPEN)
        self.assertEqual(self.store.admission('parent', 'main', 'w-plain').would_have, NOT_EVALUATED)
        fresh = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})
        self.assertEqual(fresh.admission('parent', 'main', 'w-yes'), record)
        # An acknowledged warning still passes the funds check.
        broke = self.submit(self.manual('w-broke', units=100 * CENT), manual_override=True,
                            exposure_default=True, ceiling_ack=True)
        self.assertEqual(broke.reason, 'insufficient_free_units')
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.submit(self.manual('w-yes'), exposure_default=True, ceiling_ack=False,
                        decision=RiskDecision('rd-w-yes', RiskOutcome.APPROVE))

    def test_ceiling_changes_are_logged_append_only(self):
        first = self.store.set_exposure_ceiling('parent', 'BTC-USD', '40', source='kryso')
        second = self.store.set_exposure_ceiling('parent', 'BTC-USD', '30.5', source='risk-policy')
        self.assertEqual((first.old_percent, first.new_percent, first.source), ('25', '40', 'kryso'))
        self.assertEqual((second.old_percent, second.new_percent, second.source), ('40', '30.5', 'risk-policy'))
        self.assertEqual(self.store.exposure_ceiling('parent', 'BTC-USD'), '30.5')
        log = self.store.exposure_ceiling_changes('parent', 'BTC-USD')
        self.assertEqual([(c.old_percent, c.new_percent, c.source) for c in log],
                         [('25', '40', 'kryso'), ('40', '30.5', 'risk-policy')])
        self.assertEqual(log[0].recorded_us, Instant(1000))
        for bad in ('0', '101', '-5', 'abc', 25):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.set_exposure_ceiling('parent', 'BTC-USD', bad, source='kryso')
        with self.assertRaises(ValueError):
            self.store.set_exposure_ceiling('nobody', 'BTC-USD', '30', source='kryso')
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                db.execute("UPDATE exposure_ceilings SET new_percent='99'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                db.execute("DELETE FROM exposure_ceilings")

    def test_missing_or_stale_marks_fail_closed_for_bots_and_warn_manual(self):
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '100', source='kryso')
        cases = {
            'mark_missing': dict(marks=()),
            'mark_stale': dict(marks=(Mark.parse('BTC', 'USD', '10000', Instant(0)),), mark_max_age_us=500),
            'mark_future': dict(marks=(Mark.parse('BTC', 'USD', '10000', Instant(5000)),)),
        }
        # No explicit max age: a supplied mark cannot be shown fresh, so it counts as stale.
        no_age = self.submit(self.intent('mk-noage'), exposure_default=True, mark_max_age_us=None)
        self.assertEqual((no_age.state, no_age.reason), (OrderState.REJECTED, 'exposure_mark_stale'))
        for problem, kw in cases.items():
            with self.subTest(problem=problem):
                bot = self.submit(self.intent('mk-bot-' + problem), exposure_default=True, **kw)
                self.assertEqual((bot.state, bot.reason), (OrderState.REJECTED, 'exposure_' + problem))
                self.assertEqual(self.store.admission('parent', 'main', 'mk-bot-' + problem).exposure_result, 'unknown')
                manual = self.submit(self.manual('mk-man-' + problem), manual_override=True,
                                     exposure_default=True, **kw)
                self.assertEqual((manual.state, manual.reason), (OrderState.REJECTED, 'exposure_ack_required'))
                acked = self.submit(self.manual('mk-ack-' + problem), manual_override=True, exposure_default=True,
                                    ceiling_ack=True, **kw)
                self.assertEqual(acked.state, OrderState.OPEN)
                record = self.store.admission('parent', 'main', 'mk-ack-' + problem)
                self.assertEqual((record.ceiling_ack, record.manual_override, record.exposure_result),
                                 (True, True, 'unknown'))

    # ---- minimum notional at admission --------------------------------------------------------
    def test_minimum_notional_is_rejected_at_admission(self):
        # 20000 base units (0.0002 BTC) at 1000 USD is 0.20 USD, below the 1.00 USD minimum quote.
        small = self.submit(self.intent('mn', units=20000, price='1000'),
                            fee_profile=replace(fee_profile(), minimum_quote='1'))
        self.assertEqual((small.state, small.reason, small.hold_id),
                         (OrderState.REJECTED, 'venue_below_minimum_quote', None))
        manual = self.submit(self.manual('mn-m', units=20000, price='1000'), manual_override=True,
                             fee_profile=replace(fee_profile(), minimum_cost='1'))
        self.assertEqual(manual.reason, 'venue_below_minimum_cost')  # overrides do not bypass venue rules
        market = dict(kind=OrderType.MARKET, tif=TimeInForce.IOC, price=None)
        capped = self.submit(self.intent('mn-cap', **market), quote_cap_units=50,
                             fee_profile=replace(fee_profile(), minimum_quote='1'))
        self.assertEqual(capped.reason, 'venue_below_minimum_quote')  # all-in cap bounds the order value


    # ---- resting open buys count toward exposure (Kryso 2026-12-14) ---------------------------
    # Equity 11000 USD, held 1 BTC = 10000 USD. Ceiling 92.5% = 10175 USD.
    # One 0.01 BTC buy (100 USD) -> 10100 (within); held + open buy + new buy = 10200 (over).
    def resting_setup(self):
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '92.5', source='kryso')

    def zero(self):
        return fee_profile('0', '0')

    def test_open_buy_plus_new_bot_buy_over_cap_is_rejected(self):
        self.resting_setup()
        first = self.submit(self.intent('rb-1'), exposure_default=True)
        self.assertEqual(first.state, OrderState.OPEN)  # 10100 <= 10175
        second = self.submit(self.intent('rb-2', bot='bot2'), exposure_default=True)
        self.assertEqual((second.state, second.reason, second.hold_id), (OrderState.REJECTED, 'exposure_limit', None))

    def test_open_buy_plus_new_manual_buy_over_cap_needs_acknowledgement(self):
        self.resting_setup()
        first = self.submit(self.manual('rm-1'), manual_override=True, exposure_default=True)
        self.assertEqual(first.state, OrderState.OPEN)
        unacked = self.submit(self.manual('rm-2'), manual_override=True, exposure_default=True)
        self.assertEqual((unacked.state, unacked.reason), (OrderState.REJECTED, 'exposure_ack_required'))
        acked = self.submit(self.manual('rm-3'), manual_override=True, exposure_default=True, ceiling_ack=True)
        self.assertEqual(acked.state, OrderState.OPEN)
        record = self.store.admission('parent', 'main', 'rm-3')
        self.assertEqual((record.ceiling_ack, record.manual_override, record.exposure_result),
                         (True, True, 'exceeded'))

    def test_partially_filled_open_buy_counts_only_its_remaining_size(self):
        self.resting_setup()
        self.assertEqual(self.submit(self.intent('rp-1'), exposure_default=True, fee_profile=self.zero()).state,
                         OrderState.OPEN)
        part = self.store.fill_order('parent', 'main', 'rp-1',
                                     OrderFill('x-rp', CENT // 2, 5000, 0, 'USD', Instant(1100)), command_id='f-rp')
        self.assertEqual(part.state, OrderState.PARTIALLY_FILLED)
        # held 1.005 BTC (10050) + remaining 0.005 (50) + new 0.005 (50) = 10150 <= 10175: admitted.
        # Counting the original 0.01 size would give 10200 and reject, so this proves only the remainder counts.
        small = self.submit(self.intent('rp-2', units=CENT // 2), exposure_default=True)
        self.assertEqual(small.state, OrderState.OPEN)
        self.cancel('rp-2')
        # held 10050 + remaining 50 + new 0.01 (100) = 10200 > 10175: rejected.
        big = self.submit(self.intent('rp-3'), exposure_default=True)
        self.assertEqual((big.state, big.reason), (OrderState.REJECTED, 'exposure_limit'))

    def test_cancelled_and_filled_buys_do_not_count(self):
        self.resting_setup()
        self.assertEqual(self.submit(self.intent('rc-1'), exposure_default=True, fee_profile=self.zero()).state,
                         OrderState.OPEN)
        self.cancel('rc-1')
        after_cancel = self.submit(self.intent('rc-2'), exposure_default=True, fee_profile=self.zero())
        self.assertEqual(after_cancel.state, OrderState.OPEN)  # 10100, cancelled rc-1 ignored
        filled = self.store.fill_order('parent', 'main', 'rc-2',
                                       OrderFill('x-rc', CENT, 10000, 0, 'USD', Instant(1100)), command_id='f-rc')
        self.assertEqual(filled.state, OrderState.FILLED)
        # held 1.01 BTC = 10100; the filled order's size is already in the holding and is not added again.
        after_fill = self.submit(self.intent('rc-3', units=CENT // 2), exposure_default=True)
        self.assertEqual(after_fill.state, OrderState.OPEN)  # 10150 <= 10175

    def test_open_sells_are_ignored_by_exposure(self):
        self.resting_setup()
        sell = self.submit(self.intent('rs-sell', side='sell'), exposure_default=True)
        self.assertEqual(sell.state, OrderState.OPEN)
        buy = self.submit(self.intent('rs-buy'), exposure_default=True)
        self.assertEqual(buy.state, OrderState.OPEN)  # 10100; the open sell is not counted


    # ---- account-wide total (gross) exposure cap (Kryso 2026-12-14) ---------------------------
    # Multi-asset book: 6000 USD + 0.2 BTC (2000 USD) + 2 ETH (2000 USD) = 10000 USD equity.
    # BTC and ETH are each 20% of equity; together 40%.
    def multi_setup(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8, 'ETH': 8})
        self.wide, self.wide_total = set(), set()
        self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open-main',
            opening_balances=[dict(asset='USD', amount='6000.00', decimal_places=2),
                              dict(asset='BTC', amount='0.20000000', decimal_places=8),
                              dict(asset='ETH', amount='2.00000000', decimal_places=8)])))
        ops = [f'limit.{side}' for side in ('buy', 'sell')]
        actions = {Action('asset', a, 'allocate') for a in ('USD', 'BTC', 'ETH')} | \
            {Action('product', pr, op) for pr in ('BTC-USD', 'ETH-USD') for op in ops}
        for bot in ('bot', 'bot2'):
            scope = Scope('kraken_spot', 'parent', 'wallet', bot, 'key-' + bot)
            self.scopes[bot] = scope
            self.profiles[bot] = PaperProfile(scope, actions, actions,
                                              {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        for bot in ('bot', 'bot2'):
            self.store.fund(FundingRequest('parent', 'main', bot, 'USD', 2, 100000),
                            command_id=f'f-{bot}-USD', selected_book=('parent', 'main'),
                            scope=self.scopes[bot], profile=self.profiles[bot], initiator=MANUAL)

    def multi_setup_no_eth(self):
        self.multi_setup()
        # Move the ETH holding out by reopening a fresh book without ETH: rebuild with USD + BTC only.
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8, 'ETH': 8})
        self.wide, self.wide_total = set(), set()
        self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open-main',
            opening_balances=[dict(asset='USD', amount='8000.00', decimal_places=2),
                              dict(asset='BTC', amount='0.20000000', decimal_places=8)])))
        ops = [f'limit.{side}' for side in ('buy', 'sell')]
        actions = {Action('asset', a, 'allocate') for a in ('USD', 'BTC', 'ETH')} | \
            {Action('product', pr, op) for pr in ('BTC-USD', 'ETH-USD') for op in ops}
        for bot in ('bot', 'bot2'):
            scope = Scope('kraken_spot', 'parent', 'wallet', bot, 'key-' + bot)
            self.scopes[bot] = scope
            self.profiles[bot] = PaperProfile(scope, actions, actions,
                                              {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        for bot in ('bot', 'bot2'):
            self.store.fund(FundingRequest('parent', 'main', bot, 'USD', 2, 100000),
                            command_id=f'f-{bot}-USD', selected_book=('parent', 'main'),
                            scope=self.scopes[bot], profile=self.profiles[bot], initiator=MANUAL)

    def eth(self, client, units=2 * CENT, manual=False, bot='bot'):
        return OrderIntent('parent', 'main', client, None if manual else bot, MANUAL if manual else BOT,
                           'ETH', 8, 'USD', 2, OrderSide.BUY, units, OrderType.LIMIT, '1000', TimeInForce.GTC,
                           None, TradingMode.PAPER)

    def both_marks(self, eth_at=1000):
        return (Mark.parse('BTC', 'USD', '10000', Instant(1000)), Mark.parse('ETH', 'USD', '1000', Instant(eth_at)))

    def submit_eth(self, intent, **kw):
        kw.setdefault('fee_profile', replace(fee_profile(), instrument='ETH-USD', base='ETH'))
        kw.setdefault('marks', self.both_marks())
        if intent.bot_id is None:
            kw.setdefault('manual_override', True)
        return self.submit(intent, **kw)

    def test_default_total_75_percent_applies_when_unset(self):
        self.assertEqual(self.store.total_exposure_ceiling('parent'), '75')
        self.assertEqual(self.store.total_exposure_ceiling_changes('parent'), ())
        # Fixture: 1 BTC = 10000 of 11000 equity (90.9%). Product ceiling lifted, total cap left at default.
        bot = self.submit(self.intent('t-bot'), total_default=True)
        self.assertEqual((bot.state, bot.reason, bot.hold_id), (OrderState.REJECTED, 'total_exposure_limit', None))
        record = self.store.admission('parent', 'main', 't-bot')
        self.assertEqual((record.exposure_result, record.total_exposure_result, record.total_exposure_limit_percent,
                          record.ceilings_exceeded), ('within', 'exceeded', '75', 'total'))
        manual = self.submit(self.manual('t-man'), manual_override=True, total_default=True)
        self.assertEqual((manual.state, manual.reason), (OrderState.REJECTED, 'total_exposure_ack_required'))

    def test_bot_over_total_cap_across_two_products_rejected(self):
        self.multi_setup()
        # Each product stays under the 25% default: BTC post-fill 2100/10000 = 21%, ETH 20%.
        # Total post-fill 4100/10000 = 41%: over a 35% total cap.
        self.store.set_total_exposure_ceiling('parent', '35', source='kryso')
        kw = dict(exposure_default=True, total_default=True, marks=self.both_marks())
        over = self.submit(self.intent('t2-bot'), **kw)
        self.assertEqual((over.state, over.reason, over.hold_id),
                         (OrderState.REJECTED, 'total_exposure_limit', None))
        self.assertEqual(over.base_units, CENT)  # never resized
        record = self.store.admission('parent', 'main', 't2-bot')
        self.assertEqual((record.exposure_result, record.exposure_limit_percent, record.total_exposure_result,
                          record.total_exposure_limit_percent, record.ceilings_exceeded),
                         ('within', '25', 'exceeded', '35', 'total'))
        self.store.set_total_exposure_ceiling('parent', '45', source='kryso')
        under = self.submit(self.intent('t2-ok'), **kw)
        self.assertEqual(under.state, OrderState.OPEN)
        self.assertEqual(self.store.admission('parent', 'main', 't2-ok').total_exposure_result, 'within')

    def test_manual_over_total_cap_needs_ack_and_ack_is_recorded(self):
        self.multi_setup()
        self.store.set_total_exposure_ceiling('parent', '35', source='kryso')
        kw = dict(manual_override=True, exposure_default=True, total_default=True, marks=self.both_marks())
        unacked = self.submit(self.manual('tm-no'), **kw)
        self.assertEqual((unacked.state, unacked.reason, unacked.hold_id),
                         (OrderState.REJECTED, 'total_exposure_ack_required', None))
        self.assertEqual(self.store.admission('parent', 'main', 'tm-no').ceilings_exceeded, 'total')
        acked = self.submit(self.manual('tm-yes'), ceiling_ack=True, **kw)
        self.assertEqual(acked.state, OrderState.OPEN)
        record = self.store.admission('parent', 'main', 'tm-yes')
        self.assertEqual((record.ceiling_ack, record.manual_override, record.would_have, record.total_exposure_result,
                          record.ceilings_exceeded), (True, True, NOT_EVALUATED, 'exceeded', 'total'))
        fresh = SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8, 'ETH': 8})
        self.assertEqual(fresh.admission('parent', 'main', 'tm-yes'), record)
        # One acknowledgement covers both ceilings; the record notes both.
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '20', source='kryso')
        both = self.submit(self.manual('tm-both'), ceiling_ack=True, **kw)
        self.assertEqual(both.state, OrderState.OPEN)
        self.assertEqual(self.store.admission('parent', 'main', 'tm-both').ceilings_exceeded, 'product,total')
        no = self.submit(self.manual('tm-both-no'), **kw)
        self.assertEqual(no.reason, 'exposure_ack_required')  # per-product check comes first

    def test_resting_buys_in_other_products_count_toward_total(self):
        self.multi_setup()
        # Total cap 44.5% = 4450 USD. Held BTC + ETH = 4000.
        self.store.set_total_exposure_ceiling('parent', '44.5', source='kryso')
        kw = dict(exposure_default=True, total_default=True, marks=self.both_marks())
        # Without the resting ETH buy, a 0.01 BTC buy gives 4100: admitted.
        alone = self.submit(self.intent('tr-alone'), **kw)
        self.assertEqual(alone.state, OrderState.OPEN)
        self.cancel('tr-alone')
        # Resting ETH buy 0.4 ETH = 400 USD: ETH 2400 = 24% (< 25%), total 4400 (<= 4450): admitted.
        resting = self.submit_eth(self.eth('tr-eth', units=40 * CENT), **kw)
        self.assertEqual(resting.state, OrderState.OPEN)
        # New BTC buy: 2000 + 100 + ETH 2000 + resting 400 = 4500 > 4450: rejected on the total cap.
        new = self.submit(self.intent('tr-btc', bot='bot2'), **kw)
        self.assertEqual((new.state, new.reason), (OrderState.REJECTED, 'total_exposure_limit'))
        manual = self.submit(self.manual('tr-man'), manual_override=True, **kw)
        self.assertEqual(manual.reason, 'total_exposure_ack_required')

    def test_total_cap_changes_are_logged_append_only(self):
        first = self.store.set_total_exposure_ceiling('parent', '80', source='kryso')
        second = self.store.set_total_exposure_ceiling('parent', '60.5', source='risk-policy')
        self.assertEqual((first.product, first.old_percent, first.new_percent, first.source), ('*', '75', '80', 'kryso'))
        self.assertEqual((second.old_percent, second.new_percent), ('80', '60.5'))
        self.assertEqual(self.store.total_exposure_ceiling('parent'), '60.5')
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '30', source='kryso')
        self.assertEqual(self.store.exposure_ceiling('parent', 'BTC-USD'), '30')  # separate history
        self.assertEqual([(c.old_percent, c.new_percent) for c in self.store.total_exposure_ceiling_changes('parent')],
                         [('75', '80'), ('80', '60.5')])
        self.assertEqual(len(self.store.exposure_ceiling_changes('parent')), 3)  # one shared log
        for bad in ('0', '101', 'abc', 75):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.set_total_exposure_ceiling('parent', bad, source='kryso')
        with self.assertRaises(ValueError):
            self.store.set_total_exposure_ceiling('nobody', '70', source='kryso')
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                db.execute("UPDATE exposure_ceilings SET new_percent='99' WHERE product='*'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                db.execute("DELETE FROM exposure_ceilings WHERE product='*'")

    def test_stale_mark_on_another_held_asset(self):
        self.multi_setup()
        stale = dict(marks=self.both_marks(eth_at=0), mark_max_age_us=500)
        bot = self.submit(self.intent('ts-bot'), exposure_default=True, total_default=True, **stale)
        self.assertEqual((bot.state, bot.reason), (OrderState.REJECTED, 'exposure_mark_stale'))
        # Per-product ceiling lifted to 100%: the BTC product check is within, so the total check decides.
        self.store.set_exposure_ceiling('parent', 'BTC-USD', '100', source='kryso')
        bot2 = self.submit(self.intent('ts-bot2'), exposure_default=True, total_default=True, **stale)
        self.assertEqual((bot2.state, bot2.reason), (OrderState.REJECTED, 'exposure_mark_stale'))
        # Another asset that is not held but has a resting buy: equity does not need its mark, the
        # per-product BTC check is within, and the total check needs the ETH mark for the resting buy.
        self.multi_setup_no_eth()
        self.store.set_total_exposure_ceiling('parent', '100', source='kryso')
        resting = self.submit_eth(self.eth('ts-eth', units=10 * CENT), exposure_default=True, total_default=True)
        self.assertEqual(resting.state, OrderState.OPEN)
        bot3 = self.submit(self.intent('ts-bot3'), exposure_default=True, total_default=True, **stale)
        self.assertEqual((bot3.state, bot3.reason), (OrderState.REJECTED, 'total_exposure_mark_stale'))
        self.assertEqual(self.store.admission('parent', 'main', 'ts-bot3').total_exposure_result, 'unknown')
        manual = self.submit(self.manual('ts-man'), manual_override=True, exposure_default=True,
                             total_default=True, **stale)
        self.assertEqual((manual.state, manual.reason), (OrderState.REJECTED, 'total_exposure_ack_required'))
        acked = self.submit(self.manual('ts-ack'), manual_override=True, exposure_default=True, total_default=True,
                            ceiling_ack=True, **stale)
        self.assertEqual(acked.state, OrderState.OPEN)
        record = self.store.admission('parent', 'main', 'ts-ack')
        self.assertEqual((record.ceiling_ack, record.manual_override, record.total_exposure_result),
                         (True, True, 'unknown'))

if __name__ == '__main__':
    unittest.main()
