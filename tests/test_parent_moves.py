import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from backend import funding_journal
from backend.allocations import BotShare
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.holds import HoldRequest, ParentHoldRequest, ParentReleaseRequest, ReleaseRequest
from backend.manual_funding import FundingRequest, Initiator, ReturnRequest
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

MANUAL = Initiator.MANUAL_USER


class ParentMoveTests(unittest.TestCase):
    """Opening 100 units; bot funded 50 and other 20 leaves parent free 30."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(100), 123))
        self.store = self.connect()
        self.original = self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open',
            opening_balances=[dict(asset='USD', amount='1.00', decimal_places=2)])))
        self.buy = Action('product', 'BTC-USD', 'limit.buy')
        actions = {Action('asset', 'USD', 'allocate'), self.buy}
        self.grants = {action: Grant(True, Instant(10), Instant(200)) for action in actions}
        self.scopes, self.profiles = {}, {}
        for bot in ('bot', 'other'):
            self.scopes[bot] = Scope('kraken_spot', 'parent', 'wallet', bot, 'key-' + bot)
            self.profiles[bot] = PaperProfile(self.scopes[bot], actions, actions, self.grants)
        self.fund('bot', 50, 'fund-bot')
        self.fund('other', 20, 'fund-other')

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2})

    def fund(self, bot, units, command, store=None):
        return (store or self.store).fund(
            FundingRequest('parent', 'main', bot, 'USD', 2, units), command_id=command,
            selected_book=('parent', 'main'), scope=self.scopes[bot], profile=self.profiles[bot], initiator=MANUAL)

    def give_back(self, command='ret', units=10, bot='bot', store=None, scope=None, actor=MANUAL, **changes):
        request = replace(ReturnRequest('parent', 'main', bot, 'USD', 2, units), **changes)
        return (store or self.store).return_to_parent(request, command_id=command, selected_book=('parent', 'main'),
                                                      scope=scope or self.scopes[bot], initiator=actor)

    def hold(self, command='h-bot', units=40, bot='bot', store=None, risk=None):
        return (store or self.store).hold(HoldRequest('parent', 'main', bot, 'USD', 2, units), command_id=command,
                                          selected_book=('parent', 'main'), scope=self.scopes[bot],
                                          profile=self.profiles[bot], action=self.buy, risk=risk)

    def parent_hold(self, command='p1', units=20, store=None, actor=MANUAL, risk=None, **changes):
        request = replace(ParentHoldRequest('parent', 'main', 'USD', 2, units), **changes)
        return (store or self.store).parent_hold(request, command_id=command, selected_book=('parent', 'main'),
                                                 initiator=actor, risk=risk)

    def parent_release(self, command='pr1', hold='p1', store=None, actor=MANUAL):
        return (store or self.store).parent_release(ParentReleaseRequest('parent', 'main', hold),
                                                    command_id=command, selected_book=('parent', 'main'),
                                                    initiator=actor)

    def state(self, store=None):
        return (store or self.connect()).allocation('parent', 'main', 'USD')

    def totals(self):
        state = self.state()
        return (state.parent_free_units, state.parent_reserved_units, state.bots, state.total_units)

    def rows(self, table):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def test_return_moves_only_bot_free_units_with_lot_provenance(self):
        self.hold()
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.give_back(units=11)
        returned = self.give_back()
        self.assertEqual(returned.event.sequence, 5)
        self.assertEqual([(p.ledger_account, p.units) for p in returned.postings],
                         [('bot:bot', -10), ('available', 10)])
        self.assertEqual(self.totals(), (40, 0, (BotShare('bot', 0, 40), BotShare('other', 20, 0)), 100))
        lots = self.connect().lots('parent', 'main', 'USD')
        source = self.original.event
        self.assertEqual([(lot.lot_id, lot.units, lot.acquired_us, lot.acquired_remainder_ns, lot.basis)
                          for lot in lots['available']],
                         [((source.stream_id, 1, 0), 40, source.processed_time_us, 123, None)])
        self.assertNotIn('bot:bot', lots)

    def test_return_is_manual_scoped_idempotent_and_survives_revocation(self):
        with self.assertRaisesRegex(ValueError, 'manual_user_required'):
            self.give_back(actor=Initiator.BOT)
        with self.assertRaisesRegex(ValueError, 'manual_user_required'):
            self.give_back(actor=Initiator.SCHEDULER)
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.give_back(scope=self.scopes['other'])
        with self.assertRaisesRegex(ValueError, 'scale_mismatch'):
            self.give_back(decimal_places=3)
        self.profiles['bot'].refresh(self.scopes['bot'], 1, {})
        first = self.give_back()
        self.clock.set_wall(WallSample(Instant(150)))
        self.assertEqual(self.give_back(store=self.connect()), first)
        for change in ({'units': 9}, {'bot': 'other'}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'command ID conflict'):
                self.give_back(**change)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.give_back('fund-bot')
        self.assertEqual(self.totals()[0], 40)

    def test_parent_hold_and_release_keep_bots_untouched(self):
        self.hold()
        held = self.parent_hold()
        self.assertEqual([(p.ledger_account, p.units) for p in held.postings],
                         [('available', -20), ('reserved', 20)])
        expected_bots = (BotShare('bot', 10, 40), BotShare('other', 20, 0))
        self.assertEqual(self.totals(), (10, 20, expected_bots, 100))
        self.assertEqual(self.state().reserved_units, 60)
        lots = self.connect().lots('parent', 'main', 'USD')
        self.assertEqual([(lot.lot_id[1:], lot.units) for lot in lots['reserved']], [((1, 0), 20)])
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.parent_release('steal', hold='h-bot')
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.store.release(ReleaseRequest('parent', 'main', 'bot', 'p1'), command_id='steal2',
                               selected_book=('parent', 'main'), scope=self.scopes['bot'])
        first = self.parent_release()
        self.assertEqual([(p.ledger_account, p.units) for p in first.postings],
                         [('reserved', -20), ('available', 20)])
        self.assertEqual(self.parent_release(store=self.connect()), first)
        with self.assertRaisesRegex(ValueError, 'hold_released'):
            self.parent_release('pr2')
        with self.assertRaisesRegex(ValueError, 'unknown_hold'):
            self.parent_release('pr3', hold='missing')
        self.assertEqual(self.totals(), (30, 0, expected_bots, 100))
        self.assertNotIn('reserved', self.connect().lots('parent', 'main', 'USD'))

    def test_parent_and_bot_holds_cannot_cross(self):
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.parent_hold(units=31)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.hold(units=51)
        for actor in (Initiator.BOT, Initiator.SCHEDULER):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, 'manual_user_required'):
                self.parent_hold(actor=actor)
        with self.assertRaisesRegex(ValueError, 'scale_mismatch'):
            self.parent_hold(decimal_places=3)
        self.parent_hold(units=30)
        self.hold(units=50)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.fund('other', 1, 'more')
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.give_back(units=1)
        self.assertEqual(self.totals(), (0, 30, (BotShare('bot', 0, 50), BotShare('other', 20, 0)), 100))
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.parent_hold('h-bot', units=1)

    def test_competing_parent_hold_and_bot_funding(self):
        def attempt(name):
            store = self.connect()
            try:
                if name == 'p':
                    return self.parent_hold('p', units=20, store=store)
                return self.fund('other', 20, 'f', store=store)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(4) as pool:
            a, b, c, d = pool.map(attempt, ['p', 'f', 'p', 'f'])
        self.assertEqual((a, b), (c, d))
        self.assertEqual([x for x in (a, b) if isinstance(x, str)], ['insufficient_free_units'])
        free, reserved, bots, total = self.totals()
        self.assertEqual((free, total), (10, 100))
        self.assertEqual(reserved + sum(bot.free_units for bot in bots), 90)

    def test_risk_hook_reads_current_state_and_rejection_rolls_back(self):
        seen = []

        def deny(request, holding, now):
            seen.append((request.units, holding.parent_free_units, holding.bot_free_units('bot'), now))
            return 'risk_denied'
        before = self.totals()
        self.give_back()
        with self.assertRaisesRegex(ValueError, 'risk_denied'):
            self.hold(units=40, risk=deny)
        with self.assertRaisesRegex(ValueError, 'risk_denied'):
            self.parent_hold(units=20, risk=deny)
        self.assertEqual(seen, [(40, 40, 40, Instant(100)), (20, 40, 40, Instant(100))])
        self.assertEqual((self.rows('holds'), self.rows('parent_events')), (0, 1))

        def broken(*_):
            raise RuntimeError('hook failed')
        with self.assertRaisesRegex(RuntimeError, 'hook failed'):
            self.hold(units=1, risk=broken)
        with self.assertRaisesRegex(ValueError, 'risk_denied'):
            self.hold(units=1, risk=lambda *_: 0)
        self.assertEqual(self.rows('holds'), 0)
        self.assertEqual(self.totals()[0], before[0] + 10)
        self.assertEqual(self.hold(risk=lambda *_: None).event.sequence, 5)
        self.assertEqual(self.parent_hold(risk=lambda *_: None).event.sequence, 6)

    def test_injected_failure_rolls_back_and_guards_parent_events(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON parent_events BEGIN SELECT RAISE(ABORT,'injected'); END")
            for action in (self.give_back, self.parent_hold):
                with self.subTest(action=action.__name__), self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                    action()
            self.assertEqual(self.totals()[:2], (30, 0))
            db.execute('DROP TRIGGER fail')
            self.assertEqual(self.parent_hold().event.sequence, 4)
            cols = 'binding,bot,asset,scale,units,received_us,processed_us,received_ns,processed_ns'
            for sql in ('DELETE FROM parent_events', "UPDATE parent_events SET units='1'",
                        f"INSERT INTO parent_events SELECT account,book,'gap',seq+3,kind,'gap',{cols} FROM parent_events",
                        f"INSERT INTO parent_events SELECT account,book,'x',5,'release','missing',{cols} FROM parent_events",
                        f"INSERT INTO parent_events SELECT account,book,'y',5,'release',hold,binding,bot,asset,scale,"
                        "'1',received_us,processed_us,received_ns,processed_ns FROM parent_events",
                        f"INSERT INTO parent_events SELECT account,book,'z',5,'return','z',{cols} FROM parent_events",
                        f"INSERT INTO holds SELECT account,book,'p1',5,'hold','p1',binding,'bot',asset,scale,units,"
                        "received_us,processed_us,received_ns,processed_ns FROM parent_events",
                        f"INSERT INTO funding SELECT account,book,'dup',4,{cols} FROM funding LIMIT 1"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def test_upgrade_real_v4_layout_preserves_events(self):
        self.hold(units=10)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TABLE IF EXISTS archives')
            db.execute('DROP TABLE IF EXISTS restores')
            db.execute('DROP TABLE IF EXISTS deletions')
            db.execute('DROP TABLE IF EXISTS order_events')
            db.execute('DROP TABLE IF EXISTS orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            for table in ('funding', 'holds', 'parent_events', 'trades'):
                db.execute(f'DROP TRIGGER IF EXISTS archived_{table}')
            db.execute('DROP TABLE cost_policies')
            db.execute('DROP TABLE trades')
            db.execute('DROP TABLE parent_events')
            for table in ('funding', 'holds'):
                db.execute(f'DROP TRIGGER next_seq_{table}')
            funding_journal.order_triggers(db, ('funding', 'holds'))
            db.execute('PRAGMA user_version=4')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(self.state(migrated).bots, (BotShare('bot', 40, 10), BotShare('other', 20, 0)))
        self.assertEqual(self.parent_hold(store=migrated).event.sequence, 5)
        self.assertEqual(self.give_back(store=migrated).event.sequence, 6)

    def test_malformed_v4_does_not_advance(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute('DROP TABLE IF EXISTS archives')
            db.execute('DROP TABLE IF EXISTS restores')
            db.execute('DROP TABLE IF EXISTS deletions')
            db.execute('DROP TABLE IF EXISTS order_events')
            db.execute('DROP TABLE IF EXISTS orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            for table in ('funding', 'holds', 'parent_events', 'trades'):
                db.execute(f'DROP TRIGGER IF EXISTS archived_{table}')
            db.execute('DROP TABLE cost_policies')
            db.execute('DROP TABLE trades')
            db.execute('DROP TABLE parent_events')
            db.execute('DROP TRIGGER prevent_DELETE_holds')
            db.execute('PRAGMA user_version=4')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (4,))
