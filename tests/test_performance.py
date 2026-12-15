import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from backend import funding_journal
from backend.capabilities import Action, Grant, PaperProfile, Scope
from backend.clocks import ManualClock, WallSample
from backend.holds import HoldRequest, ReleaseRequest
from backend.manual_funding import FundingRequest, Initiator, ReturnRequest
from backend.performance import CostMethod, CostPolicy, Mark, TradeFill
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook

MANUAL = Initiator.MANUAL_USER
BTC = 10**8


class PerformanceTests(unittest.TestCase):
    """Parent opens 1000.00 USD. Prices in tests are whole USD per whole BTC."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = self.base = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(1000), 7))
        self.store = self.connect()
        self.original = self.open('main')
        actions = {Action('asset', 'USD', 'allocate'), Action('asset', 'BTC', 'allocate'),
                   Action('product', 'BTC-USD', 'limit.sell')}
        self.scope = Scope('kraken_spot', 'parent', 'wallet', 'bot', 'key-bot')
        self.profile = PaperProfile(self.scope, actions, actions,
                                    {a: Grant(True, Instant(10), Instant(10**9)) for a in actions})

    def connect(self):
        return SQLiteBooks(self.root, self.clock, {'USD': 2, 'BTC': 8, 'ETH': 18})

    def open(self, book, balances=(('USD', '1000.00', 2),)):
        return self.store.open(OpenPaperBook.model_validate(dict(
            account_id='parent', book_id=book, command_id='open-' + book,
            opening_balances=[dict(asset=a, amount=v, decimal_places=p) for a, v, p in balances])))

    def policy(self, method, command='pol', store=None, actor=MANUAL):
        return (store or self.store).set_cost_policy(method, command_id=command, initiator=actor)

    def reset(self, name):
        """Fresh database for scenarios that need a different global policy."""
        self.root = self.base / name
        self.store = self.connect()
        self.original = self.open('main')

    def trade(self, command, side, base_units, quote_units, *, fee=0, fee_asset='USD', bot=None,
              execution=None, at=50, book='main', store=None, **changes):
        fill = TradeFill('parent', book, bot, execution or 'x-' + command, side, 'BTC', 8, base_units,
                         'USD', 2, quote_units, fee, fee_asset, Instant(at), None)
        return (store or self.store).record_trade(replace(fill, **changes), command_id=command,
                                                  selected_book=('parent', book))

    def perf(self, marks=(), as_of=40, max_age=100, book='main', store=None):
        rows = (store or self.connect()).performance('parent', book, quote='USD', marks=marks,
                                                     as_of=Instant(as_of), max_age_us=max_age)
        return {(row.owner, row.asset): row for row in rows}

    def mark(self, price='400', at=30, quote='USD'):
        return Mark.parse('BTC', quote, price, Instant(at))

    def fund(self, asset, units, command, scale=8, book='main'):
        return self.store.fund(FundingRequest('parent', book, 'bot', asset, scale, units), command_id=command,
                               selected_book=('parent', book), scope=self.scope, profile=self.profile,
                               initiator=MANUAL)

    def basis_total(self, book='main'):
        lots = self.connect().lots('parent', book, 'BTC')
        return sum(lot.basis for rows in lots.values() for lot in rows)

    def two_buys(self, **changes):
        self.trade('b1', 'buy', BTC, 10000, at=10, **changes)
        self.trade('b2', 'buy', BTC, 30000, at=20, **changes)

    def test_fifo_lifo_and_average_partial_multi_lot_disposals(self):
        expected = {CostMethod.FIFO: (20000, 5000, ('b2', 15000)),
                    CostMethod.LIFO: (10000, 15000, ('b1', 5000)),
                    CostMethod.AVERAGE: (15000, 10000, ('b2', 10000))}
        for method, (realized, unrealized, (lot_source, lot_basis)) in expected.items():
            with self.subTest(method=method):
                book = 'main'
                self.reset(method.value)
                self.policy(method)
                self.trade('b1-' + book, 'buy', BTC, 10000, at=10, book=book)
                buy2 = self.trade('b2-' + book, 'buy', BTC, 30000, at=20, book=book)
                self.trade('s-' + book, 'sell', 3 * BTC // 2, 45000, at=30, book=book)
                [lot] = self.connect().lots('parent', book, 'BTC')['available']
                source = buy2.event.sequence if lot_source == 'b2' else buy2.event.sequence - 1
                self.assertEqual((lot.lot_id[1:], lot.units, lot.basis, lot.basis_asset),
                                 ((source, 0), BTC // 2, Fraction(lot_basis), 'USD'))
                self.assertEqual(lot.acquired_us, Instant(20 if lot_source == 'b2' else 10))
                row = self.perf([self.mark()], book=book)[(None, 'BTC')]
                self.assertEqual((row.units, row.realized, row.unrealized, row.reason),
                                 (BTC // 2, Fraction(realized), Fraction(unrealized), None))
                usd = self.connect().allocation('parent', book, 'USD')
                self.assertEqual(usd.parent_free_units, 100000 - 40000 + 45000)

    def test_global_policy_changes_until_first_trade_anywhere_and_lock_survives_restart(self):
        self.assertIsNone(self.store.cost_policy())
        with self.assertRaisesRegex(ValueError, 'cost_policy_required'):
            self.trade('b1', 'buy', BTC, 10000)
        for actor in (Initiator.BOT, Initiator.SCHEDULER):
            with self.subTest(actor=actor), self.assertRaisesRegex(ValueError, 'manual_user_required'):
                self.policy(CostMethod.FIFO, actor=actor)
        self.assertEqual(self.policy(CostMethod.FIFO), CostPolicy(CostMethod.FIFO, 1, False))
        self.open('two')
        self.fund('USD', 20000, 'fund', scale=2)
        self.assertEqual(self.policy(CostMethod.LIFO, 'pol2'), CostPolicy(CostMethod.LIFO, 2, False))
        self.assertEqual(self.policy(CostMethod.LIFO, 'pol2', store=self.connect()),
                         CostPolicy(CostMethod.LIFO, 2, False))
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.policy(CostMethod.AVERAGE, 'pol2')
        self.trade('b1', 'buy', BTC, 10000, book='two')  # a trade in any book locks every book
        for command in ('pol3', 'pol4'):
            with self.assertRaisesRegex(ValueError, 'cost_policy_locked'):
                self.policy(CostMethod.AVERAGE, command)
        fresh = self.connect()
        self.assertEqual(fresh.cost_policy(), CostPolicy(CostMethod.LIFO, 2, True))
        with self.assertRaisesRegex(ValueError, 'cost_policy_locked'):
            self.policy(CostMethod.FIFO, 'pol5', store=fresh)
        self.assertEqual(self.policy(CostMethod.LIFO, 'pol2', store=fresh), CostPolicy(CostMethod.LIFO, 2, True))
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'locked'):
                db.execute("INSERT INTO cost_policies SELECT 'raw',3,'fifo',binding,recorded_us,recorded_ns "
                           "FROM cost_policies LIMIT 1")

    def test_trades_need_the_one_global_policy_then_work_in_every_book(self):
        self.open('two')
        for book in ('main', 'two'):
            with self.subTest(book=book), self.assertRaisesRegex(ValueError, 'cost_policy_required'):
                self.trade('pre-' + book, 'buy', BTC, 10000, book=book)
        with closing(sqlite3.connect(self.store.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'required'):
                db.execute("INSERT INTO trades SELECT 'parent','main','raw',2,'rx',NULL,'buy','BTC',8,'1',"
                           "'USD',2,'1','0','USD',1,NULL,1,1,0,0 WHERE 1")
        self.policy(CostMethod.FIFO)  # one selection covers both books
        for book in ('main', 'two'):
            with self.subTest(book=book):
                self.assertEqual(self.trade('ok-' + book, 'buy', BTC, 10000, book=book).event.sequence, 2)

    def test_one_global_policy_applies_to_every_book_and_bot(self):
        self.open('two')
        self.policy(CostMethod.FIFO)
        self.policy(CostMethod.LIFO, 'pick')  # last selection before any trade wins
        self.fund('USD', 50000, 'fund-two', scale=2, book='two')
        for book, bot in (('main', None), ('two', 'bot')):
            self.trade('b1-' + book, 'buy', BTC, 10000, at=10, book=book, bot=bot)
            self.trade('b2-' + book, 'buy', BTC, 30000, at=20, book=book, bot=bot)
            self.trade('s-' + book, 'sell', BTC, 45000, at=30, book=book, bot=bot)
        self.assertEqual(self.connect().cost_policy(), CostPolicy(CostMethod.LIFO, 2, True))
        for book, ledger, owner in (('main', 'available', None), ('two', 'bot:bot', 'bot')):
            with self.subTest(book=book):
                [lot] = self.connect().lots('parent', book, 'BTC')[ledger]
                self.assertEqual((lot.units, lot.basis, lot.acquired_us), (BTC, Fraction(10000), Instant(10)))
                row = self.perf([self.mark()], book=book)[(owner, 'BTC')]
                self.assertEqual((row.realized, row.unrealized), (Fraction(15000), Fraction(30000)))

    def test_internal_moves_carry_basis_without_realization(self):
        for method in (CostMethod.FIFO, CostMethod.AVERAGE):
            with self.subTest(method=method):
                self.reset(method.value)
                self.policy(method)
                self.two_buys()
                self.fund('BTC', 3 * BTC // 2, 'f1')
                bot = self.connect().lots('parent', 'main', 'BTC')['bot:bot']
                expected = ([Fraction(10000), Fraction(15000)] if method is CostMethod.FIFO
                            else [Fraction(20000), Fraction(10000)])
                self.assertEqual([lot.basis for lot in bot], expected)
                self.assertEqual([lot.acquired_us for lot in bot], [Instant(10), Instant(20)])
                self.store.hold(HoldRequest('parent', 'main', 'bot', 'BTC', 8, 6 * BTC // 5), command_id='h1',
                                selected_book=('parent', 'main'), scope=self.scope, profile=self.profile,
                                action=Action('product', 'BTC-USD', 'limit.sell'))
                self.assertEqual(self.basis_total(), 40000)
                self.store.release(ReleaseRequest('parent', 'main', 'bot', 'h1'), command_id='r1',
                                   selected_book=('parent', 'main'), scope=self.scope)
                self.store.return_to_parent(ReturnRequest('parent', 'main', 'bot', 'BTC', 8, BTC // 2),
                                            command_id='ret', selected_book=('parent', 'main'),
                                            scope=self.scope, initiator=MANUAL)
                lots = self.connect().lots('parent', 'main', 'BTC')
                self.assertEqual(self.basis_total(), 40000)
                self.assertEqual(sum(lot.units for rows in lots.values() for lot in rows), 2 * BTC)
                for rows in lots.values():
                    for lot in rows:
                        self.assertEqual(lot.basis_asset, 'USD')
                rows = self.perf([self.mark('200')])
                self.assertEqual({key: row.realized for key, row in rows.items()},
                                 {(None, 'BTC'): 0, ('bot', 'BTC'): 0})
                self.assertEqual(sum(row.unrealized for row in rows.values()), 0)

    def test_zero_missing_and_unknown_currency_fees(self):
        cases = {'zero': (dict(fee=0), 10000, 30000),
                 'unknown-zero': (dict(fee=0, fee_asset=None), 10000, 30000),
                 'quote': (dict(fee=50), 10050, 29950),
                 'base': (dict(fee=BTC // 1000, fee_asset='BTC'), 10000, 29960),
                 'missing': (dict(fee=None, fee_asset=None), None, None),
                 'missing-amount': (dict(fee=None), None, None),
                 'unknown': (dict(fee=25, fee_asset=None), None, None)}
        self.policy(CostMethod.FIFO)
        for book, (fee, basis, realized) in cases.items():
            with self.subTest(book=book):
                self.open(book)
                self.trade('b-' + book, 'buy', BTC, 10000, book=book, **fee)
                [lot] = self.connect().lots('parent', book, 'BTC')['available']
                self.assertEqual(lot.basis, None if basis is None else Fraction(basis))
                row = self.perf([self.mark()], book=book)[(None, 'BTC')]
                self.assertEqual(row.unrealized, None if basis is None else 40000 * lot.units // BTC - basis)
                self.assertEqual(row.reason, 'unknown_basis' if basis is None else None)
                self.trade('s-' + book, 'sell', lot.units, 40000 * lot.units // BTC, book=book)
                row = self.perf([self.mark()], book=book)[(None, 'BTC')]
                self.assertEqual((row.units, row.realized), (0, None if realized is None else Fraction(realized)))
                spent = 100000 - self.connect().allocation('parent', book, 'USD').parent_free_units
                self.assertEqual(spent, 10000 + (50 if book == 'quote' else 0) - 40000 * lot.units // BTC)
        with self.assertRaisesRegex(ValueError, 'unsupported_fee_asset'):
            self.trade('eth', 'buy', BTC, 10000, fee=1, fee_asset='ETH', book='zero')
        self.trade('s-missing2', 'buy', BTC, 10000, book='zero')
        self.trade('s-missing3', 'sell', BTC, 20000, fee=None, book='zero')
        self.assertIsNone(self.perf(book='zero')[(None, 'BTC')].realized)

    def test_unknown_not_zero_without_fresh_matching_marks(self):
        self.policy(CostMethod.FIFO)
        self.trade('b1', 'buy', BTC, 10000)
        for marks, reason in (((), 'mark_missing'), ([self.mark(quote='EUR')], 'mark_missing'),
                              ([self.mark(at=41)], 'mark_future'), ([self.mark(at=-61)], 'mark_stale')):
            with self.subTest(reason=reason):
                row = self.perf(marks)[(None, 'BTC')]
                self.assertEqual((row.units, row.basis, row.realized, row.unrealized, row.reason),
                                 (BTC, Fraction(10000), Fraction(0), None, reason))
        self.assertEqual(self.perf([self.mark(at=-60)])[(None, 'BTC')].unrealized, 30000)
        self.open('legacy', balances=(('USD', '1.00', 2), ('BTC', '1', 8)))
        row = self.perf([self.mark()], book='legacy')[(None, 'BTC')]
        self.assertEqual((row.basis, row.unrealized, row.reason), (None, None, 'unknown_basis'))
        with self.assertRaises(ValueError):
            Mark.parse('BTC', 'USD', '0', Instant(1))
        with self.assertRaises(ValueError):
            Mark.parse('BTC', 'USD', 4.5, Instant(1))
        with self.assertRaises(ValueError):
            self.connect().performance('parent', 'main', quote='USD', marks=(), as_of=40, max_age_us=1)

    def test_trade_balances_and_free_only(self):
        self.policy(CostMethod.FIFO)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.trade('big', 'buy', BTC, 100001)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.trade('short', 'sell', 1, 1)
        with self.assertRaisesRegex(ValueError, 'insufficient_free_units'):
            self.trade('bot', 'buy', 1, 1, bot='bot')
        tx = self.trade('b1', 'buy', BTC, 10000, fee=5)
        self.assertEqual([(p.ledger_account, p.asset, p.units) for p in tx.postings],
                         [('available', 'BTC', BTC), ('market', 'BTC', -BTC), ('available', 'USD', -10000),
                          ('market', 'USD', 10000), ('available', 'USD', -5), ('fees', 'USD', 5)])
        for side, units, bad in (('short', 1, {}), ('buy', 0, {}), ('buy', 1, dict(quote='BTC')),
                                 ('buy', 1, dict(base_places=7)), ('buy', 1, dict(fee=-1)),
                                 ('buy', 1, dict(execution_id=' x')), ('buy', 1, dict(executed_us=5))):
            with self.subTest(side=side, units=units, bad=bad), self.assertRaises(ValueError):
                self.trade('bad', side, units, 1, **bad)

    def test_execution_dedup_restart_and_rollback(self):
        self.policy(CostMethod.FIFO)
        first = self.trade('t1', 'buy', BTC, 10000, execution='x1')
        self.clock.set_wall(WallSample(Instant(2000)))
        fresh = self.connect()
        self.assertEqual(self.trade('t1', 'buy', BTC, 10000, execution='x1', store=fresh), first)
        self.assertEqual(self.trade('t2', 'buy', BTC, 10000, execution='x1', store=fresh), first)
        with self.assertRaisesRegex(ValueError, 'command ID conflict'):
            self.trade('t1', 'buy', BTC, 10001, execution='x1')
        with self.assertRaisesRegex(ValueError, 'execution ID conflict'):
            self.trade('t3', 'buy', BTC, 10001, execution='x1')
        self.open('other')
        with self.assertRaisesRegex(ValueError, 'execution ID conflict'):
            self.trade('t4', 'buy', BTC, 10000, execution='x1', book='other')
        before = self.perf([self.mark()])
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("CREATE TRIGGER fail AFTER INSERT ON trades BEGIN SELECT RAISE(ABORT,'injected'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.trade('t5', 'sell', BTC // 2, 20000)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.trade('o1', 'buy', BTC, 10000, book='other')
            db.execute('DROP TRIGGER fail')
            self.assertEqual(db.execute('SELECT count(*) FROM trades').fetchone(), (1,))
            self.assertEqual(self.perf([self.mark()]), before)
            with self.assertRaisesRegex(ValueError, 'cost_policy_locked'):
                self.policy(CostMethod.LIFO, 'pol-late')
            for sql in ('DELETE FROM trades', "UPDATE trades SET quote_units='1'",
                        "UPDATE cost_policies SET method='lifo'", 'DELETE FROM cost_policies'):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
        self.assertEqual(self.trade('t5', 'sell', BTC // 2, 20000).event.sequence, 3)
        after = self.perf([self.mark()], store=self.connect())
        self.assertEqual((after[(None, 'BTC')].realized, after[(None, 'BTC')].unrealized), (15000, 15000))

    def drop_v6(self, db):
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
        for table in ('funding', 'holds', 'parent_events'):
            db.execute(f'DROP TRIGGER next_seq_{table}')

    def test_upgrade_real_v5_layout_preserves_events(self):
        self.fund('USD', 100, 'fund', scale=2)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            self.drop_v6(db)
            funding_journal.order_triggers(db, ('funding', 'holds', 'parent_events'))
            db.execute('PRAGMA user_version=5')
        migrated = self.connect()
        with closing(sqlite3.connect(migrated.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (12,))
        self.assertEqual(migrated.allocation('parent', 'main', 'USD').bot_free_units('bot'), 100)
        self.policy(CostMethod.FIFO, store=migrated)
        self.assertEqual(self.trade('b1', 'buy', BTC, 10000, store=migrated).event.sequence, 3)

    def test_malformed_v5_does_not_advance(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            self.drop_v6(db)
            funding_journal.order_triggers(db, ('funding', 'holds', 'parent_events'))
            db.execute('DROP TRIGGER prevent_DELETE_parent_events')
            db.execute('PRAGMA user_version=5')
            db.commit()
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (5,))
