"""Immutable post-opening events: funding, returns, holds, releases and paper trade fills.

Every event shares the book stream after opening sequence 1 and posts balanced legs.
Internal moves carry lots and basis without realizing P&L; only trade disposals realize.
Selection among several lots follows the one workspace-wide cost policy, locked by the first trade
in any book.
"""

import json
from dataclasses import astuple, dataclass, field
from fractions import Fraction

from backend.allocations import AssetAllocation, BotShare
from backend.capabilities import Scope
from backend.journal_order import JournalEvent
from backend.lots import CostMethod, Lot, pooled_basis, take
from backend.paper_journal import Posting, Transaction
from backend.performance import TradeFill
from backend.time_us import Instant

_FUNDING = ('account book command seq binding bot asset scale units received_us processed_us '
            'received_ns processed_ns')
_HOLDS = ('account book command seq kind hold binding bot asset scale units received_us processed_us '
          'received_ns processed_ns')
_V5_TABLES = ('funding', 'holds', 'parent_events')
_EVENTS = _V5_TABLES + ('trades',)
_TRADES = ('account book command seq execution bot side base base_scale base_units quote quote_scale '
           'quote_units fee_units fee_asset executed_us executed_ns received_us processed_us '
           'received_ns processed_ns')
_PARENT_KINDS = {'return': 'return', 'parent_hold': 'hold', 'parent_release': 'release'}


def _columns(db, table):
    return [r[1] for r in db.execute('SELECT * FROM pragma_table_info(?)', (table,))]


def _triggers(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}


