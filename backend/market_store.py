"""EX-02 append-only market evidence store (journal schema v10). Paper-only and offline.

Evidence is global, not per book: archives and deletions never touch it. No row is ever updated or
deleted. Command IDs share one namespace across the four market tables, separate from book commands.
"""

import json
from contextlib import closing
from dataclasses import dataclass

from backend.clocks import WallSample
from backend.market_evidence import (DepthSnapshot, RateQuality, RateSource, TradeBatch, VenueProfile)
from backend.orders import at_or_after, provably_before
from backend.time_us import Instant

TABLES = ('market_depth', 'market_batches', 'market_trades', 'venue_profiles')
_COMMANDS = ('market_depth', 'market_batches', 'venue_profiles')


def _encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(',', ':'))


def upgrade(db):
    """v9 -> v10 under the caller's BEGIN IMMEDIATE; a damaged v9 raises and stays v9."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    needed = {'order_event_order', 'archive_open_orders', 'order_hold_holds', 'order_hold_parent_events',
              'prevent_UPDATE_orders', 'prevent_UPDATE_order_events'}
    if not {'orders', 'order_events'} <= tables or tables & set(TABLES) or not needed <= triggers:
        raise ValueError('unexpected order journal layout')
    ns = lambda c: f'{c} INTEGER CHECK({c} IS NULL OR (typeof({c})=\'integer\' AND {c} BETWEEN 0 AND 999))'
    recorded = ('recorded_us INTEGER NOT NULL, recorded_ns INTEGER NOT NULL '
                'CHECK(typeof(recorded_ns)=\'integer\' AND recorded_ns BETWEEN 0 AND 999)')
    db.execute(f"""CREATE TABLE market_depth (
        command TEXT PRIMARY KEY, family TEXT NOT NULL, instrument TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1), sequence INTEGER CHECK(sequence IS NULL OR sequence >= 0),
        sequence_gap INTEGER NOT NULL CHECK(sequence_gap IN (0,1)), received_us INTEGER NOT NULL,
        {ns('received_ns')}, source_us INTEGER, {ns('source_ns')}, trade_cursor TEXT,
        depth_limit INTEGER NOT NULL CHECK(depth_limit > 0), truncated INTEGER NOT NULL CHECK(truncated IN (0,1)),
        source TEXT NOT NULL, payload TEXT NOT NULL, {recorded},
        CHECK(source_ns IS NULL OR source_us IS NOT NULL), UNIQUE(family,instrument,revision))""")
    db.execute(f"""CREATE TABLE market_batches (
        command TEXT PRIMARY KEY, family TEXT NOT NULL, instrument TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1), cursor TEXT, first_id TEXT, last_id TEXT,
        new_count INTEGER NOT NULL CHECK(new_count >= 0), overlap_count INTEGER NOT NULL CHECK(overlap_count >= 0),
        gap_from TEXT, gap_to TEXT, received_us INTEGER NOT NULL, {ns('received_ns')}, source TEXT NOT NULL,
        payload TEXT NOT NULL, {recorded}, CHECK((gap_from IS NULL) = (gap_to IS NULL)),
        UNIQUE(family,instrument,revision))""")
    db.execute(f"""CREATE TABLE market_trades (
        family TEXT NOT NULL, instrument TEXT NOT NULL, trade_id TEXT NOT NULL,
        batch TEXT NOT NULL REFERENCES market_batches(command), price TEXT NOT NULL, size TEXT NOT NULL,
        side TEXT NOT NULL, time_us INTEGER, {ns('time_ns')}, CHECK(time_ns IS NULL OR time_us IS NOT NULL),
        PRIMARY KEY(family,instrument,trade_id))""")
    db.execute(f"""CREATE TABLE venue_profiles (
        command TEXT NOT NULL UNIQUE, family TEXT NOT NULL, instrument TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1), effective_us INTEGER NOT NULL, {ns('effective_ns')},
        rate_quality TEXT NOT NULL CHECK(rate_quality IN ('estimate','unavailable')),
        rate_source TEXT NOT NULL CHECK(rate_source IN ('public_schedule','none')),
        payload TEXT NOT NULL, {recorded}, PRIMARY KEY(family,instrument,version))""")
    for table in TABLES:
        for action in ('UPDATE', 'DELETE'):
            db.execute(f"CREATE TRIGGER prevent_{action}_{table} BEFORE {action} ON {table} "
                       "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")
    for table, column in (('market_depth', 'revision'), ('market_batches', 'revision'),
                          ('venue_profiles', 'version')):
        db.execute(f"""CREATE TRIGGER next_{column}_{table} BEFORE INSERT ON {table}
            WHEN NEW.{column} != 1 + (SELECT count(*) FROM {table} WHERE family=NEW.family
                                      AND instrument=NEW.instrument)
            BEGIN SELECT RAISE(ABORT,'invalid market revision'); END""")
    db.execute('PRAGMA user_version=10')


@dataclass(frozen=True, slots=True)
class DepthRecord:
    revision: int
    snapshot: DepthSnapshot
    sequence_gap: bool
    recorded: WallSample


@dataclass(frozen=True, slots=True)
class TradeRecord:
    revision: int
    batch: TradeBatch
    new: int
    overlap: int
    gap: tuple[str, str] | None
    recorded: WallSample


def _command(command_id):
    if type(command_id) is not str or not command_id or command_id.strip() != command_id or len(command_id) > 256:
        raise ValueError('invalid command ID')


def _sample(us, ns):
    return WallSample(Instant(us), ns)


class MarketEvidenceStore:
    """Mixin for SQLiteBooks: needs self._connect() and self._clock."""

    @staticmethod
    def _fresh_market_command(db, command_id):
        for table in _COMMANDS:
            if db.execute(f'SELECT 1 FROM {table} WHERE command=?', (command_id,)).fetchone():
                raise ValueError('command ID conflict')

    def record_depth(self, snapshot: DepthSnapshot, *, command_id: str) -> DepthRecord:
        if not isinstance(snapshot, DepthSnapshot):
            raise TypeError('expected DepthSnapshot')
        _command(command_id)
        payload = _encode(snapshot.to_wire())
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision, sequence_gap, payload, recorded_us, recorded_ns FROM market_depth '
                             'WHERE command=?', (command_id,)).fetchone()
            if row:
                if row[2] != payload:
                    raise ValueError('command ID conflict')
                return DepthRecord(row[0], snapshot, bool(row[1]), _sample(row[3], row[4]))
            self._fresh_market_command(db, command_id)
            key = (snapshot.family, snapshot.instrument)
            prev = db.execute('SELECT revision, received_us, received_ns FROM market_depth WHERE family=? '
                              'AND instrument=? ORDER BY revision DESC LIMIT 1', key).fetchone()
            gap = False
            if prev and provably_before(snapshot.received_us.unix_us, snapshot.received_remainder_ns,
                                        prev[1], prev[2]):
                raise ValueError('out-of-order depth receipt')
            if snapshot.sequence is not None:
                last = db.execute('SELECT max(sequence) FROM market_depth WHERE family=? AND instrument=?',
                                  key).fetchone()[0]
                if last is not None:
                    if snapshot.sequence <= last:
                        raise ValueError('out-of-order depth sequence')
                    gap = snapshot.sequence > last + 1
            revision = prev[0] + 1 if prev else 1
            now = self._clock.wall()
            db.execute('INSERT INTO market_depth VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                command_id, *key, revision, snapshot.sequence, int(gap), snapshot.received_us.unix_us,
                snapshot.received_remainder_ns, None if snapshot.source_us is None else snapshot.source_us.unix_us,
                snapshot.source_remainder_ns, snapshot.trade_cursor, snapshot.depth_limit, int(snapshot.truncated),
                snapshot.source, payload, now.instant.unix_us, now.remainder_ns))
            return DepthRecord(revision, snapshot, gap, now)

    def latest_depth(self, family: str, instrument: str) -> DepthRecord | None:
        with closing(self._connect()) as db:
            row = db.execute('SELECT revision, sequence_gap, payload, recorded_us, recorded_ns FROM market_depth '
                             'WHERE family=? AND instrument=? ORDER BY revision DESC LIMIT 1',
                             (family, instrument)).fetchone()
        if row is None:
            return None
        return DepthRecord(row[0], DepthSnapshot.from_wire(json.loads(row[2])), bool(row[1]), _sample(row[3], row[4]))

    def record_trades(self, batch: TradeBatch, *, command_id: str) -> TradeRecord:
        """Append new prints; identical overlaps are counted, conflicting or stale replays are refused."""
        if not isinstance(batch, TradeBatch):
            raise TypeError('expected TradeBatch')
        _command(command_id)
        payload = _encode(batch.to_wire())
        key = (batch.family, batch.instrument)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision, new_count, overlap_count, gap_from, gap_to, payload, recorded_us, '
                             'recorded_ns FROM market_batches WHERE command=?', (command_id,)).fetchone()
            if row:
                if row[5] != payload:
                    raise ValueError('command ID conflict')
                return TradeRecord(row[0], batch, row[1], row[2], None if row[3] is None else (row[3], row[4]),
                                   _sample(row[6], row[7]))
            self._fresh_market_command(db, command_id)
            high = db.execute('SELECT last_id FROM market_batches WHERE family=? AND instrument=? AND last_id IS '
                              'NOT NULL ORDER BY revision DESC LIMIT 1', key).fetchone()
            high = None if high is None else int(high[0])
            ids = [int(t.trade_id) for t in batch.trades] if batch.numeric else None
            if ids and high is not None and ids[-1] <= high:
                raise ValueError('out-of-order trade batch')
            fresh, overlap = [], 0
            for t in batch.trades:
                stored = db.execute('SELECT price, size, side, time_us, time_ns FROM market_trades WHERE family=? '
                                    'AND instrument=? AND trade_id=?', (*key, t.trade_id)).fetchone()
                values = (t.price, t.size, t.native_side, None if t.time_us is None else t.time_us.unix_us,
                          t.time_remainder_ns)
                if stored is None:
                    fresh.append((t.trade_id, *values))
                elif stored != values:
                    raise ValueError('conflicting trade replay')
                else:
                    overlap += 1
            gap = None
            if ids and high is not None:
                above = [i for i in ids if i > high]
                if above and above[0] > high + 1:
                    gap = (str(high + 1), str(above[0] - 1))
            prev = db.execute('SELECT max(revision) FROM market_batches WHERE family=? AND instrument=?',
                              key).fetchone()[0]
            revision = (prev or 0) + 1
            now = self._clock.wall()
            db.execute('INSERT INTO market_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                command_id, *key, revision, batch.cursor, str(ids[0]) if ids else None,
                str(ids[-1]) if ids else None, len(fresh), overlap, *(gap or (None, None)),
                batch.received_us.unix_us, batch.received_remainder_ns, batch.source, payload,
                now.instant.unix_us, now.remainder_ns))
            db.executemany('INSERT INTO market_trades VALUES (?,?,?,?,?,?,?,?,?)',
                           [(*key, f[0], command_id, *f[1:]) for f in fresh])
            return TradeRecord(revision, batch, len(fresh), overlap, gap, now)

    def trade_state(self, family: str, instrument: str) -> tuple[str | None, str | None]:
        """(highest numeric trade ID seen, latest supplied cursor); cursors are opaque, not timestamps."""
        with closing(self._connect()) as db:
            last = db.execute('SELECT last_id FROM market_batches WHERE family=? AND instrument=? AND last_id IS '
                              'NOT NULL ORDER BY revision DESC LIMIT 1', (family, instrument)).fetchone()
            cursor = db.execute('SELECT cursor FROM market_batches WHERE family=? AND instrument=? AND cursor IS '
                                'NOT NULL ORDER BY revision DESC LIMIT 1', (family, instrument)).fetchone()
        return (last and last[0]), (cursor and cursor[0])

    def record_profile(self, profile: VenueProfile, *, command_id: str) -> VenueProfile:
        if not isinstance(profile, VenueProfile):
            raise TypeError('expected VenueProfile')
        if profile.rate_source is RateSource.ACCOUNT or profile.rate_quality is RateQuality.EXACT:
            raise ValueError('account rate evidence is not supported (no authenticated access)')
        _command(command_id)
        payload = _encode(profile.to_wire())
        key = (profile.family, profile.instrument)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT payload FROM venue_profiles WHERE command=?', (command_id,)).fetchone()
            if row:
                if row[0] != payload:
                    raise ValueError('command ID conflict')
                return profile
            self._fresh_market_command(db, command_id)
            prev = db.execute('SELECT version, effective_us, effective_ns FROM venue_profiles WHERE family=? '
                              'AND instrument=? ORDER BY version DESC LIMIT 1', key).fetchone()
            if profile.version != (prev[0] + 1 if prev else 1):
                raise ValueError('profile version must be the next version')
            if prev and provably_before(profile.effective_us.unix_us, profile.effective_remainder_ns,
                                        prev[1], prev[2]):
                raise ValueError('profile takes effect before its predecessor')
            now = self._clock.wall()
            db.execute('INSERT INTO venue_profiles VALUES (?,?,?,?,?,?,?,?,?,?,?)', (
                command_id, *key, profile.version, profile.effective_us.unix_us, profile.effective_remainder_ns,
                profile.rate_quality.value, profile.rate_source.value, payload, now.instant.unix_us,
                now.remainder_ns))
            return profile

    def profile_at(self, family: str, instrument: str, at: Instant, at_remainder_ns: int | None
                   ) -> VenueProfile | None:
        """Latest version in effect at (at, ns) under TIME-05 floor-microsecond rules."""
        with closing(self._connect()) as db:
            rows = db.execute('SELECT effective_us, effective_ns, payload FROM venue_profiles WHERE family=? '
                              'AND instrument=? ORDER BY version DESC', (family, instrument)).fetchall()
        for us, ns, payload in rows:
            if at_or_after(at.unix_us, at_remainder_ns, us, ns):
                return VenueProfile.from_wire(json.loads(payload))
        return None
