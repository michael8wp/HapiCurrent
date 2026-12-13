"""SQLite opening journal. Each account/book pair starts its own stream."""

import sqlite3
from contextlib import closing
from pathlib import Path

from backend.clocks import Clock
from backend.journal_order import JournalEvent
from backend.paper_books import BookRegistry, OpeningSnapshot
from backend.paper_journal import Posting, Transaction
from backend.time_us import Instant
from contracts import OpenPaperBook


class SQLiteBooks:
    def __init__(self, data_root: Path, clock: Clock, asset_scales: dict[str, int]):
        self.path = data_root.resolve() / "paper-books.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._scales = dict(asset_scales)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 2:
                return
            if version == 1:
                self._upgrade_v1(db)
                return
            if version or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise ValueError("not an empty or supported paper journal")
            db.execute("""CREATE TABLE openings (
                account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
                stream TEXT NOT NULL UNIQUE, seq INTEGER NOT NULL CHECK(seq=1),
                received_us INTEGER NOT NULL, processed_us INTEGER NOT NULL,
                payload TEXT NOT NULL, row_count INTEGER NOT NULL CHECK(row_count>=0),
                PRIMARY KEY(account,book), UNIQUE(account,command))""")
            db.execute("""CREATE TABLE postings (
                stream TEXT NOT NULL REFERENCES openings(stream), idx INTEGER NOT NULL,
                ledger TEXT NOT NULL, asset TEXT NOT NULL, scale INTEGER NOT NULL,
                units TEXT NOT NULL, PRIMARY KEY(stream,idx))""")
            for table in ("openings", "postings"):
                for action in ("UPDATE", "DELETE"):
                    # Only fixed internal identifiers, never request data.
                    ddl = (f"CREATE TRIGGER prevent_{action}_{table} BEFORE {action} ON {table} "
                           "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
                    db.execute(ddl)
            db.execute("""CREATE TRIGGER posting_bounds BEFORE INSERT ON postings
                          WHEN NEW.idx < 0 OR NEW.idx >= COALESCE((SELECT row_count
                          FROM openings WHERE stream=NEW.stream),0)
                          BEGIN SELECT RAISE(ABORT,'invalid posting index'); END""")
            self._upgrade_v1(db)

    @staticmethod
    def _upgrade_v1(db):
        # Under BEGIN IMMEDIATE. NULL records lost precision, not a sampled zero.
        expected = {
            "openings": "account book command stream seq received_us processed_us payload row_count",
            "postings": "stream idx ledger asset scale units",
        }
        for table, columns in expected.items():
            names = [r[1] for r in db.execute("SELECT * FROM pragma_table_info(?)", (table,))]
            if names != columns.split():
                raise ValueError("unexpected v1 paper journal schema")
        for column in ("received_remainder_ns", "processed_remainder_ns"):
            db.execute(f"ALTER TABLE openings ADD COLUMN {column} INTEGER "
                       f"CHECK({column} IS NULL OR (typeof({column})='integer' "
                       f"AND {column} BETWEEN 0 AND 999))")
        db.execute("PRAGMA user_version=2")

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        return db

    def snapshot(self, account_id: str, book_id: str) -> OpeningSnapshot | None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            return self._read(db, account_id, book_id)

    @staticmethod
    def _read(db, account, book):
        row = db.execute("""SELECT stream,seq,command,received_us,processed_us,row_count,
                                   received_remainder_ns,processed_remainder_ns
                            FROM openings WHERE account=? AND book=?""", (account, book)).fetchone()
        if row is None:
            return None
        stream, seq, command, received, processed, count, received_ns, processed_ns = row
        event = JournalEvent(stream, seq, command, Instant(received), Instant(processed),
                             received_remainder_ns=received_ns, processed_remainder_ns=processed_ns)
        rows = db.execute("""SELECT idx,ledger,asset,scale,units FROM postings
                             WHERE stream=? ORDER BY idx""", (stream,))
        postings = []
        for idx, ledger, asset, scale, units in rows:
            if idx != len(postings) or str(int(units)) != units:
                raise ValueError("invalid journal posting")
            postings.append(Posting(ledger, asset, scale, int(units)))
        if len(postings) != count:
            raise ValueError("incomplete journal")
        tx = Transaction(event, tuple(postings)) if postings else None
        return OpeningSnapshot(account, book, event, tx)

    def open(self, request: OpenPaperBook) -> OpeningSnapshot:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT payload FROM openings WHERE account=? AND command=?",
                                  (request.account_id, request.command_id)).fetchone()
            if previous is not None:
                if OpenPaperBook.model_validate_json(previous[0]) != request:
                    raise ValueError("command ID conflict")
                original = self._read(db, request.account_id, request.book_id)
                if original is None:
                    raise ValueError("missing journal entry")
                return original
            if self._read(db, request.account_id, request.book_id) is not None:
                raise ValueError("book already open")
            candidate = BookRegistry(self.path.parent, self._clock, self._scales).open(request)
            event = candidate.event
            rows = candidate.transaction.postings if candidate.transaction else ()
            db.execute("""INSERT INTO openings (account, book, command, stream, seq, received_us,
                        processed_us, payload, row_count, received_remainder_ns, processed_remainder_ns)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (
                request.account_id, request.book_id, request.command_id, event.stream_id,
                event.sequence, event.received_time_us.unix_us, event.processed_time_us.unix_us,
                request.model_dump_json(), len(rows), event.received_remainder_ns,
                event.processed_remainder_ns))
            db.executemany("INSERT INTO postings VALUES (?,?,?,?,?,?)", (
                (event.stream_id, idx, p.ledger_account, p.asset, p.decimal_places, str(p.units))
                for idx, p in enumerate(rows)))
            return candidate
