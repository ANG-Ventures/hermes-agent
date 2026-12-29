"""``delegation_units``: one row per background unit in ``<home>/state/delegation_units.db`` (ontology D3).

The database is the only store of the registry (slice D3-20). The caller holds the registry lock for every write; a write
is one transaction, which raises the revision in ``delegation_units_meta``.

``async-delegations.json`` was the store before. No code here writes it. Wherever one lies, the next locked load takes in
what it has and renames it (:func:`_retire`): the last file of a profile from before the rows, or one that a process of
older code, still running after the deploy, wrote beside them. Older code stamped the file with the revision (``STAMP``)
of the rows it was made from, and that decides which record is newer:

- same id, revision not below the rows': the file includes the rows' last write, except the units that the stamp names
  as lacking (``lacks``). What differs is newer in the file (a crash between the two writes), and any other unit it
  lacks was pruned.
- anything else: an older copy, or a file started anew. It replaces no row and removes none, except that an end only the
  file has is taken.
- no stamp, and the rows hold something the file lacks: nothing says what it dropped. The load raises, and a person
  moves one of the two away.

A record that is damaged in the file is never newer than an intact row. A new database gets an id of its own, also when
it is imported from a stamped file: the revisions after a restored copy are not those a process has read before.

Only a holder of the registry lock lets SQLite open the database (``_open``). Everyone else reads a copy (``_copy``):
SQLite takes locks also to read, to open and to close, and a process stopped with one of them would keep the next writer
waiting inside the registry lock.

A row that is not what was written makes the whole database unreadable: a reader would else take a live unit for a missing
one.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import marshal
import os
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple

from tools.delegation_store.records import SCHEMA_VERSION, RegistryError
from tools.delegation_store.sidecars import parse_sidecar, read_offloaded_record, read_sidecar
from hermes_cli.sqlite_util import is_busy_error, open_db, write_txn
from utils.gil import sha256_hex

logger = logging.getLogger(__name__)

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
  in_file INTEGER NOT NULL DEFAULT 1,  -- 0: older code set the row beside a JSON file that lacked it; the next import takes it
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
  json_sha256 TEXT NOT NULL,           -- ``_IMPORTED`` and the hash of the last JSON file taken in (older code: the bare hash)
  units INTEGER NOT NULL,              -- how many rows there are
  head TEXT NOT NULL);                 -- the registry without its records
PRAGMA user_version = {DB_VERSION};
"""

LOCKED_WAIT_MS = 5000
#: How long a reader without the registry lock lets a writer finish before it reads the last commit beside its log.
LOG_WAIT_MS = 50
#: The registry key of the revision it was read at, ``{"id": ..., "rev": ...}``; in a JSON file, of the rows it was made from.
STAMP = "rows_revision"
#: The stamps the registry had before each import into a new database, the last one first.
STAMPS_BEFORE = "rows_revisions_before"
#: Before the hash in ``json_sha256``: code from before D3-20, after a revert, then never takes the rows for a copy of the
#: file it finds, or of a missing one, and writes the file again from the rows.
_IMPORTED = "imported:"
_NOT_HEAD = frozenset({"records", "_invalid_record_ids", STAMP})
#: Stands for a body that is not the one written. Equal to no record.
_UNREADABLE = object()


class UnitsUnavailable(RegistryError, OSError):
    """The rows cannot be read or written. An ``OSError`` too, so the drain keeps a spilled result for its next tick
    as it does for a full disk, and never sets it aside."""


class Rules(NamedTuple):
    """What the registry knows about its records."""
    #: The bytes of a JSON file: its registry, and the error a strict load of it raises.
    parse: Callable[[bytes], tuple[dict[str, Any], str | None]]
    validate: Callable[[dict[str, Any]], tuple[list[str], str | None]]
    #: (the row's record, the JSON file's or None), when the file is not newer: the record to go on with; None when the
    #: unit was finished with.
    choose: Callable[[dict[str, Any], Any], dict[str, Any] | None]
    #: (the row's record, the file's damaged one), when the file is as new as the rows: the record to go on with.
    rescue: Callable[[dict[str, Any], Any], dict[str, Any]]
    checksum: Callable[[dict[str, Any]], str]
    #: How long after its last change a dropped row stays in ``delegation_units_pruned``.
    keep_pruned_seconds: float