def upgrade(db):
    expected = {f'prevent_{op}_{table}' for op in ('UPDATE', 'DELETE') for table in ('openings', 'postings')}
    if not expected.union({'posting_bounds'}).issubset(_triggers(db)):
        raise ValueError('missing opening journal guards')
    for table, columns in (
        ('openings', 'account book command stream seq received_us processed_us payload row_count '
                     'received_remainder_ns processed_remainder_ns'),
        ('postings', 'stream idx ledger asset scale units'),
    ):
        if _columns(db, table) != columns.split():
            raise ValueError('unexpected opening journal layout')
    db.execute("""CREATE TABLE funding (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 2), binding TEXT NOT NULL,
        bot TEXT NOT NULL, asset TEXT NOT NULL, scale INTEGER NOT NULL,
        units TEXT NOT NULL, received_us INTEGER NOT NULL, processed_us INTEGER NOT NULL,
        received_ns INTEGER NOT NULL CHECK(received_ns BETWEEN 0 AND 999),
        processed_ns INTEGER NOT NULL CHECK(processed_ns BETWEEN 0 AND 999),
        PRIMARY KEY(account,book,seq), UNIQUE(account,command),
        FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    for op in ('UPDATE', 'DELETE'):
        db.execute(f"CREATE TRIGGER prevent_{op}_funding BEFORE {op} ON funding "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    db.execute('PRAGMA user_version=3')


def upgrade_holds(db):
    """v3 -> v4 under BEGIN IMMEDIATE. Existing funding rows keep their sequence."""
    if (not {'prevent_UPDATE_funding', 'prevent_DELETE_funding'}.issubset(_triggers(db))
            or _columns(db, 'funding') != _FUNDING.split()):
        raise ValueError('unexpected funding journal layout')
    db.execute("""CREATE TABLE holds (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 2),
        kind TEXT NOT NULL CHECK(kind IN ('hold','release')), hold TEXT NOT NULL,
        binding TEXT NOT NULL, bot TEXT NOT NULL, asset TEXT NOT NULL, scale INTEGER NOT NULL,
        units TEXT NOT NULL, received_us INTEGER NOT NULL, processed_us INTEGER NOT NULL,
        received_ns INTEGER NOT NULL CHECK(received_ns BETWEEN 0 AND 999),
        processed_ns INTEGER NOT NULL CHECK(processed_ns BETWEEN 0 AND 999),
        CHECK((kind = 'hold') = (hold = command)),
        PRIMARY KEY(account,book,seq), UNIQUE(account,command),
        FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    db.execute("CREATE UNIQUE INDEX one_release ON holds(account,book,hold) WHERE kind='release'")
    for op in ('UPDATE', 'DELETE'):
        db.execute(f"CREATE TRIGGER prevent_{op}_holds BEFORE {op} ON holds "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    order_triggers(db, ('funding', 'holds'))
    db.execute("""CREATE TRIGGER release_matches_hold BEFORE INSERT ON holds WHEN NEW.kind='release'
        AND NOT EXISTS (SELECT 1 FROM holds WHERE account=NEW.account AND book=NEW.book AND kind='hold'
                        AND command=NEW.hold AND bot=NEW.bot AND asset=NEW.asset AND scale=NEW.scale
                        AND units=NEW.units)
        BEGIN SELECT RAISE(ABORT,'release without matching hold'); END""")
    db.execute('PRAGMA user_version=4')


def order_triggers(db, tables):
    """One contiguous stream and one command namespace across the given event tables."""
    count = ' + '.join(f'(SELECT count(*) FROM {t} WHERE account=NEW.account AND book=NEW.book)' for t in tables)
    for table in tables:
        others = ' OR '.join(f'EXISTS (SELECT 1 FROM {t} WHERE account=NEW.account AND command=NEW.command)'
                             for t in tables if t != table)
        db.execute(f"""CREATE TRIGGER next_seq_{table} BEFORE INSERT ON {table}
            WHEN NEW.seq != 2 + {count} OR {others}
            BEGIN SELECT RAISE(ABORT,'invalid event order'); END""")


def upgrade_parent(db):
    """v4 -> v5 under BEGIN IMMEDIATE: manual returns and parent holds in the same stream."""
    expected = {f'prevent_{op}_{t}' for op in ('UPDATE', 'DELETE') for t in ('funding', 'holds')}
    if (not expected.union({'next_seq_funding', 'next_seq_holds', 'release_matches_hold'}).issubset(_triggers(db))
            or _columns(db, 'funding') != _FUNDING.split() or _columns(db, 'holds') != _HOLDS.split()):
        raise ValueError('unexpected hold journal layout')
    db.execute("""CREATE TABLE parent_events (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 2),
        kind TEXT NOT NULL CHECK(kind IN ('return','hold','release')), hold TEXT NOT NULL,
        binding TEXT NOT NULL, bot TEXT, asset TEXT NOT NULL, scale INTEGER NOT NULL,
        units TEXT NOT NULL, received_us INTEGER NOT NULL, processed_us INTEGER NOT NULL,
        received_ns INTEGER NOT NULL CHECK(received_ns BETWEEN 0 AND 999),
        processed_ns INTEGER NOT NULL CHECK(processed_ns BETWEEN 0 AND 999),
        CHECK((kind = 'release') = (hold != command)),
        CHECK((kind = 'return') = (bot IS NOT NULL)),
        PRIMARY KEY(account,book,seq), UNIQUE(account,command),
        FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    db.execute("CREATE UNIQUE INDEX one_parent_release ON parent_events(account,book,hold) WHERE kind='release'")
    for op in ('UPDATE', 'DELETE'):
        db.execute(f"CREATE TRIGGER prevent_{op}_parent_events BEFORE {op} ON parent_events "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    for table in ('funding', 'holds'):
        db.execute(f'DROP TRIGGER next_seq_{table}')
    order_triggers(db, _V5_TABLES)
    db.execute("""CREATE TRIGGER release_matches_parent_hold BEFORE INSERT ON parent_events
        WHEN NEW.kind='release' AND NOT EXISTS (SELECT 1 FROM parent_events WHERE account=NEW.account
            AND book=NEW.book AND kind='hold' AND command=NEW.hold AND asset=NEW.asset
            AND scale=NEW.scale AND units=NEW.units)
        BEGIN SELECT RAISE(ABORT,'release without matching hold'); END""")
    db.execute('PRAGMA user_version=5')


def upgrade_trades(db):
    """v5 -> v6 under BEGIN IMMEDIATE: paper fills in the stream and one global lockable cost policy."""
    expected = {f'prevent_{op}_{t}' for op in ('UPDATE', 'DELETE') for t in _V5_TABLES}
    expected |= {f'next_seq_{t}' for t in _V5_TABLES} | {'release_matches_parent_hold'}
    if (not expected.issubset(_triggers(db)) or _columns(db, 'funding') != _FUNDING.split()
            or _columns(db, 'holds') != _HOLDS.split() or _columns(db, 'parent_events') != _HOLDS.split()):
        raise ValueError('unexpected parent journal layout')
    db.execute("""CREATE TABLE trades (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 2), execution TEXT NOT NULL, bot TEXT,
        side TEXT NOT NULL CHECK(side IN ('buy','sell')),
        base TEXT NOT NULL, base_scale INTEGER NOT NULL, base_units TEXT NOT NULL,
        quote TEXT NOT NULL, quote_scale INTEGER NOT NULL, quote_units TEXT NOT NULL,
        fee_units TEXT, fee_asset TEXT, executed_us INTEGER NOT NULL,
        executed_ns INTEGER CHECK(executed_ns IS NULL OR executed_ns BETWEEN 0 AND 999),
        received_us INTEGER NOT NULL, processed_us INTEGER NOT NULL,
        received_ns INTEGER NOT NULL CHECK(received_ns BETWEEN 0 AND 999),
        processed_ns INTEGER NOT NULL CHECK(processed_ns BETWEEN 0 AND 999),
        CHECK(base != quote),
        PRIMARY KEY(account,book,seq), UNIQUE(account,command), UNIQUE(account,execution),
        FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    # Database-wide history: no account or book. Its command IDs are their own namespace.
    db.execute("""CREATE TABLE cost_policies (
        command TEXT NOT NULL UNIQUE, revision INTEGER PRIMARY KEY CHECK(revision >= 1),
        method TEXT NOT NULL CHECK(method IN ('fifo','lifo','average')), binding TEXT NOT NULL,
        recorded_us INTEGER NOT NULL, recorded_ns INTEGER NOT NULL CHECK(recorded_ns BETWEEN 0 AND 999))""")
    for table in ('trades', 'cost_policies'):
        for op in ('UPDATE', 'DELETE'):
            db.execute(f"CREATE TRIGGER prevent_{op}_{table} BEFORE {op} ON {table} "
                       "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    for table in _V5_TABLES:
        db.execute(f'DROP TRIGGER next_seq_{table}')
    order_triggers(db, _EVENTS)
    db.execute("""CREATE TRIGGER policy_order BEFORE INSERT ON cost_policies
        WHEN NEW.revision != 1 + (SELECT count(*) FROM cost_policies)
        BEGIN SELECT RAISE(ABORT,'invalid policy order'); END""")
    db.execute("""CREATE TRIGGER policy_locked BEFORE INSERT ON cost_policies
        WHEN EXISTS (SELECT 1 FROM trades)
        BEGIN SELECT RAISE(ABORT,'cost policy locked'); END""")
    db.execute("""CREATE TRIGGER trade_requires_policy BEFORE INSERT ON trades
        WHEN NOT EXISTS (SELECT 1 FROM cost_policies)
        BEGIN SELECT RAISE(ABORT,'cost policy required'); END""")
    db.execute('PRAGMA user_version=6')


def _current_archive(account, book):
    return (f"EXISTS (SELECT 1 FROM archives a WHERE a.account={account} AND a.book={book} AND NOT EXISTS "
            f"(SELECT 1 FROM restores r WHERE r.account=a.account AND r.archive=a.command))")


def upgrade_archives(db):
    """v6 -> v7 under BEGIN IMMEDIATE: archive, restore and confirmed permanent deletion of runs.

    Archived books reject every event insert. A restore reopens the same book; it never merges.
    Rows may be deleted only for a book with a recorded deletion, which requires a current archive.
    """
    expected = {f'prevent_{op}_{t}' for op in ('UPDATE', 'DELETE')
                for t in _EVENTS + ('cost_policies', 'openings', 'postings')}
    expected |= {f'next_seq_{t}' for t in _EVENTS} | {'policy_order', 'policy_locked', 'trade_requires_policy'}
    if (not expected.issubset(_triggers(db)) or _columns(db, 'trades') != _TRADES.split()
            or _columns(db, 'cost_policies') != 'command revision method binding recorded_us recorded_ns'.split()):
        raise ValueError('unexpected trade journal layout')
    db.execute("""CREATE TABLE archives (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 1), successor TEXT CHECK(successor IS NULL OR successor != book),
        binding TEXT NOT NULL, archived_us INTEGER NOT NULL,
        archived_ns INTEGER NOT NULL CHECK(archived_ns BETWEEN 0 AND 999),
        UNIQUE(account,command), FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    db.execute("""CREATE TABLE restores (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL, archive TEXT NOT NULL,
        binding TEXT NOT NULL, restored_us INTEGER NOT NULL,
        restored_ns INTEGER NOT NULL CHECK(restored_ns BETWEEN 0 AND 999),
        UNIQUE(account,command), UNIQUE(account,archive),
        FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    db.execute("""CREATE TABLE deletions (
        account TEXT NOT NULL, book TEXT NOT NULL, command TEXT NOT NULL, stream TEXT NOT NULL UNIQUE,
        archive TEXT NOT NULL, seq INTEGER NOT NULL, trades INTEGER NOT NULL CHECK(trades >= 0),
        binding TEXT NOT NULL, deleted_us INTEGER NOT NULL,
        deleted_ns INTEGER NOT NULL CHECK(deleted_ns BETWEEN 0 AND 999),
        PRIMARY KEY(account,book), UNIQUE(account,command))""")
    deleted = 'EXISTS (SELECT 1 FROM deletions d WHERE d.account=OLD.account AND d.book=OLD.book)'
    for table in _EVENTS + ('openings', 'archives', 'restores', 'postings'):
        condition = ('EXISTS (SELECT 1 FROM deletions d WHERE d.stream=OLD.stream)'
                     if table == 'postings' else deleted)
        db.execute(f'DROP TRIGGER IF EXISTS prevent_DELETE_{table}')
        db.execute(f"CREATE TRIGGER prevent_DELETE_{table} BEFORE DELETE ON {table} WHEN NOT {condition} "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    for op, table in (('UPDATE', 'archives'), ('UPDATE', 'restores'), ('UPDATE', 'deletions'),
                      ('DELETE', 'deletions')):
        db.execute(f'DROP TRIGGER IF EXISTS prevent_{op}_{table}')
        db.execute(f"CREATE TRIGGER prevent_{op}_{table} BEFORE {op} ON {table} "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    current = _current_archive('NEW.account', 'NEW.book')
    for table in _EVENTS:
        db.execute(f'DROP TRIGGER IF EXISTS archived_{table}')
        db.execute(f"""CREATE TRIGGER archived_{table} BEFORE INSERT ON {table} WHEN {current}
            BEGIN SELECT RAISE(ABORT,'archived book'); END""")
    db.execute('DROP TRIGGER IF EXISTS deleted_openings')
    db.execute("""CREATE TRIGGER deleted_openings BEFORE INSERT ON openings
        WHEN EXISTS (SELECT 1 FROM deletions WHERE account=NEW.account AND book=NEW.book)
        BEGIN SELECT RAISE(ABORT,'deleted book'); END""")
    count = ' + '.join(f'(SELECT count(*) FROM {t} WHERE account=NEW.account AND book=NEW.book)' for t in _EVENTS)

    def commands(*tables):
        return ' OR '.join(f'EXISTS (SELECT 1 FROM {t} WHERE account=NEW.account AND command=NEW.command)'
                           for t in _EVENTS + ('openings',) + tables)
    db.execute(f"""CREATE TRIGGER archive_order BEFORE INSERT ON archives
        WHEN NEW.seq != 1 + {count} OR {current} OR {commands('restores', 'deletions')}
          OR (NEW.successor IS NOT NULL AND NOT EXISTS
              (SELECT 1 FROM openings WHERE account=NEW.account AND book=NEW.successor))
        BEGIN SELECT RAISE(ABORT,'invalid archive'); END""")
    open_holds = ' OR '.join(
        f"""EXISTS (SELECT 1 FROM {t} h WHERE h.account=NEW.account AND h.book=NEW.book AND h.kind='hold'
               AND NOT EXISTS (SELECT 1 FROM {t} r WHERE r.account=h.account AND r.book=h.book
                               AND r.kind='release' AND r.hold=h.command))""" for t in ('holds', 'parent_events'))
    db.execute(f"""CREATE TRIGGER archive_without_holds BEFORE INSERT ON archives WHEN {open_holds}
        BEGIN SELECT RAISE(ABORT,'open holds'); END""")
    exact = ("EXISTS (SELECT 1 FROM archives a WHERE a.account=NEW.account AND a.book=NEW.book "
             "AND a.command=NEW.archive AND NOT EXISTS (SELECT 1 FROM restores r "
             "WHERE r.account=a.account AND r.archive=a.command))")
    db.execute(f"""CREATE TRIGGER restore_order BEFORE INSERT ON restores
        WHEN NOT {exact} OR {commands('archives', 'deletions')}
        BEGIN SELECT RAISE(ABORT,'invalid restore'); END""")
    db.execute(f"""CREATE TRIGGER deletion_order BEFORE INSERT ON deletions
        WHEN NOT {exact} OR {commands('archives', 'restores')}
          OR NEW.stream IS NOT (SELECT stream FROM openings WHERE account=NEW.account AND book=NEW.book)
          OR NEW.seq IS NOT (SELECT seq FROM archives WHERE account=NEW.account AND command=NEW.archive)
          OR NEW.trades != (SELECT count(*) FROM trades WHERE account=NEW.account AND book=NEW.book)
        BEGIN SELECT RAISE(ABORT,'invalid deletion'); END""")
    db.execute('DROP TRIGGER policy_locked')
    db.execute("""CREATE TRIGGER policy_locked BEFORE INSERT ON cost_policies
        WHEN EXISTS (SELECT 1 FROM trades) OR EXISTS (SELECT 1 FROM deletions WHERE trades > 0)
        BEGIN SELECT RAISE(ABORT,'cost policy locked'); END""")
    db.execute('PRAGMA user_version=7')


def upgrade_exports(db):
    """v7 -> v8 under BEGIN IMMEDIATE: a deletion must carry the SHA-256 of its verified export file.

    Deletions recorded under v7 have no export; they keep a NULL digest. New ones must have 64 lowercase hex.
    """
    expected = {f'prevent_DELETE_{t}' for t in _EVENTS + ('openings', 'archives', 'restores', 'postings')}
    expected |= {'prevent_UPDATE_archives', 'prevent_UPDATE_restores', 'prevent_UPDATE_deletions',
                 'prevent_DELETE_deletions', 'deleted_openings', 'archive_order', 'archive_without_holds',
                 'restore_order', 'deletion_order', 'policy_locked'} | {f'archived_{t}' for t in _EVENTS}
    if (not expected.issubset(_triggers(db))
            or _columns(db, 'deletions') != 'account book command stream archive seq trades binding deleted_us deleted_ns'.split()
            or _columns(db, 'archives') != 'account book command seq successor binding archived_us archived_ns'.split()
            or _columns(db, 'restores') != 'account book command archive binding restored_us restored_ns'.split()):
        raise ValueError('unexpected archive journal layout')
    db.execute("""ALTER TABLE deletions ADD COLUMN export_sha256 TEXT CHECK(export_sha256 IS NULL OR
        (length(export_sha256)=64 AND export_sha256 NOT GLOB '*[^0-9a-f]*'))""")
    db.execute("""CREATE TRIGGER deletion_export BEFORE INSERT ON deletions
        WHEN NEW.export_sha256 IS NULL OR length(NEW.export_sha256) != 64
          OR NEW.export_sha256 GLOB '*[^0-9a-f]*'
        BEGIN SELECT RAISE(ABORT,'export digest required'); END""")
    db.execute('PRAGMA user_version=8')


_OPEN_ORDER = """EXISTS (SELECT 1 FROM order_events e JOIN orders o ON o.account=e.account AND o.client=e.client
    WHERE o.account={account} AND o.book={book}
      AND e.revision=(SELECT max(revision) FROM order_events WHERE account=e.account AND client=e.client)
      AND e.kind IN ('accepted','filled') AND CAST(e.filled AS INTEGER) < CAST(o.units AS INTEGER))"""


def upgrade_orders(db):
    """v8 -> v9 under BEGIN IMMEDIATE: append-only paper orders and their events (EX-01).

    Money still moves only through holds and trades in the book stream. An order's open hold can be
    released only after an order event stops referencing it, open orders block archival, and order
    rows of archived books are frozen like every other event.
    """
    expected = {'deletion_export', 'deletion_order', 'restore_order', 'archive_order', 'archive_without_holds',
                'deleted_openings', 'policy_locked', 'prevent_UPDATE_deletions', 'prevent_DELETE_deletions'}
    expected |= {f'prevent_DELETE_{t}' for t in _EVENTS + ('openings', 'archives', 'restores', 'postings')}
    expected |= {f'archived_{t}' for t in _EVENTS} | {f'next_seq_{t}' for t in _EVENTS}
    if not expected.issubset(_triggers(db)) or 'export_sha256' not in _columns(db, 'deletions'):
        raise ValueError('unexpected export journal layout')
    db.execute("""CREATE TABLE orders (
        account TEXT NOT NULL, book TEXT NOT NULL, client TEXT NOT NULL, bot TEXT, initiator TEXT NOT NULL,
        payload TEXT NOT NULL, binding TEXT NOT NULL, side TEXT NOT NULL CHECK(side IN ('buy','sell')),
        base TEXT NOT NULL, base_scale INTEGER NOT NULL, quote TEXT NOT NULL, quote_scale INTEGER NOT NULL,
        units TEXT NOT NULL CHECK(CAST(units AS INTEGER) > 0 AND CAST(CAST(units AS INTEGER) AS TEXT) = units),
        limit_price TEXT, tif TEXT NOT NULL, expires_us INTEGER,
        expires_ns INTEGER CHECK(expires_ns IS NULL OR (expires_us IS NOT NULL AND expires_ns BETWEEN 0 AND 999)),
        submitted_us INTEGER NOT NULL, submitted_ns INTEGER NOT NULL CHECK(submitted_ns BETWEEN 0 AND 999),
        PRIMARY KEY(account,client), FOREIGN KEY(account,book) REFERENCES openings(account,book))""")
    db.execute("""CREATE TABLE order_events (
        account TEXT NOT NULL, book TEXT NOT NULL, client TEXT NOT NULL, revision INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('accepted','rejected','filled','cancelled','expired')),
        command TEXT NOT NULL, reason TEXT, filled TEXT NOT NULL CHECK(CAST(filled AS INTEGER) >= 0
            AND CAST(CAST(filled AS INTEGER) AS TEXT) = filled),
        hold TEXT, execution TEXT, binding TEXT NOT NULL, recorded_us INTEGER NOT NULL,
        recorded_ns INTEGER NOT NULL CHECK(recorded_ns BETWEEN 0 AND 999),
        PRIMARY KEY(account,client,revision), UNIQUE(account,command),
        FOREIGN KEY(account,client) REFERENCES orders(account,client))""")
    deleted = 'EXISTS (SELECT 1 FROM deletions d WHERE d.account=OLD.account AND d.book=OLD.book)'
    current = ("EXISTS (SELECT 1 FROM archives a WHERE a.account=NEW.account AND a.book=NEW.book AND NOT EXISTS "
               "(SELECT 1 FROM restores r WHERE r.account=a.account AND r.archive=a.command))")
    for table in ('orders', 'order_events'):
        db.execute(f"CREATE TRIGGER prevent_UPDATE_{table} BEFORE UPDATE ON {table} "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
        db.execute(f"CREATE TRIGGER prevent_DELETE_{table} BEFORE DELETE ON {table} WHEN NOT {deleted} "
                   "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
        db.execute(f"""CREATE TRIGGER archived_{table} BEFORE INSERT ON {table} WHEN {current}
            BEGIN SELECT RAISE(ABORT,'archived book'); END""")
    prev = ("(SELECT {col} FROM order_events p WHERE p.account=NEW.account AND p.client=NEW.client "
            "AND p.revision=NEW.revision-1)")
    units = '(SELECT CAST(units AS INTEGER) FROM orders o WHERE o.account=NEW.account AND o.client=NEW.client)'
    filled = 'CAST(NEW.filled AS INTEGER)'
    prev_filled = f"CAST({prev.format(col='filled')} AS INTEGER)"
    db.execute(f"""CREATE TRIGGER order_event_order BEFORE INSERT ON order_events
        WHEN NOT EXISTS (SELECT 1 FROM orders o WHERE o.account=NEW.account AND o.client=NEW.client
                         AND o.book=NEW.book)
          OR NEW.revision != 1 + (SELECT count(*) FROM order_events WHERE account=NEW.account AND client=NEW.client)
          OR (NEW.revision = 1) != (NEW.kind IN ('accepted','rejected'))
          OR (NEW.kind IN ('accepted','rejected') AND NEW.filled != '0')
          OR (NEW.kind IN ('rejected','cancelled','expired') AND NEW.hold IS NOT NULL)
          OR (NEW.kind = 'rejected' AND NEW.reason IS NULL)
          OR {filled} > {units} OR (NEW.kind = 'filled' AND ({filled} = {units}) != (NEW.hold IS NULL))
          OR (NEW.revision > 1 AND ({prev.format(col='kind')} IN ('rejected','cancelled','expired')
              OR {prev_filled} = {units}))
          OR (NEW.kind = 'filled' AND {filled} <= {prev_filled})
          OR (NEW.kind IN ('cancelled','expired') AND {filled} != {prev_filled})
        BEGIN SELECT RAISE(ABORT,'invalid order event'); END""")
    db.execute('DROP TRIGGER IF EXISTS archive_open_orders')
    db.execute(f"""CREATE TRIGGER archive_open_orders BEFORE INSERT ON archives
        WHEN {_OPEN_ORDER.format(account='NEW.account', book='NEW.book')}
        BEGIN SELECT RAISE(ABORT,'open orders'); END""")
    for table in ('holds', 'parent_events'):
        db.execute(f'DROP TRIGGER IF EXISTS order_hold_{table}')
        db.execute(f"""CREATE TRIGGER order_hold_{table} BEFORE INSERT ON {table}
            WHEN NEW.kind = 'release' AND EXISTS (SELECT 1 FROM order_events e WHERE e.account=NEW.account
                AND e.book=NEW.book AND e.hold=NEW.hold AND e.revision=(SELECT max(revision) FROM order_events
                WHERE account=e.account AND client=e.client))
            BEGIN SELECT RAISE(ABORT,'order hold'); END""")
    db.execute('PRAGMA user_version=9')


def open_orders_exist(db, account, book):
    return db.execute('SELECT ' + _OPEN_ORDER.format(account='?', book='?'), (account, book)).fetchone()[0] == 1


def order_hold(db, account, book, hold):
    """True while an order's latest event still owns this hold (only the executor may release it)."""
    return db.execute("""SELECT 1 FROM order_events e WHERE e.account=? AND e.book=? AND e.hold=?
        AND e.revision=(SELECT max(revision) FROM order_events WHERE account=e.account AND client=e.client)""",
                      (account, book, hold)).fetchone() is not None


def policy_locked(db):
    """The first trade anywhere locks D2 forever, including trades in later deleted archives."""
    return db.execute('SELECT EXISTS (SELECT 1 FROM trades) OR '
                      'EXISTS (SELECT 1 FROM deletions WHERE trades > 0)').fetchone()[0] == 1


def legs(kind, bot):
    """Parent ledgers: available (free) and reserved (held). Bot ledgers: bot:<id> and held:<id>."""
    if kind == 'parent_hold':
        return 'available', 'reserved'
    if kind == 'parent_release':
        return 'reserved', 'available'
    return {'fund': ('available', 'bot:' + bot), 'hold': ('bot:' + bot, 'held:' + bot),
            'release': ('held:' + bot, 'bot:' + bot), 'return': ('bot:' + bot, 'available')}[kind]


def transaction(event, bot, asset, scale, units, kind='fund'):
    if type(units) is not int or not 0 < units < 10**128:
        raise ValueError('invalid funding units')
    source, target = legs(kind, bot)
    return Transaction(event, (Posting(source, asset, scale, -units), Posting(target, asset, scale, units)))


@dataclass
class Journal:
    """Replayed state of one book: lots by (ledger, asset), command history and holds."""
    opening: object
    scales: dict
    lots: dict = field(default_factory=dict)
    history: dict = field(default_factory=dict)
    holds: dict = field(default_factory=dict)
    released: set = field(default_factory=set)
    bots: dict = field(default_factory=dict)
    method: CostMethod | None = None
    policies: list = field(default_factory=list)
    executions: dict = field(default_factory=dict)
    realized: list = field(default_factory=list)


def _add(lots, ledger, asset, rows):
    existing = {lot.lot_id: lot for lot in lots.get((ledger, asset), ())}
    for lot in rows:
        previous = existing.get(lot.lot_id)
        existing[lot.lot_id] = lot if previous is None else previous.merge(lot)
    lots[(ledger, asset)] = tuple(sorted(existing.values(), key=lambda lot: lot.lot_id))


def _take(journal, ledger, asset, units):
    rows = journal.lots.get((ledger, asset), ())
    if sum(lot.units for lot in rows) < units:
        raise ValueError('invalid allocation history')
    taken, remaining = take(rows, units, journal.method)
    if remaining:
        journal.lots[(ledger, asset)] = tuple(sorted(remaining, key=lambda lot: lot.lot_id))
    else:
        del journal.lots[(ledger, asset)]
    return taken


def _move(journal, source, target, asset, units):
    _add(journal.lots, target, asset, _take(journal, source, asset, units))


def free_units(journal, bot, asset):
    ledger = 'available' if bot is None else 'bot:' + bot
    return sum(lot.units for lot in journal.lots.get((ledger, asset), ()))


def _apply(journal, kind, command, hold, binding, tx, bot):
    """bot is None for parent holds and releases, which never touch bot ledgers."""
    first, second = tx.postings
    _move(journal, first.ledger_account, second.ledger_account, first.asset, second.units)
    key = (bot, first.asset, first.decimal_places, second.units)
    if kind == 'fund':
        journal.bots.setdefault(first.asset, {}).setdefault(bot, None)
    elif kind in ('hold', 'parent_hold'):
        journal.holds[command] = key
    elif kind in ('release', 'parent_release'):
        if journal.holds.get(hold) != key or hold in journal.released:
            raise ValueError('invalid allocation history')
        journal.released.add(hold)
    journal.history[command] = (kind, hold, binding, tx)


def trade_transaction(event, fill):
    owner = 'available' if fill.bot_id is None else 'bot:' + fill.bot_id
    sign = 1 if fill.side == 'buy' else -1
    rows = [Posting(owner, fill.base, fill.base_places, sign * fill.base_units),
            Posting('market', fill.base, fill.base_places, -sign * fill.base_units),
            Posting(owner, fill.quote, fill.quote_places, -sign * fill.quote_units),
            Posting('market', fill.quote, fill.quote_places, sign * fill.quote_units)]
    for asset, places in ((fill.base, fill.base_places), (fill.quote, fill.quote_places)):
        if fill.fee_in(asset):
            rows += [Posting(owner, asset, places, -fill.fee_in(asset)), Posting('fees', asset, places, fill.fee_in(asset))]
    return Transaction(event, tuple(rows))


def trade_need(fill):
    """(asset, units) the owner must hold free before the fill."""
    if fill.side == 'buy':
        return fill.quote, fill.quote_units + fill.fee_in(fill.quote)
    return fill.base, fill.base_units + fill.fee_in(fill.base)


def _apply_trade(journal, command, fill, tx):
    if journal.method is None:
        raise ValueError('cost_policy_required')
    if fill.fee_asset is not None and fill.fee_asset not in (fill.base, fill.quote):
        raise ValueError('unsupported_fee_asset')
    for asset, places in ((fill.base, fill.base_places), (fill.quote, fill.quote_places)):
        if journal.scales.setdefault(asset, places) != places:
            raise ValueError('invalid allocation history')
    owner = 'available' if fill.bot_id is None else 'bot:' + fill.bot_id
    stream, seq = tx.event.stream_id, tx.event.sequence
    when = (fill.executed_us, fill.executed_remainder_ns)
    asset, units = trade_need(fill)
    taken = _take(journal, owner, asset, units)
    if fill.side == 'buy':
        received = fill.base_units - fill.fee_in(fill.base)
        if received <= 0:
            raise ValueError('invalid fee')
        basis = Fraction(units) if fill.fee_known else None
        _add(journal.lots, owner, fill.base, (Lot((stream, seq, 0), fill.base, fill.base_places, received, *when,
                                                  basis, fill.quote if basis is not None else None),))
    else:
        proceeds = fill.quote_units - fill.fee_in(fill.quote)
        if proceeds < 0:
            raise ValueError('invalid fee')
        if proceeds:
            _add(journal.lots, owner, fill.quote, (Lot((stream, seq, 2), fill.quote, fill.quote_places,
                                                       proceeds, *when),))
        basis, basis_asset = pooled_basis(taken)
        known = fill.fee_known and basis is not None and basis_asset == fill.quote
        journal.realized.append((fill.bot_id, fill.base, fill.quote, proceeds - basis if known else None))
    if fill.bot_id is not None:
        for asset in (fill.base, fill.quote):
            journal.bots.setdefault(asset, {}).setdefault(fill.bot_id, None)
    journal.executions[fill.execution_id] = command
    journal.history[command] = ('trade', fill.execution_id, fill, tx)


def replay(db, opening):
    """Fold every event in sequence order; any gap, overdraft or mismatch fails closed."""
    event = opening.event
    journal = Journal(opening, {p.asset: p.decimal_places for p in opening.balances})
    # The one global policy; before the first trade anywhere no event depends on the method.
    for command, method, binding_text in db.execute('SELECT command,method,binding FROM cost_policies ORDER BY revision'):
        journal.policies.append((command, CostMethod(method), binding_text))
        journal.method = CostMethod(method)
    postings = opening.transaction.postings if opening.transaction else ()
    for idx, p in enumerate(postings):
        if p.ledger_account == 'available':
            if ('available', p.asset) in journal.lots:
                raise ValueError('invalid allocation history')
            journal.lots[('available', p.asset)] = (Lot(
                (event.stream_id, event.sequence, idx), p.asset, p.decimal_places, p.units,
                event.processed_time_us, event.processed_remainder_ns),)
    rows = db.execute("""SELECT seq,'fund',command,command,binding,bot,asset,scale,units,
                                received_us,processed_us,received_ns,processed_ns
                         FROM funding WHERE account=? AND book=?
                         UNION ALL
                         SELECT seq,kind,command,hold,binding,bot,asset,scale,units,
                                received_us,processed_us,received_ns,processed_ns
                         FROM holds WHERE account=? AND book=?
                         UNION ALL
                         SELECT seq,CASE kind WHEN 'return' THEN 'return' ELSE 'parent_' || kind END,
                                command,hold,binding,bot,asset,scale,units,
                                received_us,processed_us,received_ns,processed_ns
                         FROM parent_events WHERE account=? AND book=?""",
                      (opening.account_id, opening.book_id) * 3).fetchall()
    rows += [(row[3], 'trade') + row for row in db.execute(
        f"SELECT {','.join(_TRADES.split())} FROM trades WHERE account=? AND book=?",
        (opening.account_id, opening.book_id))]
    for expected, row in enumerate(sorted(rows, key=lambda r: r[0]), start=2):
        if row[1] == 'trade':
            (_, _, account, book, command, seq, execution, bot, side, base, bs, bu, quote, qs, qu,
             fee, fee_asset, executed, en, received, processed, rn, pn) = row
            if seq != expected or any(t is not None and (len(t) > 128 or str(int(t)) != t) for t in (bu, qu, fee)):
                raise ValueError('invalid allocation history')
            fill = TradeFill(account, book, bot, execution, side, base, bs, int(bu), quote, qs, int(qu),
                             None if fee is None else int(fee), fee_asset, Instant(executed), en)
            tx_event = JournalEvent(event.stream_id, seq, command, Instant(received), Instant(processed),
                                    received_remainder_ns=rn, processed_remainder_ns=pn)
            _apply_trade(journal, command, fill, trade_transaction(tx_event, fill))
            continue
        seq, kind, command, hold, binding, bot, symbol, scale, text, received, processed, rn, pn = row
        if (seq != expected or symbol not in journal.scales or scale != journal.scales[symbol]
                or len(text) > 128 or str(int(text)) != text):
            raise ValueError('invalid allocation history')
        tx_event = JournalEvent(event.stream_id, seq, command, Instant(received), Instant(processed),
                                received_remainder_ns=rn, processed_remainder_ns=pn)
        tx = transaction(tx_event, bot, symbol, scale, int(text), kind)
        _apply(journal, kind, command, hold, binding, tx, bot)
    return journal


def holding(journal, asset):
    if asset not in journal.scales:
        raise ValueError('asset not held')

    def units(ledger):
        return sum(lot.units for lot in journal.lots.get((ledger, asset), ()))
    bots = tuple(BotShare(bot, units('bot:' + bot), units('held:' + bot))
                 for bot in journal.bots.get(asset, {}))
    return AssetAllocation(asset, journal.scales[asset], units('available'), units('reserved'), bots)


def lots(journal, asset):
    if asset not in journal.scales:
        raise ValueError('asset not held')
    return {ledger: rows for (ledger, symbol), rows in sorted(journal.lots.items()) if symbol == asset}


def binding(scope):
    """Bot events bind the full capability scope; parent events bind the core-supplied initiator."""
    return json.dumps(astuple(scope)) if isinstance(scope, Scope) else json.dumps([scope.value])


def append(db, journal, kind, command, hold, binding, bot, asset, scale, units, received, processed):
    opening = journal.opening
    event = JournalEvent(opening.event.stream_id, len(journal.history) + 2, command,
                         received.instant, processed.instant,
                         received_remainder_ns=received.remainder_ns,
                         processed_remainder_ns=processed.remainder_ns)
    tx = transaction(event, bot, asset, scale, units, kind)
    _apply(journal, kind, command, hold, binding, tx, bot)  # Lot checks fail before any insert.
    times = (received.instant.unix_us, processed.instant.unix_us, received.remainder_ns, processed.remainder_ns)
    if kind == 'fund':
        db.execute('INSERT INTO funding VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            opening.account_id, opening.book_id, command, event.sequence, binding,
            bot, asset, scale, str(units)) + times)
    elif kind in _PARENT_KINDS:
        db.execute('INSERT INTO parent_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            opening.account_id, opening.book_id, command, event.sequence, _PARENT_KINDS[kind], hold, binding,
            bot, asset, scale, str(units)) + times)
    else:
        db.execute('INSERT INTO holds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            opening.account_id, opening.book_id, command, event.sequence, kind, hold, binding,
            bot, asset, scale, str(units)) + times)
    return tx


def append_trade(db, journal, command, fill, received, processed):
    opening = journal.opening
    event = JournalEvent(opening.event.stream_id, len(journal.history) + 2, command,
                         received.instant, processed.instant,
                         received_remainder_ns=received.remainder_ns,
                         processed_remainder_ns=processed.remainder_ns)
    tx = trade_transaction(event, fill)
    _apply_trade(journal, command, fill, tx)  # Lot and policy checks fail before any insert.
    fee = None if fill.fee_units is None else str(fill.fee_units)
    db.execute(f"INSERT INTO trades ({','.join(_TRADES.split())}) VALUES ({','.join('?' * 21)})", (
        opening.account_id, opening.book_id, command, event.sequence, fill.execution_id, fill.bot_id,
        fill.side, fill.base, fill.base_places, str(fill.base_units), fill.quote, fill.quote_places,
        str(fill.quote_units), fee, fill.fee_asset, fill.executed_us.unix_us, fill.executed_remainder_ns,
        received.instant.unix_us, processed.instant.unix_us, received.remainder_ns, processed.remainder_ns))
    return tx


def append_policy(db, command, method, binding, recorded):
    """Append the next global revision; triggers reject it once any book has a trade."""
    revision = db.execute('SELECT count(*) FROM cost_policies').fetchone()[0] + 1
    db.execute('INSERT INTO cost_policies VALUES (?,?,?,?,?,?)', (
        command, revision, method.value, binding, recorded.instant.unix_us, recorded.remainder_ns))
    return revision


def reject_existing(db, account, command):
    for table in _EVENTS + ('archives', 'restores', 'deletions', 'order_events'):
        if db.execute(f'SELECT 1 FROM {table} WHERE account=? AND command=?', (account, command)).fetchone():
            raise ValueError('command ID conflict')
    if db.execute('SELECT 1 FROM orders WHERE account=? AND client=?', (account, command)).fetchone():
        raise ValueError('command ID conflict')


def retry(previous, kind, hold, binding, bot, asset, scale, units):
    """An identical retry returns the original transaction; anything else conflicts."""
    original, original_hold, original_binding, tx = previous
    if (original != kind or original_hold != hold or original_binding != binding or
            tx != transaction(tx.event, bot, asset, scale, units, kind)):
        raise ValueError('command ID conflict')
    return tx
