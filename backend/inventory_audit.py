"""Read-only continuity of explicitly linked paper inventory, in atomic units."""
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from backend.orders import valid_id


@dataclass(frozen=True)
class Coverage:
    bot: str | None
    asset: str
    places: int
    free: int
    tracked: int
    held: int
    overcommitted: int
    first_breach: int | None
    peak_shortage: int
    candidates: tuple[str, ...]
    intervals: tuple[tuple[int, int | None], ...]

    @property
    def unallocated(self):
        return self.free - (self.tracked - self.held)

    @property
    def current_shortage(self):
        return max(0, self.overcommitted - self.unallocated)

    @property
    def status(self):
        if self.current_shortage or self.overcommitted:
            return 'deficient'
        return 'restored_unresolved' if self.first_breach is not None else 'healthy'


@dataclass(frozen=True)
class InventoryAudit:
    account: str
    book: str
    rows: tuple[Coverage, ...]
    gaps: tuple[str, ...] = ()
    legacy_orders: tuple[str, ...] = ()
    through_sequence: int | None = None

    @property
    def needs_review(self):
        """Triage only. False is not permission to trade or restore authority."""
        return bool(self.legacy_orders or self.gaps or any(r.status != 'healthy' for r in self.rows))

    @property
    def status(self):
        if self.gaps:
            return 'indeterminate'
        states = {row.status for row in self.rows}
        if 'deficient' in states:
            return 'deficient'
        if 'restored_unresolved' in states:
            return 'restored_unresolved'
        if states and self.legacy_orders:
            return 'partial_history'
        return 'healthy' if states else 'no_linked_inventory'


@dataclass
class _Scope:
    free: int = 0
    positions: Counter = field(default_factory=Counter)
    reserved: Counter = field(default_factory=Counter)
    peak: int = 0
    candidates: set = field(default_factory=set)
    intervals: list = field(default_factory=list)
    overcommitted: int = 0

    def checkpoint(self, seq):
        # Do not let negative remaining units on A fund a positive claim on B.
        needed = self.positions - self.reserved  # Counter subtraction retains positives only
        excess = self.reserved - self.positions
        self.overcommitted = sum(excess.values())
        shortage = max(0, sum(needed.values()) - self.free)
        if shortage or excess:
            if not self.intervals or self.intervals[-1][1] is not None:
                self.intervals.append((seq, None))
            self.peak = max(self.peak, shortage)
            self.candidates.update(excess)
            if shortage > self.overcommitted:
                self.candidates.update(needed)
        elif self.intervals and self.intervals[-1][1] is None:
            self.intervals[-1] = (self.intervals[-1][0], seq)

    def result(self, key, places):
        return Coverage(*key, places, self.free, sum(self.positions.values()), sum(self.reserved.values()),
                        self.overcommitted, self.intervals[0][0] if self.intervals else None,
                        self.peak, tuple(sorted(self.candidates)),
                        tuple(self.intervals))


def _simulation_boundaries(db, book, history):
    """An IOC partial fill and cancellation may be one durable operation."""
    interior = set()
    closes = db.execute("""SELECT s.client,s.command,s.execution,s.residual,
                                  e.kind,e.command,e.binding,p.execution,p.hold
        FROM sim_evaluations s
        LEFT JOIN order_events e ON e.account=s.account AND e.book=s.book
            AND e.client=s.client AND e.revision=s.order_revision
        LEFT JOIN order_events p ON p.account=e.account AND p.book=e.book
            AND p.client=e.client AND p.revision=e.revision-1
        WHERE s.account=? AND s.book=? AND s.residual IN ('cancel','expire')""", book)
    for client, cmd, execution, residual, kind, event, binding, prior, hold in closes:
        expected = 'cancelled' if residual == 'cancel' else 'expired'
        close = cmd if execution is None else cmd + '#' + expected
        if (kind != expected or event != close
                or json.loads(binding) != ['simulation', cmd, residual]):
            raise ValueError(f'inconsistent simulation close: {client}')
        if execution is not None:
            release = history.get(close + '#release')
            if (prior != execution or hold not in history or not release
                    or release[3].event.sequence != history[hold][3].event.sequence + 1):
                raise ValueError(f'incomplete simulation group: {client}')
            interior.add(history[hold][3].event.sequence)
    return interior


