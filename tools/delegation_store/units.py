"""``delegation_units``: one row per background unit in ``<home>/state/delegation_units.db`` (ontology D3, slice D3-19).

``records.delegation_units`` of the profile that owns the registry: ``off`` never opens the database; ``shadow`` writes
the rows and compares them with the JSON file at every locked read; ``on`` reads the rows. The JSON file is written in
every mode and stays complete until D3-20.

The caller holds the registry lock and writes the JSON file FIRST, then the rows commit in one transaction. Both carry
one revision (``Stamp``), which grows with every write that reaches the rows. A process with the switch ``off``, also one
older than this module, leaves the file's stamp as it is, so the stamp says which rows the file was made from:

- same id, revision not below the rows': the file includes the rows' last write. What differs is newer in the file, and
  a unit it lacks was pruned (a crash or a failed commit between the two writes, an ``off`` process).
- anything else: an older copy, or a file started anew after the old one was lost. It replaces no row and removes none.
  ``on`` puts what only the rows have back into the file; ``shadow`` leaves the file alone and keeps those rows
  (``in_file = 0``) for ``on``.

``off`` must not raise the revision. It does not write the rows, so a higher number would claim that the file includes
rows it has never seen: an older copy that ``off`` processes write on from would overtake the rows, and the next ``on``
would delete the results only the rows have.

A file without a stamp beside rows it does not cover was started by older code or copied from before the rows. Nothing
says what it dropped, so ``on`` refuses it and ``shadow`` leaves both stores as they are.

The hash of the file only tells whether there is anything to compare. ``on``: a row that cannot be right makes the
database unreadable. ``shadow``: no fault here may slow or fail an operation; a damaged database is renamed and imported
again, unless it has writes the JSON file lacks: then it is left alone.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, NamedTuple

from tools.delegation_store.records import SCHEMA_VERSION, RegistryError
from tools.delegation_store.sidecars import parse_sidecar, read_offloaded_record, read_sidecar
from hermes_cli.record_switch import Mode, profile_mode
from hermes_cli.sqlite_util import is_busy_error, open_db, write_txn
from utils.gil import sha256_hex

logger = logging.getLogger(__name__)

#: A registry (shared: nothing in it may be changed) and the error a strict load of it raises.
Loaded = tuple[dict[str, Any], str | None]
Validate = Callable[[dict[str, Any]], tuple[list[str], str | None]]

#: ``PRAGMA user_version``. A database with a higher one belongs to newer code and is left alone.
DB_VERSION = 1
_FIELD = "{} GENERATED ALWAYS AS (CASE WHEN json_valid(body) THEN json_extract(body, '$.{}') END) VIRTUAL"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS delegation_units (
  seq INTEGER PRIMARY KEY,             -- registry order
  delegation_id TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL,                  -- the whole record; every generated column is read out of it
  sha256 TEXT NOT NULL,                -- of delegation_id and body: tells a row damaged later from a record imported damaged
  rev INTEGER NOT NULL,                -- delegation_units_meta.rev of the write that last changed it
  in_file INTEGER NOT NULL DEFAULT 1,  -- 0: newer than the JSON file's record, or the file lost the unit
  {_FIELD.format("state TEXT", "state")},
  {_FIELD.format("updated_at REAL", "updated_at")},
  {_FIELD.format("attempt_id TEXT", "attempt.attempt_id")},
  {_FIELD.format("generation INTEGER", "attempt.generation")},
  {_FIELD.format("owner_boot_id TEXT", "attempt.owner_boot_id")},
  {_FIELD.format("outbox_event_id TEXT", "outbox[#-1].event_id")},
  {_FIELD.format("delivery_state TEXT", "outbox[#-1].state")});
CREATE TABLE IF NOT EXISTS delegation_unit_bodies (   -- the full record of a unit whose row holds only previews
  delegation_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS delegation_units_pruned (  -- rows the registry dropped, for a person to look up; never read back
  delegation_id TEXT PRIMARY KEY, body TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS delegation_units_meta (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  store_id TEXT NOT NULL, rev INTEGER NOT NULL,   -- the Stamp
  json_sha256 TEXT NOT NULL,           -- of the JSON file that the rows with in_file = 1 equal
  units INTEGER NOT NULL,              -- how many rows there are
  head TEXT NOT NULL);                 -- the registry without its records
PRAGMA user_version = {DB_VERSION};
"""

