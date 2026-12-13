import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.archives import Archive, Deletion, Restoration
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.holds import HoldRequest, ParentHoldRequest, ParentReleaseRequest, ReleaseRequest
from backend.manual_funding import FundingRequest, Initiator, ReturnRequest
from backend.performance import CostMethod, CostPolicy, Mark, TradeFill
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

MANUAL = Initiator.MANUAL_USER
BTC = 10**8
EVENTS = ('funding', 'holds', 'parent_events', 'trades')


def opening(book, amount='1000.00', account='parent', command=None):
    return OpenPaperBook.model_validate(dict(
        account_id=account, book_id=book, command_id=command or 'open-' + book,
        opening_balances=[dict(asset='USD', amount=amount, decimal_places=2)]))


class ResetArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(1000), 7))
        self.store = self.connect()
        self.original = self.store.open(opening('main'))
        self.sell = Action('product', 'BTC-USD', 'limit.sell')
        actions = {Action('asset', 'USD', 'allocate'), self.sell}
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-bot')
        self.profile = PaperProfile(self.scope, actions, actions,
                                    {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        self.store.set_cost_policy(CostMethod.FIFO, command_id='global', initiator=MANUAL)

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8})

    def fund(self, command, units=20000, book='main', store=None):
        return (store or self.store).fund(
            FundingRequest('parent', book, 'bot', 'USD', 2, units), command_id=command,
            selected_book=('parent', book), scope=self.scope, profile=self.profile, initiator=MANUAL)

    def hold(self, command, units=100, book='main'):
        return self.store.hold(HoldRequest('parent', book, 'bot', 'USD', 2, units), command_id=command,
                               selected_book=('parent', book), scope=self.scope, profile=self.profile,
                               action=self.sell)

    def release(self, command, hold, store=None):
        return (store or self.store).release(ReleaseRequest('parent', 'main', 'bot', hold), command_id=command,
                                             selected_book=('parent', 'main'), scope=self.scope)

    def parent_hold(self, command, units=100, book='main'):
        return self.store.parent_hold(ParentHoldRequest('parent', book, 'USD', 2, units), command_id=command,
                                      selected_book=('parent', book), initiator=MANUAL)

    def trade(self, command, book='main', execution=None, side='buy', base=BTC, quote=10000):
        fill = TradeFill('parent', book, None, execution or 'x-' + command, side, 'BTC', 8, base,
                         'USD', 2, quote, 0, 'USD', Instant(50))
        return self.store.record_trade(fill, command_id=command, selected_book=('parent', book))

    def archive(self, command='reset', book='main', successor=None, actor=MANUAL, store=None, account='parent'):
        return (store or self.store).archive(account, book, command_id=command, initiator=actor,
                                             successor=successor)

    def view(self, store, book='main', asset='BTC'):
        marks = [Mark.parse('BTC', 'USD', '400', Instant(900))]
        return (store.snapshot('parent', book), store.allocation('parent', book, 'USD'),
                store.lots('parent', book, asset),
                store.performance('parent', book, quote='USD', marks=marks, as_of=Instant(1000), max_age_us=500))

    def count(self, table):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def test_archive_keeps_history_readable_and_opens_successor_atomically(self):
        self.fund('f1')
        self.trade('t1')
        before = self.view(self.store)
        result = self.archive(successor=opening('main-2', '500.00'))
        self.assertEqual(result, Archive('parent', 'main', 'reset', 3, 'main-2', Instant(1000), 7))
        self.clock.set_wall(WallSample(Instant(5000)))
        fresh = self.connect()
        self.assertEqual(self.view(fresh), before)
        self.assertEqual((fresh.archive_status('parent', 'main'), fresh.archive_status('parent', 'main-2')),
                         (result, None))
        successor = fresh.snapshot('parent', 'main-2')
        self.assertEqual((successor.event.sequence, [p.units for p in successor.balances]), (1, [50000]))
        self.assertNotEqual(successor.event.stream_id, self.original.event.stream_id)
        self.assertEqual(self.fund('f2', book='main-2', store=fresh).event.sequence, 2)
        with self.assertRaisesRegex(ValueError, 'execution ID conflict'):
            self.trade('t2', book='main-2', execution='x-t1')
        self.assertEqual(self.trade('t3', book='main-2').event.sequence, 3)
        self.assertEqual(fresh.cost_policy(), CostPolicy(CostMethod.FIFO, 1, True))
        with self.assertRaisesRegex(ValueError, 'cost_policy_locked'):
            fresh.set_cost_policy(CostMethod.LIFO, command_id='new-run', initiator=MANUAL)
        self.assertEqual(self.view(self.connect()), before)

    def test_archived_book_rejects_every_write_but_returns_retries(self):
        first = self.fund('f1')
        self.hold('h1')
        self.release('r1', 'h1')
        archived = self.archive()
        writes = (lambda: self.fund('f2'), lambda: self.hold('h2'), lambda: self.parent_hold('p1'),
                  lambda: self.trade('t1'),
                  lambda: self.store.return_to_parent(ReturnRequest('parent', 'main', 'bot', 'USD', 2, 1),
                                                      command_id='ret', selected_book=('parent', 'main'),
                                                      scope=self.scope, initiator=MANUAL))
        for write in writes:
            with self.subTest(write=write), self.assertRaisesRegex(ValueError, 'book_archived'):
                write()
        self.assertEqual(self.fund('f1', store=self.connect()), first)
        self.assertEqual(self.archive(store=self.connect()), archived)
        with self.assertRaisesRegex(ValueError, 'book_archived'):
            self.archive('again')
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.archive(successor=opening('later'))
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.fund('reset', book='main')
        self.assertEqual(sum(self.count(t) for t in EVENTS), 3)
        with closing(sqlite3.connect(self.store.path)) as db:
            for sql in ("INSERT INTO funding SELECT account,book,'raw',seq+3,binding,bot,asset,scale,units,"
                        "received_us,processed_us,received_ns,processed_ns FROM funding",
                        'DELETE FROM archives', "UPDATE archives SET successor='x'", 'DELETE FROM openings',
                        "INSERT INTO archives SELECT account,'main','dup',seq,NULL,binding,0,0 FROM archives"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def test_open_holds_block_archive_and_survive_restart(self):
        self.fund('f1')
        self.hold('h1')
        self.parent_hold('p1')
        fresh = self.connect()
        state = fresh.allocation('parent', 'main', 'USD')
        self.assertEqual((state.parent_reserved_units, state.bots[0].reserved_units), (100, 100))
        with self.assertRaisesRegex(ValueError, 'open_holds'):
            self.archive(store=fresh, successor=opening('main-2'))
        self.assertIsNone(fresh.snapshot('parent', 'main-2'))
        with closing(sqlite3.connect(self.store.path)) as db:
            seq = '1+' + '+'.join(f'(SELECT count(*) FROM {t})' for t in EVENTS)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'open holds'):
                db.execute(f"INSERT INTO archives SELECT 'parent','main','raw',{seq},NULL,'[]',0,0")
        self.release('r1', 'h1', store=fresh)
        with self.assertRaisesRegex(ValueError, 'open_holds'):
            self.archive(store=fresh)
        fresh.parent_release(ParentReleaseRequest('parent', 'main', 'p1'), command_id='pr1',
                             selected_book=('parent', 'main'), initiator=MANUAL)
        self.assertEqual(self.archive(store=fresh).last_sequence, 6)

    def test_manual_only_atomic_validated_and_isolated_by_account(self):
        for actor in (Initiator.BOT, Initiator.SCHEDULER):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, 'manual_user_required'):
                self.archive(actor=actor)
        self.store.open(opening('two'))
        self.fund('f1')
        for successor, reason in ((opening('main'), 'successor'), (opening('x', account='other'), 'successor'),
                                  (opening('two'), 'book already open'),
                                  (opening('new', command='f1'), 'command ID conflict'),
                                  (opening('new', command='reset'), 'command ID conflict')):
            with self.subTest(successor=successor.book_id), self.assertRaisesRegex(ValueError, reason):
                self.archive(successor=successor)
        with self.assertRaisesRegex(ValueError, 'unknown book'):
            self.archive(book='missing')
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON archives BEGIN SELECT RAISE(ABORT,'injected'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.archive(successor=opening('main-2'))
            db.execute('DROP TRIGGER fail')
        self.assertIsNone(self.store.snapshot('parent', 'main-2'))
        self.assertIsNone(self.store.archive_status('parent', 'main'))
        self.store.open(opening('main', account='other'))
        theirs = self.archive(account='other')
        mine = self.archive(successor=opening('main-2'))
        self.assertEqual((theirs.account_id, mine.account_id), ('other', 'parent'))
        self.assertEqual(self.store.archives('parent'), (mine,))
        self.assertIsNone(self.store.archive_status('parent', 'two'))
        self.assertEqual(self.fund('f2', book='two').event.sequence, 2)

    def test_upgrade_real_v6_layout_and_damaged_v6(self):
        self.fund('f1')
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TABLE archives')
            db.execute('DROP TABLE restores')
            db.execute('DROP TABLE deletions')
            for table in EVENTS:
                db.execute(f'DROP TRIGGER archived_{table}')
            db.execute('PRAGMA user_version=6')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (7,))
        self.assertEqual(migrated.allocation('parent', 'main', 'USD').bot_free_units('bot'), 20000)
        self.assertEqual(self.archive(store=migrated).last_sequence, 2)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute('DROP TABLE archives')
            db.execute('DROP TABLE restores')
            db.execute('DROP TABLE deletions')
            for table in EVENTS:
                db.execute(f'DROP TRIGGER archived_{table}')
            db.execute('DROP TRIGGER prevent_DELETE_trades')
            db.execute('PRAGMA user_version=6')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (6,))

    def test_restore_returns_archived_book_as_standalone_active_book(self):
        self.fund('f1')
        self.trade('t1')
        first = self.archive(successor=opening('main-2', '500.00'))
        self.fund('f2', book='main-2')
        before, other = self.view(self.store), self.view(self.store, 'main-2', 'USD')
        for actor in (Initiator.BOT, Initiator.SCHEDULER):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, 'manual_user_required'):
                self.store.restore('parent', 'main', command_id='undo', initiator=actor)
        self.clock.set_wall(WallSample(Instant(2000), 3))
        restored = self.store.restore('parent', 'main', command_id='undo', initiator=MANUAL)
        self.assertEqual(restored, Restoration('parent', 'main', 'undo', 'reset', Instant(2000), 3))
        fresh = self.connect()
        self.assertEqual((fresh.archive_status('parent', 'main'), fresh.archives('parent')), (None, ()))
        self.assertEqual(self.view(fresh), before)
        self.assertEqual(self.view(fresh, 'main-2', 'USD'), other)
        self.assertEqual(fresh.snapshot('parent', 'main').event.stream_id, self.original.event.stream_id)
        self.assertEqual(fresh.restore('parent', 'main', command_id='undo', initiator=MANUAL), restored)
        for book, command, reason in (('main-2', 'undo', 'command ID conflict'), ('main', 'undo-2', 'book_active'),
                                      ('main-2', 'undo-3', 'book_active'), ('missing', 'undo-4', 'unknown book'),
                                      ('main', 'f1', 'command ID conflict')):
            with self.subTest(book=book, command=command), self.assertRaisesRegex(ValueError, reason):
                fresh.restore('parent', book, command_id=command, initiator=MANUAL)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.fund('undo', store=fresh)
        self.assertEqual(self.fund('f3', store=fresh).event.sequence, 4)
        self.assertEqual(self.archive(store=fresh, successor=opening('main-2', '500.00')), first)
        again = self.archive('reset-2', store=fresh)
        self.assertEqual(again.last_sequence, 4)
        self.assertEqual(fresh.restore('parent', 'main', command_id='undo-5', initiator=MANUAL).archive_command_id,
                         'reset-2')
        self.assertEqual(self.view(self.connect(), 'main-2', 'USD'), other)
        with closing(sqlite3.connect(self.store.path)) as db:
            for sql in ('DELETE FROM restores', "UPDATE restores SET book='main-2'",
                        "INSERT INTO restores SELECT account,'main-2','raw',archive,binding,0,0 FROM restores"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def test_delete_archive_requires_confirmation_and_is_permanent(self):
        self.store.open(opening('keep'))
        self.fund('f1')
        self.trade('t1')
        self.fund('k1', book='keep')
        self.archive()
        self.store.open(opening('other'))
        other = self.archive('reset-o', book='other')
        kept, archived_other = self.view(self.store, 'keep', 'USD'), self.view(self.store, 'other', 'USD')
        warning = self.store.deletion_warning('parent', 'main')
        self.assertEqual((warning.archive_command_id, warning.last_sequence, warning.trades),
                         ('reset', 3, 1))
        self.assertIn('permanent_deletion', warning.warnings)
        delete = self.store.delete_archive
        for confirmation in (None, '', 'nope'):
            with self.subTest(confirmation=confirmation), self.assertRaisesRegex(ValueError, 'confirmation_required'):
                delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=confirmation)
        with self.assertRaisesRegex(ValueError, 'manual_user_required'):
            delete('parent', 'main', command_id='del', initiator=Initiator.BOT, confirmation=warning.token)
        with self.assertRaisesRegex(ValueError, 'book_active'):
            self.store.deletion_warning('parent', 'keep')
        with self.assertRaisesRegex(ValueError, 'book_active'):
            delete('parent', 'keep', command_id='del', initiator=MANUAL, confirmation=warning.token)
        with self.assertRaisesRegex(ValueError, 'confirmation_required'):
            delete('parent', 'other', command_id='del', initiator=MANUAL, confirmation=warning.token)
        stale = self.store.deletion_warning('parent', 'other')
        self.store.restore('parent', 'other', command_id='undo-o', initiator=MANUAL)
        other = self.archive('reset-o2', book='other')
        with self.assertRaisesRegex(ValueError, 'confirmation_required'):
            delete('parent', 'other', command_id='del', initiator=MANUAL, confirmation=stale.token)
        self.assertEqual(self.store.archive_status('parent', 'main').command_id, 'reset')
        self.clock.set_wall(WallSample(Instant(3000), 9))
        deleted = delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=warning.token)
        self.assertEqual(deleted, Deletion('parent', 'main', 'del', 'reset', 3, 1, Instant(3000), 9))
        fresh = self.connect()
        self.assertEqual(delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=None), deleted)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            fresh.delete_archive('parent', 'other', command_id='del', initiator=MANUAL, confirmation=None)
        self.assertIsNone(fresh.snapshot('parent', 'main'))
        self.assertIsNone(fresh.archive_status('parent', 'main'))
        for attempt in (lambda: fresh.restore('parent', 'main', command_id='back', initiator=MANUAL),
                        lambda: fresh.open(opening('main')), lambda: fresh.deletion_warning('parent', 'main'),
                        lambda: self.archive('again', store=fresh)):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(ValueError, 'book_deleted'):
                attempt()
        with self.assertRaises(ValueError):
            self.fund('f9', store=fresh)
        with closing(sqlite3.connect(self.store.path)) as db:
            for table in EVENTS + ('archives', 'restores', 'openings'):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table} WHERE book='main'").fetchone(), (0,))
            self.assertEqual(db.execute('SELECT count(*) FROM postings WHERE stream=?',
                                        (self.original.event.stream_id,)).fetchone(), (0,))
        self.assertEqual((self.view(fresh, 'keep', 'USD'), self.view(fresh, 'other', 'USD')), (kept, archived_other))
        self.assertEqual(fresh.archives('parent'), (other,))
        self.assertEqual(fresh.cost_policy(), CostPolicy(CostMethod.FIFO, 1, True))
        with self.assertRaisesRegex(ValueError, 'cost_policy_locked'):
            fresh.set_cost_policy(CostMethod.LIFO, command_id='after-delete', initiator=MANUAL)
        self.assertEqual(self.fund('k2', book='keep', store=fresh).event.sequence, 3)
        with closing(sqlite3.connect(self.store.path)) as db:
            for sql in ("DELETE FROM funding WHERE book='keep'", "DELETE FROM openings WHERE book='other'",
                        "DELETE FROM archives WHERE book='other'", 'DELETE FROM deletions',
                        "UPDATE deletions SET trades=0",
                        "INSERT INTO deletions SELECT account,'keep','raw',stream,archive,seq,trades,binding,0,0 "
                        "FROM deletions",
                        "INSERT INTO cost_policies VALUES ('raw',2,'lifo','[]',0,0)"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