def _links(db, journal, book):
    """Validate against actual journal commands, never a suffix or timestamp alone."""
    fills, holds = {}, {}
    interior = _simulation_boundaries(db, book, journal.history)
    entries, exits, legacy = {}, [], set()
    cancellations, replacements = {}, {}
    events = db.execute("""SELECT o.client,o.payload,o.bot,o.side,o.base,o.quote,o.units,
                                  e.revision,e.kind,e.command,e.execution,e.hold,e.filled,e.reason,e.binding
        FROM orders o LEFT JOIN order_events e USING(account, book, client)
        WHERE o.account=? AND o.book=? ORDER BY o.client,e.revision""", book)
    orphan = db.execute("""SELECT e.command FROM order_events e
        LEFT JOIN orders o USING(account, book, client)
        WHERE e.account=? AND e.book=? AND o.client IS NULL LIMIT 1""", book).fetchone()
    if orphan:
        raise ValueError(f'orphan event: {orphan[0]}')
    movements = {}
    previous = {}
    history = journal.history
    for event in events:
        (client, payload, bot, side, base, quote, units, rev, kind, cmd, execution,
         hold, filled, reason, binding) = event
        data = json.loads(payload)
        if not isinstance(data, list) or len(data) not in (17, 18):
            raise ValueError(f'unknown order format: {client}')
        if data[:4] != [*book, client, bot] or (data[5], data[7], data[9]) != (base, quote, side):
            raise ValueError(f'inconsistent order scope: {client}')
        scope = bot, base, data[6], quote, data[8]
        pid = None
        if len(data) == 18:
            if not isinstance(data[17], dict) or 'position' not in data[17]:
                raise ValueError(f'missing binding: {client}')
            pid = data[17]['position']
            if pid is not None and not valid_id(pid):
                raise ValueError(f'invalid binding: {client}')
            if kind != 'rejected':
                expected = 'pos:' + client if side == 'buy' else data[17].get('requested')
                if pid != expected:
                    raise ValueError(f'inconsistent position: {client}')
        last, old_hold, done, last_seq = previous.get(client, (0, None, 0, 1))
        if (rev != last + 1 or (last and not old_hold)
                or (not last) != (kind in ('accepted', 'rejected'))
                or (kind != 'filled' and int(filled) != done)):
            raise ValueError(f'incomplete order history: {client}')
        if kind == 'rejected':
            continue
        needs_hold = kind in ('accepted', 'filled') and int(filled) < int(units)
        if needs_hold != (hold is not None) or (kind == 'filled') != (execution is not None):
            raise ValueError(f'incomplete order event: {cmd}')
        seq = last_seq
        if last:
            release = history.get(cmd + '#release')
            if not release or release[1] != old_hold or not release[0].endswith('release'):
                raise ValueError(f'missing release: {cmd}')
            movements[cmd + '#release'] = client
            seq = release[3].event.sequence
            if seq <= last_seq:
                raise ValueError(f'reversed order history: {client}')
        if kind == 'filled':
            if journal.executions.get(execution) != cmd or execution in fills:
                raise ValueError(f'unmatched execution: {cmd}')
            _, _, trade, tx = history[cmd]
            if (tx.event.sequence != seq + 1 or (trade.bot_id, trade.side, trade.base, trade.quote)
                    != (bot, side, base, quote) or done + trade.base_units != int(filled)):
                raise ValueError(f'inconsistent fill: {cmd}')
            if (trade.base_places, trade.quote_places) != (data[6], data[8]):
                raise ValueError(f'inconsistent trade precision: {cmd}')
            if side == 'buy' and pid:
                entries.setdefault(pid, (scope, tx.event.sequence))
            if len(data) == 17:
                legacy.add(client)
            fills[execution] = pid
            interior.add(seq)
            seq += 1
        if hold:
            entry = history.get(hold)
            if not entry or hold != cmd + '#hold' or hold not in journal.holds:
                raise ValueError(f'missing hold: {cmd}')
            movements[hold] = client
            owner, asset, _, amount = journal.holds[hold]
            if owner != bot or asset != (base if side == 'sell' else quote):
                raise ValueError(f'wrong hold scope: {cmd}')
            if side == 'sell':
                if amount != int(units) - int(filled):
                    raise ValueError(f'wrong sell hold: {cmd}')
                holds[hold] = pid
            if kind == 'filled':
                if entry[3].event.sequence != seq + 1:
                    raise ValueError(f'noncontiguous re-hold: {cmd}')
                interior.add(seq)
            seq = entry[3].event.sequence
        if kind == 'accepted' and side == 'sell' and pid:
            exits.append((pid, scope, seq, client))
            entry = data[17].get('cancel_entry')
            if entry is not None:
                if not valid_id(entry):
                    raise ValueError(f'invalid entry reference: {client}')
                replacements[client] = entry, pid, seq - 1
        if reason == 'linked_reduction':
            link = json.loads(binding)
            if (kind != 'cancelled' or side != 'buy' or not isinstance(link, list) or len(link) != 2
                    or link[0] != reason or not valid_id(link[1]) or cmd != link[1] + '#cancel-entry'):
                raise ValueError(f'inconsistent linked cancellation: {client}')
            cancellations[link[1]] = client, pid, seq
            interior.add(seq)
        previous[client] = rev, hold, int(filled), seq
    # Client IDs sort lexically, not chronologically. Cross-check after all orders.
    for pid, scope, seq, client in exits:
        if pid not in entries or entries[pid][0] != scope or entries[pid][1] >= seq:
            raise ValueError(f'unbacked position reference: {client}')
    if replacements != cancellations:
        raise ValueError('incomplete linked cancellation')
    for client, (_, hold, _, _) in previous.items():
        if hold in journal.released:
            raise ValueError(f'premature release: {client}')
    # Check the reverse direction too: losing an order AND its events must
    # not turn its surviving financial history into ordinary manual activity.
    for command, (kind, _, binding, _) in history.items():
        if kind not in ('hold', 'release', 'parent_hold', 'parent_release'):
            continue
        evidence = json.loads(binding)
        if command in movements:
            if evidence != ['order', movements[command]]:
                raise ValueError(f'mismatched order movement: {command}')
        elif isinstance(evidence, list) and len(evidence) == 2 and evidence[0] == 'order':
            raise ValueError(f'orphan order movement: {command}')
    return fills, holds, interior, tuple(sorted(legacy))


