import json
import sqlite3
import threading
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.admission import DecisionRefs, RiskDecision, RiskOutcome
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.market_evidence import (FeeTier, RateQuality, RateSource, VenueProfile)
from backend.clocks import ManualClock, WallSample
from backend.holds import ReleaseRequest
from backend.manual_funding import FundingRequest, Initiator
from backend.orders import (OrderFill, OrderIntent, OrderSide, OrderState, OrderType, TimeInForce,
                            TradingMode)
from backend.performance import CostMethod, Mark
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

MANUAL, BOT = Initiator.MANUAL_USER, Initiator.BOT
CENT = 10**6  # 0.01 BTC in satoshis
ORDER_TABLES = ('orders', 'order_events')


def opening(book='main', amount='1000.00'):
    return OpenPaperBook.model_validate(dict(
        account_id='parent', book_id=book, command_id='open-' + book,
        opening_balances=[dict(asset='USD', amount=amount, decimal_places=2)]))


class OrderLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(1000), 5))
        self.store = self.connect()
        self.store.open(opening())
        self.wide = set()
        self.buy, self.sell = (Action('product', 'BTC-USD', f'limit.{side}') for side in ('buy', 'sell'))
        actions = {Action('asset', 'USD', 'allocate'), self.buy, self.sell}
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-bot')
        self.profile = PaperProfile(self.scope, actions, actions,
                                    {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        self.store.set_cost_policy(CostMethod.FIFO, command_id='global', initiator=MANUAL)
        self.store.fund(FundingRequest('parent', 'main', 'bot', 'USD', 2, 20000), command_id='f0',
                        selected_book=('parent', 'main'), scope=self.scope, profile=self.profile,
                        initiator=MANUAL)

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})

    def intent(self, client, side='buy', units=CENT, price='10000', bot='bot', initiator=BOT,
               tif=TimeInForce.GTC, expires=None, kind=OrderType.LIMIT, mode=TradingMode.PAPER,
               book='main', base='BTC', places=8, expires_ns=None):
        return OrderIntent('parent', book, client, bot, initiator, base, places, 'USD', 2, OrderSide(side),
                           units, kind, price, tif, expires, mode, expires_ns)

    def fee_profile(self, maker='0', taker='0', currency='USD'):
        """Explicit zero-fee simulated schedule by default, so EX-01 reservation figures stay unchanged."""
        return VenueProfile('kraken_spot', 'BTC-USD', 'BTC', 'USD', 1, Instant(10), None, 'test', 'online', '0.1',
                            '0.00000001', '0.01', '0.0001', None, None, currency, (FeeTier('t', '0', maker, taker),),
                            't', RateQuality.ESTIMATE, RateSource.SIMULATED)

    def approval(self, intent, **kw):
        """EX-04 admission defaults: bot orders carry an approving risk decision and decision references;
        manual orders are explicit manual overrides. Tests of the admission rules pass admission=False."""
        if intent.bot_id is not None:
            kw.setdefault('decision', RiskDecision('rd-' + intent.client_order_id, RiskOutcome.APPROVE))
            kw.setdefault('refs', DecisionRefs('sig-' + intent.client_order_id, None,
                                               'rd-' + intent.client_order_id, 'cfg-1'))
        else:
            kw.setdefault('manual_override', True)
        kw.setdefault('fee_profile', self.fee_profile())
        kw.setdefault('marks', (Mark.parse('BTC', 'USD', '10000', Instant(1000)),))
        kw.setdefault('mark_max_age_us', 60_000_000)
        if not kw.pop('exposure_default', False) and intent.account_id not in self.wide:
            # Existing lifecycle tests are not about exposure: lift the 25% default to 100%.
            self.store.set_exposure_ceiling(intent.account_id, f'{intent.base}-{intent.quote}', '100',
                                            source='test-setup')
            self.wide.add(intent.account_id)
        return kw

    def submit(self, intent, store=None, risk=None, scope='default', admission=True, **kw):
        bot = intent.bot_id is not None
        if admission:
            kw = self.approval(intent, **kw)
        else:
            # Even without admission defaults, supply the exposure inputs the new check needs.
            kw.setdefault('marks', (Mark.parse('BTC', 'USD', '10000', Instant(1000)),))
            kw.setdefault('mark_max_age_us', 60_000_000)
            kw.setdefault('fee_profile', self.fee_profile())
            if intent.bot_id is None:
                kw.setdefault('ceiling_ack', True)  # manual warning acknowledged; funds/hook stay under test
            elif intent.account_id not in self.wide:
                self.store.set_exposure_ceiling(intent.account_id, f'{intent.base}-{intent.quote}', '100',
                                                source='test-setup')
                self.wide.add(intent.account_id)
        return (store or self.store).submit_order(
            intent, scope=(self.scope if bot else None) if scope == 'default' else scope,
            profile=self.profile if bot else None, risk=risk, **kw)

    def fill(self, client, command, units, quote, execution=None, at=1100, fee=0, store=None, book='main', ns=None):
        return (store or self.store).fill_order(
            'parent', book, client, OrderFill(execution or 'x-' + command, units, quote, fee, 'USD', Instant(at), ns),
            command_id=command)

    def cancel(self, client, command, initiator=MANUAL, bot=None, store=None, book='main'):
        return (store or self.store).cancel_order('parent', book, client, command_id=command,
                                                  initiator=initiator, bot_id=bot)

    def usd(self, store=None):
        state = (store or self.store).allocation('parent', 'main', 'USD')
        bot = next(b for b in state.bots if b.bot_id == 'bot')
        return state.parent_free_units, state.parent_reserved_units, bot.free_units, bot.reserved_units

    def count(self, table):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def test_accept_reserves_through_holds_and_persists_across_restart(self):
        receipt = self.submit(self.intent('o1'))
        self.assertEqual((receipt.state, receipt.reason, receipt.filled_units, receipt.remaining_units),
                         (OrderState.OPEN, None, 0, CENT))
        self.assertEqual((receipt.reserved_asset, receipt.reserved_units, receipt.hold_id, receipt.revision),
                         ('USD', 10000, 'o1#hold', 1))
        self.assertEqual((receipt.updated_us, receipt.updated_remainder_ns), (Instant(1000), 5))
        self.assertEqual(self.usd(), (80000, 0, 10000, 10000))
        fresh = self.connect()
        self.assertEqual(fresh.order('parent', 'main', 'o1'), receipt)
        self.assertEqual(fresh.open_orders('parent', 'main'), (receipt,))
        self.assertEqual(self.submit(self.intent('o1'), store=fresh), receipt)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.submit(self.intent('o1', price='9000'), store=fresh)
        with self.assertRaisesRegex(ValueError, 'order_hold'):
            fresh.release(ReleaseRequest('parent', 'main', 'bot', 'o1#hold'), command_id='r1',
                          selected_book=('parent', 'main'), scope=self.scope)
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'order hold'):
                db.execute("INSERT INTO holds SELECT account,book,'raw',seq+1,'release',command,binding,bot,"
                           "asset,scale,units,received_us,processed_us,received_ns,processed_ns FROM holds")
        parent = self.submit(self.intent('p1', bot=None, initiator=MANUAL))
        self.assertEqual((parent.state, parent.reserved_units), (OrderState.OPEN, 10000))
        self.assertEqual(self.usd(), (70000, 10000, 10000, 10000))
        rejected = self.submit(self.intent('s1', side='sell'))
        self.assertEqual((rejected.state, rejected.reason, rejected.hold_id), (OrderState.REJECTED,
                                                                              'insufficient_free_units', None))
        self.assertEqual(self.connect().open_orders('parent', 'main'), (receipt, parent))
        with self.assertRaisesRegex(ValueError, 'unknown_order'):
            fresh.order('parent', 'main', 'missing')

    def test_rejections_are_durable_and_unsupported_modes_never_persist(self):
        holds = self.count('holds')
        with self.assertRaisesRegex(ValueError, 'live_mode_forbidden'):
            self.submit(self.intent('live', mode=TradingMode.LIVE))
        self.assertEqual(self.count('orders'), 0)
        seen = []

        def risk(intent, holding, now):
            seen.append((intent.client_order_id, holding.asset, now))
            return 'too_big' if intent.base_units > CENT else None
        cases = (
            (self.intent('m1', kind=OrderType.MARKET, price=None), 'unsupported_time_in_force'),
            (self.intent('g1', tif=TimeInForce.GTD), 'invalid_expiry'),
            (self.intent('g2', tif=TimeInForce.GTD, expires=Instant(1000)), 'invalid_expiry'),
            (self.intent('g3', expires=Instant(5000)), 'invalid_expiry'),
            (self.intent('l1', price=None), 'limit_price_required'),
            # 1 BTC post-fill is worth 10000 USD, above even a 100% equity ceiling: exposure rejects first.
            (self.intent('big', units=CENT * 100), 'exposure_limit'),
            (self.intent('e1', base='ETH', places=18), 'unsupported_product'),
            (self.intent('b2', bot='bot2'), 'scope_mismatch'),
        )
        for intent, reason in cases:
            with self.subTest(client=intent.client_order_id):
                receipt = self.submit(intent)
                self.assertEqual((receipt.state, receipt.reason, receipt.reserved_units, receipt.revision),
                                 (OrderState.REJECTED, reason, 0, 1))
                self.assertEqual(self.submit(intent, store=self.connect()), receipt)
        # The legacy string hook stays usable for manually entered orders only (EX-04).
        risky = self.intent('r1', units=CENT * 2, bot=None, initiator=MANUAL)
        self.assertEqual(self.submit(risky, risk=risk, admission=False, fee_profile=self.fee_profile()).reason, 'too_big')
        self.assertEqual(seen, [('r1', 'USD', Instant(1000))])
        self.assertEqual(self.submit(risky, risk=risk, admission=False, fee_profile=self.fee_profile()).reason, 'too_big')
        self.assertEqual(len(seen), 1)
        # A bot order cannot use the legacy hook in place of a typed risk decision.
        self.assertEqual(self.submit(self.intent('r1b', units=CENT * 2), risk=risk, admission=False,
                                     fee_profile=self.fee_profile()).reason,
                         'risk_decision_required')

        def broken(intent, holding, now):
            raise RuntimeError('boom')
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            self.submit(self.intent('r2', bot=None, initiator=MANUAL), risk=broken, admission=False, fee_profile=self.fee_profile())
        with self.assertRaisesRegex(ValueError, 'unknown_order'):
            self.store.order('parent', 'main', 'r2')
        self.assertEqual((self.count('holds'), self.count('orders')), (holds, len(cases) + 2))
        for bad in (dict(units=0), dict(units=1.5), dict(units=True), dict(price='1e3'), dict(price=1.5),
                    dict(price='0'), dict(price='-1'), dict(client='a#b'), dict(client=' '), dict(places=-1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.intent(bad.pop('client', 'ok'), **bad)
        for intent in (self.intent('x1', initiator=MANUAL), self.intent('x2', bot=None, initiator=BOT)):
            with self.subTest(client=intent.client_order_id), self.assertRaisesRegex(ValueError, 'initiator_mismatch'):
                self.submit(intent)
        with self.assertRaisesRegex(ValueError, 'scope_required'):
            self.submit(self.intent('x3'), scope=None)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.submit(self.intent('f0'))
        self.assertEqual(self.count('orders'), len(cases) + 2)

    def test_position_attribution_uses_execution_links_not_pair_or_map_order(self):
        for client in ('one', 'two'):
            self.submit(self.intent(client, bot=None, initiator=MANUAL))
        mapping = {'two': 'other', 'one': 'first'}
        lookup = self.store.project_order_positions
        self.assertEqual(lookup('parent', 'main', mapping), {})
        self.fill('one', 'part', CENT // 2, 4500)
        self.fill('two', 'whole', CENT, 10000)
        self.fill('one', 'rest', CENT // 2, 5000)
        positions = lookup('parent', 'main', mapping)
        self.assertEqual(positions['first'].average_entry, 9500)
        self.assertEqual(positions['other'].average_entry, 10000)
        self.assertEqual([f.execution_id for f in positions['first'].fills], ['x-part', 'x-rest'])
        combined = lookup('parent', 'main', {'two': 'p', 'one': 'p'})['p']
        self.assertEqual([f.execution_id for f in combined.fills], ['x-part', 'x-whole', 'x-rest'])
        self.assertEqual(combined.average_entry, 9750)
        self.assertEqual(lookup('parent', 'main', mapping), positions)
        with self.assertRaisesRegex(ValueError, 'unknown_order'):
            lookup('parent', 'wrong', mapping)

    def test_position_replay_after_restart_omits_unmapped_and_rejects_cross_owner(self):
        self.submit(self.intent('bot-buy'))
        self.submit(self.intent('manual-buy', bot=None, initiator=MANUAL))
        self.fill('bot-buy', 'partial', CENT // 2, 4700, fee=1)
        self.cancel('bot-buy', 'cancel-rest', initiator=BOT, bot='bot')
        self.fill('manual-buy', 'other', CENT, 10000)
        lookup = self.connect().project_order_positions
        position = lookup('parent', 'main', {'bot-buy': 'p'})['p']
        self.assertEqual(position.base_units, CENT // 2)
        self.assertEqual(position.fills[0].fee_units, 1)
        with self.assertRaisesRegex(ValueError, 'position owner'):
            lookup('parent', 'main', {'bot-buy': 'p', 'manual-buy': 'p'})

    def test_lab_replays_journal_checkpoints_without_future_fills(self):
        from backend import backtest_runner as lab
        pid = self.submit(self.intent('entry')).position_id
        snapshots = []
        for command, quantity, quote in [('a', CENT // 4, 2000), ('b', 3 * CENT // 4, 7500)]:
            self.fill('entry', command, quantity, quote, fee=1)
            snapshots.append(self.store.order_positions('parent', 'main')[pid])
        for name in ('reduce', 'close'):
            self.submit(self.intent(name, side='sell', units=CENT // 2), position_id=pid)
            self.fill(name, 'fill-' + name, CENT // 2, 5100)
            snapshots.append(self.store.order_positions('parent', 'main')[pid])
        recorded = self.connect().order_positions('parent', 'main')[pid]
        trace = list(lab.replay_position(recorded))
        self.assertEqual([row.base_units for row in trace], [CENT // 4, CENT, CENT // 2, 0])
        self.assertEqual([row.average_entry for row in trace], [8000, 9500, 9500, None])
        for row, snapshot in zip(trace, snapshots, strict=True):
            self.assertEqual((row.base_units, row.average_entry, row.fill),
                             (snapshot.base_units, snapshot.average_entry, snapshot.fills[-1]))
        self.assertEqual(list(lab.replay_position(snapshots[0])), trace[:1])

    def test_base_fee_cannot_consume_units_reserved_by_another_reduction(self):
        for name in ('first', 'second'):
            receipt = self.submit(self.intent(name, bot=None, initiator=MANUAL))
            self.fill(name, 'fill-' + name, CENT, 9500)
        pid = receipt.position_id
        for name in ('sell-a', 'sell-b'):
            reduction = self.intent(name, side='sell', units=CENT // 2, bot=None, initiator=MANUAL)
            self.assertEqual(self.submit(reduction, position_id=pid).state, OrderState.OPEN)
        before = self.store.order_positions('parent', 'main')
        with self.assertRaisesRegex(ValueError, 'position_quantity_exceeded'):
            self.store.fill_order('parent', 'main', 'sell-a',
                                  OrderFill('execution', CENT // 2, 5000, 1, 'BTC', Instant(1100)),
                                  command_id='fee-fill')
        self.assertEqual(self.connect().order_positions('parent', 'main'), before)
        self.assertEqual(self.store.order('parent', 'main', 'sell-a').state, OrderState.OPEN)
        self.cancel('sell-b', 'free-headroom')
        self.store.fill_order('parent', 'main', 'sell-a',
                              OrderFill('execution', CENT // 2, 5000, 1, 'BTC', Instant(1100)),
                              command_id='fee-fill')
        self.assertEqual(self.store.order_positions('parent', 'main')[pid].base_units, CENT // 2 - 1)

    def test_explicit_exit_cancels_only_the_linked_entry_remainder(self):
        pid = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'partial', CENT // 2, 4500)
        self.submit(self.intent('other'))
        def exit_order(client, entry):
            return self.submit(self.intent(client, side='sell', units=CENT // 2),
                               position_id=pid, cancel_entry_id=entry)
        self.assertEqual(exit_order('wrong', 'other').reason, 'position_entry_mismatch')
        self.assertEqual(self.store.order('parent', 'main', 'other').state, OrderState.OPEN)
        receipt = exit_order('protect', 'entry')
        self.assertEqual(receipt.state, OrderState.OPEN)
        self.assertEqual(exit_order('protect', 'entry'), receipt)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            exit_order('protect', None)
        self.assertEqual(self.connect().order('parent', 'main', 'entry').state, OrderState.CANCELLED)
        with self.assertRaisesRegex(ValueError, 'order_terminal'):
            self.fill('entry', 'late', CENT // 2, 4500)
        self.fill('protect', 'exit', CENT // 2, 5100)
        self.assertEqual(self.connect().order_positions('parent', 'main')[pid].base_units, 0)

    def test_protective_exit_failure_rolls_back_entry_cancellation(self):
        from unittest.mock import patch
        pid = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'partial', CENT // 2, 4500)
        before = self.usd()
        sell = self.intent('protect', side='sell', units=CENT // 2)
        with patch.object(self.store, '_hold', side_effect=RuntimeError('failed exit hold')):
            with self.assertRaisesRegex(RuntimeError, 'failed exit hold'):
                self.submit(sell, position_id=pid, cancel_entry_id='entry')
        self.assertEqual(self.usd(), before)
        self.assertEqual(self.connect().order('parent', 'main', 'entry').state, OrderState.PARTIALLY_FILLED)
        self.assertEqual(self.submit(sell, position_id=pid, cancel_entry_id='entry').state, OrderState.OPEN)

    def test_unlinked_inventory_is_separate_from_a_tracked_position(self):
        from backend.performance import TradeFill
        from backend.holds import ParentHoldRequest
        book = ('parent', 'main')
        standalone = TradeFill(*book, None, 'manual', 'buy', 'BTC', 8, CENT, 'USD', 2,
                               9000, 0, 'USD', Instant(1000))
        self.store.record_trade(standalone, command_id='outside', selected_book=book)
        pid = self.submit(self.intent('entry', bot=None, initiator=MANUAL)).position_id
        self.fill('entry', 'bought', CENT, 9500)
        def sell(client, units, **kw):
            return self.submit(self.intent(client, side='sell', units=units, bot=None, initiator=MANUAL), **kw)
        self.assertEqual(sell('reduce', CENT // 2, position_id=pid).state, OrderState.OPEN)
        self.assertEqual(sell('too-many', CENT + 1).reason, 'position_required')
        self.assertEqual(sell('unlinked', CENT).state, OrderState.OPEN)
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.parent_hold(ParentHoldRequest(*book, 'BTC', 8, 1), command_id='borrow',
                                   selected_book=book, initiator=MANUAL)
        self.fill('reduce', 'linked-fill', CENT // 2, 5000)
        self.fill('unlinked', 'outside-fill', CENT, 10000)
        self.assertEqual(self.connect().order_positions(*book)[pid].base_units, CENT // 2)

    def test_direct_trade_cannot_consume_tracked_units(self):
        from backend.performance import TradeFill
        self.submit(self.intent('entry'))
        self.fill('entry', 'bought', CENT, 9500)
        trade = TradeFill('parent', 'main', 'bot', 'outside', 'sell', 'BTC', 8, CENT,
                          'USD', 2, 10000, 0, 'USD', Instant(1200))
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.record_trade(trade, command_id='outside', selected_book=('parent', 'main'))

    def test_bot_hold_and_return_cannot_take_position_inventory(self):
        from backend.holds import HoldRequest
        from backend.manual_funding import ReturnRequest
        book = ('parent', 'main')
        self.submit(self.intent('entry'))
        self.fill('entry', 'bought', CENT, 9500)
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.hold(HoldRequest(*book, 'bot', 'BTC', 8, 1), command_id='extra-hold',
                            selected_book=book, scope=self.scope, profile=self.profile, action=self.sell)
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.return_to_parent(ReturnRequest(*book, 'bot', 'BTC', 8, 1), command_id='extra-return',
                                        selected_book=book, scope=self.scope, initiator=MANUAL)

    def test_unlinked_sell_fee_cannot_spill_into_tracked_inventory(self):
        from backend.performance import TradeFill
        book = ('parent', 'main')
        trade = TradeFill(*book, None, 'loose', 'buy', 'BTC', 8, CENT, 'USD', 2, 9000, 0, 'USD', Instant(1000))
        self.store.record_trade(trade, command_id='loose-buy', selected_book=book)
        self.submit(self.intent('sell', side='sell', bot=None, initiator=MANUAL))
        pid = self.submit(self.intent('entry', bot=None, initiator=MANUAL)).position_id
        self.fill('entry', 'bought', CENT, 9500)
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.fill_order(*book, 'sell', OrderFill('fee', CENT, 10000, 1, 'BTC', Instant(1200)),
                                  command_id='sale')
        self.assertEqual(self.connect().order(*book, 'sell').state, OrderState.OPEN)
        self.fill('sell', 'sale', CENT, 10000, fee=1)
        self.assertEqual(self.store.order_positions(*book)[pid].base_units, CENT)

    def test_inventory_audit_remembers_replenished_legacy_shortage(self):
        from backend import funding_journal
        from backend.performance import TradeFill
        book = ('parent', 'main')
        pid = self.submit(self.intent('entry', bot=None, initiator=MANUAL)).position_id
        self.fill('entry', 'bought', CENT, 9500)
        # Reproduce a pre-guard spend through the real journal, not the guarded writer.
        sale = TradeFill(*book, None, 'external', 'sell', 'BTC', 8, CENT, 'USD', 2,
                         9500, 0, 'USD', Instant(1200))
        with closing(self.store._connect()) as db, db:
            now = self.clock.wall()
            tx = funding_journal.append_trade(db, self.store._journal(db, book), 'legacy', sale, now, now)
        row, = self.connect().inventory_audit(*book).rows
        self.assertEqual((row.status, row.unallocated, row.first_breach),
                         ('deficient', -CENT, tx.event.sequence))
        buy = TradeFill(*book, None, 'replacement', 'buy', 'BTC', 8, CENT, 'USD', 2,
                        9500, 0, 'USD', Instant(1100))
        restored = self.store.record_trade(buy, command_id='restore', selected_book=book)
        before = self.store.path.read_bytes()
        report = self.store.inventory_audit(*book)
        row, = report.rows
        self.assertEqual((row.status, row.unallocated, row.peak_shortage, row.candidates),
                         ('restored_unresolved', 0, CENT, (pid,)))
        self.assertEqual(row.intervals, ((tx.event.sequence, restored.event.sequence),))
        self.assertEqual(row.current_shortage, 0)
        self.assertEqual(report, self.connect().inventory_audit(*book))
        self.assertEqual(before, self.store.path.read_bytes())

    def test_reconciliation_draft_binds_simulated_reviewer_without_posting(self):
        import hashlib
        book = ('parent', 'main')
        self.submit(self.intent('old'))
        self.fill('old', 'bought', CENT, 9500)
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_remove(payload, '$[17]') WHERE client='old'")
        report = self.store.inventory_audit(*book)
        before = self.store.path.read_bytes()
        draft = self.store.preview_reconciliation(report, proposal='Leave unattributed',
                                                  reason='Original owner unknown')
        wire = draft.to_wire()
        self.assertEqual(wire['attestation'], {'kind': 'simulated', 'signature': None})
        self.assertEqual(wire['state'], 'unsigned_draft')
        body = wire['statement']
        self.assertEqual(body['reviewer']['fingerprint'], 'simulated:paper-reviewer:v1')
        self.assertEqual(body['scope'], {'mode': 'paper', 'account': 'parent', 'book': 'main'})
        self.assertEqual(body['evidence']['legacy_orders'], ['old'])
        self.assertEqual(body['evidence']['through_sequence'], str(report.through_sequence))
        self.assertEqual(body['prepared_at'], self.clock.wall().to_wire())
        self.assertEqual(wire['statement_sha256'], hashlib.sha256(draft.statement_bytes).hexdigest())
        body['reviewer']['fingerprint'] = 'forged'
        self.assertNotEqual(body, draft.to_wire()['statement'])
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store.inventory_audit(*book), report)

    def test_reconciliation_draft_rejects_stale_review_and_untrusted_identity(self):
        from dataclasses import replace
        from backend import funding_journal
        from backend.performance import TradeFill
        book = ('parent', 'main')
        self.submit(self.intent('entry', bot=None, initiator=MANUAL))
        self.fill('entry', 'buy', CENT, 9500)
        preview = self.store.preview_reconciliation
        args = dict(proposal='Investigate', reason='Check custody')
        clean = self.store.inventory_audit(*book)
        with self.assertRaisesRegex(ValueError, 'review not required'):
            preview(clean, **args)
        sale = TradeFill(*book, None, 'external', 'sell', 'BTC', 8, CENT, 'USD', 2,
                         9500, 0, 'USD', Instant(1200))
        with closing(self.store._connect()) as db, db:
            now = self.clock.wall()
            funding_journal.append_trade(db, self.store._journal(db, book), 'legacy', sale, now, now)
        reviewed = self.store.inventory_audit(*book)
        draft = preview(reviewed, **args)
        self.assertEqual(draft.to_wire()['statement']['evidence']['rows'][0]['tracked'], str(CENT))
        self.assertEqual(draft.to_wire(), self.connect().preview_reconciliation(reviewed, **args).to_wire())
        for change in (dict(proposal='Wait'), dict(reason='Other reason')):
            self.assertNotEqual(draft.to_wire()['statement_sha256'],
                                preview(reviewed, **(args | change)).to_wire()['statement_sha256'])
        for change in (dict(reason='  '), dict(proposal=None)):
            with self.assertRaises(ValueError):
                preview(reviewed, **(args | change))
        with self.assertRaises(TypeError):
            preview(reviewed, fingerprint='trusted', **args)
        with self.assertRaisesRegex(ValueError, 'stale review'):
            preview(replace(reviewed, rows=()), **args)
        buy = replace(sale, side='buy', execution_id='new')
        self.store.record_trade(buy, command_id='replacement', selected_book=book)
        with self.assertRaisesRegex(ValueError, 'stale review'):
            preview(reviewed, **args)
        restored = self.store.inventory_audit(*book)
        self.assertEqual(restored.status, 'restored_unresolved')
        self.assertNotEqual(draft.to_wire()['statement_sha256'],
                            preview(restored, **args).to_wire()['statement_sha256'])

    def test_inventory_audit_partial_sell_and_cancel_do_not_break_coverage(self):
        book = ('parent', 'main')
        pid = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'buy', CENT, 9500)
        self.submit(self.intent('exit', side='sell'), position_id=pid)
        self.fill('exit', 'part', CENT // 2, 5000)
        report = self.store.inventory_audit(*book)
        self.assertEqual(report.gaps, ())
        row, = report.rows
        self.assertEqual((row.bot, row.held, row.free, row.tracked, row.status),
                         ('bot', CENT // 2, 0, CENT // 2, 'healthy'))
        self.cancel('exit', 'release')
        row, = self.connect().inventory_audit(*book).rows
        self.assertEqual((row.held, row.free, row.status), (0, CENT // 2, 'healthy'))

    def test_inventory_audit_incomplete_fill_group_is_indeterminate(self):
        self.submit(self.intent('entry'))
        self.fill('entry', 'part', CENT // 2, 4700)
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_order_events')
            db.execute("UPDATE order_events SET execution='missing' WHERE kind='filled'")
        report = self.store.inventory_audit('parent', 'main')
        self.assertEqual(report.status, 'indeterminate')
        self.assertTrue(report.gaps)
        self.assertFalse(report.rows)

    def test_inventory_audit_does_not_upgrade_old_schema(self):
        path = self.root / 'old book.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA user_version=8')
        before = path.read_bytes()
        report = SQLiteBooks.audit_file(path, 'parent', 'main')
        self.assertEqual(report.status, 'indeterminate')
        self.assertEqual(path.read_bytes(), before)

    def test_inventory_audit_sibling_cannot_mask_overcommitted_position(self):
        first = self.submit(self.intent('first', units=CENT // 2)).position_id
        self.fill('first', 'one', CENT // 2, 4700)
        second = self.submit(self.intent('second')).position_id
        self.fill('second', 'two', CENT, 9500)
        self.submit(self.intent('exit', side='sell'), position_id=second)
        # Simulate an old misattribution: aggregate holdings still cover the sale.
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_set(payload, '$[17].position', ?, "
                       "'$[17].requested', ?) WHERE client='exit'", (first, first))
        report = self.store.inventory_audit('parent', 'main')
        self.assertEqual(report.status, 'deficient')
        row, = report.rows
        self.assertEqual((row.unallocated, row.overcommitted, row.candidates),
                         (0, CENT // 2, (first,)))
        self.cancel('exit', 'cancel')
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'restored_unresolved')

    def test_inventory_audit_missing_modern_buy_binding_is_not_a_legacy_order(self):
        self.submit(self.intent('entry'))
        self.fill('entry', 'buy', CENT, 9500)
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_set(payload, '$[17].position', NULL)")
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'indeterminate')

    def test_inventory_audit_orphan_events_and_orphan_order_holds(self):
        self.submit(self.intent('entry'))
        self.fill('entry', 'buy', CENT, 9500)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('DROP TRIGGER prevent_DELETE_orders')
            db.execute('DELETE FROM orders')
        report = self.store.inventory_audit('parent', 'main')
        self.assertEqual(report.status, 'indeterminate')
        self.assertIn('orphan event', report.gaps[0])
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TRIGGER prevent_DELETE_order_events')
            db.execute('DELETE FROM order_events')
        self.assertIn('orphan order movement', self.store.inventory_audit('parent', 'main').gaps[0])

    def test_inventory_audit_requires_both_halves_of_linked_cancel(self):
        pid = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'partial', CENT // 2, 4500)
        self.submit(self.intent('protect', side='sell', units=CENT // 2),
                    position_id=pid, cancel_entry_id='entry')
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'healthy')
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_set(payload, '$[17].cancel_entry', NULL) "
                       "WHERE client='protect'")
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'indeterminate')

    def test_inventory_audit_rejects_cross_owner_claim_even_if_totals_fit(self):
        parent = self.submit(self.intent('parent-buy', bot=None, initiator=MANUAL)).position_id
        self.fill('parent-buy', 'parent-fill', CENT, 9500)
        bot = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'buy', CENT, 9500)
        self.submit(self.intent('exit', side='sell'), position_id=bot)
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_set(payload, '$[17].position', ?, "
                       "'$[17].requested', ?) WHERE client='exit'", (parent, parent))
        self.assertEqual(self.store.inventory_audit('parent', 'main').status, 'indeterminate')

    def test_inventory_audit_mixed_legacy_and_managed_fills_are_visible(self):
        for client in ('old', 'new'):
            self.submit(self.intent(client, bot=None, initiator=MANUAL))
            self.fill(client, 'buy-' + client, CENT, 9500)
        with closing(self.store._connect()) as db, db:
            db.execute('DROP TRIGGER prevent_UPDATE_orders')
            db.execute("UPDATE orders SET payload=json_remove(payload, '$[17]') WHERE client='old'")
        report = self.connect().inventory_audit('parent', 'main')
        self.assertEqual(report.status, 'partial_history')
        self.assertEqual(report.legacy_orders, ('old',))
        row, = report.rows
        self.assertEqual((row.tracked, row.free, row.unallocated), (CENT, 2 * CENT, CENT))
        self.assertTrue(report.needs_review)

    def test_inventory_audit_review_separates_simultaneous_owner_shortages(self):
        from backend import funding_journal
        from backend.performance import TradeFill
        book = ('parent', 'main')
        for label, owner, actor in [('a', None, MANUAL), ('b', 'bot', BOT)]:
            self.submit(self.intent(label, bot=owner, initiator=actor))
            self.fill(label, 'buy-' + label, CENT, 9500)
            trade = TradeFill(*book, owner, 'sale-' + label, 'sell', 'BTC', 8, CENT, 'USD', 2,
                              9700, 0, 'USD', Instant(1200))
            with closing(self.store._connect()) as db, db:
                now = self.clock.wall()
                funding_journal.append_trade(db, self.store._journal(db, book), 'old-' + label, trade, now, now)
        report = self.connect().inventory_audit(*book)
        self.assertTrue(report.needs_review)
        self.assertEqual({(r.bot, r.asset, r.candidates, r.current_shortage) for r in report.rows},
                         {(None, 'BTC', ('pos:a',), CENT), ('bot', 'BTC', ('pos:b',), CENT)})
        self.assertEqual(report.through_sequence, max(r.first_breach for r in report.rows))

    def test_inventory_review_preview_only_for_current_local_evidence(self):
        from fastapi.testclient import TestClient
        from run import create_app
        from backend import funding_journal
        from backend.performance import TradeFill
        book = ('parent', 'main')
        app = create_app(books=self.store, selected_book=book, inventory_review=True)
        client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5000))
        url = '/api/v1/inventory/paper'
        def preview(**extra):
            return client.post(url + '/preview', json={**body, **extra})
        self.submit(self.intent('entry', bot=None, initiator=MANUAL))
        self.fill('entry', 'buy', CENT, 9500)
        body = {'snapshot': client.get(url).json()['snapshot'], 'reason': 'Check source of sale'}
        self.assertEqual(preview().status_code, 409)
        sale = TradeFill(*book, None, 'external', 'sell', 'BTC', 8, CENT, 'USD', 2, 9500, 0, 'USD', Instant(1200))
        with closing(self.store._connect()) as db, db:
            now = self.clock.wall()
            funding_journal.append_trade(db, self.store._journal(db, book), 'legacy', sale, now, now)
        self.assertEqual(preview().status_code, 409)
        body['snapshot'] = client.get(url).json()['snapshot']
        before = self.store.inventory_audit(*book)
        for extra in ({'proposal': 'override'}, {'reviewer': 'owner'}, {'reason': ' '}, {'book': 'other'}):
            self.assertEqual(preview(**extra).status_code, 422)
        result = preview()
        self.assertEqual(result.headers['cache-control'], 'no-store')
        draft = result.json()
        self.assertEqual(draft['state'], 'unsigned_draft')
        self.assertIsNone(draft['attestation']['signature'])
        self.assertEqual(draft['statement']['proposal'], 'Investigate inventory discrepancy')
        self.assertEqual(draft['statement']['reviewer']['fingerprint'], 'simulated:paper-reviewer:v1')
        self.assertEqual(before, self.store.inventory_audit(*book))
        restarted = create_app(books=self.store, selected_book=book, inventory_review=True)
        other = TestClient(restarted, base_url='http://127.0.0.1', client=('127.0.0.1', 5000))
        self.assertEqual(other.post(url + '/preview', json=body).status_code, 409)
        self.store.open(opening().model_copy(update={'account_id': 'second', 'command_id': 'open-second'}))
        app.state.selected_book = ('second', 'main')
        self.assertEqual(preview().status_code, 409)
        second = client.get(url).json()
        self.assertEqual((second['account'], second['rows']), ('second', []))
        app.state.selected_book = book
        app.state.inventory_review = False
        self.assertEqual(preview().status_code, 403)

    def test_inventory_review_reads_only_explicit_local_selected_snapshot(self):
        from fastapi.testclient import TestClient
        from run import create_app
        url = '/api/v1/inventory/paper'
        def local(app):
            return TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5000))

        self.assertEqual(local(create_app()).get(url).json()['status'], 'unselected')
        self.assertEqual(local(create_app(books=self.store, selected_book=('parent', 'main'))).get(url).status_code, 403)
        app = create_app(books=self.store, selected_book=('parent', 'main'), inventory_review=True)
        self.assertEqual(TestClient(app).get(url).status_code, 403)
        client = local(app)
        self.assertEqual(client.get(url + '?book=other').status_code, 400)
        for verb in ('POST', 'PUT', 'PATCH', 'DELETE'):
            self.assertEqual(client.request(verb, url).status_code, 405)
        self.assertEqual(client.get(url).json()['status'], 'no_linked_inventory')
        pid = self.submit(self.intent('entry')).position_id
        self.fill('entry', 'buy', CENT, 9500)
        self.submit(self.intent('sell', side='sell', units=CENT // 2), position_id=pid)
        before = self.store.path.read_bytes()
        response = client.get(url)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        body = response.json()
        self.assertEqual((body['status'], body['account'], body['book']), ('healthy', 'parent', 'main'))
        self.assertIsInstance(body['through_sequence'], str)
        row, = body['rows']
        self.assertEqual((row['bot'], row['asset'], row['places'], row['tracked'], row['held'],
                          row['free'], row['unallocated']), ('bot', 'BTC', 8, str(CENT), str(CENT // 2),
                                                            str(CENT // 2), '0'))
        self.assertEqual(before, self.store.path.read_bytes())
        self.assertEqual(local(create_app()).get(url).json()['status'], 'unselected')

    def test_inventory_review_discards_changed_selection_and_masks_read_errors(self):
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from run import create_app
        url = '/api/v1/inventory/paper'
        app = create_app(books=self.store, selected_book=('parent', 'main'), inventory_review=True)
        client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5000))
        for headers in ({'Host': 'external.example'}, {'X-Forwarded-For': '127.0.0.1'},
                        {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(client.get(url, headers=headers).status_code, 403)
        real = self.store.inventory_audit

        def switch(*book):
            result = real(*book)
            app.state.selected_book = ('other', 'changed')
            return result

        with patch.object(self.store, 'inventory_audit', side_effect=switch):
            result = client.get(url)
            self.assertEqual(result.status_code, 409)
            self.assertNotIn('parent', result.text)
        with patch.object(self.store, 'inventory_audit', side_effect=sqlite3.OperationalError('private path')):
            result = client.get(url)
            self.assertEqual(result.status_code, 503)
            self.assertNotIn('private path', result.text)

    def test_parent_cannot_allocate_tracked_inventory_to_bot(self):
        self.submit(self.intent('entry', bot=None, initiator=MANUAL))
        self.fill('entry', 'bought', CENT, 9500)
        action = Action('asset', 'BTC', 'allocate')
        profile = PaperProfile(self.scope, {action}, {action}, {action: Grant(True, Instant(10), Instant(10**9))})
        with self.assertRaisesRegex(ValueError, 'position_required'):
            self.store.fund(FundingRequest('parent', 'main', 'bot', 'BTC', 8, 1), command_id='extra-fund',
                            selected_book=('parent', 'main'), scope=self.scope, profile=profile, initiator=MANUAL)

    def test_durable_position_before_fill_and_restart_without_mapping(self):
        first = self.submit(self.intent('entry'))
        pid = first.position_id
        self.assertTrue(pid)
        self.assertEqual(self.submit(self.intent('entry')).position_id, pid)
        self.assertEqual(self.store.order_positions('parent', 'main'), {})
        self.fill('entry', 'part', CENT // 2, 4500)
        self.fill('entry', 'rest', CENT // 2, 5000)
        self.assertEqual(self.connect().order_positions('parent', 'main')[pid].average_entry, 9500)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.submit(self.intent('entry'), position_id=pid)
        self.assertEqual(self.submit(self.intent('missing', side='sell')).reason, 'position_required')
        sell = self.submit(self.intent('exit', side='sell'), position_id=pid)
        self.assertEqual(sell.position_id, pid)
        self.fill('exit', 'sold', CENT, 10000)
        self.assertEqual(self.connect().order_positions('parent', 'main')[pid].base_units, 0)
        self.assertEqual(self.submit(self.intent('reuse'), position_id=pid).reason, 'position_not_open')

    def test_explicit_position_reference_is_scoped_and_does_not_enable_bot_adds(self):
        pid = self.submit(self.intent('b')).position_id
        self.fill('b', 'buy', CENT, 9000)
        self.assertEqual(self.submit(self.intent('add'), position_id=pid).reason, 'position_add_disabled')
        manual = self.intent('mine', bot=None, initiator=MANUAL)
        self.assertEqual(self.submit(manual, position_id=pid).reason, 'position_not_open')
        self.assertIsNone(self.store.order('parent', 'main', 'mine').position_id)

    def test_pending_reductions_cannot_spend_another_positions_units(self):
        ids = []
        for client in ('a', 'b'):
            ids.append(self.submit(self.intent(client, bot=None, initiator=MANUAL)).position_id)
            self.fill(client, 'fill-' + client, CENT, 9000)
        self.assertNotEqual(*ids)
        def reduce(client):
            return self.submit(self.intent(client, side='sell', units=CENT * 3 // 4,
                                           bot=None, initiator=MANUAL), position_id=ids[0])
        self.assertEqual(reduce('first').state, OrderState.OPEN)
        self.assertEqual(reduce('overlap').reason, 'position_quantity_exceeded')
        self.cancel('first', 'cancel')
        self.assertEqual(reduce('retry').state, OrderState.OPEN)
        self.fill('retry', 'sold', CENT * 3 // 4, 7500)
        positions = self.connect().order_positions('parent', 'main')
        self.assertEqual([positions[p].base_units for p in ids], [CENT // 4, CENT])

    def test_cancel_entry_remainder_before_reducing_and_legacy_has_no_link(self):
        intent = self.intent('entry')
        self.assertEqual(self.store._position_binding(intent.payload()), (None, None))
        pid = self.submit(intent).position_id
        self.fill('entry', 'partial', CENT // 2, 4500)
        def exit_half(client):
            return self.submit(self.intent(client, side='sell', units=CENT // 2), position_id=pid)
        self.assertEqual(exit_half('early').reason, 'position_entry_pending')
        self.cancel('entry', 'cancel', initiator=BOT, bot='bot')
        self.assertEqual(exit_half('later').position_id, pid)

    def test_partial_then_full_fill_moves_reservation_and_records_trades(self):
        self.submit(self.intent('o1'))
        with self.assertRaisesRegex(ValueError, 'fill_before_order'):
            self.fill('o1', 'early', 100, 1, at=900)
        part = self.fill('o1', 'fill-1', 4 * CENT // 10, 3990)
        self.assertEqual((part.state, part.filled_units, part.remaining_units, part.reserved_units, part.hold_id,
                          part.revision), (OrderState.PARTIALLY_FILLED, 4 * CENT // 10, 6 * CENT // 10, 6000,
                                           'fill-1#hold', 2))
        self.assertEqual(self.usd(), (80000, 0, 20000 - 3990 - 6000, 6000))
        lots = self.store.lots('parent', 'main', 'BTC')['bot:bot']
        self.assertEqual(([lot.units for lot in lots], [lot.basis for lot in lots]), ([4 * CENT // 10], [Fraction(3990)]))
        self.assertEqual(self.fill('o1', 'fill-1', 4 * CENT // 10, 3990, store=self.connect()), part)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.fill('o1', 'fill-1', 4 * CENT // 10, 3980)
        with self.assertRaisesRegex(ValueError, 'overfill'):
            self.fill('o1', 'fill-x', CENT, 10000)
        with self.assertRaisesRegex(ValueError, 'limit_violated'):
            self.fill('o1', 'fill-y', 1000, 11)
        with self.assertRaisesRegex(ValueError, 'execution ID conflict'):
            self.fill('o1', 'fill-z', 1000, 10, execution='x-fill-1')
        full = self.fill('o1', 'fill-2', 6 * CENT // 10, 6000, store=self.connect())
        self.assertEqual((full.state, full.remaining_units, full.reserved_units, full.hold_id, full.revision),
                         (OrderState.FILLED, 0, 0, None, 3))
        self.assertEqual(self.usd(), (80000, 0, 20000 - 3990 - 6000, 0))
        self.assertEqual([e.kind for e in self.store.order_events('parent', 'main', 'o1')],
                         ['accepted', 'filled', 'filled'])
        with self.assertRaisesRegex(ValueError, 'order_terminal'):
            self.fill('o1', 'fill-3', 100, 1)
        self.assertEqual(self.connect().order('parent', 'main', 'o1'), full)
        self.assertEqual(self.connect().open_orders('parent', 'main'), ())
        sell = self.submit(self.intent('s1', side='sell', units=CENT // 2), position_id=full.position_id)
        self.assertEqual((sell.reserved_asset, sell.reserved_units), ('BTC', CENT // 2))
        with self.assertRaisesRegex(ValueError, 'limit_violated'):
            self.fill('s1', 'sell-low', CENT // 2, 4999)
        sold = self.fill('s1', 'sell-1', CENT // 2, 5001)
        self.assertEqual((sold.state, sold.reserved_units), (OrderState.FILLED, 0))
        self.assertEqual(self.usd()[2], 20000 - 3990 - 6000 + 5001)

    def test_cancel_releases_remainder_and_is_idempotent(self):
        self.submit(self.intent('o1'))
        self.fill('o1', 'fill-1', 4 * CENT // 10, 3990)
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.cancel('o1', 'c0', initiator=BOT, bot='bot2')
        cancelled = self.cancel('o1', 'c1', initiator=BOT, bot='bot')
        self.assertEqual((cancelled.state, cancelled.filled_units, cancelled.reserved_units, cancelled.hold_id),
                         (OrderState.CANCELLED, 4 * CENT // 10, 0, None))
        self.assertEqual(self.usd(), (80000, 0, 20000 - 3990, 0))
        fresh = self.connect()
        self.assertEqual(self.cancel('o1', 'c1', initiator=BOT, bot='bot', store=fresh), cancelled)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.cancel('o1', 'c1', store=fresh)
        with self.assertRaisesRegex(ValueError, 'order_terminal'):
            self.cancel('o1', 'c2', store=fresh)
        with self.assertRaisesRegex(ValueError, 'unknown_order'):
            self.cancel('missing', 'c3', store=fresh)
        self.submit(self.intent('p1', bot=None, initiator=MANUAL))
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.cancel('p1', 'c4', initiator=BOT, bot='bot')
        self.assertEqual(self.cancel('p1', 'c5').state, OrderState.CANCELLED)
        self.submit(self.intent('o2'))
        self.assertEqual(self.cancel('o2', 'c6').state, OrderState.CANCELLED)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.cancel('o2', 'c5')
        self.assertEqual(self.usd(), (80000, 0, 20000 - 3990, 0))
        self.assertEqual([e.kind for e in fresh.order_events('parent', 'main', 'o1')],
                         ['accepted', 'filled', 'cancelled'])

    def test_expiry_releases_gtd_orders_only_after_their_time(self):
        gtd = self.submit(self.intent('g1', tif=TimeInForce.GTD, expires=Instant(2000)))
        self.submit(self.intent('g2', tif=TimeInForce.GTC, units=CENT // 2))
        self.clock.set_wall(WallSample(Instant(1500)))
        self.assertEqual(self.store.expire_orders('parent', 'main', as_of=Instant(1500), command_id='sweep-0'), ())
        self.clock.set_wall(WallSample(Instant(2500)))
        with self.assertRaisesRegex(ValueError, 'expiry_in_future'):
            self.store.expire_orders('parent', 'main', as_of=Instant(3000), command_id='sweep-1')
        with self.assertRaisesRegex(ValueError, 'order_expired'):
            self.fill('g1', 'late', 100, 1, at=2000)
        expired = self.store.expire_orders('parent', 'main', as_of=Instant(2000), command_id='sweep-1')
        self.assertEqual([(r.client_order_id, r.state, r.reserved_units) for r in expired],
                         [('g1', OrderState.EXPIRED, 0)])
        self.assertEqual(self.connect().expire_orders('parent', 'main', as_of=Instant(2000), command_id='sweep-1'),
                         expired)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.store.expire_orders('parent', 'main', as_of=Instant(2100), command_id='sweep-1')
        self.assertEqual([r.client_order_id for r in self.store.open_orders('parent', 'main')], ['g2'])
        self.assertEqual(self.usd(), (80000, 0, 15000, 5000))
        with self.assertRaisesRegex(ValueError, 'order_terminal'):
            self.cancel('g1', 'c1')
        self.assertEqual(gtd.state, OrderState.OPEN)

    def test_cancel_racing_fill_is_serialized(self):
        outcomes = set()
        for n in range(6):
            client = f'race{n}'
            self.submit(self.intent(client, units=CENT // 10))
            barrier, results = threading.Barrier(2), {}

            def run(name, action):
                barrier.wait()
                try:
                    results[name] = action()
                except ValueError as error:
                    results[name] = str(error)
            threads = [threading.Thread(target=run, args=('cancel', lambda: self.cancel(client, f'rc{n}', store=self.connect()))),
                       threading.Thread(target=run, args=('fill', lambda: self.fill(client, f'rf{n}', CENT // 10, 1000,
                                                                                    store=self.connect())))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            final = self.store.order('parent', 'main', client)
            if final.state is OrderState.CANCELLED:
                self.assertEqual((results['fill'], final.filled_units), ('order_terminal', 0))
            else:
                self.assertEqual((final.state, results['cancel']), (OrderState.FILLED, 'order_terminal'))
            outcomes.add(final.state)
            self.assertEqual(final.reserved_units, 0)
        filled = sum(1 for n in range(6) if self.store.order('parent', 'main', f'race{n}').state is OrderState.FILLED)
        self.assertEqual(self.usd(), (80000, 0, 20000 - 1000 * filled, 0))
        self.assertTrue(outcomes <= {OrderState.CANCELLED, OrderState.FILLED})

    def test_open_orders_block_archive_and_archived_books_reject_orders(self):
        self.submit(self.intent('o1'))
        with self.assertRaisesRegex(ValueError, 'open_orders'):
            self.store.archive('parent', 'main', command_id='reset', initiator=MANUAL)
        self.cancel('o1', 'c1')
        self.store.archive('parent', 'main', command_id='reset', initiator=MANUAL)
        before = self.count('orders')
        for attempt in (lambda: self.submit(self.intent('o2')), lambda: self.cancel('o1', 'c2'),
                        lambda: self.fill('o1', 'f1', 100, 1)):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(ValueError, 'book_archived'):
                attempt()
        self.assertEqual(self.count('orders'), before)
        self.assertEqual(self.store.order('parent', 'main', 'o1').state, OrderState.CANCELLED)
        self.store.restore('parent', 'main', command_id='undo', initiator=MANUAL)
        self.assertEqual(self.submit(self.intent('o3')).state, OrderState.OPEN)
        with closing(sqlite3.connect(self.store.path)) as db:
            for sql in ("DELETE FROM orders", "UPDATE order_events SET reason='x'", 'DELETE FROM order_events',
                        "INSERT INTO order_events SELECT account,book,client,revision+1,'filled','raw',NULL,'0',NULL,"
                        "NULL,binding,0,0 FROM order_events WHERE client='o1' AND revision=2"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
        self.cancel('o3', 'c3')
        self.store.archive('parent', 'main', command_id='reset-2', initiator=MANUAL)
        warning = self.store.deletion_warning('parent', 'main')
        self.assertIn('has_orders', warning.warnings)
        self.assertNotIn('pending_orders', warning.warnings)
        target = self.root / 'export.json'
        self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                  confirmation=warning.token, export_path=target)
        document = json.loads(target.read_text())
        self.assertEqual([row['client'] for row in document['tables']['orders']], ['o1', 'o3'])
        self.assertEqual(len(document['tables']['order_events']), 4)
        self.assertEqual((self.count('orders'), self.count('order_events')), (0, 0))
        with self.assertRaisesRegex(ValueError, 'book_deleted'):
            self.submit(self.intent('o4'))

    def test_upgrade_v8_to_v9_and_damaged_v8(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            for table in ('order_events', 'orders'):
                db.execute(f'DROP TABLE {table}')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            db.execute('PRAGMA user_version=8')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(self.usd(migrated), (80000, 0, 20000, 0))
        self.assertEqual(self.submit(self.intent('o1'), store=migrated).state, OrderState.OPEN)
        self.cancel('o1', 'c1', store=migrated)
        with closing(sqlite3.connect(self.store.path)) as db:
            for table in ('order_events', 'orders'):
                db.execute(f'DROP TABLE {table}')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            db.execute('DROP TRIGGER deletion_export')
            db.execute('PRAGMA user_version=8')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (8,))

    def test_same_microsecond_fill_ordering_never_fabricates_zero_nanoseconds(self):
        # A Kraken fill at 1000 us + 200 ns, like the TIME-05 fixture, against a local submit at 1000 us + 150 ns.
        self.clock.set_wall(WallSample(Instant(1000), 150))
        for client in ('k1', 'k2', 'k3', 'k4'):
            self.submit(self.intent(client, units=CENT // 5))
        self.assertEqual(self.store.order('parent', 'main', 'k1').updated_remainder_ns, 150)
        accepted = self.fill('k1', 'f-200', CENT // 10, 1000, at=1000, ns=200)
        self.assertEqual((accepted.state, accepted.filled_units), (OrderState.PARTIALLY_FILLED, CENT // 10))
        self.assertEqual(self.fill('k1', 'f-150', CENT // 10, 1000, at=1000, ns=150).filled_units, CENT // 5)
        with self.assertRaisesRegex(ValueError, 'fill_before_order'):
            self.fill('k2', 'f-100', CENT // 10, 1000, at=1000, ns=100)
        with self.assertRaisesRegex(ValueError, 'fill_before_order'):
            self.fill('k2', 'f-999us', CENT // 10, 1000, at=999, ns=999)
        with self.assertRaisesRegex(ValueError, 'fill_before_order'):
            self.fill('k2', 'f-999us-coarse', CENT // 10, 1000, at=999)
        coarse = self.fill('k3', 'f-coarse', CENT // 10, 1000, at=1000)
        self.assertEqual(coarse.filled_units, CENT // 10)
        self.assertEqual(self.fill('k4', 'f-next-us', CENT // 10, 1000, at=1001, ns=0).filled_units, CENT // 10)
        self.assertEqual(self.fill('k3', 'f-coarse', CENT // 10, 1000, at=1000, store=self.connect()), coarse)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.fill('k3', 'f-coarse', CENT // 10, 1000, at=1000, ns=0)
        with self.assertRaises(ValueError):
            OrderFill('x', 1, 1, 0, 'USD', Instant(1000), 1000)

    def test_gtd_expiry_compares_exact_pairs_and_floors_when_unknown(self):
        for bad in (dict(expires=None, expires_ns=5), dict(expires=Instant(2000), expires_ns=1000),
                    dict(expires=Instant(2000), expires_ns=-1), dict(expires=Instant(2000), expires_ns=True),
                    dict(expires=Instant(2000), expires_ns='5')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.intent('bad', tif=TimeInForce.GTD, **bad)
        # Submit-time validity: expiry must be after now = 1000 us + 5 ns.
        for ns, reason in ((100, None), (6, None), (5, 'invalid_expiry'), (4, 'invalid_expiry'),
                           (None, 'invalid_expiry')):
            receipt = self.submit(self.intent(f'v{ns}', units=CENT // 5, tif=TimeInForce.GTD, expires=Instant(1000),
                                              expires_ns=ns))
            self.assertEqual(receipt.reason, reason, ns)
            if reason is None:
                self.assertEqual(receipt.state, OrderState.OPEN)
                self.cancel(f'v{ns}', f'cv{ns}')
        for client in ('g1', 'g2', 'g3', 'g4'):
            self.submit(self.intent(client, units=CENT // 5, tif=TimeInForce.GTD, expires=Instant(2000), expires_ns=200))
        self.submit(self.intent('gz', units=CENT // 5, tif=TimeInForce.GTD, expires=Instant(2000)))
        self.clock.set_wall(WallSample(Instant(1500)))
        self.assertEqual(self.fill('g1', 'fa', CENT // 10, 1000, at=2000, ns=199).filled_units, CENT // 10)
        for client, ns in (('g2', 200), ('g3', 201), ('g3', None)):
            with self.subTest(ns=ns), self.assertRaisesRegex(ValueError, 'order_expired'):
                self.fill(client, f'fb-{client}-{ns}', CENT // 10, 1000, at=2000, ns=ns)
        with self.assertRaisesRegex(ValueError, 'order_expired'):
            self.fill('gz', 'fz', CENT // 10, 1000, at=2000, ns=0)
        self.assertEqual(self.fill('g4', 'fc', CENT // 10, 1000, at=1999, ns=999).filled_units, CENT // 10)
        self.clock.set_wall(WallSample(Instant(2000), 500))
        with self.assertRaisesRegex(ValueError, 'expiry_in_future'):
            self.store.expire_orders('parent', 'main', as_of=Instant(2000), as_of_remainder_ns=501, command_id='s0')
        with self.assertRaises(ValueError):
            self.store.expire_orders('parent', 'main', as_of=Instant(2000), as_of_remainder_ns=1000, command_id='s0')
        # 'gz' has unknown expiry precision, so its floor microsecond decides: due; the 200 ns orders are not.
        first = self.store.expire_orders('parent', 'main', as_of=Instant(2000), as_of_remainder_ns=199,
                                         command_id='sweep-199')
        self.assertEqual([r.client_order_id for r in first], ['gz'])
        self.assertEqual(self.store.expire_orders('parent', 'main', as_of=Instant(1999), as_of_remainder_ns=999,
                                                  command_id='sweep-early'), ())
        swept = self.store.expire_orders('parent', 'main', as_of=Instant(2000), as_of_remainder_ns=200,
                                         command_id='sweep-200')
        self.assertEqual([r.client_order_id for r in swept], ['g1', 'g2', 'g3', 'g4'])
        self.assertEqual(self.connect().expire_orders('parent', 'main', as_of=Instant(2000), as_of_remainder_ns=200,
                                                      command_id='sweep-200'), swept)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.store.expire_orders('parent', 'main', as_of=Instant(2000), command_id='sweep-200')
        # Unknown as_of precision compares floor microseconds: same microsecond is due.
        self.assertEqual(self.store.expire_orders('parent', 'main', as_of=Instant(2000), command_id='sweep-coarse'), ())
        self.clock.set_wall(WallSample(Instant(3000), 900))
        self.submit(self.intent('h1', units=CENT // 5, tif=TimeInForce.GTD, expires=Instant(3001), expires_ns=200))
        self.clock.set_wall(WallSample(Instant(3001), 100))
        known = self.store.expire_orders('parent', 'main', as_of=Instant(3001), as_of_remainder_ns=100,
                                         command_id='sweep-known')
        self.assertEqual(known, ())
        floor = self.store.expire_orders('parent', 'main', as_of=Instant(3001), command_id='sweep-floor')
        self.assertEqual([r.client_order_id for r in floor], ['h1'])
        self.assertEqual(self.usd(), (80000, 0, 20000 - 2 * 1000, 0))
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT expires_us,expires_ns FROM orders WHERE client IN ('g1','gz','h1') "
                                        "ORDER BY rowid").fetchall(), [(2000, 200), (2000, None), (3001, 200)])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO orders SELECT account,book,'raw',bot,initiator,payload,binding,side,base,"
                           "base_scale,quote,quote_scale,units,limit_price,tif,NULL,1000,submitted_us,submitted_ns "
                           "FROM orders WHERE client='g1'")