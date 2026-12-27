"""``delegation_units``: one row per background unit in ``<home>/state/delegation_units.db`` (ontology D3, slice D3-19).

``records.delegation_units`` of the profile that owns the registry: ``off`` never opens the database; ``shadow`` writes
the rows and compares them with the JSON file at every locked read; ``on`` reads the rows. The JSON file is written in
every mode and stays complete until D3-20.

The caller holds the registry lock and writes the JSON file FIRST. The rows then commit in one transaction together
with the hash of that file. So a hash that does not match the file means the file is ahead (a crash or a failed commit
between the two writes, a process that has the switch ``off``), and the next locked load copies the difference into the
rows. A load without the lock answers from the file instead.

``on``: units the file LOST (it is missing, or was started anew by a process with the switch ``off``) are written back
to it from the rows, never deleted from them. A row that cannot be right makes the database unreadable.
``shadow``: no fault here may slow or fail an operation; the file decides what the rows hold.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

from tools.delegation_store.records import RegistryError
from tools.delegation_store.sidecars import parse_sidecar, read_offloaded_record, read_sidecar
from hermes_cli.record_switch import Mode, profile_mode
from hermes_cli.sqlite_util import is_busy_error, open_db, write_txn

logger = logging.getLogger(__name__)

#: A registry (shared: nothing in it may be changed) and the error a strict load of it raises.
Loaded = tuple[dict[str, Any], str | None]
Validate = Callable[[dict[str, Any]], tuple[list[str], str | None]]

_FIELD = "{} GENERATED ALWAYS AS (CASE WHEN json_valid(body) THEN json_extract(body, '$.{}') END) VIRTUAL"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS delegation_units (
  seq INTEGER PRIMARY KEY,             -- registry order
  delegation_id TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL,                  -- the whole record; every column below is read out of it
  rev INTEGER NOT NULL,                -- delegation_units_meta.rev of the write that last changed it
  {_FIELD.format("state TEXT", "state")},
  {_FIELD.format("updated_at REAL", "updated_at")},
  {_FIELD.format("attempt_id TEXT", "attempt.attempt_id")},
  {_FIELD.format("generation INTEGER", "attempt.generation")},
  {_FIELD.format("owner_boot_id TEXT", "attempt.owner_boot_id")},
  {_FIELD.format("outbox_event_id TEXT", "outbox[#-1].event_id")},
  {_FIELD.format("delivery_state TEXT", "outbox[#-1].state")});
CREATE TABLE IF NOT EXISTS delegation_unit_bodies (   -- the full record of a unit whose row holds only previews
  delegation_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS delegation_units_meta (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  store_id TEXT NOT NULL, rev INTEGER NOT NULL,
  json_sha256 TEXT NOT NULL,           -- of the JSON file these rows equal
  units INTEGER NOT NULL,              -- how many rows there are
  head TEXT NOT NULL);                 -- the registry without its records
"""

#: How long ``shadow``, and a reader without the registry lock, waits for a database another connection has locked. A
#: state change opens it twice and each open can wait twice: four waits, 0.2 s in all.
SHORT_WAIT_MS = 50
LOCKED_WAIT_MS = 5000
_NOT_HEAD = frozenset({"records", "_invalid_record_ids"})
#: Stands for a body that is not JSON. Equal to no record a JSON file can hold.
_UNREADABLE = object()

#: What this process has logged already: a fault nobody repairs is one line, not one per read.
_LOGGED: set[tuple[str, str]] = set()

#: {database: (store_id, rev, registry, strict error)}: a load parses only the rows changed after ``rev``.
_CACHE: dict[str, tuple[str, int, dict[str, Any], str | None]] = {}


class UnitsUnavailable(RegistryError, OSError):
    """The rows cannot be read or written. An ``OSError`` too, so the drain keeps a spilled result for its next tick
    as it does for a full disk, and never sets it aside."""


class JsonFile(NamedTuple):
    """The JSON file, for :func:`load`."""
    read: Callable[[], Loaded]
    write: Callable[[dict[str, Any]], object]
    lost: Callable[[dict[str, Any], dict[str, Any]], bool]  # (record, the file's records): lost with an older file