class Loaded(NamedTuple):
    registry: dict[str, Any]   # shared: nothing in it may be changed
    error: str | None          # what a strict load of it raises


class _Stamp(NamedTuple):
    id: str
    rev: int
    lacks: tuple[str, ...] = ()  # units of the rows that the file did not have, or had only damaged or older


class _Meta(NamedTuple):
    store_id: str
    rev: int
    json_sha256: str
    units: int
    head: str
    found: int  # how many rows there are now


class _Rows(NamedTuple):
    registry: dict[str, Any]   # of the rows with in_file = 1
    error: str | None          # what a strict load of that registry raises
    lost: dict[str, Any]       # the records of the other rows


#: {database: (store_id, rev, rows)}: a load parses only the rows changed after ``rev``.
_CACHE: dict[str, tuple[str, int, _Rows]] = {}


def db_path(path: Path) -> Path:
    return path.with_name("delegation_units.db")


def has_registry(path: Path) -> bool:
    return path.exists() or db_path(path).exists()


def _parse_stamp(value: Any) -> _Stamp:
    if isinstance(value, dict) and type(value.get("id")) is str and type(value.get("rev")) is int:
        if 0 <= value["rev"] < 2 ** 62:
            lacks = value.get("lacks")
            return _Stamp(value["id"], value["rev"], tuple(map(str, lacks)) if isinstance(lacks, list) else ())
    return _Stamp("", 0)


def _stamp(registry: dict[str, Any]) -> _Stamp:
    return _parse_stamp(registry.get(STAMP))


def _stamps_before(registry: dict[str, Any]) -> list[Any]:
    value = registry.get(STAMPS_BEFORE)
    return value if isinstance(value, list) else []


def _create(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > DB_VERSION:
        raise UnitsUnavailable(f"delegation units have schema version {version}, this code knows {DB_VERSION}")
    if version < DB_VERSION:
        conn.executescript(_SCHEMA)


@contextlib.contextmanager
def _open(path: Path) -> Iterator[sqlite3.Connection]:
    """The database itself, for a holder of the registry lock."""
    db = db_path(path)
    with _named_errors(db):
        with contextlib.suppress(FileExistsError):  # SQLite would create it with the umask's mode
            os.close(os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        with contextlib.closing(open_db(db, db_label=db.name, row_factory=None, busy_timeout_ms=LOCKED_WAIT_MS,
                                        synchronous_full=True,  # a finished result's only other copy is deleted next
                                        initialize=_create)) as conn:
            conn.isolation_level = None  # explicit transactions only
            yield conn


def _still(db: Path, *, with_logs: bool) -> dict[str, bytes] | None:
    """The database file and the logs beside it that have content, by suffix; None while one of them changes, and without
    ``with_logs`` also while there is a log: a writer is at work, or was killed. Every connection of ours is closed after
    use, so without a log the last commit is in the one file."""
    def logs() -> dict[str, bytes]:
        found = {suffix: _file_bytes(db.with_name(db.name + suffix)) for suffix in ("-wal", "-journal")}
        return {suffix: raw for suffix, raw in found.items() if raw}
    raw, beside = db.read_bytes(), logs()
    if beside and not with_logs or raw != db.read_bytes() or beside != logs():
        return None
    return {"": raw, **beside}


@contextlib.contextmanager
def _copy(path: Path) -> Iterator[sqlite3.Connection]:
    """The rows as last committed, for a caller without the registry lock: it takes no lock of the database.

    In memory, unless a writer that was stopped or killed left its log: SQLite then recovers a private copy of both, for
    there is no other store to answer from."""
    db, started = db_path(path), time.monotonic()
    with _named_errors(db), contextlib.ExitStack() as cleanup:
        while (files := _still(db, with_logs=time.monotonic() - started >= LOG_WAIT_MS / 1000)) is None:
            if time.monotonic() - started >= LOCKED_WAIT_MS / 1000:
                raise TimeoutError(f"{db} is being written")
            time.sleep(0.005)
        if len(files) == 1:
            conn = cleanup.enter_context(contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)))
            raw = bytearray(files[""])
            if raw[18:20] == b"\2\2":  # its header says WAL, which a database in memory cannot be
                raw[18:20] = b"\1\1"
            if raw:
                conn.deserialize(raw)
        else:
            folder = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="delegation-units-")))
            for suffix, content in files.items():
                (folder / f"{db.name}{suffix}").write_bytes(content)
            conn = cleanup.enter_context(contextlib.closing(sqlite3.connect(folder / db.name, isolation_level=None)))
        _create(conn)
        yield conn


