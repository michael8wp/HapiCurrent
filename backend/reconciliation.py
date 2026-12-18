"""Unsigned paper review previews. No signing, verification or posting authority."""
import hashlib
import json
from dataclasses import dataclass, fields, is_dataclass

from backend.clocks import WallSample
from backend.inventory_audit import InventoryAudit


def _evidence(value):
    """Preserve exact units and journal sequences across browser round trips."""
    if is_dataclass(value):
        return {f.name: _evidence(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, tuple):
        return [_evidence(item) for item in value]
    if type(value) is int:
        return str(value)
    return value


@dataclass(frozen=True, slots=True)
class PaperReviewDraft:
    report: InventoryAudit
    proposal: str
    reason: str
    prepared_at: WallSample

    def __post_init__(self):
        if not self.report.needs_review:
            raise ValueError('review not required')
        if any(type(s) is not str or not s.strip() for s in (self.proposal, self.reason)):
            raise ValueError('proposal and reason required')

    @property
    def statement_bytes(self) -> bytes:
        # The reviewer reference belongs INSIDE the content to be confirmed.
        # The simulated domain must never be accepted by a real verifier.
        statement = {
            'domain': 'hapicurrent.paper.reconciliation.simulated.v1',
            'scope': {'mode': 'paper', 'account': self.report.account, 'book': self.report.book},
            'reviewer': {'fingerprint': 'simulated:paper-reviewer:v1'},
            'prepared_at': self.prepared_at.to_wire(),
            'proposal': self.proposal,
            'reason': self.reason,
            'status': self.report.status,
            'evidence': _evidence(self.report),
        }
        return json.dumps(statement, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False, allow_nan=False).encode('utf-8')

    def to_wire(self) -> dict:
        content = self.statement_bytes
        return {
            'state': 'unsigned_draft',
            'statement': json.loads(content),
            'statement_sha256': hashlib.sha256(content).hexdigest(),
            'attestation': {'kind': 'simulated', 'signature': None},
        }
