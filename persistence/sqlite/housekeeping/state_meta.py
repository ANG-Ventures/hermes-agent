"""``StateMetaRepository`` on SQLite: the ``state_meta`` key/value rows, read and written through the store holder's
own ``get_meta``, ``set_meta`` and ``list_meta_prefix``."""

from __future__ import annotations

from typing import Callable, Optional, Sequence, TypeVar

from persistence.housekeeping.state_meta import StateMetaEntry, StateMetaTransaction

from .._backend import SQLiteStore, register_repository, translated
from ..conversation._store.sql_common import _placeholders, _sql_session_last_active

__all__ = ["SQLiteStateMetaRepository"]

_T = TypeVar("_T")
_GET_SQL = "SELECT value FROM state_meta WHERE key = ?"
_SESSIONS_CHUNK = 500  # bound on one sessions IN (...) read


class _Transaction:
    """``StateMetaTransaction`` on the open write connection."""

    def __init__(self, holder, conn) -> None:
        self._holder, self._conn = holder, conn

    def get(self, key: str) -> Optional[str]:
        row = self._conn.execute(_GET_SQL, (key,)).fetchone()
        return None if row is None else row[0]

    def set(self, key: str, value: str) -> None:
        self._holder.set_meta(key, value, cursor=self._conn.cursor())

    def session_last_active(self, session_id: str) -> Optional[float]:
        row = self._conn.execute(
            f"SELECT {_sql_session_last_active('s')} FROM sessions s WHERE s.id = ?", (session_id,)).fetchone()
        return None if row is None or row[0] is None else float(row[0])


class SQLiteStateMetaRepository:
    """Core-owned bookkeeping keys of the bound profile's ``state.db``."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    def get(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            return self._store.holder().get_meta(key)

    def get_committed(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            row = self._store.holder()._read_one(_GET_SQL, (key,))
        return None if row is None else row[0]

    def set(self, key: str, value: str) -> None:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            self._store.holder().set_meta(key, value)

    def replace(self, key: str, expected: str, value: str) -> bool:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            return self._store.holder().replace_meta(key, expected, value)

    def set_at_admission_boundary(self, key: str, encode: Callable[[int], str], *, expected: str | None = None) -> bool:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            holder = self._store.holder()

            def write(conn):
                # BEGIN IMMEDIATE orders the marker and the pause together with every admit.
                seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM session_admissions").fetchone()[0]
                if expected is None:
                    holder.set_meta(key, encode(seq), cursor=conn.cursor())
                    return True
                return conn.execute("UPDATE state_meta SET value = ? WHERE key = ? AND value = ?",
                                    (encode(seq), key, expected)).rowcount == 1

            return holder._execute_write(write)

    def transact(self, change: Callable[[StateMetaTransaction], _T]) -> _T:
        with translated():
            holder = self._store.holder()
            return holder._execute_write(lambda conn: change(_Transaction(holder, conn)))

    def sessions_last_active(self, session_ids: Sequence[str]) -> dict[str, float]:
        ids, out = list(session_ids), {}
        with translated():
            for i in range(0, len(ids), _SESSIONS_CHUNK):
                chunk = ids[i:i + _SESSIONS_CHUNK]
                rows = self._store.holder()._read_all(
                    f"SELECT s.id, {_sql_session_last_active('s')} FROM sessions s WHERE s.id IN ({_placeholders(chunk)})",
                    tuple(chunk))
                out.update((sid, float(last)) for sid, last in rows if last is not None)
        return out

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        if not prefix:
            raise ValueError("state_meta prefix must be non-empty")
        with translated():
            rows = self._store.holder().list_meta_prefix(prefix)
        # The store's LIKE folds ASCII case and returns stored (rowid) order.
        return tuple(StateMetaEntry(key, value) for key, value in rows)


register_repository("state_meta", SQLiteStateMetaRepository)
