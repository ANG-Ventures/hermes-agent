"""Add the fork's state_meta verbs (get_committed, transact, sessions_last_active) to the interface, SQLite, reference."""
import pathlib


def sub(path, pairs):
    p = pathlib.Path(path)
    s = p.read_text()
    for old, new in pairs:
        assert s.count(old) == 1, (path, s.count(old), old[:80])
        s = s.replace(old, new)
    p.write_text(s)


if __name__ == "__main__":
    sub("persistence/housekeeping/state_meta.py", [
        ("\n\nError taxonomy: a store failure",
         "\n\nTransactions: ``transact`` is the ONE read-check-write over several of these keys (the goal/loop orphan reaper, which "
         "must see both rows of a session and that session's recency at the instant it retires one; the refund of an undispatched "
         "idle wake). The transaction view it lends reaches the meta keys and one session's recency, nothing else.\n"
         "\n\nError taxonomy: a store failure"),
        ("from typing import Callable, Optional, Protocol, runtime_checkable\n",
         "from typing import Callable, Optional, Protocol, Sequence, TypeVar, runtime_checkable\n"),
        ('__all__ = ["StateMetaEntry", "StateMetaRepository"]\n',
         '__all__ = ["StateMetaEntry", "StateMetaRepository", "StateMetaTransaction"]\n\n_T = TypeVar("_T")\n'),
        ("@runtime_checkable\nclass StateMetaRepository(Protocol):\n",
         '''class StateMetaTransaction(Protocol):
    """What the ``change`` callable of ``StateMetaRepository.transact`` may touch, inside that one write transaction."""

    def get(self, key: str) -> Optional[str]:
        """The value ``key`` holds now, this transaction's own writes included; ``None`` when never set."""
        ...

    def set(self, key: str, value: str) -> None:
        """Upsert ``key``; visible to other readers only once the transaction commits."""
        ...

    def session_last_active(self, session_id: str) -> Optional[float]:
        """The session's recency as ``sessions_last_active`` computes it; ``None`` for an unknown session."""
        ...


@runtime_checkable
class StateMetaRepository(Protocol):
'''),
        ('''    def set(self, key: str, value: str) -> None:
        """Upsert ``key`` to ``value`` in this scope: a first''',
         '''    def get_committed(self, key: str) -> Optional[str]:
        """``get``, but the last COMMITTED value: it never queues behind this process's own writers, so a hot-path load
        (a goal pin, a loop load) does not wait out a writer's lock retries. For keys no write in flight reads back."""
        ...

    def set(self, key: str, value: str) -> None:
        """Upsert ``key`` to ``value`` in this scope: a first'''),
        ('''    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
''', '''    def transact(self, change: Callable[[StateMetaTransaction], _T]) -> _T:
        """Run ``change`` in one write transaction and return its result: no other writer lands between its reads and
        its writes, and all its writes commit together. An exception from ``change`` rolls back and propagates. ``change``
        may run again after a lock retry, so it must be safe to repeat, do no I/O and call no other store verb."""
        ...

    def sessions_last_active(self, session_ids: Sequence[str]) -> dict[str, float]:
        """``{session id: epoch}`` of each known session's recency: the freshest of its activity stamp and newest message,
        else its start. Unknown sessions, and sessions with no trusted stamp, are absent."""
        ...

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
'''),
    ])
    sub("persistence/sqlite/housekeeping/state_meta.py", [
        ("from typing import Callable, Optional\n\nfrom persistence.housekeeping.state_meta import StateMetaEntry\n",
         "from typing import Callable, Optional, Sequence, TypeVar\n\n"
         "from persistence.housekeeping.state_meta import StateMetaEntry, StateMetaTransaction\n"),
        ('from .._backend import SQLiteStore, register_repository, translated\n\n__all__ = ["SQLiteStateMetaRepository"]\n',
         '''from .._backend import SQLiteStore, register_repository, translated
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
'''),
        ('''    def set(self, key: str, value: str) -> None:
        if not key:''', '''    def get_committed(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            row = self._store.holder()._read_one(_GET_SQL, (key,))
        return None if row is None else row[0]

    def set(self, key: str, value: str) -> None:
        if not key:'''),
        ('''    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
''', '''    def transact(self, change: Callable[[StateMetaTransaction], _T]) -> _T:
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
'''),
    ])
    sub("tests/contracts/_reference/housekeeping/state_meta.py", [
        ("from typing import Callable, Dict, Optional\n", "from typing import Callable, Dict, Optional, Sequence, TypeVar\n"),
        ("from persistence.housekeeping.state_meta import StateMetaEntry\n",
         "from persistence.housekeeping.state_meta import StateMetaEntry, StateMetaTransaction\n"),
        ("_ASCII_LOWER = str.maketrans(", "_T = TypeVar(\"_T\")\n_ASCII_LOWER = str.maketrans("),
        ('''    def set(self, key: str, value: str) -> None:
        scope = self._backend.scope
''', '''    def get_committed(self, key: str) -> Optional[str]:
        return self.get(key)

    def session_last_active(self, session_id: str) -> Optional[float]:
        return self.sessions_last_active([session_id]).get(session_id)

    def sessions_last_active(self, session_ids: Sequence[str]) -> dict[str, float]:
        from ..conversation.sessions import InMemorySessionRepository

        scope, sessions = self._backend.scope, InMemorySessionRepository(self._backend)
        table = self._backend.scope_store(scope).get("sessions", {})
        found = {sid: sessions._last_active(scope, table[sid]) for sid in session_ids if sid in table}
        return {sid: last for sid, last in found.items() if last is not None}

    def transact(self, change: Callable[[StateMetaTransaction], _T]) -> _T:
        table = state_meta_table(self._backend, self._backend.scope)
        before = dict(table)
        try:
            return change(self)
        except BaseException:
            table.clear()
            table.update(before)
            raise

    def set(self, key: str, value: str) -> None:
        scope = self._backend.scope
'''),
    ])
    p = pathlib.Path("tests/contracts/housekeeping/test_state_meta_contract.py")
    p.write_text(p.read_text().rstrip("\n") + '''


# ── transact / get_committed / sessions_last_active (goal and loop rows) ────────────────────────────


def test_get_committed_reads_the_latest_committed_value(backend, scope_a):
    repo = backend.open(scope_a).state_meta
    assert repo.get_committed("goal:s1") is None
    repo.set("goal:s1", "a")
    assert repo.get_committed("goal:s1") == "a"
    with pytest.raises(ValueError):
        repo.get_committed("")


def test_transact_commits_its_writes_together_and_returns_the_result(backend, scope_a):
    repo = backend.open(scope_a).state_meta
    repo.set("goal:s1", "a")

    def change(txn):
        assert txn.get("goal:s1") == "a" and txn.get("loop:s1") is None
        txn.set("goal:s1", "b")
        txn.set("loop:s1", "l")
        return txn.get("goal:s1")

    # CONTRACT: the transaction reads its own writes.
    assert repo.transact(change) == "b"
    assert (repo.get("goal:s1"), repo.get("loop:s1")) == ("b", "l")


def test_transact_writes_nothing_when_the_change_raises(backend, scope_a):
    repo = backend.open(scope_a).state_meta
    repo.set("goal:s1", "a")

    def change(txn):
        txn.set("goal:s1", "b")
        raise LookupError("no")

    with pytest.raises(LookupError):
        repo.transact(change)
    assert repo.get("goal:s1") == "a"


def test_unknown_sessions_have_no_recency(backend, scope_a):
    repo = backend.open(scope_a).state_meta
    assert repo.sessions_last_active(["nobody"]) == {}
    assert repo.transact(lambda txn: txn.session_last_active("nobody")) is None
''')