@contextlib.contextmanager
def _named_errors(db: Path) -> Iterator[None]:
    try:
        yield
    except (RegistryError, TimeoutError):  # already named, or the JSON file's own
        raise
    except Exception as exc:  # health: allow BLE001 -- a hand-edited row can raise anything; all of it is "unreadable"
        if is_busy_error(exc):
            raise TimeoutError(f"{db} is locked") from exc
        raise UnitsUnavailable(f"delegation units unreadable: {db}: {type(exc).__name__}: {exc}") from exc


def _file_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _head(raw: Any) -> dict[str, Any]:
    head = json.loads(raw)
    version = head.get("schema_version") if type(head) is dict else None
    if type(version) is int and version > SCHEMA_VERSION:
        raise UnitsUnavailable(f"delegation units hold registry schema {version}, this code knows {SCHEMA_VERSION}")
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


def _rows(conn: sqlite3.Connection, path: Path, validate: Callable[[dict[str, Any]], tuple[list[str], str | None]]) -> _Rows:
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
    registry = {**{key: value for key, value in head.items() if key not in _NOT_HEAD},
                STAMP: {"id": meta.store_id, "rev": meta.rev}, "records": records}
    if kept or invalid:
        registry["_invalid_record_ids"] = kept + invalid
    rows = _Rows(registry, cached.error if kept else error, lost)
    if len(records) + len(lost) == meta.units and not any(record is _UNREADABLE for record in known.values()):
        _CACHE[str(path)] = (meta.store_id, meta.rev, rows)  # damage is read again each time: a repair changes no revision
    return rows


def _check(rows: _Rows, meta: _Meta | None) -> None:
    """Raise when a row was damaged after it was written: a reader would take a live unit for a missing or invalid one."""
    every = {**rows.registry["records"], **rows.lost}
    bad = [rid for rid, record in every.items() if record is _UNREADABLE]
    if meta is None or bad or len(every) != meta.units:
        raise ValueError(f"{len(every)} rows of {meta and meta.units}, damaged: {bad[:5]}")


def _differs(old: Any, new: Any) -> bool:
    """Compared as they are stored: ``True`` is not ``1``. One record at a time, so other threads get their turn."""
    if old is new:
        return False
    try:
        return marshal.dumps(old, 2) != marshal.dumps(new, 2)  # version 2: no reference counts in the bytes
    except ValueError:
        return True  # ``_UNREADABLE``, or a value that is not JSON, which the write of the row refuses


