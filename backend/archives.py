"""Archived runs. An archive closes one book stream; it never edits or deletes its history."""

from dataclasses import dataclass
import re

from backend.time_us import Instant


@dataclass(frozen=True, slots=True)
class Archive:
    """A book (one run) closed by an explicit manual reset, with its optional successor book."""
    account_id: str
    book_id: str
    command_id: str
    last_sequence: int
    successor_book_id: str | None
    archived_us: Instant
    archived_remainder_ns: int

    def __post_init__(self) -> None:
        for value in (self.account_id, self.book_id, self.command_id):
            if not isinstance(value, str) or not re.fullmatch(r'\S+', value):
                raise ValueError('invalid archive identifier')
        if self.successor_book_id is not None and (not isinstance(self.successor_book_id, str)
                                                   or self.successor_book_id == self.book_id):
            raise ValueError('invalid successor')
        if type(self.last_sequence) is not int or not 1 <= self.last_sequence < 2**63:
            raise ValueError('invalid archive sequence')
        if not isinstance(self.archived_us, Instant):
            raise ValueError('invalid archive instant')
        if type(self.archived_remainder_ns) is not int or not 0 <= self.archived_remainder_ns < 1000:
            raise ValueError('invalid archive remainder')


@dataclass(frozen=True, slots=True)
class Restoration:
    """An archived book returned to active as the same standalone book; it never merges into another."""
    account_id: str
    book_id: str
    command_id: str
    archive_command_id: str
    restored_us: Instant
    restored_remainder_ns: int


@dataclass(frozen=True, slots=True)
class DeletionWarning:
    """What a permanent deletion destroys. Confirm by passing `token` back to delete_archive.

    The token covers every warning, so any change (another archive, or pending orders once EX-01
    adds them) needs a fresh confirmation.
    """
    account_id: str
    book_id: str
    archive_command_id: str
    last_sequence: int
    trades: int
    warnings: tuple[str, ...]
    token: str


@dataclass(frozen=True, slots=True)
class Deletion:
    """A confirmed permanent deletion. Only this record remains; the rows were exported first (SHA-256)."""
    account_id: str
    book_id: str
    command_id: str
    archive_command_id: str
    last_sequence: int
    trades: int
    deleted_us: Instant
    deleted_remainder_ns: int
    export_sha256: str | None = None  # None only for a v7 deletion made before exports were required
