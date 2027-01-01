"""Move the turns of a worker run into the store of the profile it ran as (t_2df81596).

A kanban worker whose loop runs on a pool host records its turns in its own run home, which that host empties. Reports
and the usage ledger read only the board host's stores, and a Claude Duet turn has its dollars nowhere else. The run sends
:func:`pack` of its store home with its transcript, and the board host puts the rows into the profile's store with
:func:`take`. What they feed is ``turns`` and ``turn_api_calls``; the other tables are the running process's own state.
"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from plugins.blackbox import store

_TABLES = ("turns", "turn_api_calls")


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA {schema}.table_info({table})")]


def pack(home: Path) -> bytes | None:
    """The turns recorded in ``home`` as a database file's bytes; None when it has no store. Only reads the store."""
    ledger = home / "blackbox" / "turns.db"
    if not ledger.exists():
        return None
    with closing(sqlite3.connect(":memory:", uri=True, timeout=30)) as conn:
        conn.execute("ATTACH DATABASE ? AS run", (f"{ledger.resolve().as_uri()}?mode=ro",))
        with conn:
            conn.execute("BEGIN")       # a turn and its calls from one snapshot
            for table in _TABLES:
                conn.execute(f"CREATE TABLE main.{table} AS SELECT * FROM run.{table}")
        return conn.serialize()


def take(data: bytes, host: str | None) -> int:
    """Add packed turns to this profile's store -> the rows added. A row that is there already is left as it is, so the
    same run can be taken twice. All of it or nothing. ``host``: the pool host the run was on. The run itself was not
    told and recorded that it ran on its own machine (``studio-local``)."""
    with tempfile.TemporaryDirectory(prefix="run-turns-") as tmp:
        sent = Path(tmp) / "turns.db"
        sent.write_bytes(data)
        with closing(store._connect()) as conn:
            conn.execute("ATTACH DATABASE ? AS run", (str(sent),))
            added = 0
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if host:
                    conn.execute("UPDATE run.turns SET placement_host = ? WHERE placement_host IS NOT NULL", (host,))
                for table in _TABLES:
                    here = _columns(conn, "main", table)
                    names = ", ".join(c for c in _columns(conn, "run", table) if c in here)
                    added += conn.execute(
                        f"INSERT OR IGNORE INTO main.{table} ({names}) SELECT {names} FROM run.{table}").rowcount
            return added
