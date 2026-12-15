"""Self-contained export of one archived book, written and verified before its permanent deletion."""

import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path

FORMAT = 'hapicurrent-paper-book-export'
_BOOK_TABLES = ('openings', 'funding', 'holds', 'parent_events', 'trades', 'archives', 'restores', 'orders',
                'order_events', 'sim_evaluations', 'order_admissions')


def export_target(value) -> Path:
    if isinstance(value, bytes) or not isinstance(value, (str, os.PathLike)) or not str(os.fspath(value)).strip():
        raise ValueError('invalid_export_path')
    return Path(os.fspath(value)).resolve()


def _rows(db: sqlite3.Connection, sql: str, args: tuple) -> list[dict]:
    """Rows keyed by column. Integers become decimal strings, so no reader can lose precision."""
    cursor = db.execute(sql, args)
    names = [column[0] for column in cursor.description]
    result = []
    for row in cursor:
        if any(isinstance(value, (float, bytes)) for value in row):
            raise ValueError('export_unsupported_value')
        result.append({name: str(value) if isinstance(value, int) else value for name, value in zip(names, row)})
    return result


def build_export(db: sqlite3.Connection, account: str, book: str, stream: str, archive: str,
                 last_sequence: int, trades: int) -> bytes:
    tables = {name: _rows(db, f'SELECT * FROM {name} WHERE account=? AND book=? ORDER BY rowid', (account, book))
              for name in _BOOK_TABLES}
    tables['postings'] = _rows(db, 'SELECT * FROM postings WHERE stream=? ORDER BY idx', (stream,))
    tables['cost_policies'] = _rows(db, 'SELECT * FROM cost_policies ORDER BY revision', ())
    document = {'format': FORMAT, 'version': 1, 'integers': 'decimal strings', 'account': account, 'book': book,
                'stream': stream, 'archive': archive, 'last_sequence': str(last_sequence), 'trades': str(trades),
                'tables': tables}
    return (json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=True) + '\n').encode('ascii')


def write_export(path: Path, data: bytes) -> str:
    """Write data to a new file without ever replacing one, verify it by read-back, return its SHA-256.

    The bytes go to a temporary file in the target directory, are fsynced and re-read, then the file is
    linked into place (atomic, and it fails if the target exists). Raises ValueError('export_exists') or
    ValueError('export_unwritable'); no temporary file is left behind.
    """
    if os.path.lexists(path):
        raise ValueError('export_exists')
    if not path.parent.is_dir():
        raise ValueError('export_unwritable')
    digest = hashlib.sha256(data).hexdigest()
    temp = path.parent / f'.{path.name}.{uuid.uuid4().hex}.tmp'
    try:
        with open(temp, 'xb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if hashlib.sha256(temp.read_bytes()).hexdigest() != digest:
            raise ValueError('export_unwritable')
        try:
            os.link(temp, path)
        except FileExistsError:
            raise ValueError('export_exists') from None
        except OSError:
            if os.name != 'nt':
                raise
            os.rename(temp, path)  # Windows rename also refuses an existing target.
        _sync_directory(path.parent)
    except FileExistsError:
        raise ValueError('export_exists') from None
    except OSError:
        raise ValueError('export_unwritable') from None
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        remove_export(path)
        raise ValueError('export_unwritable')
    return digest


def _sync_directory(directory: Path) -> None:
    if os.name == 'nt':
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_export(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