#: How long ``shadow``, and a reader without the registry lock, waits for a database another connection has locked. A
#: state change opens it twice and each open can wait twice: four waits, 0.2 s in all.
SHORT_WAIT_MS = 50
LOCKED_WAIT_MS = 5000
#: The registry key of the JSON file's ``Stamp``: ``{"id": ..., "rev": ...}``.
STAMP = "rows_revision"
_NOT_HEAD = frozenset({"records", "_invalid_record_ids"})
#: Stands for a body that is not the one written. Equal to no record a JSON file can hold.
_UNREADABLE = object()

#: What this process has logged already: a fault nobody repairs is one line, not one per read.
_LOGGED: set[tuple[str, str]] = set()



class UnitsUnavailable(RegistryError, OSError):
    """The rows cannot be read or written. An ``OSError`` too, so the drain keeps a spilled result for its next tick
    as it does for a full disk, and never sets it aside."""


class DamagedDatabase(UnitsUnavailable):
    """What the database holds is wrong; a new one would work."""


class NewerDatabase(UnitsUnavailable):
    """Written by code newer than this."""


class Rules(NamedTuple):
    """What the registry knows about its records."""
    validate: Validate
    #: (the row's record, the JSON file's or None), when the file is not newer: the record to go on with; None when the
    #: unit was finished with.
    choose: Callable[[dict[str, Any], Any], dict[str, Any] | None]
    #: How long after its last change a dropped row stays in ``delegation_units_pruned``.
    keep_pruned_seconds: float


class JsonFile(NamedTuple):
    """The JSON file, for :func:`load` and :func:`compare`."""
    read: Callable[[], Loaded]
    write: Callable[[dict[str, Any]], dict[str, Any]]  # returns what the file now holds


class Stamp(NamedTuple):
    id: str
    rev: int

    def next(self) -> dict[str, Any]:
        return {"id": self.id, "rev": self.rev + 1}


@dataclass
class Turn:
    """One hold of the registry lock."""
    mode: Mode
    writes: bool = False
    #: The highest revision either store has had; None while the rows have not been read: the file keeps its stamp then.
    stamp: Stamp | None = None
    #: What the write at the end of this turn does for the rows: see ``_replace``, and the word for the log.
    lost: Collection[str] | None = None
    news: str = ""


class _Meta(NamedTuple):
    store_id: str
    rev: int
    json_sha256: str
    units: int
    head: str
    found: int  # how many rows there are now


class _Rows(NamedTuple):
    registry: dict[str, Any]   # of the rows the JSON file held when they were written
    error: str | None          # what a strict load of that registry raises
    lost: dict[str, Any]       # the records of the other rows


#: {database: (store_id, rev, rows)}: a load parses only the rows changed after ``rev``.
_CACHE: dict[str, tuple[str, int, _Rows]] = {}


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


def _stamp(registry: dict[str, Any]) -> Stamp:
    value = registry.get(STAMP)
    if isinstance(value, dict) and type(value.get("id")) is str and type(value.get("rev")) is int:
        if 0 <= value["rev"] < 2 ** 62:
            return Stamp(value["id"], value["rev"])
    return Stamp("", 0)