def audit(db, journal):
    opening = journal.opening
    book = opening.account_id, opening.book_id
    scopes = defaultdict(_Scope)
    for p in opening.balances:
        scopes[None, p.asset].free += p.units
    fills, holds, interior, legacy = _links(db, journal, book)
    through = opening.event.sequence
    touched = set()
    for kind, ref, data, tx in journal.history.values():
        through = tx.event.sequence
        for p in tx.postings:
            ledger = p.ledger_account
            if ledger == 'available' or ledger.startswith('bot:'):
                key = (None if ledger == 'available' else ledger[4:], p.asset)
                scopes[key].free += p.units
                touched.add(key)
        if kind == 'trade' and fills.get(ref):
            net = data.base_units if data.side == 'buy' else -data.base_units
            scopes[data.bot_id, data.base].positions[fills[ref]] += net - data.fee_in(data.base)
        if kind in ('hold', 'parent_hold', 'release', 'parent_release') and holds.get(ref):
            bot, asset, _, units = journal.holds[ref]
            scopes[bot, asset].reserved[holds[ref]] += units if kind.endswith('hold') else -units
        # Release, execution and replacement hold commit as one operation.
        if tx.event.sequence in interior:
            continue
        for key in touched:
            scopes[key].checkpoint(tx.event.sequence)
        touched.clear()
    rows = tuple(s.result(k, journal.scales[k[1]]) for k, s in scopes.items() if s.positions or s.intervals)
    return InventoryAudit(*book, rows, legacy_orders=legacy, through_sequence=through)