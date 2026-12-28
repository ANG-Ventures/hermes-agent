"""One read of a cron store: every job with its run state and its open occurrences
(docs/ontology/a1-providers-messages-cron.md, section 10). ``hermes cron view --json`` prints it.

A read either gives all of it or raises ``StoreUnavailable``; an empty list means the store was read and has no
such job. The store is opened read-only and no lock is taken, so it works while the scheduler writes.

Scripts outside the agent load this file by path: standard library only, and no dataclasses (such a module is not
in ``sys.modules``, which they need).

The jobs are those of ``runtime_state.merged_jobs``: a ``retired.json`` entry counts once the scheduler recorded it.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

if __name__ == "cron.job_view":
    from cron import runtime_state as _rs
else:  # loaded by path: the package would bring in the whole agent
    from importlib.util import module_from_spec, spec_from_file_location

    _spec = spec_from_file_location("cron_runtime_state_by_path", Path(__file__).with_name("runtime_state.py"))
    assert _spec is not None and _spec.loader is not None
    _rs = module_from_spec(_spec)
    _spec.loader.exec_module(_rs)

_BUSY_SECONDS = 5.0  # a WAL writer never blocks a reader; only an exclusive lock waits this long
_SETTLE_SECONDS = 5.0  # how long to read again while a save is under way
_RETRY_SECONDS = 0.05


class StoreUnavailable(Exception):
    """The store could not be read in full, so nothing is known about any job."""


class _SaveUnderWay(Exception):
    """jobs.json and the rows are from two sides of one save. It ends by itself, or, if its process was killed, with
    the scheduler's next load."""


class JobView(NamedTuple):
    """``jobs``: ``{definition..., "runtime": {...}, "open": [occurrence, ...]}`` each, in file order; ``runtime``
    has the keys of a ``job_runtime`` row (``runtime_state.apply_runtime`` puts them back on the definition), ``open``
    the columns of ``occurrences``, earliest slot first. ``orphan_rows``: run rows left out, no job has their id."""

    jobs: List[Dict[str, Any]]
    orphan_rows: int


def view(home: Path) -> JobView:
    """Every job of *home*'s store. Raises ``StoreUnavailable``."""
    cron_dir = Path(home) / "cron"
    jobs_file = cron_dir / "jobs.json"
    deadline = time.monotonic() + _SETTLE_SECONDS
    while True:
        before = _stamp(jobs_file)
        found: Optional[JobView] = None
        failure: Optional[Exception] = None
        try:
            found = _read(cron_dir, _parse(jobs_file))
        except (_SaveUnderWay, OSError, ValueError, TypeError, sqlite3.Error) as exc:
            failure = exc
        replaced = _stamp(jobs_file) != before  # then the definitions and the rows may be from two moments
        if found is not None and not replaced:
            return found
        if time.monotonic() >= deadline or not (replaced or isinstance(failure, _SaveUnderWay)):
            why = failure or "jobs.json was replaced during every read"
            raise StoreUnavailable(f"{cron_dir}: {why}") from failure
        time.sleep(_RETRY_SECONDS)


def _stamp(path: Path) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _parse(jobs_file: Path) -> Optional[Dict[str, Any]]:
    """The payload of jobs.json, None when there is no file."""
    try:
        data = json.loads(jobs_file.read_bytes().decode("utf-8-sig"))
    except FileNotFoundError:
        return None
    if isinstance(data, list):
        data = {"jobs": data}
    listed = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(listed, list) or not all(isinstance(job, dict) for job in listed):
        raise ValueError("jobs.json has no list of jobs")
    return data


def _read(cron_dir: Path, data: Optional[Dict[str, Any]]) -> JobView:
    """The view of the parsed jobs.json *data*."""
    path = _rs.db_path(cron_dir)
    if not path.exists():
        # The json kill switch keeps the run state in the file. A file without any does not say whether the jobs
        # never ran or the database is lost, and one with a mirror mark is a copy of a database that is lost.
        if data is None or not _rs.file_has_runtime(data) or _rs.MIRROR_EPOCH_KEY in data:
            raise FileNotFoundError(f"no {_rs.DB_NAME}, and jobs.json is not a store without one")
        return _build(data["jobs"], {}, {})
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)) as conn:
        conn.execute("BEGIN")  # one snapshot for all that follows
        records = _rs.read_records(conn)
        rows, unreadable = _rs._rows_and_unreadable(conn)
        gen = data.get("runtime_gen") if data else None
        if any(published != gen for published in _rs.published_gens(conn)):
            raise _SaveUnderWay("a save has committed its rows and not yet replaced jobs.json")
        _rs.resolve_committed_in_memory(conn, rows, gen)
        if gen and conn.execute("SELECT 1 FROM pending_runtime WHERE gen=? AND job_id=?",
                                (gen, _rs._RECORDS_ENTRY)).fetchone():
            raise _SaveUnderWay("a replacement of jobs.json has not finished its records yet")
        jobs, _ = _rs.effective_jobs(data["jobs"] if data else None, records)
        found = _build(jobs, rows, _open_occurrences(conn))
    torn = set(unreadable) - rows.keys()
    if damaged := sorted(torn & {str(job.get("id")) for job in jobs}):
        raise ValueError(f"the run row of {', '.join(damaged)} cannot be read")
    return found._replace(orphan_rows=found.orphan_rows + len(torn))


def _open_occurrences(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='occurrences'").fetchone():
        return {}  # no scheduler that writes them has opened this store yet
    cursor = conn.execute("SELECT * FROM occurrences WHERE state NOT IN ('done','missed','cancelled')"
                          " ORDER BY due_at, created_at, id")
    columns = [column[0] for column in cursor.description]
    out: Dict[str, List[Dict[str, Any]]] = {}
    for values in cursor:
        row = dict(zip(columns, values))
        out.setdefault(row["job_id"], []).append(row)
    return out


def _build(jobs: List[Dict[str, Any]], rows: Dict[str, Dict[str, Any]],
           occurrences: Dict[str, List[Dict[str, Any]]]) -> JobView:
    shown = []
    for job in jobs:
        jid = str(job.get("id"))
        definition, in_file = _rs.split_job(job)
        definition.pop(_rs.STALE_KEY, None)
        # A row is the whole run state; the file's copy counts only for a job that has no row yet.
        shown.append({**definition, "runtime": rows.get(jid, in_file), "open": occurrences.get(jid, [])})
    return JobView(shown, len(rows.keys() - {str(job.get("id")) for job in jobs}))
