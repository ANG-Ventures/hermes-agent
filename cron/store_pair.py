"""Invariant I4 (t_82c613d9): a cron store is the PAIR ``(jobs.json, runtime_state.db [+ pending
generations])``.

Since #2287 the runtime bookkeeping of every job lives in ``cron/runtime_state.db`` and
``cron/jobs.json`` is the definitions plus a coalesced mirror of the rows. A pending two-phase
generation lives in the database's ``pending_runtime`` table and is named by the file's
``runtime_gen``. Neither half means anything alone, so any code that copies, moves, restores,
imports or exports one half does the other in the same operation, under the cron store lock, and
scrubs both. This module is the ONE place that does that file handling; every leg (quick snapshot
capture/restore, cron-loss auto-restore, full backup/import, profile export/import,
``hermes cron runtime-export``) calls it. ``tests/cron/test_store_pair_lint.py`` fails on any
copy/move/rename/open-for-write of either half outside this module and the store itself.

  capture(home, dest)        both halves of ``home``'s live store into ``dest``, one lock section,
                             the db through the SQLite backup API (WAL-safe, pending rows included).
                             An export passes the staged copy to ``scrub``, the one fold there is.
  restore(src, home)         ``src``'s pair onto ``home``'s live store, one lock section. A
                             json-only source (a pre-#2287 snapshot, a legacy archive) replaces the
                             db with an empty one: the restored file's runtime is adopted on the
                             next load, never mixed with the live rows.
  restore_members(...)       same, from archive members (``hermes import``).
  remove(home)               both halves of ``home``'s live store deleted, one lock section.
  publish_definitions(...)   a definition-only edit of the live jobs (read+edit+save, one lock).
  scrub(staged_root)         export/import rule for a STAGED tree: fold every cron db into its
                             jobs.json, then drop every ``runtime_state.db*`` (binary,
                             unscrubbable, or a foreign image); refuses when a fold cannot place
                             every row (a db-only store).

The occurrences (``cron/occurrence_store.py``) of a folded store travel in its jobs.json as a versioned copy
(``SNAPSHOT_KEY``). Every way back in puts them into a new database of the STAGED store (``_unpack_occurrences``)
before that store is published, so no scan ever sees the jobs without them, and a copy that is damaged or
ambiguous is refused while the live store is untouched. Beside a database the copy is ignored: the store ran from its
database.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import IO, Callable, Dict, Iterator, List, Optional, Tuple

from cron import occurrence_store
from cron import runtime_state as _rs
from cron.jobs_normalize import _jobs_from_id_map

logger = logging.getLogger(__name__)

JOBS_NAME = "jobs.json"
DB_NAME = _rs.DB_NAME
RETIRED_NAME = _rs.RETIRED_NAME
CRON_DIR = "cron"
JOBS_REL = f"{CRON_DIR}/{JOBS_NAME}"
DB_REL = f"{CRON_DIR}/{DB_NAME}"
PAIR_NAMES = (JOBS_NAME, DB_NAME)
IMPORT_NAMES = (*PAIR_NAMES, _rs.RUNTIME_MIRROR_NAME)
_DB_SIDECARS = ("-wal", "-shm", "-journal")
# Keys of a jobs.json payload that describe a specific database (pending generation id, mirror
# seq/epoch). A json-only restore drops them: the database they describe is not restored with it.
_DB_BOUND_KEYS = ("runtime_gen", _rs.MIRROR_SEQ_KEY, _rs.MIRROR_EPOCH_KEY)


_KEPT_HINT = ("clear those retirements (cron.jobs.clear_retired_job), or discard them for good with `hermes "
              "cron runtime-export --to-json --retire --drop-orphans`")


class PairRefused(ValueError):
    """The pair operation refused; nothing was written to the live store (or the archive)."""


def is_pair_member(name: str) -> bool:
    """True for ``jobs.json`` and ``runtime_state.db`` (or any copy/sidecar of it)."""
    return name == JOBS_NAME or name.startswith(DB_NAME)


def pair_home(parts: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    """The home-relative parts of the store a path belongs to, when *parts* names a pair member
    of the root store (``cron/jobs.json``) or a profile store (``profiles/<n>/cron/jobs.json``);
    else None."""
    if len(parts) < 2 or parts[-2] != CRON_DIR or not is_pair_member(parts[-1]):
        return None
    home = parts[:-2]
    if home == () or (len(home) == 2 and home[0] == "profiles"):
        return home
    return None


def import_home(parts: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    """``pair_home``, for an archive member ``restore_members`` takes: the runtime mirror of a store too."""
    return pair_home((*parts[:-1], JOBS_NAME) if parts[-1:] == (_rs.RUNTIME_MIRROR_NAME,) else parts)


@contextlib.contextmanager
def lock(home: Path, *, read_only: bool = False) -> Iterator[None]:
    """Hold *home*'s cron jobs lock (cross-process flock + in-process RLock), routed to *home*'s
    store. Refuses (``CronLockDegraded``, nothing done) when the cross-process lock could not be
    taken (ruling R4): the holder may be mid-write across the two files. *read_only* (a capture):
    leaving the section does not flush *home*'s mirror, so a copy writes nothing into its source."""
    from cron.jobs import CronLockDegraded, _jobs_lock, _no_mirror_flush, _write_refused_by_r4, use_cron_store

    quiet = _no_mirror_flush() if read_only else contextlib.nullcontext()
    with use_cron_store(home), quiet, _jobs_lock():
        if _write_refused_by_r4():
            raise CronLockDegraded(
                f"the cron jobs lock is degraded (another process holds "
                f"{Path(home) / CRON_DIR / '.jobs.lock'}); refusing to handle jobs.json + "
                f"{DB_NAME} as a pair (nothing copied). Retry")
        yield


