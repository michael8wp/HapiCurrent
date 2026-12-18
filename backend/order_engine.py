"""EX-01 single-authority paper order executor over the SQLite book journal.

Every order change runs in one BEGIN IMMEDIATE transaction that re-reads the book, checks scope,
permission, funds and the optional pure risk hook, then records an append-only order event together
with the hold, release and trade events in the book stream. Paper only; no venue access or live mode.
"""

from contextlib import closing, nullcontext
from dataclasses import replace
from typing import TYPE_CHECKING
from fractions import Fraction
import json
import math

from backend import funding_journal as funding
from backend.holds import HoldRequest, ParentHoldRequest, check_hold, check_parent_hold
from backend.manual_funding import FundingState, Initiator
from backend.orders import (OrderEvent, OrderFill, OrderIntent, OrderReceipt, OrderSide, OrderState,
                            OrderType, TimeInForce, TradingMode, at_or_after, expired_at, fill_violation, provably_before,
                            rejection, valid_id)
from backend.position_projection import PositionProjection, project_position
from backend.performance import TradeFill
from backend.capabilities import Action
from backend.admission import (DEFAULT_EXPOSURE_PERCENT, DEFAULT_TOTAL_EXPOSURE_PERCENT, TOTAL_KEY,
                               NOT_EVALUATED, AdmissionRecord, DecisionRefs,
                               ExposureCeilingChange, ExposureCheck, RiskDecision, RiskOutcome, TradingState,
                               check_product, exposure_percent)
