"""Append-only trusted-issuer list for XRPL policy (D8 groundwork). Not wired into admission.

Follows the exposure_ceilings pattern: every add or remove is a new row with a per-target revision,
and UPDATE/DELETE are refused by triggers. The store is its own SQLite file, separate from the paper
journal, so the journal schema version (v12) is unchanged. Where this list should live long term is
an open question.

A target is either an issued-token asset key ("xrpl:<CODE>:<issuer>", trusts that one asset) or an
issuer classic address (trusts every token from that issuer). Native XRP has no issuer and is not a
target.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from backend.xrpl_assets import AssetKeyError, check_classic_address, is_valid_classic_address, parse_asset_key

TRUSTED = "trusted"
NOT_TRUSTED = "not_trusted"
REMOVED = "removed"
NOT_APPLICABLE = "not_applicable"


def normalize_target(target) -> tuple[str, str, str | None]:
    """Return (target, issuer, asset_key or None) for an asset key or issuer address."""
    if not isinstance(target, str):
        raise ValueError("target must be text")
    if target.startswith("xrpl:"):
        asset = parse_asset_key(target)
        if asset.is_native:
            raise ValueError("native XRP has no issuer")
        return target, asset.issuer, target
    return check_classic_address(target), target, None


@dataclass(frozen=True)
class TrustCheck:
    trusted: bool
    reason: str
    matched: str | None = None  # the target whose latest entry decided the result


class TrustedIssuerStore:
    def __init__(self, path: str | Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS trusted_issuers (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                target TEXT NOT NULL,
                issuer TEXT NOT NULL,
                asset_key TEXT,
                revision INTEGER NOT NULL CHECK(revision >= 1),
                action TEXT NOT NULL CHECK(action IN ('add','remove')),
                note TEXT NOT NULL,
                source TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                UNIQUE(target, revision))""")
            db.execute("CREATE TRIGGER IF NOT EXISTS prevent_UPDATE_trusted_issuers BEFORE UPDATE ON trusted_issuers "
                       "BEGIN SELECT RAISE(ABORT,'append-only trusted issuer log'); END")
            db.execute("CREATE TRIGGER IF NOT EXISTS prevent_DELETE_trusted_issuers BEFORE DELETE ON trusted_issuers "
                       "BEGIN SELECT RAISE(ABORT,'append-only trusted issuer log'); END")
            db.execute("""CREATE TRIGGER IF NOT EXISTS next_revision_trusted_issuers BEFORE INSERT ON trusted_issuers
                WHEN NEW.revision != 1 + (SELECT count(*) FROM trusted_issuers t WHERE t.target = NEW.target)
                BEGIN SELECT RAISE(ABORT,'trusted issuer revision'); END""")

    def _connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def _append(self, target: str, action: str, note: str, source: str) -> dict:
        target, issuer, asset_key = normalize_target(target)
        if not isinstance(note, str) or not isinstance(source, str) or not source:
            raise ValueError("note must be text and source must be non-empty text")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT action, revision FROM trusted_issuers WHERE target=? ORDER BY revision DESC "
                              "LIMIT 1", (target,)).fetchone()
            current = last["action"] if last else None
            if action == "add" and current == "add":
                raise ValueError("target is already trusted")
            if action == "remove" and current != "add":
                raise ValueError("target is not currently trusted")
            revision = (last["revision"] if last else 0) + 1
            db.execute("INSERT INTO trusted_issuers (target, issuer, asset_key, revision, action, note, source, "
                       "recorded_at) VALUES (?,?,?,?,?,?,?,?)",
                       (target, issuer, asset_key, revision, action, note, source, float(self.clock())))
        return self.history(target)[-1]

    def add(self, target: str, note: str = "", source: str = "manual") -> dict:
        return self._append(target, "add", note, source)

    def remove(self, target: str, note: str = "", source: str = "manual") -> dict:
        return self._append(target, "remove", note, source)

    def history(self, target: str | None = None) -> list[dict]:
        with closing(self._connect()) as db:
            if target is None:
                rows = db.execute("SELECT * FROM trusted_issuers ORDER BY seq").fetchall()
            else:
                target, _, _ = normalize_target(target)
                rows = db.execute("SELECT * FROM trusted_issuers WHERE target=? ORDER BY revision", (target,)).fetchall()
        return [dict(r) for r in rows]

    def current(self) -> list[dict]:
        """Latest entry per target that is an add."""
        latest: dict[str, dict] = {}
        for row in self.history():
            latest[row["target"]] = row
        return [row for row in latest.values() if row["action"] == "add"]

    def is_trusted(self, asset_key: str) -> TrustCheck:
        """Pure check against the logged list. Trusts an exact asset-key entry or an issuer-wide entry."""
        try:
            asset = parse_asset_key(asset_key)
        except AssetKeyError as error:
            return TrustCheck(False, f"invalid_asset_key: {error}")
        if asset.is_native:
            return TrustCheck(False, NOT_APPLICABLE)
        latest: dict[str, dict] = {}
        for row in self.history():
            if row["target"] in (asset_key, asset.issuer):
                latest[row["target"]] = row
        for target in (asset_key, asset.issuer):
            row = latest.get(target)
            if row is not None and row["action"] == "add":
                return TrustCheck(True, TRUSTED, target)
        if any(row["action"] == "remove" for row in latest.values()):
            return TrustCheck(False, REMOVED)
        return TrustCheck(False, NOT_TRUSTED)
