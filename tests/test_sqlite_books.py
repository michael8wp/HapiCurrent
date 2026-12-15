import sqlite3
import unittest

import run
from fastapi.testclient import TestClient
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.clocks import ManualClock, WallSample
from backend.sqlite_books import SQLiteBooks
from backend.time_us import Instant
from contracts import OpenPaperBook


def request(account="a", book="one", command="open", amount="9007199254740993.01"):
    return OpenPaperBook.model_validate(dict(
        account_id=account, book_id=book, command_id=command,
        opening_balances=[] if amount is None else [
            dict(asset="USD", decimal_places=2, amount=amount),
            dict(asset="XRP", decimal_places=8, amount="0.00000001"),
        ],
    ))


class SQLiteTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock(WallSample(Instant(-1)))
        self.scales = {"USD": 2, "XRP": 8}
        self.connect = lambda: SQLiteBooks(self.root, self.clock, self.scales)
        self.books = self.connect()

    def test_reopen_from_postings_preserves_exact_amounts_and_isolation(self):
        self.assertIsNone(self.books.snapshot("a", "one"))
        original = self.books.open(request(amount="123456789012345678901.01"))
        empty = self.books.open(request(account="b", amount=None))
        self.clock.set_wall(WallSample(Instant(99)))
        fresh = self.connect()
        self.assertEqual(fresh.snapshot("a", "one"), original)
        self.assertEqual(fresh.snapshot("b", "one"), empty)
        self.assertEqual([p.units for p in original.balances], [12345678901234567890101, 1])
        with closing(sqlite3.connect(self.books.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (12,))
            self.assertEqual(db.execute("SELECT count(*) FROM postings").fetchone(), (4,))

    def test_retries_and_conflicts_across_connections(self):
        first = self.books.open(request())
        self.clock.set_wall(WallSample(Instant(42)))
        fresh = self.connect()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(fresh.open, [request(), request()])), [first, first])
        for conflict in (request(amount="2"), request(book="two"), request(command="again")):
            with self.assertRaises(ValueError):
                fresh.open(conflict)
        self.assertEqual(fresh.snapshot("a", "one"), first)
        self.assertIsNone(fresh.snapshot("a", "two"))

    def test_mid_write_failure_rolls_back_even_the_command(self):
        with closing(sqlite3.connect(self.books.path)) as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON postings WHEN NEW.idx=2
                          BEGIN SELECT RAISE(ABORT,'injected'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
                self.books.open(request())
            self.assertIsNone(self.connect().snapshot("a", "one"))
            self.assertEqual(db.execute("SELECT count(*) FROM postings").fetchone(), (0,))
            db.execute("DROP TRIGGER fail")
        self.assertEqual(self.books.open(request()).event.sequence, 1)

    def test_append_only_and_unknown_schema(self):
        self.books.open(request())
        with closing(sqlite3.connect(self.books.path)) as db:
            for sql in ("DELETE FROM postings", "UPDATE openings SET seq=1",
                        "DELETE FROM openings", "UPDATE postings SET units='0'",
                        "INSERT INTO postings SELECT stream,99,ledger,asset,scale,units FROM postings LIMIT 1"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(ValueError):
            self.connect()

    def test_fresh_apps_read_only_the_selected_book(self):
        url = "/api/v1/portfolio/paper"
        first = run.create_app(books=self.books, selected_book=("a", "one"))
        with TestClient(first) as client:
            self.assertEqual(client.get(url).json()["status"], "unconfigured")
            first.state.books.open(request(amount="12.34"))
            before = client.get(url).json()
            self.assertEqual(before["status"], "configured")
            self.assertEqual(before["snapshot"]["cash_balances"][0]["available"], 12.34)
            self.assertIsNone(before["snapshot"]["total_equity"])
        self.clock.set_wall(WallSample(Instant(123)))
        fresh = run.create_app(books=self.connect(), selected_book=("a", "one"))
        with TestClient(fresh) as client:
            self.assertEqual(client.get(url).json(), before)
            self.assertEqual(client.post(url).status_code, 405)
        other = run.create_app(books=self.connect(), selected_book=("b", "one"))
        with TestClient(other) as client:
            self.assertEqual(client.get(url).json()["status"], "unconfigured")

    def test_v1_refuses_lossy_balance_without_changing_exact_snapshot(self):
        original = self.books.open(request())
        app = run.create_app(books=self.books, selected_book=("a", "one"))
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/portfolio/paper").status_code, 409)
        self.assertEqual(self.books.snapshot("a", "one"), original)

    def test_simultaneous_first_open_is_single_effect(self):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.books.open, [request(), request()]))
        self.assertEqual(results[0], results[1])
        with closing(sqlite3.connect(self.books.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM postings").fetchone(), (4,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_remainders_survive_retry_reopen_and_same_microsecond_replay(self):
        from unittest.mock import patch
        from backend.clocks import ReplayClock
        samples = [WallSample(Instant(-1), n) for n in (123, 999)]
        with patch.object(self.clock, "wall", side_effect=samples):
            original = self.books.open(request())
        fresh = self.connect()
        self.assertEqual(fresh.open(request()), original)
        self.assertEqual(original.to_wire().get("as_of_remainder_ns"), 999)
        snapshot = fresh.snapshot("a", "one")
        assert snapshot is not None
        event = snapshot.event
        replay = ReplayClock(event.received_sample())
        self.assertEqual(replay.wall(), samples[0])
        replay.apply(event.processed_sample(), elapsed_ns=876)
        self.assertEqual(replay.wall(), samples[1])
        self.assertEqual(event.sequence, 1)

    def test_v1_migration_preserves_unknown_precision_and_postings(self):
        before = self.books.open(request())
        with closing(sqlite3.connect(self.books.path)) as db, db:
            for name in ("received_remainder_ns", "processed_remainder_ns"):
                if name in {r[1] for r in db.execute("PRAGMA table_info(openings)")}:
                    db.execute("ALTER TABLE openings DROP COLUMN " + name)
            db.execute('DROP TABLE IF EXISTS archives')
            db.execute('DROP TABLE IF EXISTS restores')
            db.execute('DROP TABLE IF EXISTS deletions')
            db.execute('DROP TABLE IF EXISTS order_events')
            db.execute('DROP TABLE IF EXISTS orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            for table in ('funding', 'holds', 'parent_events', 'trades'):
                db.execute(f'DROP TRIGGER IF EXISTS archived_{table}')
            db.execute("DROP TABLE cost_policies")
            db.execute("DROP TABLE trades")
            db.execute("DROP TABLE parent_events")
            db.execute("DROP TABLE holds")
            db.execute("DROP TABLE funding")
            db.execute("PRAGMA user_version=1")
        migrated = self.connect().open(request())
        self.assertEqual(migrated.balances, before.balances)
        self.assertEqual(migrated.event.received_time_us, Instant(-1))
        self.assertIsNone(migrated.to_wire()["as_of_remainder_ns"])
        with self.assertRaises(ValueError):
            migrated.event.received_sample()
        self.assertEqual(self.connect().snapshot("a", "one"), migrated)
        self.assertEqual(self.connect().open(request(account="b")).event.processed_remainder_ns, 0)
        with closing(sqlite3.connect(self.books.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (12,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM openings")

    def test_failed_upgrade_is_atomic_and_leaves_version_untouched(self):
        with closing(sqlite3.connect(self.books.path)) as db, db:
            db.execute("ALTER TABLE openings DROP COLUMN received_remainder_ns")
            db.execute("ALTER TABLE openings DROP COLUMN processed_remainder_ns")
            db.execute('DROP TABLE IF EXISTS archives')
            db.execute('DROP TABLE IF EXISTS restores')
            db.execute('DROP TABLE IF EXISTS deletions')
            db.execute('DROP TABLE IF EXISTS order_events')
            db.execute('DROP TABLE IF EXISTS orders')
            for market in ('exposure_ceilings', 'order_admissions', 'sim_evaluations', 'sim_liquidity', 'market_trades', 'market_batches', 'market_depth', 'venue_profiles'):
                db.execute(f'DROP TABLE IF EXISTS {market}')
            for table in ('funding', 'holds', 'parent_events', 'trades'):
                db.execute(f'DROP TRIGGER IF EXISTS archived_{table}')
            db.execute("DROP TABLE cost_policies")
            db.execute("DROP TABLE trades")
            db.execute("DROP TABLE parent_events")
            db.execute("DROP TABLE holds")
            db.execute("DROP TABLE funding")
            db.execute("PRAGMA user_version=1")
        from unittest.mock import patch
        real_connect = self.books._connect
        calls = []

        def fail_second_alter(action, *_):
            if action == sqlite3.SQLITE_ALTER_TABLE:
                calls.append(action)
                if len(calls) == 2:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect():
            db = real_connect()
            db.set_authorizer(fail_second_alter)
            return db

        with patch.object(SQLiteBooks, "_connect", side_effect=connect):
            with self.assertRaises(sqlite3.DatabaseError):
                self.connect()
        self.assertEqual(len(calls), 2)
        with closing(real_connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertNotIn("received_remainder_ns", {r[1] for r in db.execute("PRAGMA table_info(openings)")})
        self.assertIsNone(self.connect().snapshot("a", "one"))