def _newer_rows(path: Path, rows: _Rows, meta: _Meta | None, registry: dict[str, Any], rules: Rules) -> dict[str, Any]:
    """The records that ``registry``, read from the JSON file, must take from the rows."""
    if meta is None:
        return {}
    every, in_file = {**rows.registry["records"], **rows.lost}, registry["records"]
    damaged = set(registry.get("_invalid_record_ids", ()))  # in the file: never better than an intact row
    stamp = _stamp(registry)
    older = stamp.id != meta.store_id or stamp.rev < meta.rev
    if older:
        _check(rows, meta)
        candidates = every
    else:
        candidates = {rid: record for rid, record in every.items()
                      if rid in damaged or rid in rows.lost and rid in stamp.lacks}
    newer = {}
    for rid, record in candidates.items():
        if not _differs(in_file.get(rid), record):
            continue
        if record is _UNREADABLE or rules.validate({rid: record})[0]:
            if record is not _UNREADABLE and rid in in_file and rid not in damaged:
                continue  # the damage came with an import, and the file has been repaired
            raise ValueError(f"the row of {rid} is damaged and the JSON file has no newer record")
        if rid not in damaged:
            chosen = rules.choose(record, in_file.get(rid))
        else:  # with a file as new as the rows, the unit may have ended there before the damage
            chosen = record if older else rules.rescue(record, in_file[rid])
        if chosen is not None and chosen is not in_file.get(rid):
            newer[rid] = chosen
    if newer and not stamp.id and path.exists():
        raise UnitsUnavailable(
            f"{path} has no {STAMP}: code older than the rows started it anew, or it is a copy from before them. Move "
            f"this file away to go on with {db_path(path).name}, or move that database away to go on with this file. "
            f"Rows it lacks or has older: {sorted(newer)[:5]}")
    return newer


def _import(conn: sqlite3.Connection, path: Path, raw: bytes | None, meta: _Meta | None, rows: _Rows,
            registry: dict[str, Any], keep_pruned_seconds: float) -> int:
    """Make the rows equal ``registry``; returns how many were written or deleted."""
    old, records = {**rows.registry["records"], **rows.lost}, registry["records"]
    changed = {rid: record for rid, record in records.items() if rid not in old or _differs(old[rid], record)}
    gone = [rid for rid in old if rid not in records]
    rev, stamp = meta.rev if meta else 0, _stamp(registry)
    if meta is None or stamp.id == meta.store_id:  # above every revision either store has had
        rev = max(rev, stamp.rev)
    if meta is None and stamp.id:  # the rows get an id of their own; a held result knows the unit by this one
        registry = {**registry, STAMPS_BEFORE: [registry[STAMP], *_stamps_before(registry)][:5]}
    with write_txn(conn):
        conn.execute("UPDATE delegation_units SET in_file = 1 WHERE in_file = 0")
        _write(conn, path, changed={rid: (record, _body(record)) for rid, record in changed.items()}, gone=gone,
               head=registry, store_id=meta.store_id if meta else uuid.uuid4().hex, rev=rev + 1,
               imported=_IMPORTED + hashlib.sha256(raw or b"").hexdigest(), keep_pruned_seconds=keep_pruned_seconds)
    return len(changed) + len(gone)


def _body(record: Any) -> str:
    return json.dumps(record, separators=(",", ":"))


def _write(conn: sqlite3.Connection, path: Path, *, changed: Mapping[str, tuple[Any, str]], gone: Iterable[str],
           head: dict[str, Any], store_id: str, rev: int, imported: str, keep_pruned_seconds: float) -> None:
    """Inside a transaction: the rows to write (record and body) and to drop, and the new revision."""
    for rid, (record, body) in changed.items():
        conn.execute("INSERT INTO delegation_units (delegation_id, body, sha256, rev) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT (delegation_id) DO UPDATE SET body = excluded.body, sha256 = excluded.sha256, "
                     "rev = excluded.rev, in_file = 1", (rid, body, _sha256(rid, body), rev))
        _keep_body(conn, path, rid, record)
    for rid in gone:
        conn.execute("INSERT OR REPLACE INTO delegation_units_pruned SELECT delegation_id, body, "
                     "COALESCE(CAST(updated_at AS REAL), ?) FROM delegation_units WHERE delegation_id = ?",
                     (time.time(), rid))
        conn.execute("DELETE FROM delegation_units WHERE delegation_id = ?", (rid,))
        conn.execute("DELETE FROM delegation_unit_bodies WHERE delegation_id = ?", (rid,))
    conn.execute("DELETE FROM delegation_units_pruned WHERE updated_at < ?", (time.time() - keep_pruned_seconds,))
    kept = {"schema_version": SCHEMA_VERSION, **{key: value for key, value in head.items() if key not in _NOT_HEAD}}
    conn.execute("INSERT OR REPLACE INTO delegation_units_meta VALUES (1, ?, ?, ?, "
                 "(SELECT COUNT(*) FROM delegation_units), ?)", (store_id, rev, imported, json.dumps(kept)))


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


