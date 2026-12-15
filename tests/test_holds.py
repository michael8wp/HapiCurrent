import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.allocations import BotShare
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.holds import HoldRequest, ReleaseRequest
from backend.manual_funding import FundingRequest, Initiator
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook


class HoldJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(100), 123))
        self.store = self.connect()
        self.opening = OpenPaperBook.model_validate(dict(
            account_id='parent', book_id='main', command_id='open',
            opening_balances=[dict(asset='USD', amount='1.00', decimal_places=2)]))
        self.original = self.store.open(self.opening)
        self.grant = Grant(True, Instant(10), Instant(200))
        self.buy = Action('product', 'BTC-USD', 'limit.buy')
        actions = {Action('asset', 'USD', 'allocate'), self.buy}
        self.grants = {action: self.grant for action in actions}
        self.scopes, self.profiles = {}, {}
        for bot in ('bot', 'other'):
            self.scopes[bot] = Scope('kraken_spot', 'parent', 'wallet', bot, 'key-' + bot)
            self.profiles[bot] = PaperProfile(self.scopes[bot], actions, actions, self.grants)
        self.fund('bot', 60, 'fund-bot')
        self.fund('other', 30, 'fund-other')

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2})

    def fund(self, bot, units, command, store=None):
        return (store or self.store).fund(
            FundingRequest('parent', 'main', bot, 'USD', 2, units), command_id=command,
            selected_book=('parent', 'main'), scope=self.scopes[bot], profile=self.profiles[bot],
            initiator=Initiator.MANUAL_USER)

    def hold(self, command='h1', units=40, bot='bot', store=None, scope=None, **changes):
        request = replace(HoldRequest('parent', 'main', bot, 'USD', 2, units), **changes)
        return (store or self.store).hold(request, command_id=command, selected_book=('parent', 'main'),
                                          scope=scope or self.scopes[bot], profile=self.profiles[bot],
                                          action=self.buy)

    def release(self, command='r1', hold='h1', bot='bot', store=None):
        return (store or self.store).release(ReleaseRequest('parent', 'main', bot, hold), command_id=command,
                                             selected_book=('parent', 'main'), scope=self.scopes[bot])

    def state(self, store=None):
        return (store or self.connect()).allocation('parent', 'main', 'USD')

    def test_hold_and_release_conserve_parent_and_bot_totals(self):
        held = self.hold()
        self.assertEqual(held.event.sequence, 4)
        self.assertEqual([(p.ledger_account, p.units) for p in held.postings],
                         [('bot:bot', -40), ('held:bot', 40)])
        state = self.state()
        self.assertEqual((state.parent_free_units, state.reserved_units, state.allocated_units,
                          state.total_units), (10, 40, 90, 100))
        self.assertEqual(state.bots, (BotShare('bot', 20, 40), BotShare('other', 30, 0)))
        released = self.release()
        self.assertEqual(released.event.sequence, 5)
        self.assertEqual([(p.ledger_account, p.units) for p in released.postings],
                         [('held:bot', -40), ('bot:bot', 40)])
        state = self.state()
        self.assertEqual((state.parent_free_units, state.bot_free_units('bot'), state.reserved_units,
                          state.total_units), (10, 60, 0, 100))

    def test_lot_provenance_survives_funding_hold_and_release(self):
        self.hold()
        lots = self.connect().lots('parent', 'main', 'USD')
        self.assertEqual({ledger: sum(lot.units for lot in rows) for ledger, rows in lots.items()},
                         {'available': 10, 'bot:bot': 20, 'bot:other': 30, 'held:bot': 40})
        source = self.original.event
        for rows in lots.values():
            for lot in rows:
                self.assertEqual((lot.lot_id, lot.acquired_us, lot.acquired_remainder_ns, lot.basis),
                                 ((source.stream_id, 1, 0), source.processed_time_us, 123, None))
        self.release()
        lots = self.connect().lots('parent', 'main', 'USD')
        self.assertNotIn('held:bot', lots)
        self.assertEqual([lot.units for lot in lots['bot:bot']], [60])

    def test_competing_holds_cannot_overspend_one_bot(self):
        def attempt(command):
            try:
                return self.hold(command, store=self.connect())
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(4) as pool:
            a, b, c, d = pool.map(attempt, ['a', 'b', 'a', 'b'])
        self.assertEqual((a, b), (c, d))
        self.assertEqual([x for x in (a, b) if isinstance(x, str)], ['insufficient_free_units'])
        self.assertEqual(self.state().bots[0], BotShare('bot', 20, 40))

    def test_no_cross_bot_spending_or_release(self):
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.hold('o0', units=31, bot='other')
        self.assertEqual(self.hold('o1', units=30, bot='other').event.sequence, 4)
        self.hold()
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.release('steal', hold='h1', bot='other')
        with self.assertRaisesRegex(ValueError, 'scope_mismatch'):
            self.hold('x', scope=self.scopes['other'])
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.hold('y', units=21)
        state = self.state()
        self.assertEqual((state.parent_free_units, state.bots),
                         (10, (BotShare('bot', 20, 40), BotShare('other', 0, 30))))

    def test_holds_restrict_owner_without_unlocking_parent_funds(self):
        self.hold(units=60)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.hold('h2', units=1)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.fund('bot', 11, 'more')
        self.fund('bot', 10, 'more')
        self.assertEqual(self.hold('h2', units=10).event.sequence, 6)
        state = self.state()
        self.assertEqual((state.parent_free_units, state.reserved_units, state.total_units), (0, 70, 100))

    def test_release_is_single_idempotent_and_scoped_to_one_hold(self):
        self.hold()
        first = self.release()
        self.clock.set_wall(WallSample(Instant(150)))
        self.assertEqual(self.release(store=self.connect()), first)
        with self.assertRaisesRegex(ValueError, 'hold_released'):
            self.release('r2')
        with self.assertRaisesRegex(ValueError, 'unknown_hold'):
            self.release('r3', hold='missing')
        for command, hold in (('r1', 'fund-bot'), ('h1', 'h1'), ('fund-bot', 'h1')):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'command ID conflict'):
                self.release(command, hold=hold)

    def test_hold_retry_and_shared_command_namespace(self):
        first = self.hold()
        self.clock.set_wall(WallSample(Instant(150), 1))
        self.assertEqual(self.hold(store=self.connect()), first)
        for change in ({'units': 39}, {'scope': replace(self.scopes['bot'], credential_id='changed')}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'command ID conflict'):
                self.hold(**change)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.hold('fund-bot')
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.fund('bot', 1, 'h1')
        with self.assertRaises(ValueError):
            self.store.open(self.opening.model_copy(update={'book_id': 'two', 'command_id': 'h1'}))
        self.assertEqual(self.state().bots[0], BotShare('bot', 20, 40))

    def test_revoked_or_stale_permission_blocks_hold_but_not_release(self):
        self.hold()
        self.profiles['bot'].refresh(self.scopes['bot'], 1, {})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            self.hold('h2', units=1)
        self.assertEqual(self.release().event.sequence, 5)
        self.profiles['bot'].refresh(self.scopes['bot'], 2, self.grants)
        self.clock.set_wall(WallSample(Instant(200)))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.hold('h3', units=1)
        self.assertEqual(self.state().bots[0], BotShare('bot', 60, 0))

    def test_injected_failure_rolls_back_and_guards_stream_order(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON holds BEGIN SELECT RAISE(ABORT,'injected'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.hold()
            self.assertEqual(self.state().bots[0], BotShare('bot', 60, 0))
            db.execute('DROP TRIGGER fail')
            self.assertEqual(self.hold().event.sequence, 4)
            columns = 'binding,bot,asset,scale,units,received_us,processed_us,received_ns,processed_ns'
            for sql in ('DELETE FROM holds', "UPDATE holds SET units='1'",
                        f"INSERT INTO holds SELECT account,book,'gap',seq+5,kind,'gap',{columns} FROM holds",
                        f"INSERT INTO holds SELECT account,book,'odd',5,kind,'other',{columns} FROM holds",
                        f"INSERT INTO funding SELECT account,book,'dup',4,{columns} FROM funding LIMIT 1",
                        f"INSERT INTO funding SELECT account,book,'h1',5,{columns} FROM funding LIMIT 1",
                        f"INSERT INTO holds SELECT account,book,'bad',5,'release','missing',{columns} FROM holds",
                        f"INSERT INTO holds SELECT account,book,'part',5,'release',hold,binding,bot,asset,scale,"
                        "'1',received_us,processed_us,received_ns,processed_ns FROM holds"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def test_upgrade_real_v3_layout_preserves_funding_and_adds_holds(self):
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
            db.execute('DROP TABLE holds')
            db.execute('DROP TRIGGER next_seq_funding')
            db.execute('PRAGMA user_version=3')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(self.state(migrated).bots, (BotShare('bot', 60, 0), BotShare('other', 30, 0)))
        self.assertEqual(self.hold(store=migrated).event.sequence, 4)

    def test_malformed_v3_does_not_advance(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute('DROP TABLE holds')
            db.execute('DROP TRIGGER prevent_DELETE_funding')
            db.execute('PRAGMA user_version=3')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (3,))