class _Meta(NamedTuple):
    store_id: str
    rev: int
    json_sha256: str
    units: int
    head: str


def mode(path: Path) -> Mode:
    return profile_mode("delegation_units", path.parent.parent)


def db_path(path: Path) -> Path:
    return path.with_name("delegation_units.db")


def has_registry(path: Path) -> bool:
    return path.exists() or (mode(path) == "on" and db_path(path).exists())


def _first_time(path: Path, what: str) -> bool:
    if (str(path), what) in _LOGGED:
        return False
    _LOGGED.add((str(path), what))
    return True


def _create(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


@contextlib.contextmanager
def _open(path: Path, wait_ms: int) -> Iterator[sqlite3.Connection]:
    db = db_path(path)
    try:
        with contextlib.suppress(FileExistsError):  # SQLite would create it with the umask's mode
            os.close(os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with contextlib.closing(open_db(db, db_label=db.name, row_factory=None, busy_timeout_ms=wait_ms,
                                        wal_lock_retries=1 if wait_ms == SHORT_WAIT_MS else 8,
                                        initialize=_create)) as conn:
            conn.isolation_level = None  # explicit transactions only
            yield conn
    except RegistryError:  # the JSON file's own
        raise
    except Exception as exc:  # health: allow BLE001 -- a hand-edited row can raise anything; all of it is "unreadable"
        if is_busy_error(exc):
            raise TimeoutError(f"{db} is locked") from exc
        raise UnitsUnavailable(f"delegation units unreadable: {db}: {type(exc).__name__}: {exc}") from exc


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def _meta(conn: sqlite3.Connection) -> _Meta | None:
    row = conn.execute("SELECT store_id, rev, json_sha256, units, head FROM delegation_units_meta").fetchone()
    if row is None:
        if conn.execute("SELECT EXISTS (SELECT 1 FROM delegation_units)").fetchone()[0]:
            raise ValueError("rows without their metadata row")
        return None
    if not (type(row[0]) is str and type(row[1]) is int and 0 <= row[1] < 2 ** 62):
        raise ValueError("malformed metadata row")
    return _Meta(*row)


def _record(body: Any) -> Any:
    try:
        return json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return _UNREADABLE


def _rows(conn: sqlite3.Connection, path: Path, validate: Validate) -> Loaded:
    """The registry the rows hold; call it inside a transaction."""
    meta = _meta(conn)
    if meta is None:
        return {"records": {}}, None
    cached = _CACHE.get(str(path))
    if cached is None or cached[0] != meta.store_id or cached[1] > meta.rev:
        cached = ("", -2 ** 63, {"records": {}}, None)
    if cached[1] == meta.rev:
        return cached[2], cached[3]
    head = json.loads(meta.head)
    if type(head) is not dict:
        raise ValueError("malformed metadata row")
    changed = {rid: _record(body) for rid, body in conn.execute(
        "SELECT delegation_id, body FROM delegation_units WHERE rev > ?", (cached[1],))}
    records = {rid: changed[rid] if rid in changed else cached[2]["records"][rid]
               for (rid,) in conn.execute("SELECT delegation_id FROM delegation_units ORDER BY seq")}
    kept = [rid for rid in cached[2].get("_invalid_record_ids", []) if rid in records and rid not in changed]
    invalid, error = validate(changed)
    registry = {**{key: value for key, value in head.items() if key not in _NOT_HEAD}, "records": records}
    if kept or invalid:
        registry["_invalid_record_ids"] = kept + invalid
    error = cached[3] if kept else error
    _CACHE[str(path)] = (meta.store_id, meta.rev, registry, error)
    return registry, error


def _check(path: Path, rows: dict[str, Any], meta: _Meta, file: JsonFile | None) -> None:
    """Raise when a row was damaged after it was written: a reader would take a live unit for a missing or invalid
    one, and the next write would copy the damage into the JSON file. ``file``: None when there is none."""
    records, invalid = rows["records"], rows.get("_invalid_record_ids", [])
    bad = [rid for rid, record in records.items() if record is _UNREADABLE or type(rid) is not str]
    if invalid and file is not None:  # the import keeps a record that was damaged in the file already
        in_file = file.read()[0]["records"]
        bad += [rid for rid in invalid if rid not in in_file or _differs(in_file[rid], records.get(rid))]
    if bad or len(records) != meta.units:
        _CACHE.pop(str(path), None)
        raise ValueError(f"{len(records)} rows of {meta.units}, damaged: {bad[:5]}")


def _differs(old: Any, new: Any) -> bool:
    if old is new:
        return False
    if isinstance(old, dict) and isinstance(new, dict) and old.get("integrity") != new.get("integrity"):
        return True  # also tells True from 1, which compare equal
    return old != new


def _replace(conn: sqlite3.Connection, path: Path, registry: dict[str, Any], validate: Validate) -> list[str]:
    """Make the rows equal ``registry``, which the JSON file already holds; returns the ids written or deleted."""
    with write_txn(conn):
        old = _rows(conn, path, validate)[0]["records"]
        meta, records = _meta(conn), registry["records"]
        rev = meta.rev + 1 if meta else 1
        changed = [rid for rid, record in records.items() if rid not in old or _differs(old[rid], record)]
        gone = [rid for rid in old if rid not in records]
        for rid in changed:
            conn.execute("INSERT INTO delegation_units (delegation_id, body, rev) VALUES (?, ?, ?) "
                         "ON CONFLICT (delegation_id) DO UPDATE SET body = excluded.body, rev = excluded.rev",
                         (rid, json.dumps(records[rid], separators=(",", ":")), rev))
            _keep_body(conn, path, rid, records[rid])
        for rid in gone:
            conn.execute("DELETE FROM delegation_units WHERE delegation_id = ?", (rid,))
            conn.execute("DELETE FROM delegation_unit_bodies WHERE delegation_id = ?", (rid,))
        head = {key: value for key, value in registry.items() if key not in _NOT_HEAD}
        conn.execute("INSERT OR REPLACE INTO delegation_units_meta VALUES (1, ?, ?, ?, ?, ?)",
                     (meta.store_id if meta else uuid.uuid4().hex, rev, _file_hash(path), len(records),
                      json.dumps(head)))
    return changed + gone


def _keep_body(conn: sqlite3.Connection, path: Path, rid: str, record: Any) -> None:
    marker = record.get("offloaded") if isinstance(record, dict) else None
    sha = marker.get("sha256") if isinstance(marker, dict) else None
    stored = conn.execute("SELECT sha256 FROM delegation_unit_bodies WHERE delegation_id = ?", (rid,)).fetchone()
    if sha == (stored[0] if stored else None):
        return
    conn.execute("DELETE FROM delegation_unit_bodies WHERE delegation_id = ?", (rid,))
    raw = read_sidecar(path, record)
    if raw is not None:
        conn.execute("INSERT INTO delegation_unit_bodies VALUES (?, ?, ?)", (rid, sha, raw))
    elif sha is not None:
        logger.warning("delegation_unit_body_missing delegation_id=%s: its side file is gone or changed", rid)


def load(path: Path, file: JsonFile, validate: Validate, *, locked: bool) -> Loaded:
    """The registry from the rows, brought up to the JSON file first when that is ahead. Without the lock nothing is
    written: the file, always at least as new, answers instead, also while the database is locked."""
    if not locked and not db_path(path).exists():
        return file.read()
    try:
        with _open(path, LOCKED_WAIT_MS if locked else SHORT_WAIT_MS) as conn:
            return _load(conn, path, file, validate, locked)
    except TimeoutError as exc:
        if locked:
            raise
        if not path.exists():
            raise UnitsUnavailable(str(exc)) from exc
        return file.read()


def _load(conn: sqlite3.Connection, path: Path, file: JsonFile, validate: Validate, locked: bool) -> Loaded:
    conn.execute("BEGIN")  # the hash and the rows of one commit
    try:
        meta, on_disk = _meta(conn), _file_hash(path)
        rows, error = _rows(conn, path, validate)
    finally:
        conn.execute("ROLLBACK")
    if meta is not None and on_disk in ("", meta.json_sha256):
        _check(path, rows, meta, file if on_disk else None)
        if on_disk or not locked or not rows["records"]:
            return rows, error
    loaded = file.read()
    records, unusable = loaded[0]["records"], set(rows.get("_invalid_record_ids", []))
    lost = {rid for rid, record in rows["records"].items()
            if rid not in records and (not on_disk or (rid not in unusable and file.lost(record, records)))}
    if lost:
        both = {rid: record for rid, record in rows["records"].items() if rid in lost or rid in records}
        registry = {**(loaded[0] if on_disk else rows), "records": {**both, **records}}
        if not locked:
            return registry, loaded[1]
        file.write(registry)
        logger.warning("delegation_units_file_rebuilt units=%d path=%s", len(lost), path)
        loaded = file.read()
    if not locked:
        return loaded
    count = len(_replace(conn, path, loaded[0], validate))
    logger.info("delegation_units_%s rows=%d path=%s", "repaired" if meta else "imported", count, path)
    after = _meta(conn)
    if after is not None:
        _CACHE[str(path)] = (after.store_id, after.rev, *loaded)
    return loaded


def save(path: Path, registry: dict[str, Any], validate: Validate, *, shadow: bool) -> None:
    """Write the changed rows after the JSON file. The file has the change already, so a failure here is logged and
    not raised: the hash no longer matches, and the next locked load repairs the rows."""
    try:
        with _open(path, SHORT_WAIT_MS if shadow else LOCKED_WAIT_MS) as conn:
            _replace(conn, path, registry, validate)
    except TimeoutError as exc:
        logger.warning("delegation_units_skipped: %s; the next write repairs the rows", exc)
    except (OSError, RegistryError) as exc:
        if not shadow or _first_time(path, str(exc)):
            logger.warning("delegation_units_behind path=%s: repaired at the next open", path, exc_info=True)


def compare(path: Path, from_json: Loaded, validate: Validate) -> None:
    """``shadow``: log every unit whose row differs from the JSON file, and correct it. Never fails the read."""
    records = from_json[0]["records"]
    try:
        with _open(path, SHORT_WAIT_MS) as conn:
            conn.execute("BEGIN")
            try:
                meta = _meta(conn)
                behind = meta is None or meta.json_sha256 != _file_hash(path)
                rows = {} if behind else _rows(conn, path, validate)[0]["records"]
            finally:
                conn.execute("ROLLBACK")
            wrong = [] if behind else [rid for rid in {**rows, **records} if rid not in rows or rid not in records
                                       or _differs(rows[rid], records[rid])]
            for rid in wrong:
                if _first_time(path, f"record {rid}"):
                    logger.warning("record_mismatch name=delegation_units key=%s", rid)
            if behind or wrong:
                count = len(_replace(conn, path, from_json[0], validate))
                logger.info("delegation_units_%s rows=%d path=%s", "repaired" if meta else "imported", count, path)
    except TimeoutError as exc:
        logger.debug("delegation_units_not_compared: %s", exc)
    except (OSError, RegistryError) as exc:
        if _first_time(path, str(exc)):
            logger.warning("delegation_units_shadow_failed path=%s", path, exc_info=True)


def full_record(path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """The full record behind an ``offloaded`` stub: its side file, or with ``on`` the copy beside the rows."""
    full, marker = read_offloaded_record(path, record), record.get("offloaded")
    if full is not None or not isinstance(marker, dict) or mode(path) != "on":
        return full
    with _open(path, LOCKED_WAIT_MS) as conn:
        row = conn.execute("SELECT body FROM delegation_unit_bodies WHERE delegation_id = ? AND sha256 = ?",
                           (record.get("delegation_id"), marker.get("sha256"))).fetchone()
    intact = row and type(row[0]) is bytes and hashlib.sha256(row[0]).hexdigest() == marker.get("sha256")
    return parse_sidecar(row[0]) if intact else None