def load(path: Path, rules: Rules, *, locked: bool) -> Loaded:
    """The registry. ``locked``: the caller holds the registry lock, so a JSON file is imported and renamed; without it
    nothing is written, and the answer is what that import would give."""
    raw = _file_bytes(path)  # before the rows: an import between the two reads is then in the rows
    if not db_path(path).exists() and (raw is None or not locked):
        return Loaded(*rules.parse(raw)) if raw is not None else _empty()
    with _open(path) if locked else _copy(path) as conn:
        meta, rows = _read(conn, path, rules)
        if meta is None and raw is None:
            return _empty()
        sha256 = hashlib.sha256(raw).hexdigest() if raw is not None else ""
        if meta is None or rows.lost or (raw is not None and meta.json_sha256 not in (sha256, _IMPORTED + sha256)):
            merged = _merged(path, raw, meta, rows, rules)
            if not locked:
                invalid, error = rules.validate(merged["records"])
                return Loaded({**merged, "_invalid_record_ids": invalid} if invalid else merged, error)
            count = _import(conn, path, raw, meta, rows, merged, rules.keep_pruned_seconds)
            logger.info("delegation_units_imported rows=%d of=%d path=%s", count, len(merged["records"]), path)
            meta, rows = _read(conn, path, rules)
        _check(rows, meta)
    if locked and raw is not None:
        _retire(path)
    return Loaded(rows.registry, rows.error)


def _empty() -> Loaded:
    return Loaded({"schema_version": SCHEMA_VERSION, "updated_at": 0.0, "records": {}}, None)


def _read(conn: sqlite3.Connection, path: Path, rules: Rules) -> tuple[_Meta | None, _Rows]:
    conn.execute("BEGIN")  # the metadata and the rows of one commit
    try:
        return _meta(conn), _rows(conn, path, rules.validate)
    finally:
        conn.execute("ROLLBACK")


def _merged(path: Path, raw: bytes | None, meta: _Meta | None, rows: _Rows, rules: Rules) -> dict[str, Any]:
    """What the JSON file ``raw`` and the rows hold together. Its quarantine marks are the file's: validate it again."""
    registry = rules.parse(raw)[0] if raw is not None else {"records": {}}
    newer = _newer_rows(path, rows, meta, registry, rules)
    for rid, record in newer.items():
        was = {**rows.registry["records"], **rows.lost}[rid].get("state")
        if record.get("state") != was:
            record["integrity"] = rules.checksum(record)
            logger.warning("delegation_unit_set_aside delegation_id=%s state=%s: it may have ended since; "
                           "not run again, a late result is still delivered", rid, was)
    if raw is None:  # the rows are all there is, settled units included
        registry, newer = {**rows.registry, "records": {}}, {**rows.registry["records"], **newer}
    registry = {**registry, "records": {**newer, **registry["records"], **newer}}
    registry.pop("_invalid_record_ids", None)
    return registry


def _retire(path: Path) -> None:
    """Rename a JSON file whose records are committed. Its side files keep their names: its records name them."""
    stem = f"{path.name}.imported-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    target, n = path.with_name(stem), 1
    while target.exists():
        target, n = path.with_name(f"{stem}.{n}"), n + 1
    try:
        os.replace(path, target)
    except OSError:  # its hash is in the metadata: the next load only tries this again
        logger.warning("delegation_units_file_not_renamed path=%s", path, exc_info=True)
        return
    logger.info("delegation_units_file_retired path=%s to=%s", path, target.name)


