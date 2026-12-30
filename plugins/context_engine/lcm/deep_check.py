"""What the doctors say about an FTS5 index without a deep check of their own (fork-only; t_d44ec599).

The deep check needs a private copy of lcm.db, and cloning a hot file held the next save back for 3.3 to 3.5 s. So
``/lcm doctor`` and the ``lcm_doctor`` tool compare structure and row counts, which only reads, and report the last deep
check on record with its age. A deep check runs in the background scan (``lcm.fts_integrity_check_interval_hours``), on
``/lcm doctor deep``, and on a backup's copy with ``hermes lcm check-copy FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .dag import build_nodes_fts_spec
from .db_bootstrap import (
    _DETACHED_DETAIL,
    _PARITY_LEVEL_DETAILS,
    _load_integrity_checked_at,
    _open_background_connection,
    ensure_metadata_table,
    load_integrity_failed,
)
from .fts_index import (
    ExternalContentFtsSpec,
    _database_path_for_connection,
    _fts_count_parity_mismatch,
    _fts_structural_problem,
)
from .fts_integrity import check_external_content_fts_integrity, check_still_file
from .sqlite_util import connect_read, says_nothing_about_the_data
from .store import build_message_fts_spec

logger = logging.getLogger(__name__)

HOW_TO_CHECK = ("`hermes lcm check-copy FILE` checks a backup of lcm.db and leaves the live file alone; "
                "`/lcm doctor deep` checks now, and saves may wait for seconds")


def _key(spec: ExternalContentFtsSpec) -> str:
    return f"fts_deep_check:{spec.table_name}"


def record(db_path: str, spec: ExternalContentFtsSpec, result: dict[str, str], *, data_at: float, source: str = "") -> None:
    """Keep *result* for the doctors. *data_at*: when the checked data was current; *source*: the copy, if it was one.

    Only a report: it neither turns search away from the index nor moves the next background check.
    """
    value = json.dumps({"status": result["status"], "detail": result["detail"][:2000], "at": data_at, "source": source})
    with closing(_open_background_connection(db_path)) as conn, conn:
        ensure_metadata_table(conn)
        conn.execute("INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (_key(spec), value))


def last_deep_check(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict | None:
    """The newest verdict on record: ``{"status": pass|fail, "detail", "at", "source"}``. A rebuild counts as a pass."""
    found = []
    if (passed := _load_integrity_checked_at(conn, spec)) is not None:
        found.append({"status": "pass", "detail": "ok", "at": passed, "source": ""})
    flag = load_integrity_failed(conn, spec)
    if flag is not None and flag["detail"] not in _PARITY_LEVEL_DETAILS | {_DETACHED_DETAIL}:
        found.append({"status": "fail", **flag, "source": ""})
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (_key(spec),)).fetchone()
    if row:
        found.append(json.loads(row[0]))
    return max(found, key=lambda one: one["at"], default=None)


def report(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """``{"status": pass|fail|unchecked, "detail"}`` without a deep check: ``unchecked`` when none is on record."""
    path = _database_path_for_connection(conn)
    if path:  # not on the shared connection: the row counts need a transaction around them
        with closing(connect_read(path, timeout=5.0)) as reader:
            problem = _visible_problem(reader, spec)
    else:
        problem = _visible_problem(conn, spec)
    if problem:
        return {"status": "fail", "detail": problem}
    last = last_deep_check(conn, spec)
    if last is None:
        return {"status": "unchecked", "detail": f"no deep check on record; {HOW_TO_CHECK}"}
    when = f"last deep check{' on the copy ' + last['source'] + ' from' if last['source'] else ''} {_age(last['at'])}"
    return {"status": last["status"], "detail": when if last["status"] == "pass" else f"{when}: {last['detail']}"}


def _visible_problem(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> str:
    if problem := _fts_structural_problem(conn, spec):
        return f"structural repair needed: {problem}"
    return "structural repair needed: row counts differ" if _fts_count_parity_mismatch(conn, spec) else ""


def _age(at: float) -> str:
    hours = max(0.0, time.time() - at) / 3600
    return f"{hours:.1f} hours ago" if hours < 48 else f"{hours / 24:.0f} days ago"


def check_now(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """The deep check, asked for by name; clones a large live file. A verdict is kept for the next plain doctor."""
    started = time.time()
    result = check_external_content_fts_integrity(conn, spec)
    path = _database_path_for_connection(conn)
    if path and result["status"] != "unchecked":
        try:
            record(path, spec, result, data_at=started)
        except sqlite3.OperationalError as exc:
            logger.warning("LCM index check of '%s' could not be kept: %s", spec.table_name, exc)
    return result


def doctor_row(conn: sqlite3.Connection, spec: ExternalContentFtsSpec, *, deep: bool) -> tuple[int | str, str, dict[str, str]]:
    """For ``/lcm doctor``: ``(row count, ok | fail | unchecked | error: ..., the report or check behind it)``."""
    try:
        count = int(conn.execute(f"SELECT COUNT(*) FROM {spec.table_name}").fetchone()[0])
        result = check_now(conn, spec) if deep else report(conn, spec)
    except Exception as exc:  # health: allow BLE001 -- the doctor reports whatever went wrong
        if says_nothing_about_the_data(exc):
            return f"error: {exc}", "unchecked", {"status": "unchecked", "detail": str(exc)}
        return f"error: {exc}", f"error: {exc}", {"status": "fail", "detail": str(exc)}
    return count, "ok" if result["status"] == "pass" else result["status"], result


def _live_databases(home: Path) -> list[Path]:
    """This profile's lcm.db first, then every other profile's."""
    from hermes_constants import get_default_hermes_root

    from .config import LCMConfig

    root = get_default_hermes_root()
    own = Path(LCMConfig.from_env().database_path_for(str(home)) or home / "lcm.db")
    return [own, home / "lcm.db", root / "lcm.db", *root.glob("profiles/*/lcm.db")]


def _why_refused(copy: Path, live: list[Path]) -> str:
    if not copy.is_file():
        return "there is no such file"
    if any(one.exists() and os.path.samefile(copy, one) for one in live):
        return "this is a live database; name a copy of it"
    try:  # immutable: creates no files beside it
        with closing(connect_read(f"{copy.resolve().as_uri()}?immutable=1", uri=True)) as conn:
            for probe in ("SELECT store_id FROM messages LIMIT 1", "SELECT node_id FROM summary_nodes LIMIT 1"):
                conn.execute(probe).fetchone()
    except sqlite3.DatabaseError as exc:
        return f"not a readable copy of lcm.db ({exc})"
    return ""


def run(home: Path, copy: Path) -> int:
    """``hermes lcm check-copy``: one line per index. 0: all pass. 1: one failed. 2: refused. 3: not checked or not kept."""
    own, *others = _live_databases(home)
    if reason := _why_refused(copy, [own, *others]):
        print(f"Refused: {copy}: {reason}.")
        return 2
    data_at, source, code = min(copy.stat().st_mtime, time.time()), str(copy.resolve()), 0
    for spec in (build_message_fts_spec(), build_nodes_fts_spec()):
        try:
            result = check_still_file(source, spec)
        except sqlite3.DatabaseError as exc:
            result = {"status": "fail", "detail": str(exc)}
        print(f"{spec.table_name}\t{result['status']}\t{result['detail']}", flush=True)
        if result["status"] == "unchecked":
            code = code or 3
            continue
        code = 1 if result["status"] == "fail" else code
        if not own.exists():
            print(f"Not kept: {own} does not exist.")
            code = code or 3
            continue
        try:
            record(str(own), spec, result, data_at=data_at, source=source)
        except sqlite3.OperationalError as exc:
            print(f"Not kept for /lcm doctor: {exc}.")
            code = code or 3
    return code
