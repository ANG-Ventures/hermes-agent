"""``delegation_units``: one row per background unit in ``<home>/state/delegation_units.db`` (ontology D3, slice D3-19).

``records.delegation_units`` of the profile that owns the registry: ``off`` never opens the database; ``shadow`` writes
the rows and compares them with the JSON file at every locked read; ``on`` reads the rows. The JSON file is written in
every mode and stays complete until D3-20.

The caller holds the registry lock and writes the JSON file FIRST. The rows then commit in one transaction together
with the hash of that file. So a hash that does not match the file means the file is ahead (a crash or a failed commit
between the two writes, a process that has the switch ``off``), and the next locked load copies the difference into the
rows. A load without the lock answers from the file instead. With ``on``, a MISSING file never empties the rows.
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
from typing import Any, Callable, Iterator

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
  head TEXT NOT NULL);                 -- the registry without its records
"""

#: {database: (store_id, rev, registry, strict error)}: a load parses only the rows changed after ``rev``.
_CACHE: dict[str, tuple[str, int, dict[str, Any], str | None]] = {}


class UnitsUnavailable(RegistryError, OSError):
    """The rows cannot be read or written. An ``OSError`` too, so the drain keeps a spilled result for its next tick
    as it does for a full disk, and never sets it aside."""


def mode(path: Path) -> Mode:
    return profile_mode("delegation_units", path.parent.parent)


def db_path(path: Path) -> Path:
    return path.with_name("delegation_units.db")


def _create(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


@contextlib.contextmanager
def _open(path: Path) -> Iterator[sqlite3.Connection]:
    db = db_path(path)
    try:
        with contextlib.suppress(FileExistsError):  # SQLite would create it with the umask's mode
            os.close(os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with contextlib.closing(open_db(db, db_label=db.name, row_factory=None,
                                        initialize=_create)) as conn:
            conn.isolation_level = None  # explicit transactions only
            yield conn
    except (sqlite3.Error, ValueError) as exc:  # ValueError: a body that is no longer JSON
        if is_busy_error(exc):
            raise TimeoutError(f"{db} is locked") from exc
        raise UnitsUnavailable(f"delegation units unreadable: {db}: {exc}") from exc


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def _meta(conn: sqlite3.Connection) -> tuple[str, int, str, str] | None:
    return conn.execute("SELECT store_id, rev, json_sha256, head FROM delegation_units_meta").fetchone()


def _rows(conn: sqlite3.Connection, path: Path, validate: Validate) -> Loaded:
    """The registry the rows hold; call it inside a transaction."""
    meta = _meta(conn)
    if meta is None:
        return {"records": {}}, None
    store_id, rev, _, head = meta
    cached = _CACHE.get(str(path))
    if cached is None or cached[0] != store_id or cached[1] > rev:
        cached = ("", -1, {"records": {}}, None)
    if cached[1] == rev:
        return cached[2], cached[3]
    changed = {rid: json.loads(body) for rid, body in conn.execute(
        "SELECT delegation_id, body FROM delegation_units WHERE rev > ?", (cached[1],))}
    records = {rid: changed[rid] if rid in changed else cached[2]["records"][rid]
               for (rid,) in conn.execute("SELECT delegation_id FROM delegation_units ORDER BY seq")}
    kept = [rid for rid in cached[2].get("_invalid_record_ids", []) if rid in records and rid not in changed]
    invalid, error = validate(changed)
    registry = {**json.loads(head), "records": records}
    if kept or invalid:
        registry["_invalid_record_ids"] = kept + invalid
    error = cached[3] if kept else error
    _CACHE[str(path)] = (store_id, rev, registry, error)
    return registry, error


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
        rev = meta[1] + 1 if meta else 1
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
        head = {key: value for key, value in registry.items() if key not in {"records", "_invalid_record_ids"}}
        conn.execute("INSERT OR REPLACE INTO delegation_units_meta VALUES (1, ?, ?, ?, ?)",
                     (meta[0] if meta else uuid.uuid4().hex, rev, _file_hash(path), json.dumps(head)))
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


def load(path: Path, read_json: Callable[[], Loaded], validate: Validate, *, locked: bool) -> Loaded:
    """The registry from the rows, brought up to the JSON file first when that is ahead. Without the lock nothing is
    written: the file, always at least as new, answers instead."""
    if not locked and not db_path(path).exists():
        return read_json()
    with _open(path) as conn:
        conn.execute("BEGIN")  # the hash and the rows of one commit
        try:
            meta, on_disk = _meta(conn), _file_hash(path)
            if meta is not None and on_disk in ("", meta[2]):
                return _rows(conn, path, validate)
        finally:
            conn.execute("ROLLBACK")
        loaded = read_json()
        if locked:
            count = len(_replace(conn, path, loaded[0], validate))
            logger.info("delegation_units_%s rows=%d path=%s", "repaired" if meta else "imported", count, path)
            store_id, rev, _, _ = _meta(conn) or ("", 0, "", "")
            _CACHE[str(path)] = (store_id, rev, *loaded)
        return loaded


def save(path: Path, registry: dict[str, Any], validate: Validate) -> None:
    """Write the changed rows after the JSON file. The file has the change already, so a failure here is logged and
    not raised: the hash no longer matches, and the next locked load repairs the rows."""
    try:
        with _open(path) as conn:
            _replace(conn, path, registry, validate)
    except (OSError, RegistryError):
        logger.warning("delegation_units_behind path=%s: repaired at the next open", path, exc_info=True)


def compare(path: Path, from_json: Loaded, validate: Validate) -> None:
    """``shadow``: log every unit whose row differs from the JSON file, and correct it. Never fails the read."""
    try:
        rows, records = load(path, lambda: from_json, validate, locked=True)[0]["records"], from_json[0]["records"]
        wrong = [rid for rid in {**rows, **records}
                 if rid not in rows or rid not in records or _differs(rows[rid], records[rid])]
        for rid in wrong:
            logger.warning("record_mismatch name=delegation_units key=%s", rid)
        if wrong:
            save(path, from_json[0], validate)
    except (OSError, RegistryError):
        logger.warning("delegation_units_shadow_failed path=%s", path, exc_info=True)


def full_record(path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """The full record behind an ``offloaded`` stub: its side file, or with ``on`` the copy beside the rows."""
    full = read_offloaded_record(path, record)
    if full is not None or "offloaded" not in record or mode(path) != "on":
        return full
    with _open(path) as conn:
        row = conn.execute("SELECT body FROM delegation_unit_bodies WHERE delegation_id = ? AND sha256 = ?",
                           (record.get("delegation_id"), record["offloaded"].get("sha256"))).fetchone()
    return parse_sidecar(row[0]) if row else None