from backend.performance import Mark
from backend.market_evidence import RateQuality, VenueProfile, conformance, exact, fee_estimate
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

    if TYPE_CHECKING:
        from sqlite3 import Connection

        from backend.clocks import Clock

        _clock: Clock
        def _connect(self) -> Connection: ...  # supplied by SQLiteBooks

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

    def project_order_positions(self, account_id: str, book_id: str,
                                order_positions: dict[str, str]) -> dict[str, PositionProjection]:
        """Read-only replay of explicitly mapped orders, not a durable allocation or approval.

        Unmapped orders and standalone trades are outside this view. An unfilled
        order contributes no position. Each client order belongs to one position.
        """
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._project_orders(db, account_id, book_id, order_positions)

    def order_positions(self, account_id: str, book_id: str) -> dict[str, PositionProjection]:
        """Replay only engine-bound orders. Legacy orders and standalone trades stay unassigned."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._project_orders(db, account_id, book_id, self._position_links(db, account_id, book_id))

    @staticmethod
    def _position_links(db, account, book):
        rows = db.execute("""SELECT client, json_extract(payload, '$[17].position') FROM orders
                             WHERE account=? AND book=? AND json_extract(payload, '$[17].position') IS NOT NULL""",
                          (account, book))
        return dict(rows)

    def _project_orders(self, db, account_id, book_id, order_positions):
        grouped: dict[str, list[tuple[int, TradeFill]]] = {}
        for client, position in order_positions.items():
            if not valid_id(position):
                raise ValueError('invalid position ID')
            intent = self._intent(self._order_row(db, account_id, book_id, client))
            rows = db.execute("""
                SELECT e.execution, t.seq, t.bot, t.side, t.base, t.base_scale, t.base_units,
                       t.quote, t.quote_scale, t.quote_units, t.fee_units, t.fee_asset,
                       t.executed_us, t.executed_ns
                FROM order_events e LEFT JOIN trades t
                  ON t.account=e.account AND t.execution=e.execution AND t.book=?
                WHERE e.account=? AND e.client=? AND e.kind='filled'
            """, (book_id, account_id, client))
            for execution, seq, bot, side, base, bs, bu, quote, qs, qu, fee, asset, us, ns in rows:
                if seq is None or (bot, side, base, bs, quote, qs) != (
                        intent.bot_id, intent.side.value, intent.base, intent.base_places,
                        intent.quote, intent.quote_places):
                    raise ValueError('missing or mismatched order execution')
                fill = TradeFill(account_id, book_id, bot, execution, side, base, bs, int(bu),
                                 quote, qs, int(qu), None if fee is None else int(fee), asset, Instant(us), ns)
                grouped.setdefault(position, []).append((seq, fill))

        # Interleaved orders share the book sequence, not order revision or wall time.
        return {pid: project_position(pid, (fill for _, fill in sorted(entries, key=lambda item: item[0])))
                for pid, entries in grouped.items()}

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
        intent = OrderIntent(p[0], p[1], p[2], p[3], Initiator(p[4]), p[5], p[6], p[7], p[8], OrderSide(p[9]),
                           int(row[12]), OrderType(p[11]), p[12], TimeInForce(p[13]),
                            None if p[14] is None else Instant(p[14]), TradingMode(p[15]), p[16])
        return intent

    @staticmethod
    def _effective(db, intent):
        """orders.units already holds the approved base units (a recorded risk resize changes it)."""
        return intent

    def _receipt(self, db, account, book, client, revision=None):
        row = self._order_row(db, account, book, client)
        if revision is None:
            revision = db.execute('SELECT max(revision) FROM order_events WHERE account=? AND client=?',
                                  (account, client)).fetchone()[0]
        event = db.execute(_EVENT + 'WHERE account=? AND client=? AND revision=?',
                           (account, client, revision)).fetchone()
        intent = self._effective(db, self._intent(row))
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
                            intent.base_units - filled, asset, reserved, hold, revision, Instant(event[8]), event[9],
                            self._position_binding(row[5])[1])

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

    def _reservation(self, db, intent, remaining):
        """(asset, scale, units) held for the unfilled units, from the admission record when there is one.

        Limit buy: remaining principal plus a proportional share of the fee allowance recorded at
        admission. Market buy: the unused part of the all-in quote cap. Market sell: remaining base.
        Orders recorded before v12 keep the EX-01 principal-only reservation.
        """
        row = db.execute('SELECT reserved, fee_allowance, quote_cap FROM order_admissions WHERE account=? AND client=?',
                         (intent.account_id, intent.client_order_id)).fetchone()
        if row is None:
            return intent.reserve(remaining)
        reserved, allowance, cap = row
        if intent.order_type is OrderType.MARKET and intent.side is OrderSide.BUY:
            spent = db.execute("SELECT t.quote_units, t.fee_units, t.fee_asset FROM order_events e JOIN trades t "
                               "ON t.account=e.account AND t.execution=e.execution WHERE e.account=? AND e.client=? "
                               "AND e.kind='filled'", (intent.account_id, intent.client_order_id)).fetchall()
            used = sum(int(q) + (int(f) if f is not None and a == intent.quote else 0) for q, f, a in spent)
            left = max(int(cap) - used, 1)
            return intent.quote, intent.quote_places, left
        if intent.side is OrderSide.BUY:
            principal = math.ceil(remaining * intent.ratio())
            share = math.ceil(int(allowance) * remaining / intent.base_units) if intent.base_units else 0
            return intent.quote, intent.quote_places, principal + share
        if intent.order_type is OrderType.MARKET:
            return intent.base, intent.base_places, remaining
        return intent.reserve(remaining)

    def _hold(self, db, journal, intent, remaining, command, received, processed):
        asset, scale, units = self._reservation(db, intent, remaining)
        if units > funding.free_units(journal, intent.bot_id, asset):
            raise ValueError('insufficient_free_units')
        kind = 'parent_hold' if intent.bot_id is None else 'hold'
        funding.append(db, journal, kind, command, command, json.dumps(['order', intent.client_order_id]),
                       intent.bot_id, asset, scale, units, received, processed)

    # ---- submit ------------------------------------------------------------------------------
    @staticmethod
    def _position_binding(payload):
        data = json.loads(payload)
        if len(data) == 17:  # legacy intent, no attribution
            return None, None
        return data[17]['requested'], data[17]['position']

    @staticmethod
    def _unallocated_units(db, journal, account, book, bot, asset):
        """Free units less the portion of tracked inventory not already on sell hold.

        Use posted integer quantities, not prices, estimated fees or tax-lot identity.
        Standalone and legacy executions change the ledger but never imply a link.
        """
        events = db.execute("""
            SELECT e.execution, e.hold, o.side FROM orders o
            JOIN order_events e ON e.account=o.account AND e.client=o.client
            WHERE o.account=? AND o.book=? AND o.bot IS ? AND o.base=?
              AND json_extract(o.payload, '$[17].position') IS NOT NULL
        """, (account, book, bot, asset))
        tracked = held = 0
        for execution, hold, side in events:
            if execution is not None:
                command = journal.executions[execution]
                fill = journal.history[command][2]
                tracked += fill.base_units if side == 'buy' else -fill.base_units
                tracked -= fill.fee_in(asset)
            if side == 'sell' and hold is not None and hold not in journal.released:
                held += journal.holds[hold][3]
        if held > tracked:
            raise ValueError('position_inventory_mismatch')
        return funding.free_units(journal, bot, asset) - (tracked - held)

    def _bind_position(self, db, intent, requested, approved, cancel_entry_id):
        # Opening client IDs are already unique per account. Only the engine creates IDs.
        if requested is None:
            return None, 'pos:' + intent.client_order_id if intent.side is OrderSide.BUY else None
        account, book = intent.account_id, intent.book_id
        links = self._position_links(db, account, book)
        links = {k: v for k, v in links.items() if v == requested}
        positions = self._project_orders(db, account, book, links)
        for pid, position in positions.items():
            first = position.fills[0]
            if not position.base_units or (first.bot_id, first.base) != (intent.bot_id, intent.base):
                continue
            if (first.quote, first.base_places, first.quote_places) != (
                    intent.quote, intent.base_places, intent.quote_places):
                return 'position_not_open', None
            if intent.side is OrderSide.BUY:
                return 'position_add_disabled', None
            pending = 0
            pending_entry = None
            for client in links:
                receipt = self._receipt(db, account, book, client)
                if receipt.state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                    if self._intent(self._order_row(db, account, book, client)).side is OrderSide.BUY:
                        pending_entry = client
                    else:
                        pending += receipt.remaining_units
            if cancel_entry_id != pending_entry:
                return ('position_entry_pending' if cancel_entry_id is None else 'position_entry_mismatch'), None
            if pending + (approved or intent.base_units) > position.base_units:
                return 'position_quantity_exceeded', None
            return None, pid
        return 'position_not_open', None

    def submit_order(self, intent, *, scope=None, profile=None, risk=None, decision=None, refs=None,
                     manual_override=False, would_have=None, fee_profile=None, quote_cap_units=None,
                     trading_state=None, marks=(), mark_max_age_us=None, ceiling_ack=False, position_id=None,
                     cancel_entry_id=None):
        """Accept (reserving through a PB-03 hold) or durably reject one paper order.

        EX-04 admission, inside one BEGIN IMMEDIATE under the profile's policy lock:
        1. paused bot (cancel-only): new submits are rejected; 2. order shape; 3. venue rules and
        permission (profile status); 4. effective permission ceiling on base units (COR-01, reject only);
        5. strategy risk approval: a typed RiskDecision is mandatory for bot orders; a manual order
        without one is admitted only when explicitly marked manual_override; 6. reservation including
        the worst-case taker fee (limit buys) or the all-in quote cap (market buys); 7. free funds.
        The legacy string risk hook stays usable for manually entered orders only.
        """
        if not isinstance(intent, OrderIntent):
            raise ValueError('invalid order intent')
        if intent.mode is not TradingMode.PAPER:
            raise ValueError('live_mode_forbidden')
        if (intent.bot_id is None) != (intent.initiator is Initiator.MANUAL_USER):
            raise ValueError('initiator_mismatch')
        if intent.bot_id is not None and (scope is None or profile is None):
            raise ValueError('scope_required')
        if decision is not None and not isinstance(decision, RiskDecision):
            raise ValueError('invalid risk decision')
        if refs is not None and not isinstance(refs, DecisionRefs):
            raise ValueError('invalid decision references')
        if type(manual_override) is not bool:
            raise ValueError('invalid manual override mark')
        if would_have is not None and would_have != NOT_EVALUATED and would_have not in \
                tuple(o.value for o in RiskOutcome):
            raise ValueError('invalid would-have decision')
        if fee_profile is not None and not isinstance(fee_profile, VenueProfile):
            raise ValueError('invalid fee profile')
        if quote_cap_units is not None and (type(quote_cap_units) is not int or not 1 <= quote_cap_units < 2**63):
            raise ValueError('invalid quote cap')
        if trading_state is not None and not isinstance(trading_state, TradingState):
            raise ValueError('invalid trading state')
        if type(ceiling_ack) is not bool:
            raise ValueError('invalid ceiling acknowledgement')
        if cancel_entry_id is not None and (intent.side is not OrderSide.SELL
                                            or not valid_id(position_id) or not valid_id(cancel_entry_id)):
            raise ValueError('entry cancellation requires a linked sell')
        marks = tuple(marks)
        if not all(isinstance(m, Mark) for m in marks) or \
                len({(m.base, m.quote) for m in marks}) != len(marks):
            raise ValueError('expected one mark per pair')
        if mark_max_age_us is not None and (type(mark_max_age_us) is not int or mark_max_age_us < 0):
            raise ValueError('invalid mark age')
        bot = intent.bot_id is not None
        admission_bound = json.dumps([
            None if decision is None else [decision.decision_id, decision.outcome.value, decision.approved_base_units,
                                           decision.policy_revision, decision.reason],
            None if refs is None else [refs.strategy_signal_id, refs.suite_decision_id, refs.risk_decision_id,
                                       refs.configuration_revision],
            manual_override, would_have, None if fee_profile is None else fee_profile.to_wire(), quote_cap_units,
            None if trading_state is None else trading_state.value, ceiling_ack,
            sorted([[m.base, m.quote, str(m.price), m.observed.unix_us] for m in marks]),
            mark_max_age_us], sort_keys=True)
        bound = funding.binding(scope if bot else intent.initiator)
        account, book, client = intent.account_id, intent.book_id, intent.client_order_id
        hold_command = client + '#hold'
        received = self._clock.wall()
        policy = profile.stable_policy() if bot else nullcontext()
        with closing(self._connect()) as db, policy, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT book,payload,binding FROM orders WHERE account=? AND client=?',
                                  (account, client)).fetchone()
            if previous is not None:
                prior = json.loads(previous[1])
                if (previous[0] != book or prior[:17] != json.loads(intent.payload())
                        or self._position_binding(previous[1])[0] != position_id
                        or (prior[17].get('cancel_entry') if len(prior) > 17 else None) != cancel_entry_id):
                    raise ValueError('command ID conflict')
                stored = db.execute('SELECT binding FROM order_admissions WHERE account=? AND client=?',
                                    (account, client)).fetchone()
                if previous[2] != bound or (stored is not None and stored[0] != admission_bound):
                    raise ValueError('command ID conflict')
                return self._receipt(db, account, book, client)
            journal = self._order_journal(db, account, book, (client, hold_command))
            processed = self._clock.wall()
            now = processed.instant
            result = self._admit(db, journal, intent, scope, profile, risk, decision, refs, manual_override,
                                 would_have, fee_profile, quote_cap_units, trading_state, processed,
                                 marks, mark_max_age_us, ceiling_ack)
            reason, approved, ceiling, reservation, allowance = result[:5]
            if position_id is not None and not valid_id(position_id):
                raise ValueError('invalid position ID')
            assigned = None
            if reason is None:
                reason, assigned = self._bind_position(db, intent, position_id, approved, cancel_entry_id)
            if reason is None and (intent.side is OrderSide.BUY or assigned is None):
                asset, _, units = reservation
                if units > self._unallocated_units(db, journal, account, book, intent.bot_id, asset):
                    reason, assigned = 'position_required', None
            if reason is None and cancel_entry_id is not None:
                # Admission and linkage succeeded. The cancellation and new hold must commit together.
                self._close_in(db, account, book, cancel_entry_id, 'cancelled', client + '#cancel-entry',
                               'linked_reduction', json.dumps(['linked_reduction', client]), received)
                journal = self._order_journal(db, account, book, (client, hold_command))
                processed = self._clock.wall()
            # Append to the immutable intent snapshot, never rewrite pre-attribution orders.
            payload = json.loads(intent.payload())
            payload.append({'requested': position_id, 'position': assigned, 'cancel_entry': cancel_entry_id})
            db.execute('INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                account, book, client, intent.bot_id, intent.initiator.value, json.dumps(payload), bound,
                intent.side.value, intent.base, intent.base_places, intent.quote, intent.quote_places,
                str(approved if reason is None and approved is not None else intent.base_units),
                intent.limit_price, intent.time_in_force.value,
                None if intent.expires_us is None else intent.expires_us.unix_us, intent.expires_remainder_ns,
                processed.instant.unix_us, processed.remainder_ns))
            outcome, override, would, ack, exposure, total, noted = result[5:]
            db.execute('INSERT INTO order_admissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                account, book, client, str(intent.base_units), None if approved is None else str(approved),
                None if outcome is None else outcome.value,
                None if decision is None else decision.decision_id,
                None if decision is None else decision.policy_revision,
                None if refs is None else refs.strategy_signal_id, None if refs is None else refs.suite_decision_id,
                None if refs is None else refs.configuration_revision,
                1 if override else 0, would, None if ceiling is None else str(ceiling),
                None if reservation is None or reason is not None else reservation[0],
                None if reservation is None or reason is not None else str(reservation[2]),
                str(allowance), None if quote_cap_units is None else str(quote_cap_units),
                None if fee_profile is None else fee_profile.family,
                None if fee_profile is None else fee_profile.instrument,
                None if fee_profile is None else fee_profile.version,
                None if fee_profile is None else fee_profile.rate_source.value,
                None if trading_state is None else trading_state.value, admission_bound,
                processed.instant.unix_us, processed.remainder_ns, 1 if ack else 0,
                None if exposure is None else exposure.result,
                None if exposure is None else exposure.limit_percent,
                None if total is None else total.result, None if total is None else total.limit_percent, noted))
            if reason is not None:
                self._event(db, intent, 1, 'rejected', client, reason, 0, None, None, bound, processed)
            else:
                effective = intent if approved is None else replace(intent, base_units=approved)
                self._hold(db, journal, effective, approved if approved is not None else intent.base_units,
                           hold_command, received, processed)
                self._event(db, intent, 1, 'accepted', client, None, 0, hold_command, None, bound, processed)
            return self._receipt(db, account, book, client)

    def _admit(self, db, journal, intent, scope, profile, risk, decision, refs, manual_override, would_have,
               fee_profile, quote_cap_units, trading_state, processed, marks=(), mark_max_age_us=None,
               ceiling_ack=False):
        """Pure admission checks in the writer. Returns (reason, approved, ceiling, reservation, allowance,
        risk outcome, override recorded, would-have, ceiling acknowledgement recorded, per-product exposure
        check, total exposure check, ceilings exceeded)."""
        bot = intent.bot_id is not None
        approved, ceiling, outcome = intent.base_units, None, None
        legacy = None
        override, would = False, None
        ack_recorded, exposure, total, noted = False, None, None, None

        def done(reason, reservation=None, allowance=0):
            return (reason, approved, ceiling, reservation, allowance, outcome, override, would, ack_recorded,
                    exposure, total, noted)

        # 1. paused bot: cancel-only.
        if bot and trading_state is TradingState.PAUSED:
            return done('bot_paused')
        # 2. order shape.
        reason = rejection(intent, self._scales, processed)
        if reason is not None:
            return done(reason)
        market = intent.order_type is OrderType.MARKET
        # 3. venue rules, from the supplied versioned venue profile (the same profile carries the fee
        # schedule). Checked on the requested size: venue rules never resize. A manual override does not
        # bypass them.
        venue_reason = self._venue_rules(intent, fee_profile, quote_cap_units)
        if market and intent.side is OrderSide.BUY and quote_cap_units is None:
            return done('quote_cap_required')
        if quote_cap_units is not None and not (market and intent.side is OrderSide.BUY):
            return done('quote_cap_not_applicable')
        # 3. venue rules and permission; 4. effective permission ceiling (COR-01).
        status = None
        if bot:
            status = profile.check(scope, Action('product', intent.product, intent.action), processed.instant)
            if status.available:
                ceiling = status.max_units
        # Decide the approved size from the risk stage before any reservation. A pure risk callable may
        # return a typed RiskDecision; it runs here, inside the writer, on the re-read holdings.
        if decision is None and callable(risk):
            asset = intent.quote if intent.side is OrderSide.BUY else intent.base
            verdict = risk(intent, self._holding(journal, asset) if asset in journal.scales else None,
                           processed.instant)
            if isinstance(verdict, RiskDecision):
                decision = verdict
                outcome = decision.outcome
            elif verdict is None or isinstance(verdict, str):
                legacy = verdict
            else:
                return done('invalid_risk_decision')
        else:
            legacy = None
        if decision is not None:
            outcome = decision.outcome
        if bot or decision is not None or manual_override or risk is not None:
            if bot and refs is None or bot and (refs.risk_decision_id is None or refs.strategy_signal_id is None
                                                or refs.configuration_revision is None):
                missing_refs = True
            else:
                missing_refs = False
        else:
            missing_refs = False
        if decision is None and not manual_override and not (not bot and callable(risk)):
            risk_reason = 'risk_decision_required'
        elif decision is None and manual_override:
            if bot:
                return done('override_not_manual')
            override, would = True, would_have or NOT_EVALUATED
            risk_reason = None
        elif decision is None:
            risk_reason = None  # manual order judged by the legacy hook below
        elif decision.outcome is RiskOutcome.REJECT:
            risk_reason = 'risk_rejected' if decision.reason is None else 'risk_rejected:' + decision.reason
        elif decision.outcome is RiskOutcome.NEEDS_INPUT:
            risk_reason = 'risk_needs_input' if decision.reason is None else 'risk_needs_input:' + decision.reason
        elif decision.outcome is RiskOutcome.RESIZE:
            if decision.approved_base_units >= intent.base_units:
                risk_reason = 'invalid_resize'
            else:
                approved = decision.approved_base_units
                risk_reason = None
        else:
            if decision.approved_base_units not in (None, intent.base_units):
                risk_reason = 'invalid_approval'
            else:
                risk_reason = None
        if decision is not None and refs is not None and refs.risk_decision_id not in (None, decision.decision_id):
            risk_reason = risk_reason or 'risk_reference_mismatch'
        if missing_refs:
            risk_reason = risk_reason or 'decision_references_required'
        if venue_reason is not None:
            return done(venue_reason)
        if status is not None and not status.available:
            return done(status.reason)
        if ceiling is not None and approved > ceiling:
            return done('unit_limit')
        if ceiling is not None and intent.base_units > ceiling:
            return done('unit_limit')
        # 4b. per-product exposure ceiling against total equity, on the post-fill position (COR-01 slot).
        exposure = self._exposure(db, journal, intent, approved, marks, mark_max_age_us, processed)
        exposure_reason = None
        if exposure.result != 'within':
            if bot:
                exposure_reason = 'exposure_limit' if exposure.result == 'exceeded' else \
                    'exposure_' + exposure.mark_problem
            elif not ceiling_ack:
                exposure_reason = 'exposure_ack_required'
            else:
                # Manual acknowledgement is recorded on the noisy override record.
                ack_recorded, override = True, True
                if would is None:
                    would = outcome.value if outcome is not None else NOT_EVALUATED
        if exposure_reason is not None:
            noted = 'product'
            return done(exposure_reason)
        # 4c. account-wide total (gross) exposure cap across all products, right after the per-product check.
        total = self._total_exposure(db, journal, intent, approved, marks, mark_max_age_us, processed)
        total_reason = None
        if total.result != 'within':
            if bot:
                total_reason = 'total_exposure_limit' if total.result == 'exceeded' else \
                    'total_exposure_' + total.mark_problem
            elif not ceiling_ack:
                total_reason = 'total_exposure_ack_required'
            elif not ack_recorded:
                # One acknowledgement covers both ceilings; recorded on the noisy override record.
                ack_recorded, override = True, True
                if would is None:
                    would = outcome.value if outcome is not None else NOT_EVALUATED
        flagged = (['product'] if exposure.result != 'within' else []) + \
            (['total'] if total.result != 'within' else [])
        noted = ','.join(flagged) or None
        if total_reason is not None:
            return done(total_reason)
        if risk_reason is not None:
            return done(risk_reason)
        # 6. reservation.
        effective = intent if approved == intent.base_units else replace(intent, base_units=approved)
        allowance = 0
        if market and intent.side is OrderSide.BUY:
            reservation = (intent.quote, intent.quote_places, quote_cap_units)
        elif intent.side is OrderSide.BUY or market:
            if fee_profile is None:
                return done('fee_profile_required')
            if (fee_profile.base, fee_profile.quote) != (intent.base, intent.quote):
                return done('fee_profile_mismatch')
            if intent.side is OrderSide.BUY:
                principal = math.ceil(approved * intent.ratio())
                fee = fee_estimate(fee_profile, Fraction(principal, 10**intent.quote_places), 'taker',
                                   base_quantity=Fraction(approved, 10**intent.base_places))
                if fee.amount is None:
                    return done('fee_' + fee.reason)
                if fee.currency is None:
                    return done('fee_currency_unknown')
                if fee.currency == intent.quote:
                    allowance = math.ceil(fee.amount * 10**intent.quote_places)
                elif fee.currency != intent.base:
                    return done('fee_currency_unsupported')
                reservation = (intent.quote, intent.quote_places, principal + allowance)
            else:
                reservation = (intent.base, intent.base_places, approved)
        else:
            reservation = effective.reserve(approved)
        # 7. funds and permission availability on the reserved asset.
        asset, scale, units = reservation
        if asset not in journal.scales:
            return done('insufficient_free_units', reservation, allowance)
        holding = self._holding(journal, asset)
        if not bot:
            reason = check_parent_hold(ParentHoldRequest(intent.account_id, intent.book_id, asset, scale, units),
                                       holding)
        else:
            held = check_hold(HoldRequest(intent.account_id, intent.book_id, intent.bot_id, asset, scale, units),
                              FundingState(intent.account_id, intent.book_id, scope, holding), profile,
                              Action('product', intent.product, intent.action), processed.instant)
            reason = None if held.available else held.reason
        if reason is None and not bot and legacy is not None and decision is None:
            reason = legacy if legacy else 'risk_denied'
        return done(reason, reservation, allowance)

    @staticmethod
    def _venue_rules(intent, venue, quote_cap_units):
        """Venue rule check: profile present and matching, venue online, increments and minimums.
        Returns a durable rejection reason or None. Pure; never resizes."""
        if venue is None:
            return 'venue_profile_required'
        if (venue.base, venue.quote) != (intent.base, intent.quote):
            return 'venue_profile_mismatch'
        if venue.status != 'online':
            return 'venue_not_online'
        size = Fraction(intent.base_units, 10**intent.base_places)
        # Increment and minimum rules, as the EX-03 model applies them. Since Kryso's 2026-12-14 decision
        # the minimum notional (below_minimum_quote / below_minimum_cost) is checked here at admission;
        # the EX-03 fill-time guard stays as defense in depth.
        if intent.order_type is OrderType.LIMIT:
            problem = conformance(venue, size, Fraction(intent.limit_price))
        else:
            if venue.base_step is None:
                problem = 'unknown_base_increment'
            elif size % exact(venue.base_step):
                problem = 'base_increment'
            elif venue.minimum_base is not None and size < exact(venue.minimum_base):
                problem = 'below_minimum_base'
            else:
                problem = None
            if problem is None and intent.side is OrderSide.BUY and quote_cap_units is not None:
                budget = Fraction(quote_cap_units, 10**intent.quote_places)
                if venue.quote_step is not None and budget % exact(venue.quote_step):
                    problem = 'quote_increment'
                else:
                    # The all-in cap bounds the order value, so a cap below the minimum is below it.
                    for minimum, label in ((venue.minimum_quote, 'below_minimum_quote'),
                                           (venue.minimum_cost, 'below_minimum_cost')):
                        if minimum is not None and budget < exact(minimum):
                            problem = label
                            break
        return None if problem is None else 'venue_' + problem

    # ---- per-product exposure ceiling -------------------------------------------------------
    def set_exposure_ceiling(self, account_id, product, percent, *, source) -> ExposureCeilingChange:
        """Set the per-product exposure ceiling (percent of total equity) for one account, at any time.
        Appends one change-log row with the old value, new value, source and TIME-05 time."""
        check_product(product)
        exposure_percent(percent)
        if type(source) is not str or not source.strip() or source != source.strip():
            raise ValueError('invalid ceiling change source')
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM openings WHERE account=?', (account_id,)).fetchone():
                raise ValueError('unknown_account')
            old = self._exposure_limit(db, account_id, product)
            revision = db.execute('SELECT count(*) FROM exposure_ceilings WHERE account=? AND product=?',
                                  (account_id, product)).fetchone()[0] + 1
            now = self._clock.wall()
            db.execute('INSERT INTO exposure_ceilings VALUES (?,?,?,?,?,?,?,?)',
                       (account_id, product, revision, old, percent, source, now.instant.unix_us, now.remainder_ns))
        return ExposureCeilingChange(account_id, product, old, percent, source, now.instant, now.remainder_ns)

    def exposure_ceiling(self, account_id, product) -> str:
        """The configured ceiling percent for one account/product, or the '25' default when unset."""
        check_product(product)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._exposure_limit(db, account_id, product)

    def exposure_ceiling_changes(self, account_id, product=None) -> tuple:
        """The append-only ceiling change log of one account, oldest first."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            rows = db.execute('SELECT account,product,old_percent,new_percent,source,recorded_us,recorded_ns '
                              'FROM exposure_ceilings WHERE account=? AND (? IS NULL OR product=?) '
                              'ORDER BY recorded_us, recorded_ns, rowid', (account_id, product, product)).fetchall()
        return tuple(ExposureCeilingChange(a, p, o, n, s, Instant(us), ns) for a, p, o, n, s, us, ns in rows)

    @staticmethod
    def _exposure_limit(db, account, product) -> str:
        row = db.execute('SELECT new_percent FROM exposure_ceilings WHERE account=? AND product=? '
                         'ORDER BY revision DESC LIMIT 1', (account, product)).fetchone()
        return DEFAULT_EXPOSURE_PERCENT if row is None else row[0]

    # ---- account-wide total exposure cap ----------------------------------------------------
    def set_total_exposure_ceiling(self, account_id, percent, *, source) -> ExposureCeilingChange:
        """Set the account-wide total (gross) exposure cap (percent of total equity), at any time. Appends
        one row to the same append-only exposure_ceilings log under the reserved product key '*'."""
        exposure_percent(percent)
        if type(source) is not str or not source.strip() or source != source.strip():
            raise ValueError('invalid ceiling change source')
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM openings WHERE account=?', (account_id,)).fetchone():
                raise ValueError('unknown_account')
            old = self._total_exposure_limit(db, account_id)
            revision = db.execute('SELECT count(*) FROM exposure_ceilings WHERE account=? AND product=?',
                                  (account_id, TOTAL_KEY)).fetchone()[0] + 1
            now = self._clock.wall()
            db.execute('INSERT INTO exposure_ceilings VALUES (?,?,?,?,?,?,?,?)',
                       (account_id, TOTAL_KEY, revision, old, percent, source, now.instant.unix_us, now.remainder_ns))
        return ExposureCeilingChange(account_id, TOTAL_KEY, old, percent, source, now.instant, now.remainder_ns)

    def total_exposure_ceiling(self, account_id) -> str:
        """The configured total exposure cap percent for one account, or the '75' default when unset."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            return self._total_exposure_limit(db, account_id)

    def total_exposure_ceiling_changes(self, account_id) -> tuple:
        """The append-only total cap change log of one account, oldest first."""
        return self.exposure_ceiling_changes(account_id, TOTAL_KEY)

    def _exposure(self, db, journal, intent, approved, marks, max_age_us, processed) -> ExposureCheck:
        """Pure exposure check on the re-read book. Total equity is the quote cash plus every other held
        asset marked to market in the order's quote. The post-fill position is the book's whole holding of
        the product's base asset (all owners), plus the remaining unfilled base size of the book's open or
        partially filled buy orders for the product, plus this order's approved size for a buy, valued at
        the mark. Sells never increase exposure."""
        limit = self._exposure_limit(db, intent.account_id, intent.product)
        quote = intent.quote
        totals = {}
        for (ledger, asset), rows in journal.lots.items():
            totals[asset] = totals.get(asset, 0) + sum(lot.units for lot in rows)
        prices = {(m.base, m.quote): m for m in marks}
        now = processed.instant.unix_us

        def mark_problem(asset):
            mark = prices.get((asset, quote))
            if mark is None:
                return 'mark_missing'
            if mark.observed.unix_us > now:
                return 'mark_future'
            if max_age_us is None or now - mark.observed.unix_us > max_age_us:
                return 'mark_stale'
            return None

        def value(asset, units):
            return Fraction(units) * prices[(asset, quote)].price * 10**intent.quote_places / 10**scales[asset]

        scales = dict(journal.scales)
        scales.setdefault(intent.base, intent.base_places)
        scales.setdefault(quote, intent.quote_places)
        for (ledger, asset), rows in journal.lots.items():
            if rows:
                scales[asset] = rows[0].decimal_places
        equity = Fraction(totals.get(quote, 0))
        for asset, units in sorted(totals.items()):
            if asset == quote or units == 0:
                continue
            problem = mark_problem(asset)
            if problem is not None or asset not in scales:
                return ExposureCheck('unknown', limit, None, None, problem or 'mark_missing')
            equity += value(asset, units)
        held = totals.get(intent.base, 0)
        if intent.side is OrderSide.SELL:
            return ExposureCheck('within', limit, equity, None)
        post = held + self._resting_buys(db, intent) + approved
        if post == 0:
            return ExposureCheck('within', limit, equity, Fraction(0))
        problem = mark_problem(intent.base)
        if problem is not None:
            return ExposureCheck('unknown', limit, equity, None, problem)
        post_value = value(intent.base, post)
        exceeded = equity <= 0 or post_value * 100 > exposure_percent(limit) * equity
        return ExposureCheck('exceeded' if exceeded else 'within', limit, equity, post_value)

    @staticmethod
    def _resting_buys(db, intent) -> int:
        """Remaining unfilled base units of the book's buy orders for this product whose latest event is
        accepted or a partial fill. Rejected, cancelled, expired and fully filled orders do not count;
        open sells are ignored. orders.units is the approved size."""
        rows = db.execute(
            "SELECT o.units, e.kind, e.filled FROM orders o JOIN order_events e ON e.account=o.account "
            "AND e.client=o.client AND e.revision=(SELECT max(revision) FROM order_events x "
            "WHERE x.account=o.account AND x.client=o.client) "
            "WHERE o.account=? AND o.book=? AND o.side='buy' AND o.base=? AND o.quote=?",
            (intent.account_id, intent.book_id, intent.base, intent.quote)).fetchall()
        return sum(max(int(units) - int(filled), 0) for units, kind, filled in rows
                   if kind in ('accepted', 'filled'))

    @staticmethod
    def _total_exposure_limit(db, account) -> str:
        row = db.execute('SELECT new_percent FROM exposure_ceilings WHERE account=? AND product=? '
                         'ORDER BY revision DESC LIMIT 1', (account, TOTAL_KEY)).fetchone()
        return DEFAULT_TOTAL_EXPOSURE_PERCENT if row is None else row[0]

    def _total_exposure(self, db, journal, intent, approved, marks, max_age_us, processed) -> ExposureCheck:
        """Pure account-wide total (gross) exposure check on the re-read book, valued in the order's quote.
        Total equity is the quote cash plus every other held asset marked to market. Post-fill total
        exposure is, over every non-quote asset, the book's holding plus the unfilled remainder of the
        book's resting buy orders for that asset (any quote currency), each valued at its mark, plus this
        order's approved size for a buy. Sells never increase it and are recorded as within."""
        limit = self._total_exposure_limit(db, intent.account_id)
        quote = intent.quote
        totals = {}
        for (ledger, asset), rows in journal.lots.items():
            totals[asset] = totals.get(asset, 0) + sum(lot.units for lot in rows)
        prices = {(m.base, m.quote): m for m in marks}
        now = processed.instant.unix_us

        def mark_problem(asset):
            mark = prices.get((asset, quote))
            if mark is None:
                return 'mark_missing'
            if mark.observed.unix_us > now:
                return 'mark_future'
            if max_age_us is None or now - mark.observed.unix_us > max_age_us:
                return 'mark_stale'
            return None

        scales = dict(journal.scales)
        scales.setdefault(intent.base, intent.base_places)
        scales.setdefault(quote, intent.quote_places)
        for (ledger, asset), rows in journal.lots.items():
            if rows:
                scales[asset] = rows[0].decimal_places
        resting = self._resting_buys_by_asset(db, intent)
        for a, (u, p) in resting.items():
            scales.setdefault(a, p)
        resting = {a: u for a, (u, p) in resting.items()}

        def value(asset, units):
            return Fraction(units) * prices[(asset, quote)].price * 10**intent.quote_places / 10**scales[asset]

        equity = Fraction(totals.get(quote, 0))
        for asset, units in sorted(totals.items()):
            if asset == quote or units == 0:
                continue
            problem = mark_problem(asset)
            if problem is not None or asset not in scales:
                return ExposureCheck('unknown', limit, None, None, problem or 'mark_missing')
            equity += value(asset, units)
        if intent.side is OrderSide.SELL:
            return ExposureCheck('within', limit, equity, None)
        gross = Fraction(0)
        assets = {a for a, u in totals.items() if u != 0} | {a for a, u in resting.items() if u != 0} | {intent.base}
        for asset in sorted(assets - {quote}):
            units = totals.get(asset, 0) + resting.get(asset, 0) + (approved if asset == intent.base else 0)
            if units == 0:
                continue
            problem = mark_problem(asset)
            if problem is not None or asset not in scales:
                return ExposureCheck('unknown', limit, equity, None, problem or 'mark_missing')
            gross += value(asset, units)
        exceeded = equity <= 0 or gross * 100 > exposure_percent(limit) * equity
        return ExposureCheck('exceeded' if exceeded else 'within', limit, equity, gross)

    @staticmethod
    def _resting_buys_by_asset(db, intent) -> dict:
        """{base asset: (remaining unfilled base units, base decimal places)} of the book's buy orders in
        any product whose latest event is accepted or a partial fill. Same open-order rule as
        _resting_buys; sells are ignored."""
        rows = db.execute(
            "SELECT o.base, o.base_scale, o.units, e.kind, e.filled FROM orders o JOIN order_events e "
            "ON e.account=o.account AND e.client=o.client AND e.revision=(SELECT max(revision) FROM order_events x "
            "WHERE x.account=o.account AND x.client=o.client) "
            "WHERE o.account=? AND o.book=? AND o.side='buy'",
            (intent.account_id, intent.book_id)).fetchall()
        out = {}
        for base, places, units, kind, filled in rows:
            if kind in ('accepted', 'filled'):
                have, _ = out.get(base, (0, places))
                out[base] = (have + max(int(units) - int(filled), 0), places)
        return out

    def admission(self, account_id, book_id, client_order_id) -> AdmissionRecord:
        """The durable admission record of one order; legacy=True for orders recorded before schema v12."""
        with closing(self._connect()) as db, db:
            db.execute('BEGIN')
            self._order_row(db, account_id, book_id, client_order_id)
            r = db.execute('SELECT requested,approved,risk_outcome,risk_decision,risk_policy,strategy_signal,'
                           'suite_decision,config_revision,manual_override,would_have,ceiling,reserved_asset,reserved,'
                           'fee_allowance,quote_cap,fee_family,fee_instrument,fee_version,fee_rate_source,trading_state,'
                           'ceiling_ack,exposure_result,exposure_limit,'
                           'total_exposure_result,total_exposure_limit,ceilings_exceeded '
                           'FROM order_admissions WHERE account=? AND client=?',
                           (account_id, client_order_id)).fetchone()
        if r is None:
            return AdmissionRecord(account_id, book_id, client_order_id, 0, None, None, None, None, None, None, None,
                                   False, None, None, None, None, 0, None, None, None, None, legacy=True)
        n = lambda v: None if v is None else int(v)
        fee = None if r[15] is None else (r[15], r[16], r[17])
        return AdmissionRecord(account_id, book_id, client_order_id, int(r[0]), n(r[1]), r[2], r[3], r[4], r[5], r[6],
                               r[7], bool(r[8]), r[9], n(r[10]), r[11], n(r[12]), int(r[13]), n(r[14]), fee, r[18],
                               r[19], ceiling_ack=bool(r[20]), exposure_result=r[21], exposure_limit_percent=r[22],
                               total_exposure_result=r[23], total_exposure_limit_percent=r[24],
                               ceilings_exceeded=r[25])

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
        intent, latest = self._effective(db, self._intent(row)), self._latest(db, account_id, client_order_id)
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
        cap = db.execute('SELECT quote_cap FROM order_admissions WHERE account=? AND client=?',
                         (account_id, client_order_id)).fetchone()
        if cap is not None and cap[0] is not None:
            spent = db.execute("SELECT t.quote_units, t.fee_units, t.fee_asset FROM order_events e JOIN trades t "
                               "ON t.account=e.account AND t.execution=e.execution WHERE e.account=? AND e.client=? "
                               "AND e.kind='filled'", (account_id, client_order_id)).fetchall()
            used = sum(int(q) + (int(f) if f is not None and a == intent.quote else 0) for q, f, a in spent)
            fee = fill.fee_units if fill.fee_units is not None and fill.fee_asset == intent.quote else 0
            if fill.fee_units is None:
                raise ValueError('fee_unknown')
            if used + fill.quote_units + fee > int(cap[0]):
                raise ValueError('quote_cap_exceeded')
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
        if current.position_id and (intent.side is OrderSide.SELL or trade.fee_in(intent.base)):
            # Replay inside the same transaction: a base-denominated fee can overdraw a position.
            links = self._position_links(db, account_id, book_id)
            linked = {k: v for k, v in links.items() if v == current.position_id}
            after = self._project_orders(db, account_id, book_id, linked)[current.position_id]
            if intent.side is OrderSide.SELL and trade.fee_in(intent.base):
                # The new remainder hold does not exist yet. Count it directly, plus
                # other outstanding reductions; account-wide free units are not enough.
                pending = remaining
                for other in linked:
                    if other == client_order_id:
                        continue
                    receipt = self._receipt(db, account_id, book_id, other)
                    if receipt.state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                        pending += receipt.remaining_units
                if pending > after.base_units:
                    raise ValueError('position_quantity_exceeded')
        if remaining:
            self._hold(db, journal, intent, remaining, hold_command, received, processed)
        if intent.side is OrderSide.BUY or current.position_id is None:
            # A fee or re-hold can consume more than the initial reservation.
            if self._unallocated_units(db, journal, account_id, book_id, intent.bot_id, asset) < 0:
                raise ValueError('position_required')
        return self._receipt(db, account_id, book_id, client_order_id)

    def _close_in(self, db, account_id, book_id, client_order_id, kind, command, reason, bound, received):
        """Executor-internal cancel or expiry of the remainder (EX-03 simulation outcomes), in the caller's
        transaction: one order event plus the release of its hold."""
        if kind not in ('cancelled', 'expired'):
            raise ValueError('invalid close')
        release_command = command + '#release'
        journal = self._order_journal(db, account_id, book_id, (command, release_command))
        intent = self._effective(db, self._intent(self._order_row(db, account_id, book_id, client_order_id)))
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
            intent = self._effective(db, self._intent(row))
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
                intent = self._effective(db, self._intent(self._order_row(db, account_id, book_id, client)))
                event_command, release_command = prefix + client, prefix + client + '#release'
                for used in (event_command, release_command):
                    funding.reject_existing(db, account_id, used)
                self._event(db, intent, current.revision + 1, 'expired', event_command, None,
                            current.filled_units, None, None, bound, processed)
                self._release(db, journal, intent, current.hold_id, release_command, received, processed)
                result.append(self._receipt(db, account_id, book_id, client))
            return tuple(result)
