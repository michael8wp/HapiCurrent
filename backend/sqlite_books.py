"""SQLite paper journal. Each account/book pair starts its own stream."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from backend import funding_journal as funding
from backend.holds import check_hold, check_parent_hold, check_risk
from backend.manual_funding import FundingState, Initiator, check_funding, check_return
from backend import archive_export
from backend import admission_store, fill_store, market_store
from backend.fill_store import FillSimulationStore
from backend.archives import Archive, Deletion, DeletionWarning, Restoration
from backend.market_store import MarketEvidenceStore
from backend.order_engine import OrderEngine
from backend.performance import CostMethod, CostPolicy, TradeFill, report
from backend.clocks import Clock
from backend.journal_order import JournalEvent
from backend.paper_books import BookRegistry, OpeningSnapshot
from backend.paper_journal import Posting, Transaction
from backend.time_us import Instant
from contracts import OpenPaperBook


class SQLiteBooks(OrderEngine, MarketEvidenceStore, FillSimulationStore):
    def __init__(self, data_root: Path, clock: Clock, asset_scales: dict[str, int]):
        self.path = data_root.resolve() / "paper-books.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._scales = dict(asset_scales)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 12:
                admission_store.extend(db)  # earlier uncommitted v12 layouts gain the exposure ceiling
                return
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise ValueError("not an empty or supported paper journal")
                self._create_v1(db)
                version = 1
            if version == 1:
                self._upgrade_v1(db)
                version = 2
            if version == 2:
                funding.upgrade(db)
                version = 3
            if version == 3:
                funding.upgrade_holds(db)
                version = 4
            if version == 4:
                funding.upgrade_parent(db)
                version = 5
            if version == 5:
                funding.upgrade_trades(db)
                version = 6
            if version == 6:
                funding.upgrade_archives(db)
                version = 7
            if version == 7:
                funding.upgrade_exports(db)
                version = 8
            if version == 8:
                funding.upgrade_orders(db)
                version = 9
            if version == 9:
                market_store.upgrade(db)
                version = 10
            if version == 10:
                fill_store.upgrade(db)
                version = 11
            if version != 11:
                raise ValueError("not an empty or supported paper journal")
            admission_store.upgrade(db)

    @staticmethod
    def _create_v1(db):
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
            return self._open(db, request)

    def _open(self, db, request):
        self._not_deleted(db, request.account_id, request.book_id)
        funding.reject_existing(db, request.account_id, request.command_id)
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

    def allocation(self, account_id, book_id, asset):
        """Parent free, bot free and bot held units for one asset; totals count each unit once."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return funding.holding(self._journal(db, (account_id, book_id)), asset)

    def lots(self, account_id, book_id, asset):
        """Lots per ledger for one asset. Basis None is unknown, never zero."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return funding.lots(self._journal(db, (account_id, book_id)), asset)

    def preview_reconciliation(self, reviewed, *, proposal: str, reason: str):
        """Prepare a paper-only draft; never accept a signer or a client-supplied proof."""
        from backend.reconciliation import PaperReviewDraft
        from backend.inventory_audit import InventoryAudit
        if type(reviewed) is not InventoryAudit:
            raise TypeError('expected inventory audit')
        current = self.inventory_audit(reviewed.account, reviewed.book)
        if current != reviewed:
            raise ValueError('stale review')
        return PaperReviewDraft(current, proposal, reason, self._clock.wall())

    def inventory_audit(self, account_id, book_id):
        return self.audit_file(self.path, account_id, book_id)

    @classmethod
    def audit_file(cls, path: Path, account_id, book_id):
        """Inspect an existing book without running the constructor's migrations."""
        from backend.inventory_audit import InventoryAudit, audit
        uri = path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute('BEGIN')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version != 12:
                return InventoryAudit(account_id, book_id, (), (f'unsupported schema: {version}',))
            opening = cls._read(db, account_id, book_id)
            if opening is None:
                raise ValueError('unknown book')
            try:
                return audit(db, funding.replay(db, opening))
            except ValueError as exc:
                return InventoryAudit(account_id, book_id, (), (str(exc),))

    def _journal(self, db, selected_book):
        opening = self._read(db, *selected_book)
        if opening is None:
            raise ValueError('unknown book')
        return funding.replay(db, opening)

    def _new_command(self, db, journal, account, command_id):
        funding.reject_existing(db, account, command_id)
        if db.execute('SELECT 1 FROM openings WHERE account=? AND command=?', (account, command_id)).fetchone():
            raise ValueError('command ID conflict')
        if self._archived(db, account, journal.opening.book_id) is not None:
            raise ValueError('book_archived')

    _ARCHIVE = 'SELECT account,book,command,seq,successor,archived_us,archived_ns FROM archives a '

    @classmethod
    def _archived(cls, db, account, book):
        """The book's current archive (one not restored), or None while active."""
        row = db.execute(cls._ARCHIVE + 'WHERE account=? AND book=? AND NOT EXISTS (SELECT 1 FROM restores r '
                         'WHERE r.account=a.account AND r.archive=a.command)', (account, book)).fetchone()
        return None if row is None else Archive(*row[:5], Instant(row[5]), row[6])

    @classmethod
    def _archive_command(cls, db, account, command):
        row = db.execute(cls._ARCHIVE + 'WHERE account=? AND command=?', (account, command)).fetchone()
        return Archive(*row[:5], Instant(row[5]), row[6])

    @staticmethod
    def _deletion(db, account, book):
        row = db.execute('SELECT account,book,command,archive,seq,trades,deleted_us,deleted_ns,export_sha256 FROM deletions '
                         'WHERE account=? AND book=?', (account, book)).fetchone()
        return None if row is None else Deletion(*row[:6], Instant(row[6]), row[7], row[8])

    def _not_deleted(self, db, account, book):
        if self._deletion(db, account, book) is not None:
            raise ValueError('book_deleted')

    def _holding(self, journal, asset):
        holding = funding.holding(journal, asset)
        scale = self._scales.get(asset)
        if type(scale) is not int or scale != holding.decimal_places:
            raise ValueError('asset scale changed')
        return holding

    @staticmethod
    def _bound(request, command_id, selected_book, scope):
        if (selected_book != (request.account_id, request.book_id) or scope.account != request.account_id
                or type(command_id) is not str):
            raise ValueError('invalid funding scope or amount')

    def fund(self, request, *, command_id, selected_book, scope, profile, initiator):
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        self._bound(request, command_id, selected_book, scope)
        if scope.bot != request.bot_id or type(request.units) is not int or type(request.decimal_places) is not int:
            raise ValueError('invalid funding scope or amount')
        received = self._clock.wall()
        with closing(self._connect()) as db, profile.stable_policy(), db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            fields = (funding.binding(scope), request.bot_id, request.asset, request.decimal_places, request.units)
            if command_id in journal.history:
                return funding.retry(journal.history[command_id], 'fund', command_id, *fields)
            self._new_command(db, journal, request.account_id, command_id)
            holding = self._holding(journal, request.asset)
            state = FundingState(*selected_book, scope, holding)
            processed = self._clock.wall()
            result = check_funding(request, state, profile, processed.instant, initiator=initiator)
            if not result.available:
                raise ValueError(result.reason)
            if request.units > self._unallocated_units(db, journal, *selected_book, None, request.asset):
                raise ValueError('position_required')
            return funding.append(db, journal, 'fund', command_id, command_id, *fields, received, processed)

    def hold(self, request, *, command_id, selected_book, scope, profile, action, risk=None):
        """Reserve a bot's own free units, rechecking grant, balance and risk inside the writer."""
        self._bound(request, command_id, selected_book, scope)
        received = self._clock.wall()
        with closing(self._connect()) as db, profile.stable_policy(), db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            fields = (funding.binding(scope), request.bot_id, request.asset, request.decimal_places, request.units)
            if command_id in journal.history:
                return funding.retry(journal.history[command_id], 'hold', command_id, *fields)
            self._new_command(db, journal, request.account_id, command_id)
            holding = self._holding(journal, request.asset)
            processed = self._clock.wall()
            result = check_hold(request, FundingState(*selected_book, scope, holding), profile,
                                action, processed.instant)
            if not result.available:
                raise ValueError(result.reason)
            check_risk(risk, request, holding, processed.instant)
            if request.units > self._unallocated_units(db, journal, *selected_book, request.bot_id, request.asset):
                raise ValueError('position_required')
            return funding.append(db, journal, 'hold', command_id, command_id, *fields, received, processed)

    def release(self, request, *, command_id, selected_book, scope):
        """Release one whole open hold to the same bot. Revocation never traps held units."""
        self._bound(request, command_id, selected_book, scope)
        if scope.bot != request.bot_id:
            raise ValueError('scope_mismatch')
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            original = journal.holds.get(request.hold_id)
            if command_id in journal.history:
                if original is None:
                    raise ValueError('command ID conflict')
                return funding.retry(journal.history[command_id], 'release', request.hold_id,
                                     funding.binding(scope), *original)
            self._new_command(db, journal, request.account_id, command_id)
            if original is None:
                raise ValueError('unknown_hold')
            if original[0] != request.bot_id:
                raise ValueError('scope_mismatch')
            if request.hold_id in journal.released:
                raise ValueError('hold_released')
            if funding.order_hold(db, request.account_id, request.book_id, request.hold_id):
                raise ValueError('order_hold')
            processed = self._clock.wall()
            return funding.append(db, journal, 'release', command_id, request.hold_id, funding.binding(scope),
                                  *original, received, processed)

    def return_to_parent(self, request, *, command_id, selected_book, scope, initiator):
        """Manual return of a bot's free units to parent free. Lots keep identity; no P&L."""
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        self._bound(request, command_id, selected_book, scope)
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            fields = (funding.binding(scope), request.bot_id, request.asset, request.decimal_places, request.units)
            if command_id in journal.history:
                return funding.retry(journal.history[command_id], 'return', command_id, *fields)
            self._new_command(db, journal, request.account_id, command_id)
            holding = self._holding(journal, request.asset)
            reason = check_return(request, FundingState(*selected_book, scope, holding), initiator=initiator)
            if reason is not None:
                raise ValueError(reason)
            processed = self._clock.wall()
            if request.units > self._unallocated_units(db, journal, *selected_book, request.bot_id, request.asset):
                raise ValueError('position_required')
            return funding.append(db, journal, 'return', command_id, command_id, *fields, received, processed)

    @staticmethod
    def _parent(request, command_id, selected_book, initiator):
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        if selected_book != (request.account_id, request.book_id) or type(command_id) is not str:
            raise ValueError('invalid funding scope or amount')

    def parent_hold(self, request, *, command_id, selected_book, initiator, risk=None):
        """Manual hold on parent free units only; bot capability checks do not apply."""
        self._parent(request, command_id, selected_book, initiator)
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            fields = (funding.binding(initiator), None, request.asset, request.decimal_places, request.units)
            if command_id in journal.history:
                return funding.retry(journal.history[command_id], 'parent_hold', command_id, *fields)
            self._new_command(db, journal, request.account_id, command_id)
            holding = self._holding(journal, request.asset)
            reason = check_parent_hold(request, holding)
            if reason is not None:
                raise ValueError(reason)
            processed = self._clock.wall()
            check_risk(risk, request, holding, processed.instant)
            if request.units > self._unallocated_units(db, journal, *selected_book, None, request.asset):
                raise ValueError('position_required')
            return funding.append(db, journal, 'parent_hold', command_id, command_id, *fields, received, processed)

    def parent_release(self, request, *, command_id, selected_book, initiator):
        """Release one whole open parent hold back to parent free."""
        self._parent(request, command_id, selected_book, initiator)
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            original = journal.holds.get(request.hold_id)
            bound = funding.binding(initiator)
            if command_id in journal.history:
                if original is None:
                    raise ValueError('command ID conflict')
                return funding.retry(journal.history[command_id], 'parent_release', request.hold_id, bound, *original)
            self._new_command(db, journal, request.account_id, command_id)
            if original is None:
                raise ValueError('unknown_hold')
            if original[0] is not None:
                raise ValueError('scope_mismatch')
            if request.hold_id in journal.released:
                raise ValueError('hold_released')
            if funding.order_hold(db, request.account_id, request.book_id, request.hold_id):
                raise ValueError('order_hold')
            processed = self._clock.wall()
            return funding.append(db, journal, 'parent_release', command_id, request.hold_id, bound, *original,
                                  received, processed)

    def set_cost_policy(self, method, *, command_id, initiator):
        """Select the one cost method for every book and bot. Free until any book records a trade.

        Policy command IDs form their own database-wide namespace, separate from account events.
        """
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        if not isinstance(method, CostMethod) or type(command_id) is not str or not command_id.strip():
            raise ValueError('invalid cost policy')
        bound = funding.binding(initiator)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            locked = funding.policy_locked(db)
            previous = db.execute('SELECT revision,method,binding FROM cost_policies WHERE command=?',
                                  (command_id,)).fetchone()
            if previous is not None:
                if previous[1:] != (method.value, bound):
                    raise ValueError('command ID conflict')
                return CostPolicy(method, previous[0], locked)
            if locked:
                raise ValueError('cost_policy_locked')
            return CostPolicy(method, funding.append_policy(db, command_id, method, bound, self._clock.wall()), False)

    def cost_policy(self):
        """The current global policy, or None until the user selects one."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            row = db.execute('SELECT revision,method FROM cost_policies ORDER BY revision DESC LIMIT 1').fetchone()
            if row is None:
                return None
            locked = funding.policy_locked(db)
            return CostPolicy(CostMethod(row[1]), row[0], locked)

    def record_trade(self, fill, *, command_id, selected_book):
        """Internal paper fill contract for EX-04: no executor, route, venue access or live mode.

        A retried command or execution with an identical fill returns the original transaction.
        """
        if not isinstance(fill, TradeFill) or selected_book != (fill.account_id, fill.book_id) \
                or type(command_id) is not str:
            raise ValueError('invalid trade scope')
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            journal = self._journal(db, selected_book)
            previous = journal.history.get(command_id)
            if previous is not None:
                if previous[0] != 'trade' or previous[2] != fill:
                    raise ValueError('command ID conflict')
                return previous[3]
            if fill.execution_id in journal.executions:
                _, _, original, tx = journal.history[journal.executions[fill.execution_id]]
                if original != fill:
                    raise ValueError('execution ID conflict')
                return tx
            if db.execute('SELECT 1 FROM trades WHERE account=? AND execution=?',
                          (fill.account_id, fill.execution_id)).fetchone():
                raise ValueError('execution ID conflict')
            self._new_command(db, journal, fill.account_id, command_id)
            if journal.method is None:
                raise ValueError('cost_policy_required')
            for asset, places in ((fill.base, fill.base_places), (fill.quote, fill.quote_places)):
                if self._scales.get(asset) != places or journal.scales.get(asset, places) != places:
                    raise ValueError('asset scale changed')
            if fill.fee_asset is not None and fill.fee_asset not in (fill.base, fill.quote):
                raise ValueError('unsupported_fee_asset')
            asset, units = funding.trade_need(fill)
            if units > funding.free_units(journal, fill.bot_id, asset):
                raise ValueError('insufficient_free_units')
            processed = self._clock.wall()
            if units > self._unallocated_units(db, journal, *selected_book, fill.bot_id, asset):
                raise ValueError('position_required')
            return funding.append_trade(db, journal, command_id, fill, received, processed)

    def performance(self, account_id, book_id, *, quote, marks, as_of, max_age_us):
        """Simulation reporting only. Uses the explicit as-of instant and marks, never the clock."""
        marks = tuple(marks)
        report({}, [], {}, quote=quote, marks=marks, as_of=as_of, max_age_us=max_age_us)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            journal = self._journal(db, (account_id, book_id))
        return report(journal.lots, journal.realized, journal.scales, quote=quote, marks=marks,
                      as_of=as_of, max_age_us=max_age_us)

    def archive(self, account_id, book_id, *, command_id, initiator, successor=None):
        """Manual reset: close one book (run) and optionally open a fresh successor book atomically.

        History stays readable and is never edited or deleted. Open holds block archival so no
        reservation is orphaned. No balances carry over; the successor opening is explicit.
        """
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        if type(command_id) is not str or not command_id.strip() or command_id != command_id.strip():
            raise ValueError('invalid archive command')
        if successor is not None and (not isinstance(successor, OpenPaperBook)
                                      or successor.account_id != account_id or successor.book_id == book_id):
            raise ValueError('invalid successor')
        bound = json.dumps([initiator.value, None if successor is None else successor.model_dump_json()])
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT book,binding FROM archives WHERE account=? AND command=?',
                                  (account_id, command_id)).fetchone()
            if previous is not None:
                if previous != (book_id, bound):
                    raise ValueError('command ID conflict')
                return self._archive_command(db, account_id, command_id)
            self._not_deleted(db, account_id, book_id)
            journal = self._journal(db, (account_id, book_id))
            if self._archived(db, account_id, book_id) is not None:
                raise ValueError('book_archived')
            self._new_command(db, journal, account_id, command_id)
            if funding.open_orders_exist(db, account_id, book_id):
                raise ValueError('open_orders')
            if set(journal.holds) - journal.released:
                raise ValueError('open_holds')
            if successor is not None:
                if successor.command_id == command_id:
                    raise ValueError('command ID conflict')
                if self._read(db, account_id, successor.book_id) is not None:
                    raise ValueError('book already open')
                self._open(db, successor)
            processed = self._clock.wall()
            db.execute('INSERT INTO archives VALUES (?,?,?,?,?,?,?,?)', (
                account_id, book_id, command_id, len(journal.history) + 1,
                None if successor is None else successor.book_id, bound,
                processed.instant.unix_us, processed.remainder_ns))
            return self._archived(db, account_id, book_id)

    def archive_status(self, account_id, book_id):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._archived(db, account_id, book_id)

    def archives(self, account_id):
        """Every currently archived book in one account, in archival order."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            rows = db.execute(self._ARCHIVE + 'WHERE account=? AND NOT EXISTS (SELECT 1 FROM restores r '
                              'WHERE r.account=a.account AND r.archive=a.command) ORDER BY rowid',
                              (account_id,)).fetchall()
            return tuple(Archive(*row[:5], Instant(row[5]), row[6]) for row in rows)

    @staticmethod
    def _lifecycle_command(command_id, initiator):
        if initiator is not Initiator.MANUAL_USER:
            raise ValueError('manual_user_required')
        if type(command_id) is not str or not command_id.strip() or command_id != command_id.strip():
            raise ValueError('invalid lifecycle command')
        return json.dumps([initiator.value])

    def _fresh_command(self, db, account, command_id):
        funding.reject_existing(db, account, command_id)
        if db.execute('SELECT 1 FROM openings WHERE account=? AND command=?', (account, command_id)).fetchone():
            raise ValueError('command ID conflict')

    def restore(self, account_id, book_id, *, command_id, initiator):
        """Return the current archive of a book to active as the same standalone book (D3).

        Balances, lots, holds and history are untouched; writes are accepted again. There is no
        target book: a restore can never merge into another book.
        """
        bound = self._lifecycle_command(command_id, initiator)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT book,binding FROM restores WHERE account=? AND command=?',
                                  (account_id, command_id)).fetchone()
            if previous is not None:
                if previous != (book_id, bound):
                    raise ValueError('command ID conflict')
                return self._restoration(db, account_id, command_id)
            self._not_deleted(db, account_id, book_id)
            self._journal(db, (account_id, book_id))
            self._fresh_command(db, account_id, command_id)
            current = self._archived(db, account_id, book_id)
            if current is None:
                raise ValueError('book_active')
            now = self._clock.wall()
            db.execute('INSERT INTO restores VALUES (?,?,?,?,?,?,?)', (
                account_id, book_id, command_id, current.command_id, bound,
                now.instant.unix_us, now.remainder_ns))
            return self._restoration(db, account_id, command_id)

    @staticmethod
    def _restoration(db, account, command):
        row = db.execute('SELECT account,book,command,archive,restored_us,restored_ns FROM restores '
                         'WHERE account=? AND command=?', (account, command)).fetchone()
        return Restoration(*row[:4], Instant(row[4]), row[5])

    def _warning(self, db, account, book):
        self._not_deleted(db, account, book)
        opening = self._read(db, account, book)
        if opening is None:
            raise ValueError('unknown book')
        current = self._archived(db, account, book)
        if current is None:
            raise ValueError('book_active')
        trades = db.execute('SELECT count(*) FROM trades WHERE account=? AND book=?', (account, book)).fetchone()[0]
        orders = db.execute('SELECT count(*) FROM orders WHERE account=? AND book=?', (account, book)).fetchone()[0]
        pending = funding.open_orders_exist(db, account, book)  # Archival refuses open orders; kept defensively.
        # Every warning is part of the confirmation token.
        warnings = (('permanent_deletion',) + (('has_trades',) if trades else ()) + (('has_orders',) if orders else ())
                    + (('pending_orders',) if pending else ()))
        token = hashlib.sha256(json.dumps([account, book, opening.event.stream_id, current.command_id,
                                           current.last_sequence, trades, warnings]).encode()).hexdigest()
        return DeletionWarning(account, book, current.command_id, current.last_sequence, trades, warnings, token)

    def deletion_warning(self, account_id, book_id):
        """Describe a permanent deletion of an archived book; active books are refused."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._warning(db, account_id, book_id)

    def delete_archive(self, account_id, book_id, *, command_id, initiator, confirmation, export_path):
        """Permanently delete one archived book after confirmation and a verified export file (D3).

        `confirmation` must equal the current DeletionWarning token. Before any row is removed, the book's
        rows (and the global cost-policy history) are written to the new file `export_path` as lossless JSON,
        fsynced, read back and hashed; an existing file is never replaced. The SHA-256 is stored on the
        deletion record. Then all of the book's rows go in one transaction; other books are untouched. A
        failure at any point leaves the book and the database as they were and removes the new file. An
        identical retry returns the stored record without touching the file. Only the deletion record
        stays, which retires the book ID and keeps the global cost policy locked if the book had trades.
        """
        self._lifecycle_command(command_id, initiator)
        target = archive_export.export_target(export_path)
        bound = json.dumps([initiator.value, str(target)])
        written = False
        with closing(self._connect()) as db:
            try:
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    previous = db.execute('SELECT book,binding,export_sha256 FROM deletions '
                                          'WHERE account=? AND command=?', (account_id, command_id)).fetchone()
                    if previous is not None:
                        if previous[0] != book_id or (previous[2] is not None and previous[1] != bound) or (
                                previous[2] is None and previous[1] not in (bound, json.dumps([initiator.value]))):
                            raise ValueError('command ID conflict')
                        return self._deletion(db, account_id, book_id)
                    warning = self._warning(db, account_id, book_id)
                    self._fresh_command(db, account_id, command_id)
                    if type(confirmation) is not str or confirmation != warning.token:
                        raise ValueError('confirmation_required')
                    stream = self._read(db, account_id, book_id).event.stream_id
                    data = archive_export.build_export(db, account_id, book_id, stream, warning.archive_command_id,
                                                       warning.last_sequence, warning.trades)
                    digest = archive_export.write_export(target, data)
                    written = True
                    now = self._clock.wall()
                    db.execute('INSERT INTO deletions VALUES (?,?,?,?,?,?,?,?,?,?,?)', (
                        account_id, book_id, command_id, stream, warning.archive_command_id, warning.last_sequence,
                        warning.trades, bound, now.instant.unix_us, now.remainder_ns, digest))
                    db.execute('DELETE FROM postings WHERE stream=?', (stream,))
                    for table in ('order_admissions', 'sim_evaluations', 'order_events', 'orders', 'trades', 'parent_events', 'holds', 'funding', 'restores',
                                  'archives', 'openings'):
                        db.execute(f'DELETE FROM {table} WHERE account=? AND book=?', (account_id, book_id))
                    return self._deletion(db, account_id, book_id)
            except BaseException:
                if written:
                    archive_export.remove_export(target)
                raise
