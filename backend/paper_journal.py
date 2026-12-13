"""Internal paper journal contracts. Each stream scopes its ledger accounts."""

from dataclasses import dataclass
import re

from backend.journal_order import JournalEvent


@dataclass(frozen=True, slots=True)
class Posting:
    """Signed integer units; one unit represents 10 ** -decimal_places assets."""

    ledger_account: str
    asset: str
    decimal_places: int
    units: int

    def __post_init__(self) -> None:
        if not isinstance(self.ledger_account, str) or not re.fullmatch(r'\S+', self.ledger_account):
            raise ValueError('invalid ledger account')
        if not isinstance(self.asset, str) or not re.fullmatch(r'[A-Z0-9]+', self.asset):
            raise ValueError('invalid asset')
        if type(self.decimal_places) is not int or self.decimal_places < 0:
            raise ValueError('invalid asset precision')
        if type(self.units) is not int or not self.units:
            raise ValueError('postings require nonzero integer units')


@dataclass(frozen=True, slots=True)
class Transaction:
    event: JournalEvent
    postings: tuple[Posting, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.event, JournalEvent):
            raise ValueError('journal provenance required')
        if not isinstance(self.postings, tuple) or len(self.postings) < 2:
            raise ValueError('expected an immutable group of at least two postings')
        scales: dict[str, int] = {}
        totals: dict[str, int] = {}
        accounts: dict[str, set[str]] = {}
        for row in self.postings:
            if not isinstance(row, Posting):
                raise ValueError('invalid posting')
            if scales.setdefault(row.asset, row.decimal_places) != row.decimal_places:
                raise ValueError('inconsistent precision within an asset')
            totals[row.asset] = totals.get(row.asset, 0) + row.units
            accounts.setdefault(row.asset, set()).add(row.ledger_account)
        if any(totals.values()) or any(len(names) < 2 for names in accounts.values()):
            raise ValueError('each asset must balance across distinct ledger accounts')
