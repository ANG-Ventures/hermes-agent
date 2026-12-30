"""What the doctors say about an FTS5 index without a deep check of their own (fork-only; t_d44ec599).

The deep check needs a private copy of lcm.db, and cloning a hot file held the next save back for 3.3 to 3.5 s. So
``/lcm doctor`` and the ``lcm_doctor`` tool compare structure and row counts, which only reads, and report the last deep
check on record with its age. A deep check runs in the background scan when ``lcm.fts_integrity_check_interval_hours`` turns that on, on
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
from typing import Any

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
NOT_CHECKED_HERE = "index not checked here"


def _key(spec: ExternalContentFtsSpec) -> str:
    return f"fts_deep_check:{spec.table_name}"


def record(db_path: str, spec: ExternalContentFtsSpec, result: dict[str, str], *, data_at: float, source: str = "") -> bool:
    """Keep *result* for the doctors. *data_at*: when the checked data was current; *source*: the copy, if it was one.

    False when the result on record stays: it is of newer data, or a failure of equally old data, because nothing says
    which of two such copies was made first. Only a report: it neither turns search away from the index nor moves the
    next background check.
    """
    value = json.dumps({"status": result["status"], "detail": result["detail"][:2000], "at": data_at, "source": source})
    with closing(_open_background_connection(db_path)) as conn, conn:
        ensure_metadata_table(conn)
        return conn.execute(
            "INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value "
            "WHERE json_extract(excluded.value, '$.at') > json_extract(metadata.value, '$.at') "
            "OR (json_extract(excluded.value, '$.at') = json_extract(metadata.value, '$.at') "
            "AND (json_extract(excluded.value, '$.status') = 'fail' OR json_extract(metadata.value, '$.status') != 'fail'))",
            (_key(spec), value)).rowcount > 0


def last_deep_check(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, Any] | None:
    """The newest verdict on record: ``{"status": pass|fail, "detail", "at", "source"}``. A rebuild counts as a pass."""
    found: list[dict[str, Any]] = []  # of equally old ones the first counts: a copy's age can be that of the check it holds
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (_key(spec),)).fetchone()
    if row:
        found.append(json.loads(row[0]))
    if (passed := _load_integrity_checked_at(conn, spec)) is not None:
        found.append({"status": "pass", "detail": "ok", "at": passed, "source": ""})
    flag = load_integrity_failed(conn, spec)
    if flag is not None and flag["detail"] not in _PARITY_LEVEL_DETAILS | {_DETACHED_DETAIL}:
        found.append({"status": "fail", **flag, "source": ""})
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
        return {"status": "unchecked", "detail": f"{NOT_CHECKED_HERE}; last check-copy: none on record; {HOW_TO_CHECK}"}
    which, copy = ("check-copy", f" ({last['source']})") if last["source"] else ("deep check", "")
    said = f"{NOT_CHECKED_HERE}; last {which}: {_age(last['at'])}, {last['status']}{copy}"
    return {"status": last["status"], "detail": said if last["status"] == "pass" else f"{said}: {last['detail']}"}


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


def live_gateway() -> int | None:
    """The pid of a gateway that may have this profile's lcm.db open: its own, or the root's, which can serve it too."""
    from gateway.status import live_gateway_pid_for_home
    from hermes_constants import get_default_hermes_root, get_hermes_home

    return next((pid for home in (get_hermes_home(), get_default_hermes_root()) if (pid := live_gateway_pid_for_home(home))), None)


_CLONES = "clones the whole live lcm.db, once per search index; the next save can wait for seconds"
_COPIES_THE_LIVE_FILE = {
    "doctor deep": _CLONES,
    "doctor repair": f"{_CLONES}. Where nothing can clone, it checks the live file itself, which blocks every save meanwhile",
    "doctor repair apply": f"writes a full copy of the live lcm.db first, as large as the file. Then it {_CLONES}",
    "backup": "writes a full copy of the live lcm.db, as large as the file",
}


def ask_before_a_copy(command_line: str, engine: Any) -> tuple[list[str], str]:
    """``(the /lcm command's words without --i-know, what to say instead of running it)``. A command that copies the live file
    says what that costs and stops while a gateway is running, unless ``--i-know`` ends it."""
    tokens = command_line.split()
    asked = tokens[:-1] if tokens and tokens[-1].lower() == "--i-know" else tokens
    command = " ".join(asked).lower()
    if (cost := _COPIES_THE_LIVE_FILE.get(command)) is None:
        return tokens, ""
    pid = None if asked is not tokens else live_gateway()
    if pid is None:
        logger.warning("/lcm %s starts: it %s", command, cost)
        return asked, ""
    return asked, "\n".join([
        f"LCM {command}",
        "status: refused",
        f"reason: a gateway is running (pid {pid}) and this {cost}",
        f"database_size: {Path(engine._store.db_path).stat().st_size >> 20} MiB",
        f"note: nothing was done; `/lcm {command} --i-know` runs it anyway",
    ])


def _live_databases(home: Path) -> list[Path]:
    """This profile's lcm.db first, then every other profile's, also where its ``.env`` sets LCM_DATABASE_PATH."""
    from agent.secret_scope import build_profile_secret_scope
    from hermes_constants import get_default_hermes_root

    from .config import LCMConfig

    root = get_default_hermes_root()
    own = Path(LCMConfig.from_env().database_path_for(str(home)) or home / "lcm.db")
    homes = [home, root, *(one for one in root.glob("profiles/*") if one.is_dir())]
    moved = [path for one in homes if (path := build_profile_secret_scope(one).get("LCM_DATABASE_PATH"))]
    return [own, *(one / "lcm.db" for one in homes), *map(Path, moved)]


def _why_refused(copy: Path, live: list[Path]) -> str:
    if not copy.is_file():
        return "there is no such file"
    if any(one.exists() and os.path.samefile(copy, one) for one in live):
        return "this is a live database; name a copy of it"
    try:  # immutable: creates no files beside it
        with closing(connect_read(f"{copy.resolve().as_uri()}?immutable=1", uri=True)) as conn:
            conn.execute("SELECT node_id FROM summary_nodes LIMIT 1").fetchone()
    except sqlite3.DatabaseError as exc:
        return f"not a readable copy of lcm.db ({exc})"
    return ""


def _data_at(copy: sqlite3.Connection, spec: ExternalContentFtsSpec) -> float | None:
    """How recent a copy's data is, from the data: the file's own time may be that of a later ``cp``.

    When its last message was written, or the last check on record in it. So a check of the live file made before the
    copy never counts as newer than the copy, and one made after it always does. ``timestamp`` is no write time: a
    replayed message keeps its first one. It was the write time in a copy from before there was ``ingested_at``.
    """
    has_write_time = any(column[1] == "ingested_at" for column in copy.execute("PRAGMA table_info(messages)"))
    written = "COALESCE(ingested_at, timestamp)" if has_write_time else "timestamp"
    newest = copy.execute(f"SELECT {written} FROM messages ORDER BY store_id DESC LIMIT 1").fetchone()
    last = last_deep_check(copy, spec)
    known = [float(at) for at in (newest[0] if newest else None, last["at"] if last else None) if at]
    return min(max(known), time.time()) if known else None


def run(home: Path, copy: Path) -> int:
    """``hermes lcm check-copy``: one line per index. 0: all pass. 1: one failed. 2: refused. 3: not checked or not kept."""
    own, *others = _live_databases(home)
    if reason := _why_refused(copy, [own, *others]):
        print(f"Refused: {copy}: {reason}.")
        return 2
    source, code = str(copy.resolve()), 0
    for spec in (build_message_fts_spec(), build_nodes_fts_spec()):
        ages: list[float | None] = []
        try:
            result = check_still_file(source, spec, lambda conn, spec=spec, ages=ages: ages.append(_data_at(conn, spec)))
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
        if not ages or ages[0] is None:
            print("Not kept for /lcm doctor: the copy does not say how old its data is.")
            code = code or 3
            continue
        try:
            if not record(str(own), spec, result, data_at=ages[0], source=source):
                print("Not kept for /lcm doctor: a check of newer data, or a failure of equally old data, is on record.")
        except sqlite3.OperationalError as exc:
            print(f"Not kept for /lcm doctor: {exc}.")
            code = code or 3
    return code
