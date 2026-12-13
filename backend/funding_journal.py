"""Immutable post-opening events: manual funding and returns, bot and parent holds and releases.

Every event shares the book stream after opening sequence 1 and posts two balanced legs.
Lots move with their units; no event realizes P&L or selects among several lots.
"""

import json
from dataclasses import astuple, dataclass, field

from backend.allocations import AssetAllocation, BotShare
from backend.capabilities import Scope
from backend.journal_order import JournalEvent
from backend.lots import Lot
from backend.paper_journal import Posting, Transaction
from backend.time_us import Instant

_FUNDING = ('account book command seq binding bot asset scale units received_us processed_us '
            'received_ns processed_ns')
_HOLDS = ('account book command seq kind hold binding bot asset scale units received_us processed_us '
          'received_ns processed_ns')
_TABLES = ('funding', 'holds', 'parent_events')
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
    order_triggers(db, _TABLES)
    db.execute("""CREATE TRIGGER release_matches_parent_hold BEFORE INSERT ON parent_events
        WHEN NEW.kind='release' AND NOT EXISTS (SELECT 1 FROM parent_events WHERE account=NEW.account
            AND book=NEW.book AND kind='hold' AND command=NEW.hold AND asset=NEW.asset
            AND scale=NEW.scale AND units=NEW.units)
        BEGIN SELECT RAISE(ABORT,'release without matching hold'); END""")
    db.execute('PRAGMA user_version=5')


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


def _move(lots, source, target, asset, units):
    rows = lots.get((source, asset), ())
    if len(rows) > 1:
        raise ValueError('ambiguous lot selection')
    if not rows or rows[0].units < units:
        raise ValueError('invalid allocation history')
    moved, rest = rows[0].split(units)
    if rest is None:
        del lots[(source, asset)]
    else:
        lots[(source, asset)] = (rest,)
    existing = {lot.lot_id: lot for lot in lots.get((target, asset), ())}
    previous = existing.get(moved.lot_id)
    existing[moved.lot_id] = moved if previous is None else previous.merge(moved)
    lots[(target, asset)] = tuple(sorted(existing.values(), key=lambda lot: lot.lot_id))


def _apply(journal, kind, command, hold, binding, tx, bot):
    """bot is None for parent holds and releases, which never touch bot ledgers."""
    first, second = tx.postings
    _move(journal.lots, first.ledger_account, second.ledger_account, first.asset, second.units)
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


def replay(db, opening):
    """Fold every event in sequence order; any gap, overdraft or mismatch fails closed."""
    event = opening.event
    journal = Journal(opening, {p.asset: p.decimal_places for p in opening.balances})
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
                         FROM parent_events WHERE account=? AND book=? ORDER BY 1""",
                      (opening.account_id, opening.book_id) * 3)
    for expected, row in enumerate(rows, start=2):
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


def reject_existing(db, account, command):
    for table in _TABLES:
        if db.execute(f'SELECT 1 FROM {table} WHERE account=? AND command=?', (account, command)).fetchone():
            raise ValueError('command ID conflict')


def retry(previous, kind, hold, binding, bot, asset, scale, units):
    """An identical retry returns the original transaction; anything else conflicts."""
    original, original_hold, original_binding, tx = previous
    if (original != kind or original_hold != hold or original_binding != binding or
            tx != transaction(tx.event, bot, asset, scale, units, kind)):
        raise ValueError('command ID conflict')
    return tx
