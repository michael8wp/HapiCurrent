"""EX-03 simulation persistence (journal schema v11). Paper-only and offline.

v11 widens the venue-profile rate-source CHECK to allow 'simulated' (a user-configured paper schedule, still
an estimate), and adds two append-only tables:

- sim_evaluations: one row per applied performance evaluation of an order (fill, rest, cancel, expiry or
  hold) with its full proposal and provenance. Per book: exported and deleted with an archived book.
- sim_liquidity: the global shared consumed-liquidity ledger (Option A), one row per consumption.

Only PERFORMANCE proposals from an authoritative model are accepted; shadow and diagnostic runs never
write. The writer re-validates the proposal against the current order, queue and ledger and applies it
through the EX-01 executor helpers in one BEGIN IMMEDIATE, so SQLiteBooks stays the only balance writer.
"""

import json
from contextlib import closing
from dataclasses import dataclass

from backend import funding_journal as funding
from backend.fill_model import (Eligibility, FillProposal, LiquidityLedger, QueueState, Residual, SimEnvironment,
                                SimOrder, proposal_violation)
from backend.orders import OrderFill, OrderReceipt, OrderState
from backend.time_us import Instant

SIM_TABLES = ('sim_evaluations', 'sim_liquidity')
_MARKET = ('market_depth', 'market_batches', 'market_trades', 'venue_profiles')


def _encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(',', ':'))


def _venue_profiles(db, name):
    ns = 'effective_ns INTEGER CHECK(effective_ns IS NULL OR (typeof(effective_ns)=\'integer\' AND effective_ns BETWEEN 0 AND 999))'
    db.execute(f"""CREATE TABLE {name} (
        command TEXT NOT NULL UNIQUE, family TEXT NOT NULL, instrument TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version >= 1), effective_us INTEGER NOT NULL, {ns},
        rate_quality TEXT NOT NULL CHECK(rate_quality IN ('estimate','unavailable')),
        rate_source TEXT NOT NULL CHECK(rate_source IN ('public_schedule','simulated','none')),
        payload TEXT NOT NULL, recorded_us INTEGER NOT NULL, recorded_ns INTEGER NOT NULL
        CHECK(typeof(recorded_ns)='integer' AND recorded_ns BETWEEN 0 AND 999), PRIMARY KEY(family,instrument,version))""")


