"""Open a SQLite database for a read that leaves no file behind and changes none (``runtime_state._open_unchanged``)."""
from __future__ import annotations

import contextlib
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

# path -> ``_files_seen`` when SQLite could not use the log there in place. It takes 10 s to say so, and one load reads
# the database five times: as long as the files are the same, so is the answer.
_not_in_place: Dict[str, list] = {}


def open_uri(path: Path, query: str) -> sqlite3.Connection:
    """A connection that has read once: SQLite opens the file, its journal and its shared memory only then."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?{query}", uri=True, timeout=30.0, isolation_level=None)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except BaseException:
        conn.close()
        raise
    return conn


def _in_memory(source: sqlite3.Connection) -> sqlite3.Connection:
    """*source* (closed here) as a private copy."""
    copied = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with contextlib.closing(source):
            source.backup(copied)
    except BaseException:
        copied.close()
        raise
    return copied


def _files_seen(path: Path) -> list:
    """What tells whether somebody opened or changed the database at *path*."""
    stats = [f.stat() if f.exists() else None for f in _with_logs(path)]
    return [Path(f"{path}-shm").exists(), *(st and (st.st_ino, st.st_size, st.st_mtime_ns) for st in stats)]


def _with_logs(path: Path) -> List[Path]:
    return [path, *(Path(f"{path}{end}") for end in ("-wal", "-journal"))]


def _open_copy(path: Path) -> Optional[sqlite3.Connection]:
    """The database at *path* from a copy of its files: SQLite recovers those instead.
    None when somebody opened or changed it meanwhile."""
    before = _files_seen(path)
    with tempfile.TemporaryDirectory(prefix="cron-read-") as tmp:
        for f in _with_logs(path):
            if f.exists():
                shutil.copyfile(f, Path(tmp) / f.name)
        if _files_seen(path) != before:
            return None
        return _in_memory(open_uri(Path(tmp) / path.name, "mode=rw"))


def open_traceless(path: Path) -> Optional[sqlite3.Connection]:
    """``runtime_state._open_unchanged`` without a trace, or None when the files changed under it."""
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    if wal.exists() and shm.exists():  # open in another process, or left by a killed one
        before = _files_seen(path)  # ahead of the wait: a change during it makes the answer void
        if _not_in_place.get(str(path)) == before:
            return _open_copy(path)
        try:
            return _in_memory(open_uri(path, "mode=ro&readonly_shm=1"))
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_PROTOCOL:
                raise  # a copy could open without the rows this error is about: a log cut short under its writer
            _not_in_place[str(path)] = before
            return _open_copy(path)  # a damaged header in a log nobody has open: empty to any reader
    try:  # fails before it creates anything: a WAL database cannot be read without locks, nor one to recover
        open_uri(path, "mode=ro&nolock=1").close()
    except sqlite3.OperationalError:
        return _open_copy(path)
    return open_uri(path, "mode=ro")
