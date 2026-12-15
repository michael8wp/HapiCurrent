import hashlib
import json
import os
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
        self.exports = self.root / 'exports'
        self.exports.mkdir()
        self.clock = ManualClock(WallSample(Instant(1000), 7))
        self.store = self.connect()
        self.original = self.store.open(opening('main'))
        self.sell = Action('product', 'BTC-USD', 'limit.sell')
        actions = {Action('asset', 'USD', 'allocate'), self.sell}
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-bot')
        self.profile = PaperProfile(self.scope, actions, actions,
                                    {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})
        self.store.set_cost_policy(CostMethod.FIFO, command_id='global', initiator=MANUAL)

    def target(self, name='export.json'):
        return self.exports / name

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
            db.execute('DROP TABLE order_events')
            db.execute('DROP TABLE orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            for table in EVENTS:
                db.execute(f'DROP TRIGGER archived_{table}')
            db.execute('PRAGMA user_version=6')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(migrated.allocation('parent', 'main', 'USD').bot_free_units('bot'), 20000)
        self.assertEqual(self.archive(store=migrated).last_sequence, 2)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute('DROP TABLE archives')
            db.execute('DROP TABLE restores')
            db.execute('DROP TABLE deletions')
            db.execute('DROP TABLE order_events')
            db.execute('DROP TABLE orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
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
            with self.subTest(confirmation=confirmation, export_path=self.target()), self.assertRaisesRegex(ValueError, 'confirmation_required'):
                delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=confirmation, export_path=self.target())
        with self.assertRaisesRegex(ValueError, 'manual_user_required'):
            delete('parent', 'main', command_id='del', initiator=Initiator.BOT, confirmation=warning.token, export_path=self.target())
        with self.assertRaisesRegex(ValueError, 'book_active'):
            self.store.deletion_warning('parent', 'keep')
        with self.assertRaisesRegex(ValueError, 'book_active'):
            delete('parent', 'keep', command_id='del', initiator=MANUAL, confirmation=warning.token, export_path=self.target())
        with self.assertRaisesRegex(ValueError, 'confirmation_required'):
            delete('parent', 'other', command_id='del', initiator=MANUAL, confirmation=warning.token, export_path=self.target())
        stale = self.store.deletion_warning('parent', 'other')
        self.store.restore('parent', 'other', command_id='undo-o', initiator=MANUAL)
        other = self.archive('reset-o2', book='other')
        with self.assertRaisesRegex(ValueError, 'confirmation_required'):
            delete('parent', 'other', command_id='del', initiator=MANUAL, confirmation=stale.token, export_path=self.target())
        self.assertEqual(self.store.archive_status('parent', 'main').command_id, 'reset')
        self.clock.set_wall(WallSample(Instant(3000), 9))
        deleted = delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=warning.token, export_path=self.target())
        digest = hashlib.sha256(self.target().read_bytes()).hexdigest()
        self.assertEqual(deleted, Deletion('parent', 'main', 'del', 'reset', 3, 1, Instant(3000), 9, digest))
        fresh = self.connect()
        self.assertEqual(delete('parent', 'main', command_id='del', initiator=MANUAL, confirmation=None, export_path=self.target()), deleted)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            fresh.delete_archive('parent', 'other', command_id='del', initiator=MANUAL, confirmation=None, export_path=self.target())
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
                        "INSERT INTO deletions SELECT account,'keep','raw',stream,archive,seq,trades,binding,0,0,'" + 'a' * 64 + "' "
                        "FROM deletions",
                        "INSERT INTO deletions SELECT account,'keep2','raw',stream,archive,seq,trades,binding,0,0,'zz' "
                        "FROM deletions",
                        "INSERT INTO cost_policies VALUES ('raw',2,'lifo','[]',0,0)"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()

    def raw_rows(self, book='main'):
        """Every row of one book straight from SQLite, integers as decimal strings."""
        stream = self.original.event.stream_id
        queries = {name: (f'SELECT * FROM {name} WHERE account=? AND book=? ORDER BY rowid', ('parent', book))
                   for name in EVENTS + ('openings', 'archives', 'restores', 'orders', 'order_events', 'sim_evaluations', 'order_admissions')}
        queries['postings'] = ('SELECT * FROM postings WHERE stream=? ORDER BY idx', (stream,))
        queries['cost_policies'] = ('SELECT * FROM cost_policies ORDER BY revision', ())
        result = {}
        with closing(sqlite3.connect(self.store.path)) as db:
            for name, (sql, args) in queries.items():
                cursor = db.execute(sql, args)
                names = [c[0] for c in cursor.description]
                result[name] = [{n: str(v) if isinstance(v, int) else v for n, v in zip(names, row)}
                                for row in cursor]
        return result

    def prepare_archived(self):
        self.fund('f1')
        self.hold('h1')
        self.release('r1', 'h1')
        self.trade('t1')
        self.archive()
        return self.store.deletion_warning('parent', 'main')

    def no_float(self, text):
        def refuse(value):
            raise AssertionError('float in export: ' + value)
        return json.loads(text, parse_float=refuse, parse_constant=refuse)

    def test_delete_writes_verified_lossless_export_before_deleting(self):
        warning = self.prepare_archived()
        before = self.raw_rows()
        self.assertEqual((len(before['trades']), len(before['funding']), len(before['holds'])), (1, 1, 2))
        deleted = self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                            confirmation=warning.token, export_path=self.target())
        data = self.target().read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(deleted.export_sha256, digest)
        self.assertEqual(os.listdir(self.exports), ['export.json'])
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT export_sha256 FROM deletions WHERE book='main'").fetchone(), (digest,))
            self.assertEqual(db.execute("SELECT count(*) FROM openings WHERE book='main'").fetchone(), (0,))
        document = self.no_float(data.decode('utf-8'))
        self.assertEqual((document['format'], document['version'], document['integers']),
                         ('hapicurrent-paper-book-export', 1, 'decimal strings'))
        self.assertEqual((document['account'], document['book'], document['stream'], document['archive']),
                         ('parent', 'main', self.original.event.stream_id, 'reset'))
        self.assertEqual(document['tables'], before)
        self.assertEqual([p['units'] for p in document['tables']['postings']][:1], ['100000'])
        self.assertEqual((document['last_sequence'], document['trades']), ('5', '1'))
        self.assertEqual(self.connect().snapshot('parent', 'main'), None)

    def test_export_failure_leaves_archived_book_intact(self):
        warning = self.prepare_archived()
        before, view = self.raw_rows(), self.view(self.store)
        existing = self.target()
        existing.write_text('keep me')
        missing = self.exports / 'no-such-dir' / 'x.json'
        not_a_dir = self.exports / 'file.txt'
        not_a_dir.write_text('x')
        for path, reason in ((existing, 'export_exists'), (self.exports, 'export_exists'),
                             (missing, 'export_unwritable'), (not_a_dir / 'x.json', 'export_unwritable'),
                             (None, 'invalid_export_path'), ('', 'invalid_export_path')):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, reason):
                self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                          confirmation=warning.token, export_path=path)
        self.assertEqual(existing.read_text(), 'keep me')
        self.assertEqual(sorted(os.listdir(self.exports)), ['export.json', 'file.txt'])
        self.assertEqual((self.raw_rows(), self.view(self.connect())), (before, view))
        self.assertEqual(self.store.archive_status('parent', 'main').command_id, 'reset')
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deletions').fetchone(), (0,))
        with self.assertRaisesRegex(ValueError, 'confirmation_required'):
            self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                      confirmation='nope', export_path=self.target('never.json'))
        self.assertFalse(self.target('never.json').exists())
        done = self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                         confirmation=warning.token, export_path=self.target('ok.json'))
        self.assertEqual(done.export_sha256, hashlib.sha256(self.target('ok.json').read_bytes()).hexdigest())

    def test_database_failure_after_export_removes_the_file_and_keeps_the_book(self):
        warning = self.prepare_archived()
        before = self.raw_rows()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON deletions BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
            self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                      confirmation=warning.token, export_path=self.target())
        self.assertEqual(os.listdir(self.exports), [])
        self.assertEqual(self.raw_rows(), before)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('DROP TRIGGER fail')
        done = self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                         confirmation=warning.token, export_path=self.target())
        self.assertEqual(os.listdir(self.exports), ['export.json'])
        self.assertIsNotNone(done.export_sha256)

    def test_delete_retry_returns_stored_deletion_without_rewriting(self):
        warning = self.prepare_archived()
        first = self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                          confirmation=warning.token, export_path=self.target())
        fresh = self.connect()
        for confirmation in (None, 'anything'):
            again = fresh.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                         confirmation=confirmation, export_path=self.target())
            self.assertEqual(again, first)
        self.target().unlink()
        self.assertEqual(fresh.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                              confirmation=None, export_path=self.target()), first)
        self.assertFalse(self.target().exists())
        for book, path in (('main', 'other.json'), ('keep', 'export.json')):
            with self.subTest(book=book, path=path), self.assertRaisesRegex(ValueError, 'command ID conflict'):
                fresh.delete_archive('parent', book, command_id='del', initiator=MANUAL,
                                     confirmation=None, export_path=self.target(path))
        self.assertEqual(os.listdir(self.exports), [])

    def downgrade_to_v7(self, db):
        db.execute('DROP TABLE order_events')
        db.execute('DROP TABLE orders')
        for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
            db.execute(f'DROP TABLE IF EXISTS {market}')
        for trigger in ('archive_open_orders', 'order_hold_holds', 'order_hold_parent_events'):
            db.execute(f'DROP TRIGGER {trigger}')
        db.execute('DROP TRIGGER deletion_export')
        db.execute('ALTER TABLE deletions DROP COLUMN export_sha256')
        db.execute('PRAGMA user_version=7')

    def test_upgrade_v7_to_v8_keeps_legacy_deletions_and_damaged_v7_stays(self):
        warning = self.prepare_archived()
        self.store.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                  confirmation=warning.token, export_path=self.target())
        with closing(sqlite3.connect(self.store.path)) as db:
            self.downgrade_to_v7(db)
            db.execute('DROP TRIGGER prevent_UPDATE_deletions')
            db.execute('''UPDATE deletions SET binding='["manual_user"]' ''')
            db.execute("CREATE TRIGGER prevent_UPDATE_deletions BEFORE UPDATE ON deletions "
                       "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
            db.commit()
            saved = db.execute("SELECT sql FROM sqlite_master WHERE name='deletion_order'").fetchone()[0]
            db.execute('DROP TRIGGER deletion_order')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (7,))
            self.assertNotIn('export_sha256', [c[1] for c in db.execute('PRAGMA table_info(deletions)')])
            db.execute(saved)
            db.commit()
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
            self.assertEqual(db.execute('SELECT export_sha256 FROM deletions').fetchone(), (None,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO deletions VALUES ('parent','x','c','s','a',1,0,'[]',0,0,NULL)")
        legacy = migrated.delete_archive('parent', 'main', command_id='del', initiator=MANUAL,
                                         confirmation=None, export_path=self.target('later.json'))
        self.assertEqual((legacy.book_id, legacy.export_sha256), ('main', None))
        self.assertFalse(self.target('later.json').exists())
        self.assertEqual(migrated.cost_policy(), CostPolicy(CostMethod.FIFO, 1, True))