def upgrade(db):
    """v10 -> v11 under the caller's BEGIN IMMEDIATE; a damaged v10 raises and stays v10."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    needed = {f'prevent_{a}_{t}' for t in _MARKET for a in ('UPDATE', 'DELETE')}
    needed |= {'next_revision_market_depth', 'next_revision_market_batches', 'next_version_venue_profiles',
               'prevent_UPDATE_orders', 'order_event_order'}
    if not set(_MARKET) | {'orders', 'order_events', 'deletions'} <= tables or tables & set(SIM_TABLES) \
            or not needed <= triggers:
        raise ValueError('unexpected market journal layout')
    _venue_profiles(db, 'venue_profiles_v11')
    db.execute('INSERT INTO venue_profiles_v11 SELECT * FROM venue_profiles')
    db.execute('DROP TABLE venue_profiles')
    db.execute('ALTER TABLE venue_profiles_v11 RENAME TO venue_profiles')
    recorded = ('recorded_us INTEGER NOT NULL, recorded_ns INTEGER NOT NULL '
                'CHECK(typeof(recorded_ns)=\'integer\' AND recorded_ns BETWEEN 0 AND 999)')
    units = lambda c, low: f"{c} TEXT NOT NULL CHECK(CAST({c} AS INTEGER) >= {low} AND CAST(CAST({c} AS INTEGER) AS TEXT) = {c})"
    db.execute(f"""CREATE TABLE sim_evaluations (
        account TEXT NOT NULL, book TEXT NOT NULL, client TEXT NOT NULL, command TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK(seq >= 1), environment TEXT NOT NULL CHECK(environment = 'performance'),
        model_id TEXT NOT NULL, model_version TEXT NOT NULL,
        eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','held','rejected')),
        residual TEXT NOT NULL CHECK(residual IN ('none','rest','cancel','expire')),
        execution TEXT, order_revision INTEGER NOT NULL CHECK(order_revision >= 1), queue TEXT,
        payload TEXT NOT NULL, provenance TEXT NOT NULL, {recorded},
        PRIMARY KEY(account,command), UNIQUE(account,client,seq),
        FOREIGN KEY(account,client) REFERENCES orders(account,client))""")
    db.execute(f"""CREATE TABLE sim_liquidity (
        key TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq >= 1), {units('displayed', 1)}, {units('consumed', 1)},
        {units('amount', 1)}, account TEXT NOT NULL, command TEXT NOT NULL, {recorded},
        CHECK(CAST(consumed AS INTEGER) <= CAST(displayed AS INTEGER)), PRIMARY KEY(key,seq))""")
    deleted = 'EXISTS (SELECT 1 FROM deletions d WHERE d.account=OLD.account AND d.book=OLD.book)'
    current = ("EXISTS (SELECT 1 FROM archives a WHERE a.account=NEW.account AND a.book=NEW.book AND NOT EXISTS "
               "(SELECT 1 FROM restores r WHERE r.account=a.account AND r.archive=a.command))")
    append_only = "BEGIN SELECT RAISE(ABORT,'append-only journal'); END"
    for table in ('venue_profiles', 'sim_evaluations', 'sim_liquidity'):
        db.execute(f'CREATE TRIGGER prevent_UPDATE_{table} BEFORE UPDATE ON {table} {append_only}')
    db.execute(f'CREATE TRIGGER prevent_DELETE_venue_profiles BEFORE DELETE ON venue_profiles {append_only}')
    db.execute(f'CREATE TRIGGER prevent_DELETE_sim_liquidity BEFORE DELETE ON sim_liquidity {append_only}')
    db.execute(f'CREATE TRIGGER prevent_DELETE_sim_evaluations BEFORE DELETE ON sim_evaluations WHEN NOT {deleted} '
               f'{append_only}')
    db.execute(f"""CREATE TRIGGER archived_sim_evaluations BEFORE INSERT ON sim_evaluations WHEN {current}
        BEGIN SELECT RAISE(ABORT,'archived book'); END""")
    db.execute("""CREATE TRIGGER next_version_venue_profiles BEFORE INSERT ON venue_profiles
        WHEN NEW.version != 1 + (SELECT count(*) FROM venue_profiles WHERE family=NEW.family
                                 AND instrument=NEW.instrument)
        BEGIN SELECT RAISE(ABORT,'invalid market revision'); END""")
    db.execute("""CREATE TRIGGER next_seq_sim_evaluations BEFORE INSERT ON sim_evaluations
        WHEN NEW.seq != 1 + (SELECT count(*) FROM sim_evaluations WHERE account=NEW.account AND client=NEW.client)
          OR NOT EXISTS (SELECT 1 FROM orders o WHERE o.account=NEW.account AND o.client=NEW.client AND o.book=NEW.book)
        BEGIN SELECT RAISE(ABORT,'invalid simulation sequence'); END""")
    db.execute("""CREATE TRIGGER next_seq_sim_liquidity BEFORE INSERT ON sim_liquidity
        WHEN NEW.seq != 1 + (SELECT count(*) FROM sim_liquidity WHERE key=NEW.key)
        BEGIN SELECT RAISE(ABORT,'invalid liquidity sequence'); END""")
    db.execute('PRAGMA user_version=11')


@dataclass(frozen=True, slots=True)
class SimulationReceipt:
    command_id: str
    eligibility: Eligibility
    residual: Residual
    execution_id: str | None
    order: OrderReceipt
    queue: QueueState | None


def _command(command_id):
    if type(command_id) is not str or not command_id or command_id.strip() != command_id or len(command_id) > 256 \
            or '#' in command_id or any(c.isspace() for c in command_id):
        raise ValueError('invalid command ID')
    return command_id


def _queue(text):
    return None if text is None else QueueState.from_wire(json.loads(text))


class FillSimulationStore:
    """Mixin for SQLiteBooks (with OrderEngine): reads simulation state and applies validated proposals."""

    # ---- reads -------------------------------------------------------------------------------
    @staticmethod
    def _ledger(db):
        rows = db.execute('SELECT key, displayed, consumed FROM sim_liquidity s WHERE seq = '
                          '(SELECT max(seq) FROM sim_liquidity WHERE key=s.key) ORDER BY key').fetchall()
        return LiquidityLedger(tuple((k, int(d), int(c)) for k, d, c in rows))

    @staticmethod
    def _sim_queue(db, account, client):
        row = db.execute('SELECT queue FROM sim_evaluations WHERE account=? AND client=? ORDER BY seq DESC LIMIT 1',
                         (account, client)).fetchone()
        return None if row is None else _queue(row[0])

    def _sim_order(self, db, account, book, client):
        row = self._order_row(db, account, book, client)
        intent = self._intent(row)
        sequence = db.execute('SELECT rowid FROM orders WHERE account=? AND client=?', (account, client)).fetchone()[0]
        current = self._receipt(db, account, book, client)
        return SimOrder.from_intent(intent, sequence=sequence, filled_units=current.filled_units,
                                    submitted_us=Instant(row[17]), submitted_ns=row[18])

    def sim_ledger(self) -> LiquidityLedger:
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._ledger(db)

    def sim_queue(self, account_id, client_order_id) -> QueueState | None:
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._sim_queue(db, account_id, client_order_id)

    def sim_order(self, account_id, book_id, client_order_id) -> SimOrder:
        """Validated order state for a model, taken from the journal (sequence = journal order)."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._sim_order(db, account_id, book_id, client_order_id)

    def sim_evaluations(self, account_id, client_order_id) -> tuple:
        with closing(self._connect()) as db:
            rows = db.execute('SELECT provenance FROM sim_evaluations WHERE account=? AND client=? ORDER BY seq',
                              (account_id, client_order_id)).fetchall()
        return tuple(json.loads(r[0]) for r in rows)

    # ---- apply -------------------------------------------------------------------------------
    def apply_simulation(self, account_id, book_id, proposal, *, command_id) -> SimulationReceipt:
        """Persist one validated performance proposal atomically: fill (trade, fee, release, re-hold),
        cancel or expiry, consumed liquidity, queue progress and provenance."""
        if not isinstance(proposal, FillProposal):
            raise TypeError('expected FillProposal')
        provenance = proposal.provenance
        if provenance.environment is not SimEnvironment.PERFORMANCE or not provenance.model.authoritative:
            raise ValueError('diagnostic_isolation')
        command = _command(command_id)
        client = proposal.order.client_order_id
        payload = _encode(proposal.to_wire())
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT client, payload FROM sim_evaluations WHERE account=? AND command=?',
                                  (account_id, command)).fetchone()
            if previous is not None:
                if previous != (client, payload):
                    raise ValueError('command ID conflict')
                return self._sim_receipt(db, account_id, book_id, command)
            funding.reject_existing(db, account_id, command)
            row = self._order_row(db, account_id, book_id, client)
            intent = self._intent(row)
            current = self._receipt(db, account_id, book_id, client)
            if current.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                raise ValueError('order_terminal')
            reason = proposal_violation(proposal, self._sim_order(db, account_id, book_id, client),
                                        self._sim_queue(db, account_id, client), self._ledger(db))
            if reason:
                raise ValueError(reason)
            if intent.bot_id is not None and provenance.strategy is None:
                raise ValueError('strategy_provenance_required')
            fill, execution = proposal.fill, None
            if fill is not None:
                order_fill = OrderFill(command, fill.base_units, fill.quote_units, fill.fee_units, fill.fee_asset,
                                       fill.executed_us, fill.executed_ns)
                self._fill_in(db, account_id, book_id, client, order_fill, command, order_fill.binding(client),
                              received)
                execution = command
            close = {Residual.CANCEL: 'cancelled', Residual.EXPIRE: 'expired'}.get(proposal.residual)
            if close is not None:
                event = command if fill is None else command + '#' + close
                self._close_in(db, account_id, book_id, client, close, event,
                               proposal.reasons[0] if proposal.reasons else None,
                               _encode(['simulation', command, proposal.residual.value]), received)
            now = self._clock.wall()
            for use in proposal.uses:
                seq = db.execute('SELECT count(*) FROM sim_liquidity WHERE key=?', (use.key,)).fetchone()[0] + 1
                db.execute('INSERT INTO sim_liquidity VALUES (?,?,?,?,?,?,?,?,?)', (
                    use.key, seq, str(use.displayed), str(use.consumed), str(use.amount), account_id, command,
                    now.instant.unix_us, now.remainder_ns))
            seq = db.execute('SELECT count(*) FROM sim_evaluations WHERE account=? AND client=?',
                             (account_id, client)).fetchone()[0] + 1
            revision = db.execute('SELECT max(revision) FROM order_events WHERE account=? AND client=?',
                                  (account_id, client)).fetchone()[0]
            queue = proposal.queue_after
            db.execute('INSERT INTO sim_evaluations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                account_id, book_id, client, command, seq, provenance.environment.value, provenance.model.model_id,
                provenance.model.version, proposal.eligibility.value, proposal.residual.value, execution, revision,
                None if queue is None else _encode(queue.to_wire()), payload, _encode(provenance.to_wire()),
                now.instant.unix_us, now.remainder_ns))
            return self._sim_receipt(db, account_id, book_id, command)

    def _sim_receipt(self, db, account, book, command):
        row = db.execute('SELECT client, eligibility, residual, execution, order_revision, queue FROM sim_evaluations '
                         'WHERE account=? AND command=?', (account, command)).fetchone()
        client, eligibility, residual, execution, revision, queue = row
        return SimulationReceipt(command, Eligibility(eligibility), Residual(residual), execution,
                                 self._receipt(db, account, book, client, revision), _queue(queue))
