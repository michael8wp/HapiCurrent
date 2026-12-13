"""In-memory opening contract for paper books. No durable or network effects."""

from dataclasses import dataclass
import json
from pathlib import Path

from backend.clocks import Clock
from backend.journal_order import JournalEvent
from backend.paper_journal import Posting, Transaction
from contracts import OpenPaperBook


@dataclass(frozen=True, slots=True)
class OpeningSnapshot:
    account_id: str
    book_id: str
    event: JournalEvent
    transaction: Transaction | None

    @property
    def balances(self) -> tuple[Posting, ...]:
        if self.transaction is None:
            return ()
        return tuple(p for p in self.transaction.postings if p.ledger_account == "available")

    def to_wire(self) -> dict[str, object]:
        """Lossless opening projection, not the v1 portfolio response."""
        return {
            "mode": "paper", "account_id": self.account_id, "book_id": self.book_id,
            "sequence": str(self.event.sequence), "as_of_us": self.event.processed_time_us.to_wire(),
            "as_of_remainder_ns": self.event.processed_remainder_ns,
            "balances": [
                {"asset": p.asset, "decimal_places": p.decimal_places, "units": str(p.units)}
                for p in self.balances
            ],
        }


class BookRegistry:
    def __init__(self, data_root: Path, clock: Clock, asset_scales: dict[str, int]):
        self.data_root = data_root
        self._clock = clock
        self._scales = dict(asset_scales)
        self._commands: dict[tuple[str, str], OpenPaperBook] = {}
        self._books: dict[tuple[str, str], OpeningSnapshot] = {}

    def snapshot(self, account_id: str, book_id: str) -> OpeningSnapshot | None:
        return self._books.get((account_id, book_id))

    def open(self, request: OpenPaperBook) -> OpeningSnapshot:
        key = (request.account_id, request.book_id)
        command = (request.account_id, request.command_id)
        previous = self._commands.get(command)
        if previous is not None:
            if previous != request:
                raise ValueError("command ID already used for a different opening")
            return self._books[key]
        if key in self._books:
            raise ValueError("book already open")
        received = self._clock.wall()
        stream = json.dumps(key, separators=(",", ":"))
        processed = self._clock.wall()
        event = JournalEvent(stream, 1, request.command_id, received.instant, processed.instant,
                             received_remainder_ns=received.remainder_ns,
                             processed_remainder_ns=processed.remainder_ns)
        postings = []
        for row in request.opening_balances:
            scale = self._scales.get(row.asset)
            if type(scale) is not int or scale != row.decimal_places:
                raise ValueError("unsupported asset or precision")
            # Exact even beyond the current Decimal context precision.
            _, digits, exponent = row.amount.as_tuple()
            if not isinstance(exponent, int):
                raise ValueError("nonfinite amount")
            shift = row.decimal_places + exponent
            if shift < 0 or len(digits) + shift > 128:
                raise ValueError("unsupported opening unit magnitude")
            units = int("".join(map(str, digits))) * 10**shift
            postings.append(Posting("available", row.asset, row.decimal_places, units))
            postings.append(Posting("opening-equity", row.asset, row.decimal_places, -units))
        transaction = Transaction(event, tuple(postings)) if postings else None
        result = OpeningSnapshot(*key, event, transaction)
        self._commands[command] = request
        self._books[key] = result
        return result