def _create(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > DB_VERSION:
        raise NewerDatabase(f"delegation units have schema version {version}, this code knows {DB_VERSION}")
    if version < DB_VERSION:
        conn.executescript(_SCHEMA)


def _is_damage(exc: Exception) -> bool:
    """False for a fault of the host (disk full, permissions, I/O), which a new database would meet too."""
    if not isinstance(exc, sqlite3.Error):
        return not isinstance(exc, (OSError, MemoryError))
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:  # raised by Python, not by SQLite
        return "decode to UTF-8" in str(exc)
    return code & 0xFF in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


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
    except RegistryError:  # already named, or the JSON file's own
        raise
    except Exception as exc:  # health: allow BLE001 -- a hand-edited row can raise anything; all of it is "unreadable"
        if is_busy_error(exc):
            raise TimeoutError(f"{db} is locked") from exc
        kind = DamagedDatabase if _is_damage(exc) else UnitsUnavailable
        raise kind(f"delegation units unreadable: {db}: {type(exc).__name__}: {exc}") from exc


def _set_aside(path: Path, why: Exception) -> None:
    """Rename a damaged database, replacing the one renamed before. The caller holds the registry lock."""
    db = db_path(path)
    for suffix in ("-wal", "-shm", "-journal", ""):  # the database last: a new one must never meet the old log
        source, target = db.with_name(db.name + suffix), db.with_name(f"{db.name}.unreadable{suffix}")
        target.unlink(missing_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.replace(source, target)
    _CACHE.pop(str(path), None)
    logger.warning("delegation_units_set_aside to=%s.unreadable, importing the JSON file again: %s", db, why)


def _file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


def _head(raw: Any) -> dict[str, Any]:
    head = json.loads(raw)
    version = head.get("schema_version") if type(head) is dict else None
    if type(version) is int and version > SCHEMA_VERSION:
        raise NewerDatabase(f"delegation units hold registry schema {version}, this code knows {SCHEMA_VERSION}")
    if version != SCHEMA_VERSION:
        raise ValueError("malformed metadata row")
    return head


def _meta(conn: sqlite3.Connection) -> _Meta | None:
    row = conn.execute("SELECT store_id, rev, json_sha256, units, head, (SELECT COUNT(*) FROM delegation_units)"
                       " FROM delegation_units_meta").fetchone()
    if row is None:
        if conn.execute("SELECT EXISTS (SELECT 1 FROM delegation_units)").fetchone()[0]:
            raise ValueError("rows without their metadata row")
        return None
    if not (type(row[0]) is str and type(row[1]) is int and 0 <= row[1] < 2 ** 62):
        raise ValueError("malformed metadata row")
    return _Meta(*row)


def _sha256(rid: str, body: str) -> str:
    return sha256_hex(f"{rid}\n{body}".encode())


def _record(rid: Any, body: Any, sha256: Any) -> Any:
    return json.loads(body) if type(body) is str and _sha256(rid, body) == sha256 else _UNREADABLE


def _rows(conn: sqlite3.Connection, path: Path, validate: Validate) -> _Rows:
    """What the rows hold; call it inside a transaction."""
    meta = _meta(conn)
    if meta is None:
        return _Rows({"records": {}}, None, {})
    store_id, rev, cached = _CACHE.get(str(path), ("", 0, None))
    if cached is None or store_id != meta.store_id or rev > meta.rev:
        rev, cached = -2 ** 63, _Rows({"records": {}}, None, {})
    if rev == meta.rev and meta.found == meta.units:
        return cached
    head = _head(meta.head)
    changed = {rid: _record(rid, body, sha256) for rid, body, sha256 in conn.execute(
        "SELECT delegation_id, body, sha256 FROM delegation_units WHERE rev > ?", (rev,))}
    known = {**cached.registry["records"], **cached.lost, **changed}
    records: dict[str, Any] = {}
    lost: dict[str, Any] = {}
    for rid, in_file in conn.execute("SELECT delegation_id, in_file FROM delegation_units ORDER BY seq"):
        {1: records, 0: lost}[in_file][rid] = known[rid]
    kept = [rid for rid in cached.registry.get("_invalid_record_ids", []) if rid in records and rid not in changed]
    invalid, error = validate({rid: record for rid, record in changed.items() if rid in records})
    registry = {**{key: value for key, value in head.items() if key not in _NOT_HEAD}, "records": records}
    if kept or invalid:
        registry["_invalid_record_ids"] = kept + invalid
    rows = _Rows(registry, cached.error if kept else error, lost)
    if len(records) + len(lost) == meta.units and not any(record is _UNREADABLE for record in known.values()):
        _CACHE[str(path)] = (meta.store_id, meta.rev, rows)  # damage is read again each time: a repair changes no revision
    return rows


def _check(rows: _Rows, meta: _Meta) -> None:
    """Raise when a row was damaged after it was written: a reader would take a live unit for a missing or invalid one."""
    every = {**rows.registry["records"], **rows.lost}
    bad = [rid for rid, record in every.items() if record is _UNREADABLE]
    if bad or len(every) != meta.units:
        raise ValueError(f"{len(every)} rows of {meta.units}, damaged: {bad[:5]}")


def _differs(old: Any, new: Any) -> bool:
    if old is new:
        return False
    if isinstance(old, dict) and isinstance(new, dict) and old.get("integrity") != new.get("integrity"):
        return True  # also tells True from 1, which compare equal
    return old != new


def _newer_rows(path: Path, rows: _Rows, meta: _Meta | None, registry: dict[str, Any], rules: Rules) -> dict[str, Any]:
    """The records that ``registry``, read from the JSON file, must take from the rows."""
    if meta is None:
        return {}
    stamp, candidates = _stamp(registry), rows.lost
    if stamp.id != meta.store_id or stamp.rev < meta.rev:
        _check(rows, meta)
        candidates = {**rows.registry["records"], **rows.lost}
    newer = {}
    for rid, record in candidates.items():
        in_file = registry["records"].get(rid)
        if not _differs(in_file, record):
            continue
        if record is not _UNREADABLE and rules.validate({rid: record})[0] and rid in registry["records"]:
            if not rules.validate({rid: in_file})[0]:
                continue  # the damage came with an import, and the file has been repaired
        if record is _UNREADABLE or rules.validate({rid: record})[0]:
            raise ValueError(f"the row of {rid} is damaged and the JSON file has no newer record")
        chosen = rules.choose(record, in_file)
        if chosen is not None and chosen is not in_file:
            newer[rid] = chosen
    if newer and not stamp.id and path.exists():
        raise UnitsUnavailable(
            f"{path} has no {STAMP}: code older than the rows started it anew, or it is a copy from before them. Set "
            f"records.delegation_units to 'off' to go on with this file, or move this file away to go on with "
            f"{db_path(path).name}. Rows it lacks or has older: {sorted(newer)[:5]}")
    return newer


def stamp_new_file(path: Path, registry: dict[str, Any]) -> None:
    """Mark a file that this process starts anew beside existing rows, whatever its switch: not the file they equal."""
    if STAMP not in registry and not path.exists() and db_path(path).exists():
        registry[STAMP] = {"id": uuid.uuid4().hex, "rev": 0}


def _replace(conn: sqlite3.Connection, path: Path, registry: dict[str, Any], rules: Rules,
             lost: Collection[str] | None = None) -> list[str]:
    """Make the rows equal ``registry``, which the JSON file already holds; returns the ids written or deleted.
    ``lost``: the ids whose rows stay as they are, beside the file. None: the same ones as before."""
    with write_txn(conn):
        rows, stamp = _rows(conn, path, rules.validate), _stamp(registry)
        old, records = rows.registry["records"], registry["records"]
        lost = rows.lost.keys() if lost is None else {rid for rid in lost if rid in old or rid in rows.lost}
        changed = [rid for rid, record in records.items()
                   if rid not in lost and (rid not in old or _differs(old[rid], record))]
        for rid in changed:
            body = json.dumps(records[rid], separators=(",", ":"))
            conn.execute("INSERT INTO delegation_units (delegation_id, body, sha256, rev) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT (delegation_id) DO UPDATE SET body = excluded.body, sha256 = excluded.sha256, "
                         "rev = excluded.rev, in_file = 1", (rid, body, _sha256(rid, body), stamp.rev))
            _keep_body(conn, path, rid, records[rid])
        gone = [rid for rid in (*old, *rows.lost) if rid not in records and rid not in lost]
        for rid in gone:
            conn.execute("INSERT OR REPLACE INTO delegation_units_pruned SELECT delegation_id, body, "
                         "COALESCE(CAST(updated_at AS REAL), ?) FROM delegation_units WHERE delegation_id = ?",
                         (time.time(), rid))
            conn.execute("DELETE FROM delegation_units WHERE delegation_id = ?", (rid,))
            conn.execute("DELETE FROM delegation_unit_bodies WHERE delegation_id = ?", (rid,))
        conn.execute("DELETE FROM delegation_units_pruned WHERE updated_at < ?", (time.time() - rules.keep_pruned_seconds,))
        head = {key: value for key, value in registry.items() if key not in _NOT_HEAD}
        conn.execute("INSERT OR REPLACE INTO delegation_units_meta VALUES (1, ?, ?, ?, "
                     "(SELECT COUNT(*) FROM delegation_units), ?)", (*stamp, _file_hash(path), json.dumps(head)))
    return changed + gone


def _mark_lost(conn: sqlite3.Connection, lost: Collection[str]) -> None:
    """Commit that the JSON file lacks these rows BEFORE it is written with a stamp that says it includes them all: a
    process killed after that write would else leave them looking pruned."""
    with write_txn(conn):
        for rid in lost:
            conn.execute("UPDATE delegation_units SET in_file = 0 WHERE delegation_id = ?", (rid,))
            logger.warning("delegation_unit_kept delegation_id=%s: the JSON file lost it or has an older record", rid)
        conn.execute("UPDATE delegation_units_meta SET rev = rev + 1, json_sha256 = ''")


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


def _bring_together(conn: sqlite3.Connection, path: Path, file: JsonFile, rules: Rules, turn: Turn, meta: _Meta | None,
                    rows: _Rows, loaded: Loaded, lost: Collection[str]) -> Loaded:
    """Write the registry ``loaded`` to both stores under a revision neither has had: at the end of a turn that writes,
    else now."""
    registry = loaded[0]
    stamp, newly_lost = _stamp(registry), set(lost) - rows.lost.keys()
    if newly_lost:
        _mark_lost(conn, newly_lost)
    if meta is not None:
        stamp = Stamp(meta.store_id, max(meta.rev, stamp.rev if stamp.id == meta.store_id else 0) + bool(newly_lost))
    elif not stamp.id:
        stamp = Stamp(uuid.uuid4().hex, 0)
    news = "repaired" if meta else "imported"
    if turn.writes:
        turn.stamp, turn.lost, turn.news = stamp, lost, news
        return loaded
    loaded = file.write({**registry, STAMP: stamp.next()}), loaded[1]
    count = len(_replace(conn, path, loaded[0], rules, lost))
    logger.info("delegation_units_%s rows=%d path=%s", news, count, path)
    turn.stamp = _stamp(loaded[0])
    after = _meta(conn)
    if after is not None and not lost:
        _CACHE[str(path)] = (after.store_id, after.rev, _Rows(*loaded, {}))
    return loaded


def load(path: Path, file: JsonFile, rules: Rules, turn: Turn | None) -> Loaded:
    """``on``: the registry from the rows, with both stores brought together first. Without the lock (no ``turn``)
    nothing is written, and the file answers while the database is locked."""
    if turn is None and not db_path(path).exists():
        return file.read()
    try:
        with _open(path, LOCKED_WAIT_MS if turn else SHORT_WAIT_MS) as conn:
            return _load(conn, path, file, rules, turn)
    except TimeoutError as exc:
        if turn:
            raise
        if not path.exists():
            raise UnitsUnavailable(str(exc)) from exc
        return file.read()


def _load(conn: sqlite3.Connection, path: Path, file: JsonFile, rules: Rules, turn: Turn | None) -> Loaded:
    meta, rows, on_disk = _read(conn, path, rules)
    if meta is not None and on_disk == meta.json_sha256 and not rows.lost:
        _check(rows, meta)
        if turn:
            turn.stamp = Stamp(meta.store_id, meta.rev)
        return rows.registry, rows.error
    registry, error = file.read()
    newer = _newer_rows(path, rows, meta, registry, rules)
    if meta is not None and not on_disk:  # the rows are all there is, settled units included
        newer = {**rows.registry["records"], **newer}
        registry = {**rows.registry, **registry}
    if newer:
        registry = {**registry, "records": {**newer, **registry["records"], **newer}}
    if turn is None:
        return registry, error
    loaded = _bring_together(conn, path, file, rules, turn, meta, rows, (registry, error), ())
    if newer:
        logger.warning("delegation_units_file_rebuilt units=%d path=%s", len(newer), path)
        for rid, record in newer.items():
            state = {**rows.registry["records"], **rows.lost}[rid].get("state")
            if record.get("state") != state:
                logger.warning("delegation_unit_set_aside delegation_id=%s state=%s: the JSON file had lost it long ago; "
                               "not run again, a late result is still delivered", rid, state)
    return loaded


def _read(conn: sqlite3.Connection, path: Path, rules: Rules) -> tuple[_Meta | None, _Rows, str]:
    conn.execute("BEGIN")  # the hash and the rows of one commit
    try:
        return _meta(conn), _rows(conn, path, rules.validate), _file_hash(path)
    finally:
        conn.execute("ROLLBACK")


def save(path: Path, registry: dict[str, Any], rules: Rules, turn: Turn) -> None:
    """Write the changed rows after the JSON file. The file has the change already, so a failure here is logged and not
    raised: the file's revision is higher, and the next locked load repairs the rows."""
    if turn.stamp is None:  # ``off``; ``shadow``, and the rows could not be read: said by ``compare``
        return

    def work(conn: sqlite3.Connection) -> None:
        count = len(_replace(conn, path, registry, rules, turn.lost))
        if turn.news:
            logger.info("delegation_units_%s rows=%d path=%s", turn.news, count, path)
    try:
        if turn.mode == "shadow":
            _in_shadow(path, work, lambda: registry)
        else:
            with _open(path, LOCKED_WAIT_MS) as conn:
                work(conn)
    except TimeoutError as exc:
        logger.warning("delegation_units_skipped: %s; the next write repairs the rows", exc)
    except (OSError, RegistryError):
        logger.warning("delegation_units_behind path=%s: repaired at the next open", path, exc_info=True)


def _has_more_than(path: Path, registry: dict[str, Any]) -> bool:
    """Whether a damaged database has, as far as it can still be read, writes that the JSON file ``registry`` lacks."""
    try:
        with contextlib.closing(sqlite3.connect(db_path(path), timeout=SHORT_WAIT_MS / 1000)) as conn:
            meta, stamp = _meta(conn), _stamp(registry)
            lost = conn.execute("SELECT EXISTS (SELECT 1 FROM delegation_units WHERE in_file = 0)").fetchone()[0]
    except (sqlite3.Error, ValueError):
        return False
    return meta is not None and bool(lost or stamp.id != meta.store_id or stamp.rev < meta.rev)


def _in_shadow(path: Path, work: Callable[[sqlite3.Connection], object], registry: Callable[[], dict[str, Any]]) -> None:
    """``work`` on the database, on a new one when this one is damaged and ``registry``, the JSON file's, has all it had.
    Raises only ``TimeoutError``."""
    try:
        try:
            with _open(path, SHORT_WAIT_MS) as conn:
                work(conn)
        except DamagedDatabase as exc:
            if _has_more_than(path, registry()):
                raise DamagedDatabase(f"{exc}; left alone, the JSON file lacks some of what it has") from exc
            _set_aside(path, exc)
            with _open(path, SHORT_WAIT_MS) as conn:
                work(conn)
    except TimeoutError:
        raise
    except (OSError, RegistryError) as exc:
        if _first_time(path, str(exc)):
            logger.warning("delegation_units_shadow_failed path=%s", path, exc_info=True)


def compare(path: Path, file: JsonFile, rules: Rules, turn: Turn) -> None:
    """``shadow``: log every unit whose row differs from the JSON file, and correct it. Never fails the read."""
    def work(conn: sqlite3.Connection) -> None:
        meta, rows, on_disk = _read(conn, path, rules)
        loaded = file.read()
        registry, records = loaded[0], rows.registry["records"]
        wrong = [] if meta is None or on_disk != meta.json_sha256 else [
            rid for rid in {**records, **registry["records"]} if rid not in rows.lost
            and (rid not in records or rid not in registry["records"] or _differs(records[rid], registry["records"][rid]))]
        for rid in wrong:
            if _first_time(path, f"record {rid}"):
                logger.warning("record_mismatch name=delegation_units key=%s", rid)
        lost = _newer_rows(path, rows, meta, registry, rules)
        if meta is not None and on_disk == meta.json_sha256 and not wrong and lost.keys() == rows.lost.keys():
            turn.stamp = Stamp(meta.store_id, meta.rev)
            return
        _bring_together(conn, path, file, rules, turn, meta, rows, loaded, lost)

    try:
        _in_shadow(path, work, lambda: file.read()[0])
    except TimeoutError as exc:
        logger.warning("delegation_units_skipped: %s; the next write repairs the rows", exc)


def lost_unit(path: Path, delegation_id: str, registry: dict[str, Any], rules: Rules) -> dict[str, Any] | None:
    """The rows' record of a unit that ``registry``, the JSON file's, has lost, and which file still counts as one that
    lost it (:func:`still_lost`); None without one: a file made from the row dropped the unit, finished with.
    Raises while the database cannot tell."""
    if delegation_id in registry["records"] or not db_path(path).exists():
        return None
    with _open(path, SHORT_WAIT_MS) as conn:
        conn.execute("BEGIN")
        meta = _meta(conn)
        row = conn.execute("SELECT body, sha256, in_file FROM delegation_units WHERE delegation_id = ?",
                           (delegation_id,)).fetchone()
        conn.execute("ROLLBACK")
        if meta is None or row is None:
            return None
        stamp, rev = _stamp(registry), meta.rev
        if row[2] == 0:  # the file of this very revision is known to lack it: only a later one can have had it
            rev = max(rev, stamp.rev if stamp.id == meta.store_id else 0) + 1
        lost = {"record": _record(delegation_id, *row[:2]), "id": meta.store_id, "rev": rev}
        if still_lost(registry, lost) is None:
            return None
        if lost["record"] is _UNREADABLE or rules.validate({delegation_id: lost["record"]})[0]:
            raise ValueError(f"the row of {delegation_id} is damaged")
    return lost


def still_lost(registry: dict[str, Any], lost: dict[str, Any] | None) -> dict[str, Any] | None:
    """The record of ``lost`` (:func:`lost_unit`) for a ``registry`` without the unit; None when that registry comes
    from a file that had the unit: it was cancelled or delivered there, and dropped."""
    if lost is None:
        return None
    stamp = _stamp(registry)
    return None if stamp.id == lost["id"] and stamp.rev >= lost["rev"] else lost["record"]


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
