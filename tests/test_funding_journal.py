import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.manual_funding import FundingRequest, Initiator
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook


class FundingJournalTests(unittest.TestCase):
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
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-ref')
        self.action = Action('asset', 'USD', 'allocate')
        self.grant = Grant(True, Instant(10), Instant(200))
        self.profile = PaperProfile(self.scope, {self.action}, {self.action}, {self.action: self.grant})
        self.req = FundingRequest('parent', 'main', 'bot', 'USD', 2, 60)

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2})

    def fund(self, command='deposit', store=None, actor=Initiator.MANUAL_USER, **changes):
        return (store or self.store).fund(replace(self.req, **changes), command_id=command,
                                         selected_book=('parent', 'main'), scope=self.scope,
                                         profile=self.profile, initiator=actor)

    def test_reopen_and_replay_balanced_transfers(self):
        first = self.fund()
        self.assertEqual(first.event.sequence, 2)
        self.assertEqual(first.event.processed_remainder_ns, 123)
        self.assertEqual([p.units for p in first.postings], [-60, 60])
        self.clock.set_wall(WallSample(Instant(90), 987))
        second = self.fund('next', units=40)
        self.assertEqual(second.event.sequence, 3)
        fresh = self.connect()
        self.assertEqual(self.fund(store=fresh), first)
        self.assertEqual(fresh.snapshot('parent', 'main'), self.original)
        state = fresh.allocation('parent', 'main', 'USD')
        self.assertEqual((state.parent_free_units, state.bot_free_units('bot'), state.total_units), (0, 100, 100))

    def test_upgrade_real_v2_layout_preserves_opening(self):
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
            db.execute('DROP TABLE IF EXISTS cost_policies')
            db.execute('DROP TABLE IF EXISTS trades')
            db.execute('DROP TABLE IF EXISTS parent_events')
            db.execute('DROP TABLE IF EXISTS holds')
            db.execute('DROP TABLE IF EXISTS funding')
            db.execute('PRAGMA user_version=2')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(migrated.open(self.opening), self.original)
        self.assertEqual(self.fund(store=migrated).event.sequence, 2)

    def test_no_command_reuse_or_actor_bypass(self):
        first = self.fund()
        for change in ({'units': 59}, {'bot_id': 'other'}, {'decimal_places': 3},
                       {'book_id': 'other'}, {'account_id': 'other'}, {'actor': Initiator.BOT}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.fund(**change)
        with self.assertRaises(ValueError):
            self.fund('open', units=1)
        with self.assertRaises(ValueError):
            self.store.open(self.opening.model_copy(update={'book_id': 'two', 'command_id': 'deposit'}))
        self.assertEqual(self.fund(), first)
        self.scope = replace(self.scope, credential_id='changed')
        with self.assertRaises(ValueError):
            self.fund()

    def test_revoked_or_expired_permission_cannot_post(self):
        self.profile.refresh(self.scope, 1, {})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            self.fund()
        self.profile.refresh(self.scope, 2, {self.action: self.grant})
        self.clock.set_wall(WallSample(Instant(200)))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.fund()
        self.clock.set_wall(WallSample(Instant(100)))
        self.assertEqual(self.fund().event.sequence, 2)

    def test_competing_writers_and_duplicate_delivery(self):
        def attempt(command):
            try:
                return self.fund(command, store=self.connect())
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(4) as pool:
            a, b, c, d = pool.map(attempt, ['a', 'b', 'a', 'b'])
        self.assertEqual((a, b), (c, d))
        self.assertEqual([x for x in (a, b) if isinstance(x, str)], ['insufficient_free_units'])
        self.assertEqual(self.connect().allocation('parent', 'main', 'USD').parent_free_units, 40)

    def test_abort_after_insert_and_retry_and_append_guards(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON funding BEGIN SELECT RAISE(ABORT,'injected'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.fund()
            self.assertEqual(self.connect().allocation('parent', 'main', 'USD').parent_free_units, 100)
            db.execute('DROP TRIGGER fail')
            self.assertEqual(self.fund().event.sequence, 2)
            for sql in ('DELETE FROM funding', "UPDATE funding SET units='1'"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def test_profile_refresh_serialized_through_commit(self):
        from threading import Event
        from unittest.mock import patch
        from backend import funding_journal
        started = Event()
        finished = Event()
        original = funding_journal.append

        def revoke():
            started.set()
            self.profile.refresh(self.scope, 1, {})
            finished.set()

        def during_append(*args):
            pool.submit(revoke)
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.wait(0.1))
            return original(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(funding_journal, 'append', during_append):
            self.fund()
        self.assertTrue(finished.is_set())
        with self.assertRaisesRegex(ValueError, 'unknown'):
            self.fund('second', units=1)

    def test_changed_scale_on_reopen_blocks_new_funding(self):
        changed = SQLiteBooks(self.root, self.clock, {'USD': 3})
        with self.assertRaisesRegex(ValueError, 'scale'):
            self.fund(store=changed)

    def test_malformed_v2_does_not_advance(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute('DROP TABLE funding')
            db.execute('DROP TRIGGER prevent_DELETE_postings')
            db.execute('PRAGMA user_version=2')
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (2,))
