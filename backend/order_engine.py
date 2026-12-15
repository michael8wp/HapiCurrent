"""EX-01 single-authority paper order executor over the SQLite book journal.

Every order change runs in one BEGIN IMMEDIATE transaction that re-reads the book, checks scope,
permission, funds and the optional pure risk hook, then records an append-only order event together
with the hold, release and trade events in the book stream. Paper only; no venue access or live mode.
"""

from contextlib import closing, nullcontext
import json

from backend import funding_journal as funding
from backend.holds import HoldRequest, ParentHoldRequest, check_hold, check_parent_hold
from backend.manual_funding import FundingState, Initiator
from backend.orders import (OrderEvent, OrderFill, OrderIntent, OrderReceipt, OrderSide, OrderState,
                            OrderType, TimeInForce, TradingMode, at_or_after, expired_at, fill_violation, provably_before,
                            rejection, valid_id)
from backend.performance import TradeFill
from backend.capabilities import Action
from backend.time_us import Instant

_ORDER = ('SELECT account,book,client,bot,initiator,payload,binding,side,base,base_scale,quote,quote_scale,'
          'units,limit_price,tif,expires_us,expires_ns,submitted_us,submitted_ns FROM orders ')
_EVENT = ('SELECT client,revision,kind,command,reason,filled,hold,execution,recorded_us,recorded_ns,binding '
          'FROM order_events ')


def _command(value):
    if not valid_id(value):
        raise ValueError('invalid order command')
    return value


