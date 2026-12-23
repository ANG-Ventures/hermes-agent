"""One row per worker process of a run: ``run_workers`` (ontology D3; ``records.run_workers``).

Store only; no caller yet (slice D3-03). A failed read raises ``RecordsUnreadable``.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

from hermes_cli.kanban_records_schema import read

EVIDENCE = ("start_token", "boot_id", "pgid", "sid", "reservation_id", "reservation_via", "spawned_at")


@dataclass(frozen=True)
class RunWorker:
    id: int
    run_id: int
    task_id: str
    process_host: str
    exec_host: Optional[str]
    pid: int
    fingerprint: str
    start_token: Optional[float]
    boot_id: Optional[str]
    pgid: Optional[int]
    sid: Optional[int]
    recorded_by: str
    claim_lost: int
    reservation_id: Optional[str]
    reservation_via: Optional[str]
    state: str
    exit_code: Optional[int]
    exit_reason: Optional[str]
    spawned_at: int
    ended_at: Optional[int]


def record(conn: sqlite3.Connection, *, run_id: int, task_id: str, process_host: str, exec_host: Optional[str],
           pid: int, fingerprint: Optional[str], recorded_by: str, claim_lost: bool = False, **evidence: Any) -> int:
    """Row id. The launcher and the worker may both record one process: the first row stands."""
    unknown = set(evidence) - set(EVIDENCE)
    if unknown:
        raise TypeError(f"unknown worker evidence: {', '.join(sorted(unknown))}")
    row = {"run_id": run_id, "task_id": task_id, "process_host": process_host, "exec_host": exec_host, "pid": pid,
           "fingerprint": fingerprint or "unverified", "recorded_by": recorded_by, "claim_lost": int(claim_lost),
           "state": "live", "spawned_at": int(time.time()), **evidence}
    conn.execute(f"INSERT INTO run_workers ({', '.join(row)}) VALUES ({', '.join('?' * len(row))}) "
                 "ON CONFLICT (run_id, pid, fingerprint) DO NOTHING", tuple(row.values()))
    return int(conn.execute("SELECT id FROM run_workers WHERE run_id = ? AND pid = ? AND fingerprint = ?",
                            (run_id, pid, row["fingerprint"])).fetchone()[0])


def end(conn: sqlite3.Connection, *, run_id: int, pid: int, exit_reason: str,
        exit_code: Optional[int] = None) -> bool:
    """False: no live row for that process."""
    return conn.execute("UPDATE run_workers SET state = 'ended', exit_reason = ?, exit_code = ?, ended_at = ? "
                        "WHERE run_id = ? AND pid = ? AND state = 'live'",
                        (exit_reason, exit_code, int(time.time()), run_id, pid)).rowcount > 0


def for_run(conn: sqlite3.Connection, run_id: int) -> list[RunWorker]:
    return read(conn, RunWorker, "run_workers", "WHERE run_id = ? ORDER BY id", (run_id,))