def save(path: Path, registry: dict[str, Any], base: Loaded, rules: Rules) -> None:
    """Commit what the caller changed in its copy of ``base``, loaded in this same hold of the registry lock. Raises when
    the rows were not written."""
    old, quarantined = base.registry["records"], set(registry.get("_invalid_record_ids", ()))
    changed = {}
    for rid, record in registry["records"].items():
        if rid in old and not _differs(old[rid], record):
            continue
        if isinstance(record, dict) and str(rid) not in quarantined:
            record["integrity"] = rules.checksum(record)
        changed[rid] = (record, _body(record))
    store_id, rev, _ = _stamp(base.registry)
    with _open(path) as conn, write_txn(conn):
        meta = _meta(conn)
        if (meta.store_id, meta.rev) != (store_id, rev) if meta else store_id:
            raise UnitsUnavailable(f"{db_path(path)} was changed by a process without the registry lock")
        _write(conn, path, changed=changed, gone=[rid for rid in old if rid not in registry["records"]],
               head={**registry, "schema_version": SCHEMA_VERSION, "updated_at": time.time()},
               store_id=store_id or uuid.uuid4().hex, rev=rev + 1, imported=meta.json_sha256 if meta else _IMPORTED,
               keep_pruned_seconds=rules.keep_pruned_seconds)


def file_registry(path: Path, rules: Rules) -> dict[str, Any] | None:
    """What a JSON file beside the rows holds; None without one."""
    raw = _file_bytes(path)
    return None if raw is None else rules.parse(raw)[0]


def lost_unit(path: Path, delegation_id: str, rules: Rules) -> dict[str, Any] | None:
    """The row of one unit, and the revision it was read at, while the registry as a whole refuses to load: kept with the
    unit's finished result, it lets a registry deliver that result once the database has been moved away
    (:func:`still_lost`). None without a row. Raises while the database cannot tell."""
    if not db_path(path).exists():
        return None
    with _copy(path) as conn:
        meta = _meta(conn)
        row = conn.execute("SELECT body, sha256, in_file FROM delegation_units WHERE delegation_id = ?",
                           (delegation_id,)).fetchone()
        if meta is None or row is None:
            return None
        record = _record(delegation_id, *row[:2])
        if record is _UNREADABLE or rules.validate({delegation_id: record})[0]:
            raise ValueError(f"the row of {delegation_id} is damaged")
    # in_file = 0: the file of this very revision is known to lack it, only a later one can have had it.
    return {"record": record, "id": meta.store_id, "rev": meta.rev + (row[2] == 0)}


def still_lost(registry: dict[str, Any], lost: dict[str, Any] | None) -> dict[str, Any] | None:
    """The record of ``lost`` (:func:`lost_unit`) for a ``registry`` without the unit; None when that registry, or the one
    it was imported from, had the unit: it was cancelled or delivered there, and dropped."""
    if lost is None:
        return None
    had = any(stamp.id == lost["id"] and stamp.rev >= lost["rev"] and lost["record"]["delegation_id"] not in stamp.lacks
              for stamp in (_stamp(registry), *map(_parse_stamp, _stamps_before(registry))))
    return None if had else lost["record"]


def full_record(path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """The full record behind an ``offloaded`` stub, which only imported records are: its side file, or the copy beside
    the rows."""
    full, marker = read_offloaded_record(path, record), record.get("offloaded")
    if full is not None or not isinstance(marker, dict) or not db_path(path).exists():
        return full
    with _copy(path) as conn:
        row = conn.execute("SELECT body FROM delegation_unit_bodies WHERE delegation_id = ? AND sha256 = ?",
                           (record.get("delegation_id"), marker.get("sha256"))).fetchone()
    intact = row and type(row[0]) is bytes and hashlib.sha256(row[0]).hexdigest() == marker.get("sha256")
    return parse_sidecar(row[0]) if intact else None