class OrderEngine:
    """Mixed into SQLiteBooks: the only writer of orders and of order holds, releases and fills."""

    # ---- reads -------------------------------------------------------------------------------
    def order(self, account_id, book_id, client_order_id):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._receipt(db, account_id, book_id, client_order_id)

    def open_orders(self, account_id, book_id):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            clients = [r[0] for r in db.execute('SELECT client FROM orders WHERE account=? AND book=? ORDER BY rowid',
                                                (account_id, book_id))]
            receipts = (self._receipt(db, account_id, book_id, c) for c in clients)
            return tuple(r for r in receipts if r.state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED))

    def order_events(self, account_id, book_id, client_order_id):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            self._order_row(db, account_id, book_id, client_order_id)
            rows = db.execute(_EVENT + 'WHERE account=? AND client=? ORDER BY revision',
                              (account_id, client_order_id)).fetchall()
            return tuple(OrderEvent(r[0], r[1], r[2], r[3], r[4], int(r[5]), r[6], r[7], Instant(r[8]), r[9])
                         for r in rows)

    @staticmethod
    def _order_row(db, account, book, client):
        row = db.execute(_ORDER + 'WHERE account=? AND client=?', (account, client)).fetchone()
        if row is None or row[1] != book:
            raise ValueError('unknown_order')
        return row

    @staticmethod
    def _intent(row):
        p = json.loads(row[5])
        return OrderIntent(p[0], p[1], p[2], p[3], Initiator(p[4]), p[5], p[6], p[7], p[8], OrderSide(p[9]),
                           int(p[10]), OrderType(p[11]), p[12], TimeInForce(p[13]),
                           None if p[14] is None else Instant(p[14]), TradingMode(p[15]), p[16])

    def _receipt(self, db, account, book, client, revision=None):
        row = self._order_row(db, account, book, client)
        if revision is None:
            revision = db.execute('SELECT max(revision) FROM order_events WHERE account=? AND client=?',
                                  (account, client)).fetchone()[0]
        event = db.execute(_EVENT + 'WHERE account=? AND client=? AND revision=?',
                           (account, client, revision)).fetchone()
        intent = self._intent(row)
        kind, filled, hold = event[2], int(event[5]), event[6]
        state = {'accepted': OrderState.OPEN, 'rejected': OrderState.REJECTED, 'cancelled': OrderState.CANCELLED,
                 'expired': OrderState.EXPIRED}.get(kind)
        if state is None:
            state = OrderState.FILLED if filled == intent.base_units else OrderState.PARTIALLY_FILLED
        reserved = 0
        if hold is not None:
            held = db.execute('SELECT units FROM holds WHERE account=? AND book=? AND command=? UNION ALL '
                              'SELECT units FROM parent_events WHERE account=? AND book=? AND command=?',
                              (account, book, hold, account, book, hold)).fetchone()
            reserved = int(held[0])
        asset = intent.quote if intent.side is OrderSide.BUY else intent.base
        return OrderReceipt(account, book, client, intent.bot_id, state, event[4], intent.base_units, filled,
                            intent.base_units - filled, asset, reserved, hold, revision, Instant(event[8]), event[9])

    # ---- shared write helpers ----------------------------------------------------------------
    def _order_journal(self, db, account, book, commands):
        """Re-read the book inside the writer; refuse deleted or archived books and used commands."""
        self._not_deleted(db, account, book)
        journal = self._journal(db, (account, book))
        if self._archived(db, account, book) is not None:
            raise ValueError('book_archived')
        for command in commands:
            funding.reject_existing(db, account, command)
            if db.execute('SELECT 1 FROM openings WHERE account=? AND command=?', (account, command)).fetchone():
                raise ValueError('command ID conflict')
        return journal

    @staticmethod
    def _latest(db, account, client):
        return db.execute(_EVENT + 'WHERE account=? AND client=? ORDER BY revision DESC LIMIT 1',
                          (account, client)).fetchone()

    @staticmethod
    def _event(db, intent, revision, kind, command, reason, filled, hold, execution, binding, now):
        db.execute('INSERT INTO order_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            intent.account_id, intent.book_id, intent.client_order_id, revision, kind, command, reason,
            str(filled), hold, execution, binding, now.instant.unix_us, now.remainder_ns))

    @staticmethod
    def _release(db, journal, intent, hold, command, received, processed):
        bot, asset, scale, units = journal.holds[hold]
        kind = 'parent_release' if intent.bot_id is None else 'release'
        funding.append(db, journal, kind, command, hold, json.dumps(['order', intent.client_order_id]),
                       bot, asset, scale, units, received, processed)

    def _hold(self, db, journal, intent, remaining, command, received, processed):
        asset, scale, units = intent.reserve(remaining)
        if units > funding.free_units(journal, intent.bot_id, asset):
            raise ValueError('insufficient_free_units')
        kind = 'parent_hold' if intent.bot_id is None else 'hold'
        funding.append(db, journal, kind, command, command, json.dumps(['order', intent.client_order_id]),
                       intent.bot_id, asset, scale, units, received, processed)

    # ---- submit ------------------------------------------------------------------------------
    def submit_order(self, intent, *, scope=None, profile=None, risk=None):
        """Accept (reserving through a PB-03 hold) or durably reject one paper order."""
        if not isinstance(intent, OrderIntent):
            raise ValueError('invalid order intent')
        if intent.mode is not TradingMode.PAPER:
            raise ValueError('live_mode_forbidden')
        if (intent.bot_id is None) != (intent.initiator is Initiator.MANUAL_USER):
            raise ValueError('initiator_mismatch')
        if intent.bot_id is not None and (scope is None or profile is None):
            raise ValueError('scope_required')
        bound = funding.binding(scope if intent.bot_id is not None else intent.initiator)
        account, book, client = intent.account_id, intent.book_id, intent.client_order_id
        hold_command = client + '#hold'
        received = self._clock.wall()
        policy = profile.stable_policy() if intent.bot_id is not None else nullcontext()
        with closing(self._connect()) as db, policy, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT book,payload,binding FROM orders WHERE account=? AND client=?',
                                  (account, client)).fetchone()
            if previous is not None:
                if previous != (book, intent.payload(), bound):
                    raise ValueError('command ID conflict')
                return self._receipt(db, account, book, client)
            journal = self._order_journal(db, account, book, (client, hold_command))
            processed = self._clock.wall()
            now = processed.instant
            reason = rejection(intent, self._scales, processed)
            if reason is None:
                asset, scale, units = intent.reserve(intent.base_units)
                if asset not in journal.scales:
                    reason = 'insufficient_free_units'
                else:
                    holding = self._holding(journal, asset)
                    if intent.bot_id is None:
                        reason = check_parent_hold(ParentHoldRequest(account, book, asset, scale, units), holding)
                    else:
                        status = check_hold(HoldRequest(account, book, intent.bot_id, asset, scale, units),
                                            FundingState(account, book, scope, holding), profile,
                                            Action('product', intent.product, intent.action), now)
                        reason = None if status.available else status.reason
                    if reason is None and risk is not None:
                        verdict = risk(intent, holding, now)
                        if verdict is not None:
                            reason = verdict if isinstance(verdict, str) and verdict else 'risk_denied'
            db.execute('INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                account, book, client, intent.bot_id, intent.initiator.value, intent.payload(), bound,
                intent.side.value, intent.base, intent.base_places, intent.quote, intent.quote_places,
                str(intent.base_units), intent.limit_price, intent.time_in_force.value,
                None if intent.expires_us is None else intent.expires_us.unix_us, intent.expires_remainder_ns,
                processed.instant.unix_us, processed.remainder_ns))
            if reason is not None:
                self._event(db, intent, 1, 'rejected', client, reason, 0, None, None, bound, processed)
            else:
                self._hold(db, journal, intent, intent.base_units, hold_command, received, processed)
                self._event(db, intent, 1, 'accepted', client, None, 0, hold_command, None, bound, processed)
            return self._receipt(db, account, book, client)

    # ---- fill --------------------------------------------------------------------------------
    def fill_order(self, account_id, book_id, client_order_id, fill, *, command_id):
        """Apply one execution: release the hold, record the trade, re-hold any remainder, atomically.

        Executor-internal (EX-03/04 produce fills); strategies and clients never call it.
        """
        if not isinstance(fill, OrderFill):
            raise ValueError('invalid order fill')
        command = _command(command_id)
        bound = fill.binding(client_order_id)
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT client,kind,binding,revision FROM order_events WHERE account=? AND command=?',
                                  (account_id, command)).fetchone()
            if previous is not None:
                if previous[:3] != (client_order_id, 'filled', bound):
                    raise ValueError('command ID conflict')
                return self._receipt(db, account_id, book_id, client_order_id, previous[3])
            return self._fill_in(db, account_id, book_id, client_order_id, fill, command, bound, received)

    def _fill_in(self, db, account_id, book_id, client_order_id, fill, command, bound, received):
        """fill_order's checks and writes inside the caller's BEGIN IMMEDIATE (also used by EX-03 wiring)."""
        release_command, hold_command = command + '#release', command + '#hold'
        journal = self._order_journal(db, account_id, book_id, (command, release_command, hold_command))
        row = self._order_row(db, account_id, book_id, client_order_id)
        intent, latest = self._intent(row), self._latest(db, account_id, client_order_id)
        current = self._receipt(db, account_id, book_id, client_order_id)
        if current.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            raise ValueError('order_terminal')
        # TIME-05: only a provably earlier fill is refused; unknown (None) precision is never read as 0 ns.
        if provably_before(fill.executed_us.unix_us, fill.executed_remainder_ns, row[17], row[18]):
            raise ValueError('fill_before_order')
        if expired_at(intent, fill.executed_us.unix_us, fill.executed_remainder_ns):
            raise ValueError('order_expired')
        if fill.base_units > current.remaining_units:
            raise ValueError('overfill')
        if fill_violation(intent, fill.base_units, fill.quote_units):
            raise ValueError('limit_violated')
        if fill.execution_id in journal.executions or db.execute(
                'SELECT 1 FROM trades WHERE account=? AND execution=?', (account_id, fill.execution_id)).fetchone():
            raise ValueError('execution ID conflict')
        if journal.method is None:
            raise ValueError('cost_policy_required')
        if fill.fee_asset is not None and fill.fee_asset not in (intent.base, intent.quote):
            raise ValueError('unsupported_fee_asset')
        trade = TradeFill(account_id, book_id, intent.bot_id, fill.execution_id, intent.side.value,
                          intent.base, intent.base_places, fill.base_units, intent.quote, intent.quote_places,
                          fill.quote_units, fill.fee_units, fill.fee_asset, fill.executed_us,
                          fill.executed_remainder_ns)
        filled = current.filled_units + fill.base_units
        remaining = intent.base_units - filled
        processed = self._clock.wall()
        self._event(db, intent, latest[1] + 1, 'filled', command, None, filled,
                    hold_command if remaining else None, fill.execution_id, bound, processed)
        self._release(db, journal, intent, latest[6], release_command, received, processed)
        asset, units = funding.trade_need(trade)
        if units > funding.free_units(journal, intent.bot_id, asset):
            raise ValueError('insufficient_free_units')
        funding.append_trade(db, journal, command, trade, received, processed)
        if remaining:
            self._hold(db, journal, intent, remaining, hold_command, received, processed)
        return self._receipt(db, account_id, book_id, client_order_id)

    def _close_in(self, db, account_id, book_id, client_order_id, kind, command, reason, bound, received):
        """Executor-internal cancel or expiry of the remainder (EX-03 simulation outcomes), in the caller's
        transaction: one order event plus the release of its hold."""
        if kind not in ('cancelled', 'expired'):
            raise ValueError('invalid close')
        release_command = command + '#release'
        journal = self._order_journal(db, account_id, book_id, (command, release_command))
        intent = self._intent(self._order_row(db, account_id, book_id, client_order_id))
        current = self._receipt(db, account_id, book_id, client_order_id)
        if current.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            raise ValueError('order_terminal')
        processed = self._clock.wall()
        self._event(db, intent, current.revision + 1, kind, command, reason, current.filled_units, None, None,
                    bound, processed)
        self._release(db, journal, intent, current.hold_id, release_command, received, processed)

    # ---- cancel ------------------------------------------------------------------------------
    def cancel_order(self, account_id, book_id, client_order_id, *, command_id, initiator, bot_id=None):
        """Cancel the unfilled remainder and release its hold. The manual user may cancel any order;
        a bot (or its scheduler) only its own."""
        command = _command(command_id)
        if not isinstance(initiator, Initiator):
            raise ValueError('invalid initiator')
        bound = json.dumps(['cancel', client_order_id, initiator.value, bot_id])
        received = self._clock.wall()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT client,kind,binding,revision FROM order_events WHERE account=? AND command=?',
                                  (account_id, command)).fetchone()
            if previous is not None:
                if previous[:3] != (client_order_id, 'cancelled', bound):
                    raise ValueError('command ID conflict')
                return self._receipt(db, account_id, book_id, client_order_id, previous[3])
            release_command = command + '#release'
            journal = self._order_journal(db, account_id, book_id, (command, release_command))
            row = self._order_row(db, account_id, book_id, client_order_id)
            intent = self._intent(row)
            if initiator is not Initiator.MANUAL_USER and (intent.bot_id is None or bot_id != intent.bot_id):
                raise ValueError('scope_mismatch')
            current = self._receipt(db, account_id, book_id, client_order_id)
            if current.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                raise ValueError('order_terminal')
            processed = self._clock.wall()
            self._event(db, intent, current.revision + 1, 'cancelled', command, None, current.filled_units,
                        None, None, bound, processed)
            self._release(db, journal, intent, current.hold_id, release_command, received, processed)
            return self._receipt(db, account_id, book_id, client_order_id)

    # ---- expiry ------------------------------------------------------------------------------
    def expire_orders(self, account_id, book_id, *, as_of, command_id, as_of_remainder_ns=None):
        """Expire every open GTD order whose expiry is at or before as_of, releasing its hold.

        as_of is supplied by the caller, with an optional 0-999 ns remainder (None: unknown precision),
        and may not be provably ahead of the injected clock. An order is due when its expiry is at or
        before as_of; within one microsecond the remainders decide only when both are known, otherwise
        floor microseconds are compared (the same microsecond is due). A sweep that expires nothing
        records nothing.
        """
        command = _command(command_id)
        if not isinstance(as_of, Instant):
            raise ValueError('invalid expiry instant')
        if as_of_remainder_ns is not None and (type(as_of_remainder_ns) is not int or not 0 <= as_of_remainder_ns < 1000):
            raise ValueError('invalid expiry instant')
        bound = json.dumps(['expire', as_of.unix_us, as_of_remainder_ns])
        received = self._clock.wall()
        if provably_before(received.instant.unix_us, received.remainder_ns, as_of.unix_us, as_of_remainder_ns):
            raise ValueError('expiry_in_future')
        prefix = command + '#'
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute("SELECT client,binding,revision FROM order_events WHERE account=? AND book=? "
                                  "AND kind='expired' AND substr(command,1,?)=? ORDER BY rowid",
                                  (account_id, book_id, len(prefix), prefix)).fetchall()
            if previous:
                if any(p[1] != bound for p in previous):
                    raise ValueError('command ID conflict')
                return tuple(self._receipt(db, account_id, book_id, p[0], p[2]) for p in previous)
            journal = self._order_journal(db, account_id, book_id, (command,))
            candidates = db.execute('SELECT client,expires_us,expires_ns FROM orders WHERE account=? AND book=? '
                                    'AND expires_us<=? ORDER BY rowid', (account_id, book_id, as_of.unix_us)).fetchall()
            due = [c for c, us, ns in candidates if at_or_after(as_of.unix_us, as_of_remainder_ns, us, ns)]
            processed = self._clock.wall()
            result = []
            for client in due:
                current = self._receipt(db, account_id, book_id, client)
                if current.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                    continue
                intent = self._intent(self._order_row(db, account_id, book_id, client))
                event_command, release_command = prefix + client, prefix + client + '#release'
                for used in (event_command, release_command):
                    funding.reject_existing(db, account_id, used)
                self._event(db, intent, current.revision + 1, 'expired', event_command, None,
                            current.filled_units, None, None, bound, processed)
                self._release(db, journal, intent, current.hold_id, release_command, received, processed)
                result.append(self._receipt(db, account_id, book_id, client))
            return tuple(result)