def _copy_db(src: Path, dst: Path) -> bool:
    from hermes_cli.backup_sqlite import _safe_copy_db

    return _safe_copy_db(src, dst)


def _restore_db(src: Path, dst: Path) -> bool:
    from hermes_cli.backup_restore import _safe_restore_db

    return _safe_restore_db(src, dst)


def _refuse_held_db(db_file: Path) -> None:
    """``PairRefused`` naming the holder when another connection keeps *db_file* locked for as long as the store's own
    writes wait. Checked before a restore writes anything; any other error is for the steps that read the file."""
    try:
        with contextlib.closing(sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=rw", uri=True,
                                                timeout=_rs.BUSY_TIMEOUT_S, isolation_level=None)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        if (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            from hermes_cli.backup_restore import held_db_message

            raise PairRefused(f"{held_db_message(db_file, _rs.BUSY_TIMEOUT_S)}; nothing restored") from exc


def _unlink_db_files(cron_dir: Path) -> None:
    """Every ``runtime_state.db*`` directly in *cron_dir* (main, sidecars, stray copies)."""
    _rs.release_anchor(cron_dir)
    with contextlib.suppress(FileNotFoundError):
        for entry in os.scandir(cron_dir):
            if entry.name.startswith(DB_NAME) and not entry.is_dir(follow_symlinks=False):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(entry.path)


def _unlink_created_db(db_file: Path) -> None:
    """Failed-restore cleanup in a LIVE store (Prism daf60a454f51): only the main db this attempt
    created and its SQLite sidecars. Never a ``runtime_state.db.bak`` / ``.pre-restore-*`` copy
    someone keeps beside it; prefix-wide removal is ``scrub``'s, on a staged tree only."""
    _rs.release_anchor(Path(db_file).parent)
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(f"{db_file}{suffix}")


def _private_write(path: Path, data: bytes) -> None:
    """Create *path* exclusively (never through a planted link) 0600 and write *data*."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _parse_payload(raw: bytes, origin: str) -> object:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PairRefused(f"{origin} is not valid JSON ({exc}); nothing restored") from exc
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise PairRefused(f"{origin} has no jobs list; nothing restored")
    return data


def _without(data, raw: bytes, keys: Tuple[str, ...]):
    """``(data, raw)`` of a jobs.json without the top-level *keys*; both as they are when it has none."""
    if not isinstance(data, dict) or not any(k in data for k in keys):
        return data, raw
    data = {k: v for k, v in data.items() if k not in keys}
    return data, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")


# --- capture -------------------------------------------------------------------------------

def _dir_identity(path: Path) -> Optional[Tuple[int, int]]:
    """``(st_dev, st_ino)`` of *path* itself (``os.lstat``), ``None`` when it is missing."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


def capture(home: Path, dest: Path, *, identity: Optional[List[Tuple[int, int]]] = None) -> List[str]:
    """Copy *home*'s live pair into directory *dest* (``dest/jobs.json``, ``dest/runtime_state.db``)
    inside ONE cron lock section: the db through the SQLite backup API, so the rows, the pending
    generations and the file that names them are from one moment. Returns the names written
    (``[]`` when *home* has no jobs.json; a db with no jobs.json is refused, the rows would be
    captured with no definitions to pair them with).

    *identity*, when given, gets the ``(st_dev, st_ino)`` of the ``cron/`` directory the members
    were read from, sampled under the lock before the reads and checked after them (Prism
    a398ca30beda): the caller records the store it captured, never the path's later occupant. A
    directory replaced while it was read refuses, since the halves may come from two stores."""
    home, dest = Path(home), Path(dest)
    live = home / CRON_DIR
    if dest.is_dir():
        _discard(dest)  # a staging dir: never leave a pair member from another moment in it
    with lock(home, read_only=True):
        read_from = _dir_identity(live)
        jobs_src, db_src = live / JOBS_NAME, live / DB_NAME
        # The backup walkers never follow a link; the pair path must not reopen one (Prism
        # 8661dfe2d768): a member that is a symlink or not a regular file refuses the pair.
        has_jobs, has_db = _regular_member(jobs_src), _regular_member(db_src)
        if not has_jobs:
            if has_db:
                raise PairRefused(f"{db_src} exists but {jobs_src} does not; refusing to capture "
                                  "runtime rows with no definitions")
            return []
        dest.mkdir(parents=True, exist_ok=True)
        _private_write(dest / JOBS_NAME, jobs_src.read_bytes())
        written = [JOBS_NAME]
        if has_db:
            if not _copy_db(db_src, dest / DB_NAME):
                _discard(dest)
                raise PairRefused(f"could not capture {db_src} consistently (SQLite backup "
                                  "failed); nothing captured")
            written.append(DB_NAME)
        if read_from is None or _dir_identity(live) != read_from:
            _discard(dest)
            raise PairRefused(f"{live} was replaced while it was captured (renamed or swapped); "
                              "nothing captured, the halves may belong to two stores")
    if identity is not None:
        identity.append(read_from)
    return written


def capture_definitions(home: Path, dest: Path) -> bool:
    """Fallback for a quick snapshot whose pair capture failed: ``dest/jobs.json`` only, under
    the lock, and NO db (the caller records the db as failed so a restore keeps the live rows).
    Returns False when *home* has no jobs.json. Same link policy as ``capture``."""
    home, dest = Path(home), Path(dest)
    if dest.is_dir():
        _discard(dest)
    with lock(home, read_only=True):
        jobs_src = home / CRON_DIR / JOBS_NAME
        if not _regular_member(jobs_src):
            return False
        dest.mkdir(parents=True, exist_ok=True)
        _private_write(dest / JOBS_NAME, jobs_src.read_bytes())
    return True


def _regular_member(path: Path, verb: str = "capture") -> bool:
    """True for a regular, non-symlink file; False when absent; ``PairRefused`` for anything
    else (a symlink, a directory, a device): the pair is never handled through a link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PairRefused(f"{path} is not a regular file (symlink or special file); refusing to "
                          f"{verb} the cron store pair through it (nothing {verb}d)")
    return True


def _refuse_linked_live_store(home: Path) -> None:
    """``PairRefused`` unless *home*'s live ``cron/`` (when present) is a real directory inside
    *home* and every live pair member (db sidecars included) is absent or a regular file: a
    restore never writes, nor clears rows, through a link into another store."""
    live = Path(home) / CRON_DIR
    try:
        st = os.lstat(live)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PairRefused(f"{live} is not a real directory (symlink or special file); refusing "
                          "to restore the cron store pair through it (nothing restored)")
    try:
        live.resolve().relative_to(Path(home).resolve())
    except ValueError:
        raise PairRefused(f"{live} resolves outside {home}; refusing to restore the cron store "
                          "pair (nothing restored)") from None
    for name in PAIR_NAMES + tuple(f"{DB_NAME}{s}" for s in _DB_SIDECARS):
        # Prism 6245695b492f: the db and its sidecars are written IN PLACE (page-level restore,
        # row clear); a hard link is a regular file whose other name is another store's db.
        if _regular_member(live / name, "restore") and name != JOBS_NAME \
                and os.lstat(live / name).st_nlink != 1:
            raise PairRefused(f"{live / name} is hard-linked ({os.lstat(live / name).st_nlink} "
                              "names); refusing to restore the cron store pair in place through "
                              "it (nothing restored)")


def _refuse_linked_source(src: Path, root: Optional[Path]) -> None:
    """``PairRefused`` when the source ``cron/`` DIRECTORY is a symlink or resolves outside
    *root* (its snapshot root; ``src.parent`` when None). Prism 17c97989d85c: the member
    lstat()s alone read another store's pair through a linked directory."""
    root = Path(root) if root is not None else src.parent
    try:
        if os.path.islink(src):
            raise ValueError
        src.resolve().relative_to(root.resolve())
    except ValueError:
        raise PairRefused(f"{src} is a symlink or resolves outside {root}; refusing to restore "
                          "the cron store pair from it (nothing restored)") from None


def _roll_back(cj, jobs_file: Path, old_jobs: Optional[bytes], db_file: Path,
               db_copy: Optional[Path], *, created_db: bool) -> None:
    """Put BOTH halves back after a restore failed or was interrupted part-way (Prism
    21c9d75bea4a): the db from its copy (or remove the db this attempt created), then jobs.json
    to its previous bytes (or remove it when there was none). Best effort, every step tried."""
    if db_copy is not None:
        with contextlib.suppress(Exception):
            _restore_db(db_copy, db_file)
    elif created_db:
        _unlink_created_db(db_file)
    try:
        current = jobs_file.read_bytes() if _regular_member(jobs_file, "restore") else None
    except (OSError, PairRefused):
        return
    if current == old_jobs:
        return
    with contextlib.suppress(Exception):
        if old_jobs is None:
            jobs_file.unlink()
        else:
            _publish_jobs(cj, jobs_file, old_jobs)


def _discard(dest: Path) -> None:
    _unlink_db_files(dest)
    with contextlib.suppress(FileNotFoundError):
        (dest / JOBS_NAME).unlink()
    with contextlib.suppress(FileNotFoundError):
        (dest / _rs.FOLD_TMP_NAME).unlink()


# --- restore -------------------------------------------------------------------------------

def _is_damage(exc: BaseException) -> bool:
    """The file itself is broken (bad pages, cut short, not a database), as opposed to busy or not readable now."""
    return (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _may_pass(exc: BaseException) -> bool:
    """Busy, out of room or unreadable right now: says nothing about what the file holds."""
    return (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_NOMEM, sqlite3.SQLITE_FULL)


def _damaged(db_file: Path) -> bool:
    try:
        # Not mode=ro: SQLite then leaves the CHECK constraints out of quick_check.
        with contextlib.closing(sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=rw", uri=True, timeout=0)) as conn:
            return conn.execute("PRAGMA quick_check(1)").fetchone() != ("ok",)
    except sqlite3.Error as exc:
        return _is_damage(exc)


def _salvage(db_file: Path, file_gen: Optional[str], dest: Path) -> None:
    """Make *dest* a new database with what the damaged *db_file* still gives, table by table and row by row, and
    what jobs.json committed (*file_gen*) applied. An error that may pass is raised: the rows behind it are not lost."""
    found: Dict[str, List[tuple]] = {}
    lost: Dict[str, Exception] = {}
    try:
        with _rs.reading(db_file.parent) as conn:
            if conn is None:
                raise FileNotFoundError(db_file)
            for table in _rs.SALVAGED_TABLES:
                try:
                    found[table] = conn.execute(f"SELECT * FROM {table}").fetchall()
                except sqlite3.Error as exc:
                    if _may_pass(exc):
                        raise
                    lost[table] = exc
    except (sqlite3.Error, ValueError) as exc:
        if _may_pass(exc):
            raise
        found.clear()
        lost.update({table: exc for table in _rs.SALVAGED_TABLES})
    _unlink_created_db(dest)
    try:
        with _rs.transaction(dest.parent) as conn:
            lost.update(_rs.put_salvaged_rows(conn, found, file_gen))
    finally:
        _rs.release_anchor(dest.parent)
    if lost:
        logger.warning("%s is damaged and %s cannot be read in full (%s)%s", db_file, ", ".join(lost),
                       next(iter(lost.values())), ": removed jobs may come back"
                       if {"job_retired", "pending_runtime"} & lost.keys() else "")


def _set_aside(cj, db_file: Path, rollback: Path) -> bool:
    """Copy the live database to *rollback*, once no other process keeps it locked. True when it is damaged:
    *rollback* is then a new database that holds
    what could still be read (``_salvage``), to go on from instead of the live one."""
    _refuse_held_db(db_file)
    copied = _copy_db(db_file, rollback)
    if not _damaged(rollback if copied else db_file):
        if not copied:
            raise PairRefused(f"could not copy the live {db_file} aside before the restore; nothing restored")
        return False
    _salvage(rollback if copied else db_file, cj._file_runtime_gen(), rollback)
    return True


def _settle_live(cj, db_file: Path, rollback: Path, *, recover: bool) -> bool:
    """Bring the live rows up to date before a restore reads them. True when *rollback*, the copy of the live
    database, holds staged entries nobody can read: those stay in the live one until the new jobs.json is in place."""
    if not _rs.has_unreadable_pending(rollback):
        if recover:
            cj._recover_pending_now()
        return False
    with cj._runtime_txn() as conn:
        _rs.warn_unreadable_pending(conn, db_file)
        _rs.settle_around_unreadable(conn, cj._file_runtime_gen())
    return True


def _sound_source_db(db_src: Path) -> bool:
    """False when the source has no database; ``PairRefused`` for a bad one. Checked before staging: opening a
    cut-to-nothing file as a store would make it a valid, empty one."""
    from hermes_cli.backup import verify_sqlite_integrity

    if not _regular_member(db_src, "restore"):
        return False
    if not (check := verify_sqlite_integrity(db_src))["valid"]:
        raise PairRefused(f"{db_src} failed its integrity check ({check['message']}); live store unchanged")
    return True


def _stage_restore(cj, live: Path, db_src: Path, rollback: Path, data):
    """``(database, generation)`` to restore: the database shows the rows and records in *live* until jobs.json
    names the generation, which commits *db_src*'s. A kill before that rename leaves the old store, one after it
    the restored one (the next load applies the generation)."""
    kept = _rs.retirement_rows(live / DB_NAME, cj._file_runtime_gen()) if rollback.exists() else {}
    stage = rollback.parent / "incoming"
    stage.mkdir()
    if not _copy_db(db_src, stage / DB_NAME):
        raise PairRefused(f"could not stage {db_src}")
    with _rs.reading(live, settle=True, file_gen=cj._file_runtime_gen(), drop_unreadable=True) as conn:
        shown = _rs.restorable_rows(conn) if conn else {}
    with _rs.reading(live) as conn:  # settled: only what nobody can read is left of it
        unreadable = _rs.unreadable_entries(conn) if conn else []
    gen = os.urandom(16).hex()
    try:
        with _rs.transaction(stage) as conn:
            _rs.warn_unreadable_pending(conn, db_src)
            _rs.drop_unreadable_pending(conn)
            # A pending replacement in the backup must not clear a newer retirement.
            named = data.get("runtime_gen") if isinstance(data, dict) else None
            named = [named] if named and isinstance(named, str) else []
            for pending in dict.fromkeys([*_rs.published_gens(conn), *named]):
                if pending in _rs.pending_gens(conn):
                    _rs.apply_pending(conn, pending)
            if cj._destructive_ok():
                if any(kept.values()):
                    _rs.put_retirement_rows(conn, kept)
                _rs.stage_restored_rows(conn, gen, shown)
                _rs.put_unreadable_entries(conn, unreadable)  # until the rename a load must still refuse the old store
            else:
                raise PairRefused("lost cron lock staging restore")
    finally:
        _rs.release_anchor(stage)
    return stage / DB_NAME, gen


def _save_missing_history(cj, live: Path) -> None:
    with _rs.reading(live, settle=True, file_gen=cj._file_runtime_gen(), drop_unreadable=True) as conn:
        records = _rs.read_records(conn, isolate=True) if conn else _rs.Records()
        rows = _rs._rows_of(conn) if conn else {}
    listed = cj._peek_jobs_unlocked()
    if listed is None:  # an id-keyed map, which only a load repairs; an unreadable file names no job
        with contextlib.suppress(OSError, ValueError):
            data = cj._parse_jobs_file(live / JOBS_NAME)[0]
            if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
                listed = _jobs_from_id_map(data["jobs"])
    jobs = [j for j in _rs.effective_jobs(listed or [], records)[0] if isinstance(j, dict)]
    missing = cj._runtime_from_mirror(jobs, rows)
    missing += [j for j in jobs if j.get("id") and str(j["id"]) not in rows and _rs.has_runtime(j)]
    if missing:
        cj._adopt_file_runtime(missing, rows)


def _restore_json(cj, jobs_file: Path, data, settled: bool) -> None:
    gen = os.urandom(16).hex()
    doc = data if isinstance(data, dict) else {"jobs": data}
    raw = json.dumps(dict(doc, runtime_gen=gen), indent=2, ensure_ascii=False).encode()
    with cj._gen_owner_lock(gen):
        with cj._runtime_txn(lands=False) as conn:
            _rs.stage_pending(conn, gen, {}, records={"json_restore": True})
        _publish_jobs(cj, jobs_file, raw, settled)
        with cj._runtime_txn() as conn:
            _rs.apply_pending(conn, gen)


def restore(src: Path, home: Path, *, db_failed: bool = False,
            root: Optional[Path] = None) -> List[str]:
    """Restore the pair in directory *src* onto *home*'s live store as ONE unit, under the store
    lock, with nothing written unless every check passes first.

    * ``src/jobs.json`` is required (a lone db has no definitions: refused).
    * ``src/runtime_state.db`` present: it replaces the live db (page-level restore, so a live
      connection sees it), rows AND pending generations; ``jobs.json`` then replaces the file, and
      that rename commits the restored rows and records (``_stage_restore``).
    * no db in *src* (json-only snapshot or archive): the live rows, pending generations and
      mirror bookkeeping and non-retired records are cleared once the file lands; its fields are
      adopted on the next load. The file's db-bound keys are dropped (they named another db).
    * no db in *src* because its capture FAILED or was skipped (``db_failed=True``, from the
      snapshot manifest's ``failed_dbs`` / ``oversized_skipped``; Prism 72fe227c70de): that is not
      a json-only snapshot. Only jobs.json is restored; the live db and its rows are kept (a row
      wins, I1), never cleared.

    The live db is copied aside (private temp, never into ``cron/``) before it is replaced, and
    put back if the jobs.json publish fails. Returns the names restored. Raises ``PairRefused`` /
    ``CronLockDegraded`` with the live store unchanged.

    A DAMAGED live db is what a restore repairs: a new database with the rows that can still be read
    takes its place first, whatever the source holds (also with ``db_failed``), and the restore goes on from
    that one as from any other; it is what a failure puts back. A staged row that is not readable JSON is dropped,
    alone and by name. A live db another process keeps locked is refused after the store's own busy timeout."""
    from cron import jobs as cj

    src, home = Path(src), Path(home)
    jobs_src, db_src = src / JOBS_NAME, src / DB_NAME
    # Links (Prism 4c71a06241bb / dd8a638040cd): the pair is never read from, nor written
    # through, a symlink, on either side, checked before the lock is taken or anything written.
    _refuse_linked_live_store(home)
    _refuse_linked_source(src, root)
    if not _regular_member(jobs_src, "restore"):
        raise PairRefused(f"{src} has no {JOBS_NAME}; refusing to restore runtime rows without "
                          "definitions (nothing restored)")
    raw = jobs_src.read_bytes()
    data = _parse_payload(raw, str(jobs_src))
    has_db = _sound_source_db(db_src)
    if isinstance(data, dict) and occurrence_store.SNAPSHOT_KEY in data:
        if not has_db and not db_failed:
            with tempfile.TemporaryDirectory(prefix="hermes-cron-import-") as tmp:
                staged = Path(tmp) / CRON_DIR
                staged.mkdir(mode=0o700)
                _private_write(staged / JOBS_NAME, raw)
                _unpack_occurrences(staged)
                return restore(staged, home)
    # Occurrences still in the file: the rows kept or restored beside it decide.
    data, raw = _without(data, raw, (occurrence_store.SNAPSHOT_KEY, *(() if has_db else _DB_BOUND_KEYS)))
    live = home / CRON_DIR
    with lock(home), cj.use_cron_store(home):
        _refuse_linked_live_store(home)  # again under the lock: nothing swapped in meanwhile
        if not cj._destructive_ok():
            raise PairRefused("restore requires the cross-process cron lock")
        live.mkdir(parents=True, exist_ok=True)
        jobs_file, db_file = live / JOBS_NAME, live / DB_NAME
        try:
            with tempfile.TemporaryDirectory(prefix="hermes-cron-pair-") as tmp:
                rollback = Path(tmp) / DB_NAME
                had_db = _regular_member(db_file, "restore")
                mirror = live / _rs.RUNTIME_MIRROR_NAME
                invalidate = has_db or not db_failed
                old_mirror = mirror.read_bytes() if invalidate and _regular_member(mirror, "restore") else None
                replaces_rows = has_db or (not db_failed and (had_db or old_mirror is not None))
                touches_db = replaces_rows or (had_db and (_damaged(db_file) or _rs.has_unreadable_pending(db_file)))
                damaged = had_db and touches_db and _set_aside(cj, db_file, rollback)
                # Prism 21c9d75bea4a: BOTH halves are set aside before either is touched, and an
                # interrupt anywhere after the first write puts BOTH back, never the db alone.
                old_jobs = jobs_file.read_bytes() if _regular_member(jobs_file, "restore") else None
                swapped = not damaged  # a damaged file nothing has replaced yet stays as it is
                try:
                    if damaged:
                        if not _restore_db(rollback, db_file):
                            raise PairRefused(f"could not replace the damaged {db_file}; nothing restored")
                        swapped = True
                    # Don't let the new generation displace a retirement the old file committed.
                    unreadable = _settle_live(cj, db_file, rollback, recover=replaces_rows and not has_db)
                    gen = ""
                    if old_mirror is not None or damaged:
                        # Before invalidating this cache or replacing jobs.json, preserve history the old store
                        # can recover only from them. Never import mirror definitions or overwrite a database row.
                        _save_missing_history(cj, live)
                    if has_db:
                        db_src, gen = _stage_restore(cj, live, db_src, rollback, data)
                        doc = data if isinstance(data, dict) else {"jobs": data}
                        raw = json.dumps(dict(doc, runtime_gen=gen), indent=2, ensure_ascii=False).encode()
                    if old_mirror is not None:
                        mirror.unlink()
                    if has_db:
                        restored_db = (_restore_db if db_file.exists() else _copy_db)(db_src, db_file)
                        if not restored_db:
                            raise PairRefused(f"{db_src} failed its integrity check or could not "
                                              "be restored; live store unchanged")
                    elif replaces_rows:
                        _restore_json(cj, jobs_file, data, unreadable)
                    if has_db or not replaces_rows:
                        _publish_jobs(cj, jobs_file, raw, unreadable)
                    if gen or unreadable:
                        with cj._runtime_txn() as conn:
                            _rs.drop_unreadable_pending(conn)
                            _rs.apply_pending(conn, gen)
                except BaseException:
                    _roll_back(cj, jobs_file, old_jobs, db_file, rollback if had_db and touches_db
                               and swapped else None, created_db=touches_db and not had_db)
                    if old_mirror is not None and not mirror.exists():
                        _private_write(mirror, old_mirror)
                    raise
                if has_db:
                    cj._secure_runtime_db()
        except sqlite3.Error as exc:  # callers go on with their other files after a refusal
            raise PairRefused(f"could not restore the cron store in {live}: {exc}") from exc
        finally:
            with cj._defs_cache_lock:
                cj._defs_cache.clear()
    logger.warning("cron store pair restored into %s from %s (%s)", live, src,
                   "jobs.json + runtime_state.db" if has_db
                   else "jobs.json only; live rows kept (snapshot db capture failed)" if db_failed
                   else "jobs.json only; live rows cleared")
    return [JOBS_NAME, DB_NAME] if has_db else [JOBS_NAME]


def _unpack_occurrences(staged: Path) -> None:
    """Turn the staged ``cron/`` dir *staged* whose jobs.json carries a copy of the occurrences back into a pair.
    ``PairRefused``, with *staged* as it was, when the copy cannot be taken as it is."""
    jobs_file, db_file = staged / JOBS_NAME, staged / DB_NAME
    if db_file.exists() or not jobs_file.is_file():
        return
    raw = jobs_file.read_bytes()
    try:
        data = _parse_payload(raw, str(jobs_file))
    except PairRefused:
        if occurrence_store.SNAPSHOT_KEY.encode() in raw:
            raise
        return  # a damaged file without occurrences is the next load's to repair
    if not isinstance(data, dict) or occurrence_store.SNAPSHOT_KEY not in data:
        return
    _regular_member(jobs_file, "import")
    try:
        rows, deciding = occurrence_store.read_snapshot(data.pop(occurrence_store.SNAPSHOT_KEY), data["jobs"])
    except occurrence_store.SnapshotRefused as exc:
        raise PairRefused(f"{jobs_file}: {exc}; nothing imported") from exc
    try:
        with _rs.transaction(staged) as conn:
            occurrence_store.put_snapshot(conn, rows, deciding)
        _rs.release_anchor(staged)
        _private_write(jobs_file, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    except BaseException as exc:
        _unlink_created_db(db_file)
        if not jobs_file.exists():
            _private_write(jobs_file, raw)
        if isinstance(exc, sqlite3.Error):
            raise PairRefused(f"could not put the cron occurrences of {jobs_file} into a database: {exc}") from exc
        raise


def _publish_jobs(cj, jobs_file: Path, raw: bytes, settled: bool = False) -> None:
    stat_before = None
    with contextlib.suppress(OSError):
        stat_before = os.stat(jobs_file)
    cj._guard_against_test_write_to_live_store(jobs_file)
    tmp = jobs_file.with_name(f".{JOBS_NAME}.restore-{os.getpid()}.tmp")
    _private_write(tmp, raw)
    try:
        landed = cj._publish_jobs_json(str(tmp), jobs_file, settled=settled)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    cj.fsync_directory((landed or jobs_file).parent)
    cj._secure_file(landed or jobs_file)
    cj._preserve_file_ownership(landed or jobs_file, stat_before)
    cj._record_load_stamp(None)


def _live_retirements(home: Path) -> Dict[str, List[tuple]]:
    """``retirement_rows`` of *home*'s live store ({}: no database), read from a copy: of a damaged one, what a
    restore would save."""
    from cron import jobs as cj

    live = Path(home) / CRON_DIR
    _refuse_linked_live_store(home)
    if not _regular_member(live / DB_NAME, "restore"):
        return {}
    try:
        with tempfile.TemporaryDirectory(prefix="hermes-cron-pair-") as tmp, lock(home, read_only=True), \
                cj.use_cron_store(home):
            _set_aside(cj, live / DB_NAME, Path(tmp) / DB_NAME)
            return _rs.retirement_rows(Path(tmp) / DB_NAME, cj._file_runtime_gen())
    except sqlite3.Error as exc:
        raise PairRefused(f"could not read the cron store in {live}: {exc}; nothing restored") from exc


def _adopt_staged_mirror(stage: Path) -> None:
    """Move what only the runtime mirror of the staged home *stage* has into its database, and drop the mirror."""
    from cron import jobs as cj

    staged = stage / CRON_DIR
    _sound_source_db(staged / DB_NAME)  # before a write makes an empty file a valid store
    try:
        with lock(stage, read_only=True):
            _save_missing_history(cj, staged)
    except sqlite3.Error as exc:
        raise PairRefused(f"could not read the {DB_NAME} to restore: {exc}; live store unchanged") from exc
    finally:
        _rs.release_anchor(staged)
    (staged / _rs.RUNTIME_MIRROR_NAME).unlink()


def restore_members(members: Dict[str, Callable[[], IO[bytes]]], home: Path, *,
                    prepare: Optional[Callable[[Path], None]] = None) -> List[str]:
    """``hermes import``: restore a pair given as archive members. *members* maps ``IMPORT_NAMES``
    to a callable returning a readable binary stream. Sidecars are never passed (an archived -wal describes
    another image). Staged privately, then ``restore``.
    *prepare*, when given, edits the staged store first (its argument is the staged HOME, the pair
    is under ``cron/``): ``hermes import --routines-paused`` pauses the jobs there. It sees the
    retirements and clears *home* has, which ``restore`` keeps: they decide which jobs can run here.
    The runtime mirror only gives the archived jobs without a row theirs, as a load of the source would; it is not
    installed: it names the source's other jobs, and with records on a load here would refuse those."""
    if set(members) == {_rs.RUNTIME_MIRROR_NAME}:
        return []
    with tempfile.TemporaryDirectory(prefix="hermes-cron-import-") as tmp:
        staged = Path(tmp) / CRON_DIR
        staged.mkdir(mode=0o700)
        for name in IMPORT_NAMES:
            opener = members.get(name)
            if opener is None:
                continue
            fd = os.open(str(staged / name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with opener() as src, os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
        _unpack_occurrences(staged)  # first: *prepare* loads and saves this store
        if _rs.RUNTIME_MIRROR_NAME in members:
            _adopt_staged_mirror(Path(tmp))
        if prepare is not None and _regular_member(staged / JOBS_NAME, "restore"):
            if _sound_source_db(staged / DB_NAME):  # *prepare* opens it, which makes an empty file a valid store
                kept = _live_retirements(home)
                try:
                    with _rs.transaction(staged) as conn:
                        _rs.warn_unreadable_pending(conn, staged / DB_NAME)
                        _rs.drop_unreadable_pending(conn)
                        if any(kept.values()):
                            _rs.put_retirement_rows(conn, kept)
                finally:
                    _rs.release_anchor(staged)
            try:
                prepare(Path(tmp))
            finally:
                _rs.release_anchor(staged)
        return restore(staged, home)


def remove(home: Path) -> None:
    """Remove *home*'s store, BOTH halves and the runtime mirror, under its lock (``hermes import --keep-host``
    of an archive that carries no cron store). Keep retirements in an empty store and leave stray copies alone."""
    from cron import jobs as cj

    live = Path(home) / CRON_DIR
    _refuse_linked_live_store(home)
    with lock(home), cj.use_cron_store(home):
        _refuse_linked_live_store(home)
        if not cj._destructive_ok():
            raise PairRefused("remove requires the cross-process cron lock")
        if _regular_member(live / DB_NAME, "remove"):
            try:
                # WAL readers can succeed while another writer owns the store.
                with contextlib.closing(sqlite3.connect(
                        f"{(live / DB_NAME).resolve().as_uri()}?mode=rw", uri=True, timeout=1)) as check:
                    check.execute("BEGIN IMMEDIATE")
                    kept = _rs.retirement_rows(live / DB_NAME, cj._file_runtime_gen())
                    if not any(kept.values()):  # else the restore below names them
                        _rs.warn_unreadable_pending(check, live / DB_NAME)
            except sqlite3.Error as exc:
                try:
                    if not _is_damage(exc):
                        raise
                    with tempfile.TemporaryDirectory(prefix="hermes-cron-pair-") as tmp:
                        _salvage(live / DB_NAME, cj._file_runtime_gen(), Path(tmp) / DB_NAME)
                        kept = _rs.retirement_rows(Path(tmp) / DB_NAME, None)
                except sqlite3.Error as why:
                    raise PairRefused(f"cannot check cron retirements: {why}") from why
            if any(kept.values()):
                restore_members({JOBS_NAME: lambda: io.BytesIO(b'{"jobs": []}')}, home)
                return
        # The mirror first: with records on, a load refuses a store whose mirror names jobs the file lacks.
        for name in (_rs.RUNTIME_MIRROR_NAME, JOBS_NAME):
            with contextlib.suppress(FileNotFoundError):
                (live / name).unlink()
        _unlink_created_db(live / DB_NAME)


# --- exports ------------------------------------------------------------------------------

def _refuse_unsettled_retired_file(cron_dir: Path, *, dropped: bool) -> None:
    """``PairRefused`` when folding the staged store in *cron_dir* changes which jobs run. *dropped*: its
    ``retired.json`` goes too, so an entry no load has recorded yet would no longer retire a job defined here.
    Else the file stays without the clears that hold its entries back."""
    from cron import jobs as cj

    db, records = cron_dir / DB_NAME, _rs.Records()
    with cj.use_cron_store(cron_dir.parent):
        if dropped and cj._record_mode() == "0":
            return  # that mode takes nothing from the file: the job runs
        if db.is_file() and not db.is_symlink():
            try:
                with cj._look() as conn:
                    records = _rs.read_records(conn, isolate=True)
            except (sqlite3.Error, RuntimeError):
                return  # the fold refuses such a database
        if not dropped:
            if held := cj._held_back(records):
                raise PairRefused(f"{RETIRED_NAME} lists job(s) {', '.join(sorted(held))}, which only a clear in "
                                  f"{DB_NAME} keeps running; take those entries out of {RETIRED_NAME} first")
            return
        lost, listed = {e["id"] for e in cj._new_retirements(records)} - records.standing, cj._peek_jobs_unlocked()
        if listed is not None:  # None: a shape only a load can read (an id-keyed map), so any of them may be defined
            lost &= {str(j.get("id")) for j in listed if isinstance(j, dict)} | set(records.local)
        if lost:
            raise PairRefused(f"{RETIRED_NAME} retires job(s) {', '.join(sorted(lost))}, which are or may be still "
                              f"defined here; load the store once (`hermes cron list`), then {_KEPT_HINT}")


def scrub(staged_root: Path, *, what: str = "export") -> None:
    """Export rule (the secret scrubber skips binaries): every staged ``cron/`` dir with a
    ``runtime_state.db`` is folded into its jobs.json (``PairRefused`` when it cannot be folded in
    full), then every ``runtime_state.db*`` left anywhere in the tree is removed. An import then puts the
    occurrences its jobs.json carries into a new database, before the tree is published. An export also
    drops each store's ``retired.json``: a retirement does not follow a job. Symlinks are
    never followed (a link is removed, not its target). Only call on a STAGED copy."""
    staged_root = Path(staged_root)
    for dirpath, dirnames, filenames in os.walk(staged_root, followlinks=False):
        here = Path(dirpath)
        where = here.relative_to(staged_root)
        drops = what == "export" and pair_home((*where.parts, JOBS_NAME)) is not None
        if here.name == CRON_DIR and RETIRED_NAME in filenames:
            try:
                _refuse_unsettled_retired_file(here, dropped=drops)
            except PairRefused as exc:
                raise PairRefused(f"refusing {what}: {where}: {exc}") from exc
        if here.name == CRON_DIR and DB_NAME in filenames and not (here / DB_NAME).is_symlink():
            try:
                folded = _rs.fold_staged_copy(here)
            except occurrence_store.SnapshotRefused as exc:
                raise PairRefused(f"refusing {what}: {where}: {exc}") from exc
            except _rs.RetiredJobsNotPortable as exc:
                raise PairRefused(f"refusing {what}: {where}: {exc}; {_KEPT_HINT}") from exc
            if not folded:
                raise PairRefused(
                    f"refusing {what}: {where} has a {DB_NAME} that "
                    "cannot be folded in full into readable jobs.json definitions (the database "
                    "would ship unscrubbed); repair cron/jobs.json or run `hermes cron "
                    "runtime-export --to-json --retire` first")
        if drops:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(here / RETIRED_NAME)
        for name in filenames + [d for d in dirnames if (here / d).is_symlink()]:
            if name.startswith(DB_NAME):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(here / name)
                logger.info("%s: dropped %s (a cron runtime db copy never ships)", what,
                            (here / name).relative_to(staged_root))
        if what == "import" and pair_home((*where.parts, JOBS_NAME)) is not None:
            try:
                _unpack_occurrences(here)
            except PairRefused as exc:
                raise PairRefused(f"refusing import: {exc}") from exc


# --- other legs ---------------------------------------------------------------------------

def publish_definitions(home: Path, edit: Callable[[List[dict]], bool]) -> bool:
    """A definition-only repair of *home*'s live jobs (e.g. the post-update prompt-field net):
    under the store lock, load the live jobs, let *edit* change them in place, and save through
    ``save_jobs`` (its shrink-merge) when *edit* returns True. Read, edit and write are one lock
    section (Prism 643fd504e41a): a job created or edited by a sibling is never dropped by a
    document read before the lock. The db rows stay authoritative for runtime. Returns whether
    anything was saved."""
    from cron import jobs as cj

    with lock(home), cj.use_cron_store(home):
        jobs = cj.load_jobs()
        if not edit(jobs):
            return False
        cj.save_jobs(jobs)
        with cj._defs_cache_lock:
            cj._defs_cache.clear()
    return True


def read_definitions(jobs_src: Path) -> List[dict]:
    """The merged jobs of a SHIPPED jobs.json (a profile distribution), loaded through a private
    throwaway store, never the live one."""
    from cron import jobs as cj

    with tempfile.TemporaryDirectory(prefix="hermes_dist_cron_") as tmp:
        staged = Path(tmp) / CRON_DIR
        staged.mkdir()
        _private_write(staged / JOBS_NAME, Path(jobs_src).read_bytes())
        with cj.use_cron_store(tmp):
            return [j for j in cj.load_jobs() if isinstance(j, dict)]


def export_to_json(*, retire: bool, drop_orphans: bool = False,
                   home: Optional[Path] = None) -> int:
    """``hermes cron runtime-export --to-json``: fold the rows into jobs.json (and with *retire*
    drop the db) as one locked operation on *home*'s store (the active store when None)."""
    from cron import jobs as cj

    ctx = cj.use_cron_store(home) if home is not None else contextlib.nullcontext()
    with ctx:
        return cj.export_runtime_to_json(retire=retire, drop_orphans=drop_orphans)
