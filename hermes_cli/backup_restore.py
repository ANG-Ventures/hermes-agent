"""SQLite-safe restore and archive-member publish plumbing for backups.

Owns the restore side of ``hermes_cli.backup``: the page-copy SQLite restore
(``_safe_restore_db`` plus the foreign-holder scan) and the zip-member publish
helpers used by ``hermes import`` and ``/backup snapshot restore``.  Backup
*creation* (``run_backup``, full-zip writing) stays in ``hermes_cli.backup``,
which composes these helpers.
"""

import json
import logging
import os
import shlex
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, List, Literal, Optional, Tuple, cast

# Stale-module bridge: this module binds ``utils.mkstemp_beside`` at import time, so a fresh
# import in a post-pull updater process (pre-handoff purge keeps root modules cached) dies
# unless the stale ``utils`` is dropped first. See hermes_cli.stale_modules.
from hermes_cli.stale_modules import drop_stale_root_modules

drop_stale_root_modules()

from agent.redact_approval_display import sanitize_command_for_display
from hermes_cli.archive_safe import normalize_archive_parts
from hermes_cli.home_data_layout import IMPORT_STAGING_SUFFIX, PROFILE_HISTORY_STORES, external_lands_on_proxy_token, is_import_staging
from hermes_cli.import_record import protected_destination
from hermes_cli.kanban_comment_archive import BOARD_NAME, restore_refusal
from hermes_cli.sqlite_safe_read import is_database_file, is_database_sidecar, read_header_bytes_preopen
from hermes_constants import get_default_hermes_root, get_hermes_home, profile_name_for_home
from persistence.core.admin import AdminUnsupported, StoreAdmin
from persistence.core.errors import CopyNotWhole, PersistenceError, SessionFileRefused
from persistence_assembly import open_store_admin
from sqlite_support import read_only_db_uri
from hermes_cli.config_backend import drop_other_access, nixos_manages_config_mode
from utils import (
    atomic_replace, mkstemp_beside, preserve_file_mode, preserve_file_owner, restore_file_mode,
    restore_file_owner,
)

logger = logging.getLogger(__name__)

# The database files the storage backend owns, by the names they keep in backups and snapshots: each profile's
# state.db and the root shared-state.db. Their copies, checks and restores go through the store admin.
_STORE_FILE_NAMES = frozenset({"state.db", "shared-state.db"})


def _is_store_file(path: Path) -> bool:
    """Whether *path* names a file the storage backend owns, as given or once resolved."""
    return path.name in _STORE_FILE_NAMES or path.resolve().name in _STORE_FILE_NAMES


def _foreign_db_holder_pids(db_path: Path) -> Optional[list[int]]:
    """PIDs of OTHER processes holding *db_path* or its WAL/SHM open.

    Linux-only ``/proc/<pid>/fd`` scan (no psutil dependency), preserving the
    kernel's ``(deleted)`` suffix so an already-unlinked sidecar generation —
    the #90950 split-brain fingerprint — still counts as held. Returns
    ``None`` when the scan is unavailable (non-Linux, or /proc unreadable);
    callers must treat ``None`` as "unknown", not as "no holders".
    """
    if not sys.platform.startswith("linux"):
        return None

    def _canonical(path: str) -> str:
        return os.path.normcase(
            os.path.abspath(path.removesuffix(" (deleted)"))
        )

    canonical_db = _canonical(os.fspath(db_path))
    watched = {canonical_db, canonical_db + "-wal", canonical_db + "-shm"}
    pids: list[int] = []
    try:
        own_pid = os.getpid()
        for pid_str in os.listdir("/proc"):
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            if pid == own_pid:
                continue
            fd_dir = f"/proc/{pid}/fd"
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue
            for fd in fds:
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if _canonical(target) in watched:
                    pids.append(pid)
                    break
    except OSError:
        return None
    return pids


def _auth_restore_target(dst: Path) -> Optional[Path]:
    """Writable auth-store path whose lock and publish name the same underlying file.

    A file symlink is resolved so refresh writers and restore take the same auth.lock. A hard-linked
    auth.json cannot be atomically replaced without splitting a deliberately shared store into two
    inodes, so that topology fails closed instead of silently breaking credential sharing.
    """
    try:
        if dst.exists():
            links = dst.stat().st_nlink
            if links > 1:
                logger.error(
                    "Refusing auth.json restore to %s: it has %d hard links; atomic replacement "
                    "would split a shared auth store",
                    dst,
                    links,
                )
                return None
        return dst.resolve(strict=False) if dst.is_symlink() else dst
    except (OSError, RuntimeError) as exc:
        logger.error("Refusing auth.json restore to %s: cannot resolve store identity: %s", dst, exc)
        return None


def _snapshot_auth_store(src: Path) -> dict:
    """The auth store in the snapshot's ``auth.json``; ``ValueError``, with the reason, for one a restore refuses."""
    try:
        store = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(store, dict):
        raise ValueError("top level is not an object")
    if not any(isinstance(store.get(key), dict) for key in ("providers", "credential_pool", "systems")):
        raise ValueError("unrecognized auth-store shape")
    return store


def _restore_auth_json(src: Path, dst: Path) -> bool:
    """Restore auth.json without rolling back a live single-use OAuth generation.

    The live read and final write share the canonical auth-store lock, so a concurrent refresh
    cannot land between preservation and publish.
    """
    try:
        snapshot_store = _snapshot_auth_store(src)
    except ValueError as exc:
        logger.error("Refusing auth.json restore from %s: %s", src, exc)
        return False
    # Legacy "systems" stores are still valid snapshot input. Mirror auth._load_auth_store's
    # migration without asking that loader to create a .corrupt sidecar inside the snapshot.
    if (
        not isinstance(snapshot_store.get("providers"), dict)
        and not isinstance(snapshot_store.get("credential_pool"), dict)
        and isinstance(snapshot_store.get("systems"), dict)
    ):
        systems = snapshot_store["systems"]
        providers = {"nous": systems["nous_portal"]} if "nous_portal" in systems else {}
        # Match auth._load_auth_store's migration shape exactly: the legacy
        # "systems" container itself is obsolete and must not be written back.
        snapshot_store = {
            "providers": providers,
            "active_provider": "nous" if providers else None,
        }

    try:
        from hermes_cli.auth import _auth_store_lock, _load_auth_store, _save_auth_store
        from hermes_cli.auth_oauth_grants import (
            merge_snapshot_auth_preserving_live_single_use_grants,
        )

        target = _auth_restore_target(dst)
        if target is None:
            return False
        with _auth_store_lock(target_path=target):
            live_store = _load_auth_store(target)
            restored = merge_snapshot_auth_preserving_live_single_use_grants(
                snapshot_store, live_store
            )
            _save_auth_store(restored, target_path=target)
        return True
    except Exception as exc:
        logger.error("Failed to restore %s safely: %s", dst, exc)
        return False


_before_store_publish: ContextVar[Optional[Callable[[], None]]] = ContextVar("before_store_publish", default=None)


@contextmanager
def before_store_publish(fn: Callable[[], None]):
    """Run *fn* inside every store-file restore in this block, right before the file first
    changes and while no other connection can commit to it (``BackupAdmin.restore_from``)."""
    token = _before_store_publish.set(fn)
    try:
        yield
    finally:
        _before_store_publish.reset(token)


def held_db_message(db: Path, waited_seconds: float, *, action: str = "restore") -> str:
    """Why *action* could not use *db* for *waited_seconds*, naming the processes that have it open and what to do."""
    from sqlite_support import name_holder_pid

    try:
        admin = open_store_admin(db)
        holders = [] if isinstance(admin, AdminUnsupported) else admin.foreign_holders()
    except Exception as exc:  # health: allow BLE001 -- who holds it is extra; failing to find out must not replace the refusal
        logger.warning("Could not look up what holds %s: %s", db, exc)
        holders = []
    named = ", ".join(name_holder_pid(pid) for pid in sorted({pid for pid, _ in holders if pid > 0}))
    who = f"another process holds the database: {named}" if named else "a process that could not be named holds the database"
    return (f"{db} stayed locked for {waited_seconds:g} s: {who}. Stop it (a gateway: `hermes gateway stop`) "
            f"and run the {action} again")


def _safe_restore_db(src: Path, dst: Path) -> bool:
    """Restore only while holding the destination authority's maintenance reservation.

    Returns ``False``, without touching *dst*, when *src* fails the SQLite
    integrity check, when the runtime owns the profile, or when a canonical
    ``state.db`` epoch floor cannot be proven. A store file is restored by its
    store admin, which carries the runtime-epoch floor and the ``before_store_publish`` hook.
    """
    if _is_store_file(dst):
        admin = open_store_admin(dst, read_only=False)
        return not isinstance(admin, AdminUnsupported) and admin.restore_from(
            src, before_publish=_before_store_publish.get())
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    from hermes_cli.backup import verify_sqlite_integrity

    # backup() copies pages without validating their contents; its fallback
    # copies bytes even when SQLite rejected the source. Neither may touch the
    # destination until the snapshot passes the existing bounded integrity policy.
    source_check = verify_sqlite_integrity(src)
    if not source_check["valid"]:
        logger.error("Refusing SQLite restore from %s: %s", src, source_check["message"])
        return False
    if why := restore_refusal(src, dst):
        print(f"  ⚠ Restore: {dst} was left as it is: {why}")
        logger.error("Refusing SQLite restore of %s: %s", dst, why)
        return False
    try:
        with exclusive_maintenance([dst.absolute().parent, dst.resolve().parent]):
            return _restore_db_pages(src, dst)
    except (OwnershipConflict, OSError, sqlite3.Error) as exc:
        logger.error("%s", exc)
        return False


def _restore_destination_epoch(dst: Path) -> int:
    """The runtime epoch a restore over the store file *dst* keeps, read by its store admin: 0 for a missing file or
    epoch row; ``OSError`` pointing at transcript salvage when it cannot be read."""
    admin = open_store_admin(dst)
    if isinstance(admin, AdminUnsupported):
        raise OSError(f"{admin.capability} is unsupported by the {admin.backend_kind} storage backend; "
                      f"refusing in-place restore of {dst}")
    return admin.restore_epoch_floor()


def _restore_db_pages(src: Path, dst: Path) -> bool:
    """Restore a SQLite database from snapshot *src* into live *dst*.

    Uses SQLite's backup() API to write snapshot pages into the live
    database file, preserving the file's inode and WAL state so that
    any other process still holding the DB open (gateway, dashboard,
    another CLI session) sees the restored data on the next read —
    instead of continuing to serve stale cached pages from a replaced
    inode.

    The old approach was ``unlink() + move()``, which replaced the file
    under any live connection.  SQLite connections cache pages in
    per-connection page caches keyed by inode; after an unlink+move the
    old inode still existed (the live connection held a reference), so
    that connection continued serving the pre-restore data while new
    connections saw the restored snapshot — a partial/inconsistent
    state (issue #65942).

    By writing pages through the backup API the file inode is preserved,
    the WAL journal is updated correctly, and all connections (old and
    new) converge on the restored data.

    Falls back to the unlink+move approach on failure ONLY when no other
    process or in-process connection holds the file: replacing the inode
    under a live holder is the #90950 split-brain, so that branch fails
    closed (returns ``False``) and the caller reports the file as skipped.
    A lock another connection keeps past this connection's busy timeout is
    a live holder too: refused (``False``) with *dst* unchanged.
    Callers go through ``_safe_restore_db``, which validates *src* and holds
    the maintenance reservation around this publication.
    """
    from hermes_cli.backup_sqlite import LOCK_WAIT_SECONDS, _lock_wait_guard, _SQLiteBackupTimeout
    from hermes_cli.sqlite_safe_read import connect_tracked

    dst_conn: Optional[sqlite3.Connection] = None
    try:
        dst_conn = connect_tracked(str(dst), tracking_path=dst, timeout=LOCK_WAIT_SECONDS)
        # This connection checkpoints (TRUNCATE, then again at close) and rewrites every page of a possibly
        # live state.db: it needs the same macOS F_FULLFSYNC barrier as the owner's writer (t_e8c62e86).
        from sqlite_support import _apply_macos_checkpoint_barrier, _enforce_macos_synchronous_full, zero_freed_pages
        zero_freed_pages(dst_conn)  # as the stores' own connections: the pages it frees may hold a deleted chat's text
        _apply_macos_checkpoint_barrier(dst_conn)
        _enforce_macos_synchronous_full(dst_conn)
        try:
            # Force a WAL checkpoint so the backup starts from a clean
            # state rather than writing on top of a deep WAL.
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as exc:
            # Optional: backup() still publishes over a deep WAL, just less tidily.
            logger.debug("Pre-restore WAL checkpoint of %s skipped: %s", dst, exc)
        src_conn = sqlite3.connect(read_only_db_uri(src), uri=True)  # health: allow HX015 -- the backup being restored, not a live store
        try:
            try:
                src_conn.backup(dst_conn, progress=_lock_wait_guard())
            except _SQLiteBackupTimeout:  # no fallback: it would replace a file that is in use
                dst_conn.close()
                logger.error("Restore refused: %s", held_db_message(dst, LOCK_WAIT_SECONDS))
                return False
        finally:
            src_conn.close()
        dst_conn.close()
        # Restore original file permissions from the snapshot
        try:
            mode = src.stat().st_mode
            dst.chmod(mode)
        except OSError as exc:
            # The data is restored; only the snapshot's file mode could not be carried over.
            logger.warning("Restored %s but could not apply the snapshot's file mode: %s", dst, exc)
        return True
    except (sqlite3.Error, OSError, ValueError) as exc:  # ValueError: an unrepresentable path
        logger.warning("SQLite safe restore failed for %s -> %s: %s", src, dst, exc)
        # Release our own handle on *dst* before the fallback: on Windows an
        # open connection blocks unlink() with WinError 32, which would make
        # the fallback below dead code exactly when it is needed.
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error as close_exc:
                logger.debug("Closing %s before the fallback restore failed: %s", dst, close_exc)
        # Fallback: unlink+move (the old approach).  This still works for
        # the common case where no other process holds the DB open.
        from hermes_cli.sqlite_safe_read import (
            LiveConnectionError,
            offline_file_access,
        )

        try:
            # The store admin's scan covers Linux, macOS and Windows and reports
            # a scan it could not finish as a (-1, reason) holder. A backend
            # with no admin cannot scan at all, which is unknown, not clear.
            admin = open_store_admin(dst)
            holders = (
                [(-1, f"{admin.capability} is unsupported by the {admin.backend_kind} storage backend")]
                if isinstance(admin, AdminUnsupported)
                else admin.foreign_holders()
            )
            if holders:
                # Replacing the inode under a live holder is the #90950
                # corruption class: the holder keeps writing through a
                # deleted-inode fd (split brain), and removing its sidecars
                # detaches the WAL index it is checkpointing through. The
                # backup-API path above is the live-safe route; if it failed,
                # fail closed rather than corrupt.
                logger.error(
                    "Refusing unlink+move restore of %s: other processes hold "
                    "the database or its WAL open, or the holder scan could not "
                    "rule them out (%s). Stop them and retry.",
                    dst, holders,
                )
                return False
            # The foreign-pid scan above deliberately excludes THIS process,
            # but an in-process SessionDB (the agent's own handle during
            # /backup snapshot restore, a second SessionDB instance, a read pool)
            # is exactly as much of a live holder: unlinking the DB and its
            # sidecars under it leaves this process on deleted-inode fds —
            # the same #90950 split brain, produced first-party (proven live
            # on main: `/proc/self/fd` shows `state.db-wal (deleted)` right
            # after this fallback ran under a tracked connection).
            # ``offline_file_access`` fails CLOSED when any tracked
            # connection to *dst* is live and holds the connection-lifecycle
            # lock across the whole swap so no new connection can appear
            # mid-replace.
            with offline_file_access(dst, what="unlink+move restore of"):
                from hermes_cli.backup import verify_sqlite_integrity
                from hermes_cli.backup_sqlite import _safe_copy_db

                tmp = dst.parent / f".{dst.name}.snap_restore"
                tmp.unlink(missing_ok=True)
                # Copied through SQLite, never byte for byte: a snapshot whose pages sit in its
                # -wal has a main file that alone opens as an empty or unreadable database.
                if not _safe_copy_db(src, tmp) or verify_sqlite_integrity(tmp)["valid"] is not True:
                    tmp.unlink(missing_ok=True)
                    logger.error("Refusing unlink+move restore of %s: no verified copy of %s", dst, src)
                    return False
                tmp.chmod(src.stat().st_mode)
                dst.unlink(missing_ok=True)
                # Drop the destination's sidecars before installing the
                # snapshot. The snapshot is a checkpointed ``sqlite3.backup()``
                # image (see ``_safe_copy_db``) that owns no WAL, so any
                # ``-wal``/``-shm`` still sitting here describes the database we
                # just unlinked — an ungracefully killed gateway leaves them
                # behind, which is exactly when a restore gets run. SQLite
                # replays that foreign WAL over the restored file on the next
                # open and the database comes up "malformed" (or silently
                # resurrects post-snapshot rows). Same reasoning as
                # ``_EXCLUDED_SUFFIXES``, applied to the restore destination.
                for _sidecar_suffix in ("-wal", "-shm", "-journal"):
                    dst.with_name(dst.name + _sidecar_suffix).unlink(missing_ok=True)
                shutil.move(str(tmp), str(dst))
            return True
        except LiveConnectionError as exc2:
            logger.error(
                "Refusing unlink+move restore of %s: %s Close the in-process "
                "database handles (or restart Hermes) and retry.",
                dst, exc2,
            )
            return False
        except (OSError, ValueError) as exc2:  # ValueError: a path the OS cannot represent
            logger.error("Fallback restore also failed for %s -> %s: %s", src, dst, exc2)
            return False


_WHOLE_ATTEMPTS = 3  # fresh copies of a state.db whose home went on between its copy and that of a session file
# What this copy-out run folded into the copy of ``state.db`` it made, by the place the file was fetched from; None
# outside a run. Only a file at such a place that the copy is shown to hold is left out of what the run writes.
_FOLDED: ContextVar[Optional[dict]] = ContextVar("session_files_folded_into_a_copy", default=None)


@contextmanager
def copy_out_run() -> Iterator[dict]:
    """One run of a command that copies a home out (a backup, a snapshot, an export, a pack). It leaves a session's
    file out of what it writes only when it has itself folded that very file into its copy of ``state.db``
    (:func:`folded_into_copy`): the copy's own registry named it, never a look at the home's. Every other file under
    ``sessions/<2 hex>/`` is carried as before this rule, whatever happened to the home between two steps of the run.
    No such run changes or removes anything under the home's ``sessions/`` folder, or makes anything there but
    the empty ``-wal`` and the ``-shm`` a read leaves (``tests/hermes_cli/test_copy_out_never_writes_the_live_sessions_folder.py``), and a home that keeps sessions
    in files behind a link is refused before the run starts (:func:`linked_session_files`).
    Yields what was folded so far: ``{place of the file in the home: what the fetched file said it was}``."""
    folded: dict = {}
    token = _FOLDED.set(folded)
    try:
        yield folded
    finally:
        _FOLDED.reset(token)


def folded_into_copy(path: Path, *, place: Optional[Path] = None) -> bool:
    """Whether the copy of ``state.db`` this run made holds what the file at ``path`` holds: ``path`` (or ``place``,
    for a copy of the file that lies elsewhere) is the place a file was fetched from and folded, and the file at
    ``path`` is that file by its own word (block and heat) at a version the folded one went through
    (``StoreAdmin.session_file_held_in``). Not by the session's name: a file of that name in another shard, another
    heat's file a restore or a heat put at the place meanwhile, and a later version of the folded one may each hold
    turns the copy lacks. True too when the place was folded and no file is at ``path`` any more (a fold and the
    sweep after it, or a new heat, took it away meanwhile): nothing is there to carry, and that is no fault of the
    run. False outside a run and while nothing was folded, which is every home with no session in a file: no file
    is opened to tell."""
    folded = (_FOLDED.get() or {}).get(place or path)
    if folded is None:
        return False
    return _file_door(path).session_file_held_in(folded, live=place is None) or not os.path.lexists(path)


@contextmanager
def keeping_copy(src: Path) -> Iterator[None]:
    """Around the step that keeps a run's copy of ``src`` (writes it into the archive). When the step fails the copy
    is not kept, so nothing counts as folded into it any more: the session files of that home are carried."""
    try:
        yield
    except BaseException:
        folded = _FOLDED.get()
        for place in [place for place in folded or () if place.parents[2] == src.parent]:
            del folded[place]
        raise


def whole_store_copy(copy_to: Callable[[Path], bool], src: Path, dst: Path) -> bool:
    """Copy the store ``src`` to ``dst`` with ``copy_to`` (its admin's ``backup_to``). A ``state.db`` copy is then
    brought to hold every session it says is in a file of its own (``StoreAdmin.make_whole``), each file fetched
    from beside ``src``, which is only read; the sessions folded are noted for the run (:func:`copy_out_run`). A
    copy that cannot be made whole is not kept: False with ``dst`` removed and the session and the reason printed
    (as when no copy can be made, which is False too). A refusal that says the home went on between the two copies
    starts again from a fresh copy, ``_WHOLE_ATTEMPTS`` times in all."""
    for attempt in range(_WHOLE_ATTEMPTS):
        if not copy_to(dst):
            return False
        if "state.db" not in (src.name, src.resolve().name):
            return True
        try:
            copy = open_store_admin(dst, read_only=False, provider="sqlite")  # reads no configuration
            if isinstance(copy, AdminUnsupported):
                raise CopyNotWhole(None, "store", f"{dst} cannot be asked which sessions it says are in files")
            done, folded = copy.make_whole(src.parent), _FOLDED.get()
            if folded is not None:
                folded.update((src.parent / copy.session_place(file.record.session_id).relative_to(dst.parent), file)
                              for file in done.files)
            return True
        except (PersistenceError, OSError) as exc:
            for side in ("", "-wal", "-shm", "-journal"):
                dst.with_name(dst.name + side).unlink(missing_ok=True)
            if isinstance(exc, CopyNotWhole) and exc.retry and attempt + 1 < _WHOLE_ATTEMPTS:
                continue
            session = getattr(exc, "session_id", None)
            why = f"session {session!r}: {exc}" if session else str(exc)
            print(f"  ⚠ Backup: {src} NOT captured, its copy does not hold every message: {why}")
            logger.error("The copy of %s was not kept, it could not be made whole: %s", src, why)
            return False
    return False


def quick_session_files(home: Path) -> list[str]:
    """Every SQLite file in a shard of ``home`` (``sessions/<2 hex>/<name>.db``), relative to it: a session's own
    file, or another program's database. None on a home that never had one."""
    return sorted(path.relative_to(home).as_posix() for path in (home / "sessions").glob("[0-9a-f][0-9a-f]/*.db")
                  if path.is_file() and not path.is_symlink())


def quick_snapshot_entries(state_files, home: Path, manifest, failed_dbs: list[str]):
    """What a quick snapshot goes through: ``state_files``, then the files in the shards of ``sessions/``, but for
    those this run folded into its copy of ``state.db`` (:func:`folded_into_copy`). What is left is carried as a
    plain file: a session's file ``state.db`` does not name (one a restore or a fold left in its shard, which may
    hold the only copy of its turns), another program's database. They are left out, and that is said, when
    ``state.db`` did not reach ``manifest`` (over the size cap, a failed copy, a copy that could not be made
    whole): the snapshot is then not a copy of the home's sessions at all. On a home with no ``state.db`` nothing
    else says so, and each is named in ``failed_dbs``, as is a database behind a dead link."""
    yield from state_files
    # A link to a file that is gone: there is a store, and no copy of it. The cron pair names its own.
    failed_dbs += [rel for rel in state_files if rel.endswith(".db") and rel not in failed_dbs
                   and (home / rel).is_symlink() and not (home / rel).exists()]
    session_files = quick_session_files(home)
    if "state.db" in manifest:
        yield from (rel for rel in session_files if not folded_into_copy(home / rel))
    elif session_files:
        print(f"  ⚠ Snapshot: {len(session_files)} session file(s) NOT captured: state.db was not, "
              "and they are restored only with it")
        logger.warning("Quick snapshot left out %d session file(s): state.db was not captured", len(session_files))
        if not os.path.lexists(home / "state.db"):
            failed_dbs += session_files


def quick_walk_leaves_out(path: Path, rel: str, failed_dbs: list[str]) -> bool:
    """What a quick snapshot does not take of a folder it copies: scratch checkouts and attachments, another reader's
    private database copies, every file SQLite keeps beside a live database, what a killed import left, and what is no file. Of the last, a
    ``*.db`` that is a link (its file is gone, or it leads to a folder), or that may not be looked at, is a database
    without a copy: named in ``failed_dbs``."""
    if not {"workspaces", "attachments", ".sqlite-snapshots"}.isdisjoint(rel.split("/")) or is_database_sidecar(path):
        return True
    if os.path.isfile(path):  # False, on every Python, for one in a folder that may be listed but not entered
        return is_import_staging(path.name)  # a killed import's copy of a board
    if path.suffix == ".db" and (os.path.islink(path) or not os.path.isdir(path)):
        failed_dbs.append(rel)
    return True


def quick_walk(folder: Path, home: Path, live_db_of: Callable[[Path], Path | None],
               manifest, failed_dbs: list[str]) -> Iterator[tuple[Path, str]]:
    """The files a quick snapshot takes of a ``folder`` it copies, each with its name under ``home``. Rollback copies
    (``live_db_of`` names their database) come last, when the caller has copied the rest: beside a database that is in
    ``manifest`` and not in ``failed_dbs`` they are not taken and not opened, and their number is printed. Any other
    one may be the only good copy the snapshot can have. What ``quick_walk_leaves_out`` names is never taken."""
    rollback_copies, left_out = [], 0
    for path in folder.rglob("*"):
        rel = path.relative_to(home)
        live = live_db_of(rel)
        if live is not None:
            rollback_copies.append((path, rel.as_posix(), live.as_posix()))
        elif not quick_walk_leaves_out(path, rel.as_posix(), failed_dbs):
            yield path, rel.as_posix()
    for path, name, live_name in rollback_copies:
        if live_name in manifest and live_name not in failed_dbs:
            left_out += path.is_file() and not name.endswith(("-wal", "-shm", "-journal"))
        elif not quick_walk_leaves_out(path, name, failed_dbs):
            yield path, name
    if left_out:
        print(f"  Snapshot: rollback copies of a database left out of {folder.relative_to(home).as_posix()}: "
              f"{left_out} (*.db.bak-* and the like); the files themselves stay where they are")


def without_listed_sidecars(snap_dir: Path, files: dict) -> dict:
    """The ``files`` of a snapshot's manifest without the ``-wal`` and ``-shm`` an older version copied from the live
    boards. Each is renamed ``*.not-restored`` first: beside the snapshot's copy, SQLite would replay it over that."""
    kept = {}
    for rel, size in files.items():
        path = snap_dir / rel
        if not (rel.endswith((".db-wal", ".db-shm", ".db-journal")) and path.resolve().is_relative_to(snap_dir.resolve())):
            kept[rel] = size
        elif path.is_file():
            os.replace(path, f"{path}.not-restored")
            logger.warning("Snapshot %s: %s is from the live database, not from its copy; not restored", snap_dir.name, rel)
    return kept


def restorable_store_copy(src: Path, dst: Path) -> bool:
    """False when ``dst``, the copy a snapshot took of the database at ``src``, is one a restore would refuse. Such
    a copy is no recovery point, and counted as one it would rotate the last restorable snapshot out: the backup
    API copies pages and does not read them, so the copy of a damaged database is made without an error.

    Two reads, the two a restore makes of it. A ``state.db`` copy's runtime epoch (``restore_epoch_floor``), on a
    read-only connection: a copy that fails it is removed. Then, for every database, the bounded integrity check
    (``verify_sqlite_integrity``: every page up to 2 GiB, header and schema above): it sees a damaged table the
    epoch read does not touch. A copy that fails it is kept, and that is printed: it is all the snapshot has of
    that database, for ``hermes sessions recover``. What either read left beside the copy is taken away."""
    from hermes_cli.backup import verify_sqlite_integrity

    made = [side for side in ("-wal", "-shm") if not os.path.lexists(f"{dst}{side}")]
    try:
        if "state.db" in (src.name, src.resolve().name):
            copy = open_store_admin(dst, read_only=True, provider="sqlite")
            if not isinstance(copy, AdminUnsupported):
                copy.restore_epoch_floor()
        check = verify_sqlite_integrity(dst)
        if not check["valid"]:
            print(f"  ⚠ Snapshot: the copy of {src.name} fails the check a restore makes ({check['message']}); "
                  "older snapshots are kept")
            logger.error("The snapshot's copy of %s fails the integrity check: %s", src, check["message"])
        return bool(check["valid"])
    except OSError as exc:
        logger.error("The snapshot's copy of %s cannot be read as a database: %s", src, exc.__cause__ or exc)
        dst.unlink(missing_ok=True)
        return False
    finally:
        for side in made:
            dst.with_name(dst.name + side).unlink(missing_ok=True)


def unrestorable_copies(home: Path, staging: Path, rels: Iterable[str]) -> list[str]:
    """Those of ``rels`` a snapshot holds a database copy of that a restore would refuse (:func:`restorable_store_copy`),
    for a copy the snapshot took by another path than its own (the cron pair's, under the cron lock): it is kept, and
    named among the failed databases, so the snapshot does not count toward retention."""
    return [rel for rel in rels if (staging / rel).is_file() and not restorable_store_copy(home / rel, staging / rel)]


def snapshot_failure_level(exc: BaseException) -> int:
    """How loud the failure of a sibling profile's pre-update snapshot is: WARNING when the home the update runs
    in is set to session files outside a lab home (no store opens under that configuration, so no profile gets a
    snapshot); DEBUG for any other, as before."""
    refused = isinstance(exc, SessionFileRefused) and exc.reason == "lab"
    return logging.WARNING if refused else logging.DEBUG


def _session_door(home: Path):
    """The door to the session files of the ``state.db`` in ``home`` (a profile, or a snapshot of one); None under
    a backend that has none."""
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_profile_repair, profile_scope

    admin = open_profile_repair(profile_scope(home=home), read_only=True)
    return None if isinstance(admin, AdminUnsupported) else admin


def is_session_file(rel: str) -> bool:
    """Whether a home-relative path is where a session's own file lies (``sessions/<2 hex>/<name>.db``)."""
    parts = Path(rel).parts
    return (len(parts) == 3 and parts[0] == "sessions" and len(parts[1]) == 2
            and all(c in "0123456789abcdef" for c in parts[1]) and parts[2].endswith(".db"))


def _snapshot_epochs_restorable(files, entry_paths) -> bool:
    """False (logged) when any listed ``state.db`` destination cannot prove its runtime epoch."""
    for rel in files:
        entry = entry_paths(rel)
        if entry and entry[0].exists() and "state.db" in (entry[1].name, entry[1].resolve().name):
            try:
                _restore_destination_epoch(entry[1])
            except OSError as exc:
                logger.error("%s", exc)
                return False
    return True


@dataclass(frozen=True)
class SnapshotEntry:
    """What a file listed in a snapshot's manifest is, and what keeps it from being restored (None: nothing)."""
    kind: Literal["database", "auth", "file"]
    fault: Optional[str] = None


def snapshot_entry(rel: str, src: Path, snap_dir: Path, *, pages: bool = True, database: bool = False) -> SnapshotEntry:
    """The one judge of a listed file: the preflight, the writer and the count of what was not restored all ask it,
    so none of them lets through what another refuses. ``src`` is the file a restore of ``rel`` reads. Restorable
    is a regular file inside ``snap_dir`` (no folder, no link that leaves it or leads nowhere) that can be read; a
    database, by ``is_database_file`` and not by its name (``database``: known to be one from elsewhere, whatever is
    left of its header), that passes the integrity check its restore makes
    (``pages=False`` for the writer: ``_safe_restore_db`` makes that check on the pages it is about to copy); an
    ``auth.json`` that holds an auth store."""
    kind: Literal["database", "auth", "file"] = "file"
    fault = None
    if not (snap_dir / rel).resolve().is_relative_to(snap_dir.resolve()):
        fault = f"{rel} is listed in the snapshot's manifest and is a link out of the snapshot"
    elif not src.is_file():
        fault = f"{rel} is listed in the snapshot's manifest and is not in the snapshot"
    elif not os.access(src, os.R_OK):
        fault = f"the snapshot's {rel} cannot be read"
    elif rel == "auth.json":  # by its place, before any look at its bytes: a database there is no auth store
        kind = "auth"
        try:
            _snapshot_auth_store(src)
        except ValueError as exc:
            fault = f"the snapshot's {rel} cannot be restored ({exc})"
    elif database or is_database_file(src):
        from hermes_cli.backup import verify_sqlite_integrity

        kind = "database"
        if pages and not (check := verify_sqlite_integrity(src))["valid"]:
            fault = f"the snapshot's {rel} cannot be restored ({check['message']})"
    return SnapshotEntry(kind, fault)


def destination_fault(rel: str, dst: Path) -> Optional[str]:
    """What stands in the home where a restore writes ``rel`` and keeps the file from being written there: a
    folder or anything else that is no regular file (a copy "onto" a folder lands inside it, under another name),
    or a parent that is no folder. None when the place holds a regular file or nothing."""
    if dst.exists() and not dst.is_file():
        return f"{rel} in the home is not a regular file, and a restore does not write it (move it away first)"
    parent = next((p for p in dst.parents if p.exists()), None)
    if parent is not None and not parent.is_dir():
        return f"{rel} cannot be written: {parent.name} in the home is not a folder (move it away first)"
    return None


def snapshot_faults(snap_dir: Path, files: Iterable[str], *, pages: bool = True) -> list[str]:
    """Why a restore would refuse the snapshot in ``snap_dir`` for what the snapshot itself holds: the fault
    :func:`snapshot_entry` finds in each file its manifest lists (a session's own file is folded, not judged).
    Empty for a snapshot that is a recovery point. Rotation counts by this (``backup_snapshot_prune``): asked only
    at restore, a snapshot no restore takes would still take the place of one it does."""
    return [fault for rel in files if not is_session_file(rel)
            and (fault := snapshot_entry(rel, snap_dir / rel, snap_dir, pages=pages).fault)]


def named_snapshot_faults(staging: Path, files: Iterable[str]) -> list[str]:
    """:func:`snapshot_faults` of the snapshot being made, each printed: what its manifest records as
    ``unrestorable``. With any, the snapshot is kept for salvage and takes no restorable one's place. No database
    is read a second time (``pages=False``): each copy went through :func:`restorable_store_copy` on its way
    in, and one that failed is in the manifest's ``failed_dbs``, which rotation counts the same way."""
    faults = snapshot_faults(staging, files, pages=False)
    for fault in faults:
        print(f"  ⚠ Snapshot: {fault}; a restore would refuse this snapshot, so older ones are kept")
        logger.error("Quick snapshot is not restorable: %s", fault)
    return faults


def snapshot_restorable(files, entry_paths, source, home: Path, snap_dir: Path, databases: Iterable[str] = ()) -> bool:
    """The preflight of a snapshot restore, before it writes anything: False, each reason printed, when a listed
    file cannot be restored (:func:`snapshot_entry`; ``source(rel, src)`` is the file that restore reads; one of
    ``databases``, the manifest's record, or one whose place in the home holds a database, is judged as one), when
    the place it goes to lies behind a link out of ``home`` (a restore does not write through one) or holds what
    is no regular file (:func:`destination_fault`), or when a ``state.db`` destination cannot prove its runtime
    epoch. Found only while writing, any of them leaves a home
    with some files rolled back and others not. A session's own file is not judged here:
    ``restored_snapshot_state`` folds those."""
    refused = []
    for rel in files:
        entry = entry_paths(rel)
        if is_session_file(rel):
            continue
        database = rel in databases or (entry is not None and entry[1].is_file() and is_database_file(entry[1]))
        why = snapshot_entry(rel, source(rel, snap_dir / rel), snap_dir, database=database).fault
        if why is None and entry is None:
            dst = home / rel
            link = f"is a symbolic link to {os.readlink(dst)}" if dst.is_symlink() else "is reached through a link"
            why = f"{rel} {link}, out of the home, and a restore does not write through it (put the file itself there)"
        why = why or (entry and destination_fault(rel, entry[1]))
        if why:
            refused.append(why)
    for why in refused:
        print(f"  ✗ Restore: {why}; nothing was restored")
        logger.error("Snapshot restore refused before any file was changed: %s", why)
    return not refused and _snapshot_epochs_restorable(files, entry_paths)


def session_file_place(parts: Iterable[str]) -> bool:
    """Whether a path under an install root is where a home keeps a session's own file: ``sessions/<2 hex>/<name>.db``
    directly under the root home or under a named profile's."""
    parts = tuple(parts)
    home = parts[:-3]
    return (len(parts) >= 3 and is_session_file("/".join(parts[-3:]))
            and (not home or (len(home) == 2 and home[0] == "profiles")))


def _file_door(path: Path, *, read_only: bool = True) -> StoreAdmin:
    """The admin handle of one database file, whatever the home it lies in is configured for: no configuration is
    read. The ``sqlite`` provider always has it."""
    return cast(StoreAdmin, open_store_admin(path, read_only=read_only, provider="sqlite"))


def _own_word_session_file(path: Path) -> bool:
    """Whether the file at ``path`` is a session's own file by the file's own word. Another program's database at
    such a place is not, and is restored as any database."""
    return _file_door(path).is_session_file()


def sessions_named_by(db_path: Path, *, strict: bool = False) -> list[str]:
    """The sessions a ``state.db`` says are in files of their own, in one read. ``CopyNotWhole`` when that cannot
    be told: a COPY that cannot say it is not put into a home."""
    door = _file_door(db_path)
    if not hasattr(door, "sessions_named_in_files"):  # a chat left open over the update that brought this code
        raise CopyNotWhole(None, "restart", "this process loaded Hermes's storage code before an update and cannot "
                                            "say which sessions a state.db names in files: restart it and run this again")
    return door.sessions_named_in_files(strict=strict)


def places_named_by(db_path: Path) -> frozenset[str]:
    """Where, relative to its home, each file lies that a ``state.db`` names (``sessions_named_by``). A file is a
    named session's by its PLACE: one with the session's name in another shard is a file nobody names."""
    door = _file_door(db_path)
    return frozenset(door.session_place(session_id).relative_to(db_path.parent).as_posix()
                     for session_id in sessions_named_by(db_path))


def not_whole_reason(what: str, exc: CopyNotWhole) -> str:
    """Why ``what`` (the ``state.db`` of an archive or of a snapshot) is not put into a home, as what happened: only
    one that names a session is said to name one."""
    if exc.reason == "restart":
        return str(exc)
    if exc.reason in ("registry", "unread"):
        return f"{what} cannot be read as a session database ({exc.__cause__ or exc})"
    return f"{what} names a session in a file of its own and cannot be brought to hold it ({exc})"


def replaced_registry(db_path: Path) -> list[str]:
    """The sessions the ``state.db`` that is about to be replaced says are in files of their own: once it is
    replaced no registry names those files, and they are set aside (``set_replaced_aside``). Read under the home's
    maintenance reservation, which a heat needs too. A store that cannot be read names none: its session files
    stay at their places, where no sweep deletes them, so no message is lost by that."""
    if not db_path.is_file():
        return []
    try:
        return _file_door(db_path).sessions_named_in_files(live=True)
    except (PersistenceError, OSError, ValueError):
        return []


def set_replaced_aside(db_path: Path, named: list[str]) -> list[str]:
    """After ``db_path`` was replaced: move the files its old registry named into ``sessions/.trash`` as
    ``*.replaced`` and say how many; one line for each that is still at its place. Nothing is deleted. Not before
    the replacement: a registry that names a file that was moved away is a half-changed home."""
    if not named:
        return []
    done = _file_door(db_path).set_session_files_aside(named)
    if done.moved:
        print(f"  ⚠ {len(done.moved)} session file(s) the replaced {db_path.name} had named are kept in "
              f"{done.moved[0].parent} as *.replaced; `hermes sessions purge` removes those that are plain copies")
        logger.warning("%d session file(s) the replaced %s had named were set aside in %s", len(done.moved), db_path,
                       done.moved[0].parent)
    return [f"session {session_id}: its file was not set aside and is still at its place ({why})"
            for session_id, why in done.left]


_WHOLE_PREFIX, _MEMBER_PREFIX = ".state-whole-", ".import-session-"
_STAGING_MARK = ".hermes-staging"
_STAGING_KEPT_S = 24 * 3600  # a younger folder may be a running import's: one is made before the reservation is held


def mark_staging(folder: Path) -> None:
    """Write into a staging folder this code made the marker that says so: the folder's own name. A folder that
    a kill left is known by it, never by its name alone."""
    (folder / _STAGING_MARK).write_bytes(os.fsencode(folder.name))


@contextmanager
def _staging(folder: Path, prefix: str):
    """A marked staging folder of this run's own in ``folder``, removed when the run is done with it."""
    with tempfile.TemporaryDirectory(prefix=prefix, dir=folder) as work:
        mark_staging(Path(work))
        yield Path(work)


def sweep_staging(folder: Path) -> None:
    """Remove from ``folder`` the staging folders a killed run left more than a day ago: those that hold the marker
    of the run that made them. One listing of ``folder``; a killed run's folder can hold a full ``state.db``."""
    with suppress(OSError):
        for entry in list(os.scandir(folder)):
            with suppress(OSError):
                if (entry.name.startswith((_WHOLE_PREFIX, _MEMBER_PREFIX)) and not entry.is_symlink()
                        and Path(entry.path, _STAGING_MARK).read_bytes() == os.fsencode(entry.name)
                        and time.time() - entry.stat(follow_symlinks=False).st_mtime > _STAGING_KEPT_S):
                    shutil.rmtree(entry.path, ignore_errors=True)


def _copied_leaving_nothing(src: Path, dst: Path) -> bool:
    """Copy the database ``src`` (a snapshot's file) to ``dst`` with the backup API, and take away the ``-wal``
    and ``-shm`` that reading it made beside it: a snapshot is not written in."""
    made = [side for side in ("-wal", "-shm") if not os.path.lexists(f"{src}{side}")]
    try:
        return bool(_file_door(src).backup_to(dst))
    finally:
        for side in made:
            Path(f"{src}{side}").unlink(missing_ok=True)


def fetch_from_snapshot(root: Path) -> Callable[[Path], Callable[[str, Path], bool]]:
    """What brings a session file a snapshot's ``state.db`` names out of the snapshot folder ``root``: the file
    at the same place under it. False for a file the snapshot does not hold; one a link leads to is not held."""
    def under(staging: Path) -> Callable[[str, Path], bool]:
        def fetch(session_id: str, dest: Path) -> bool:
            src = root / dest.relative_to(staging)
            if src.resolve() != root.resolve() / dest.relative_to(staging) or not src.is_file():
                return False
            if not _copied_leaving_nothing(src, dest):
                raise SessionFileRefused("unknown", f"{src} is there and could not be copied; nothing was changed")
            return True

        return fetch

    return under


@contextmanager
def whole_state_db(source: Path, home: Path, fetch: Callable[[Path], Any], *, take: bool = False,
                   strict: bool = False):
    """A ``state.db`` that names no session in a file, to put into ``home`` in place of ``source`` (an archive's
    member, a snapshot's file): ``source`` itself when it names none, which is one read of it. Else a copy in a
    folder of its own under ``home`` (never beside ``source``: a snapshot is not written in), with every file it
    names folded in; ``fetch(folder)`` is what brings each named file there (``StoreAdmin.make_whole``). With
    ``take`` the caller owns ``source`` and it is moved, not copied. ``CopyNotWhole`` when it cannot be made
    whole; nothing in ``home`` but that folder was touched, and a kill leaves the folder for a later call, which
    knows it by the marker written into it (``mark_staging``) and removes no other folder (``sweep_staging``)."""
    sweep_staging(home)
    if not sessions_named_by(source, strict=strict):
        yield source
        return
    with _staging(home, _WHOLE_PREFIX) as work:
        copy = work / "state.db"
        if take:
            os.replace(source, copy)
        elif not _copied_leaving_nothing(source, copy):
            raise CopyNotWhole(None, "staging", f"{source} could not be copied to be made whole")
        _file_door(copy, read_only=False).make_whole(fetch(work))
        yield copy


def _member_to(zf: zipfile.ZipFile, member: str, dest: Path) -> None:
    """Take one member out of an archive to ``dest``, streamed."""
    with zf.open(member) as src:
        with open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)


class SessionFileMembers:
    """The session files of one archive during an import into the install at ``root``. None is ever written to a
    session's place in a home: one that the archive's ``state.db`` of the same home names is folded into that
    ``state.db`` before it is put into the home (``fetch``); any other is carried into the home's ``sessions/.trash``,
    and that is said (``left_out``)."""

    def __init__(self, zf: zipfile.ZipFile, root: Path) -> None:
        self.zf, self.root, self._named = zf, root, {}
        self._waiting: dict[str, list[tuple[str, Path]]] = {}  # archived state.db -> the members it is to take in
        self._imported: set[str] = set()
        sweep_staging(root)

    def _names(self, state_member: str) -> Optional[frozenset[str]]:
        """Where the files lie that the archive's ``state_member`` names (``places_named_by``); None when the archive has no such
        member. None are known when it cannot be told: that member then fails on its own."""
        if state_member not in self._named:
            self._named[state_member] = None
            with suppress(KeyError), _staging(self.root, _MEMBER_PREFIX) as work:
                self.zf.getinfo(state_member)
                self._named[state_member] = frozenset()
                _member_to(self.zf, state_member, work / "state.db")
                with suppress(PersistenceError):
                    self._named[state_member] = places_named_by(work / "state.db")
        return self._named[state_member]

    def left_out(self, member: str, target: Path) -> Optional[str]:
        """None for a member that is imported as any database: one that is not at a session file's place, or that
        the archive's ``state.db`` of the same home does not name and that is not a session's own file by the
        file's own word (read from a copy taken out of the archive), at a place where no session's file is: none
        by the word of the file that lies there, and none the home's ``state.db`` names. Else why it is not
        written to its place in the home.
        Empty for one the archive's ``state.db`` of the same home names: that ``state.db`` takes the file in,
        whatever the file holds (one it cannot take in fails that ``state.db``). A session's own file that
        ``state.db`` does not name may hold the only copy of its turns (a restore or a kill left it in its shard,
        and a backup carries it on purpose): it is carried into the home's ``sessions/.trash``, where
        ``hermes sessions purge`` removes it once ``state.db`` holds its every message. That is said, and is empty
        too; with no ``state.db`` of its home in the archive it is the reason the import is not complete."""
        if not session_file_place(target.relative_to(self.root).parts):
            return None
        state_member = member[:-len("/".join(target.parts[-3:]))] + "state.db"
        named = self._names(state_member)
        if named and "/".join(target.parts[-3:]) in named:
            self._waiting.setdefault(state_member, []).append((member, target))
            return ""
        with _staging(self.root, _MEMBER_PREFIX) as work:
            taken = work / target.name
            _member_to(self.zf, member, taken)
            if not _own_word_session_file(taken):
                # A file that could not be set aside is named by no registry and is still a session's file.
                state = target.parents[2] / "state.db"  # the file it names is at ITS place, not in any shard
                if ((os.path.lexists(target) and _own_word_session_file(target))
                        or target in map(_file_door(state).session_place, replaced_registry(state))):
                    return ("a session's file is at this place (by the file's own word, or the home's state.db "
                            "names it); it was not written over, and the file is as it was")
                return None
            kept = _file_door(taken, read_only=False).keep_aside(target.parents[2])
        where = (f"its turns are not in the home's state.db unless that held them already. It is kept as {kept}, "
                 "which only `hermes sessions purge` removes; whatever is at its place in the home is as it was")
        if named is None:
            return f"a session's own file, and the archive holds no state.db of its home: {where}"
        print(f"  ⚠ {target.relative_to(self.root)}: a session's own file that the archive's state.db does not name: "
              f"{where}")
        return ""

    def imported(self, state_member: str) -> None:
        """The archived ``state_member`` was put into its home, with the files it names folded into it."""
        self._imported.add(state_member)

    def not_folded(self) -> list[str]:
        """After the last member: one line for each session file an archived ``state.db`` names when that
        ``state.db`` was not put into its home (refused for another file it names, failed, left out), so that
        nothing took the file in. It is carried into the home's ``sessions/.trash`` as a file no ``state.db``
        names is, and the line says where it is, or why it could not be kept."""
        lines = []
        untold: dict[Path, str] = {}  # a home whose state.db could not be asked: one wait an import, not one a file
        for state_member, waiting in self._waiting.items():
            for member, target in () if state_member in self._imported else waiting:
                rel = display_text(target.relative_to(self.root).as_posix())
                try:
                    with _staging(self.root, _MEMBER_PREFIX) as work:
                        _member_to(self.zf, member, work / target.name)
                        door = _file_door(work / target.name, read_only=False)
                        # A home that holds its every message already (an import run again) needs no second copy.
                        try:
                            why = untold.get(target.parents[2]) or door.why_not_a_copy(target.parents[2])
                        except SessionFileRefused as exc:
                            why = untold[target.parents[2]] = str(exc)
                        if not why:
                            continue
                        kept = door.keep_aside(target.parents[2])
                except (OSError, PersistenceError, zipfile.BadZipFile, EOFError, RuntimeError) as exc:
                    lines.append(f"  {rel}: the archive's state.db names it and was not imported, and the file could "
                                 f"not be kept either ({exc})")
                    continue
                lines.append(f"  {rel}: the archive's state.db names it and was not imported, and {why}. It is kept "
                             f"as {kept}, which only `hermes sessions purge` removes")
        return lines

    def fetch(self, state_member: str) -> Callable[[Path], Callable[[str, Path], bool]]:
        """What brings a file the archived ``state_member`` names out of the archive: the member at the file's
        place under the same home. False for a file the archive does not hold."""
        def under(staging: Path) -> Callable[[str, Path], bool]:
            def fetch(session_id: str, dest: Path) -> bool:
                name = state_member[:-len(Path(state_member).name)] + dest.relative_to(staging).as_posix()
                try:
                    self.zf.getinfo(name)
                except KeyError:
                    return False
                _member_to(self.zf, name, dest)
                return True

            return fetch

        return under


class _RestoredSnapshotState:
    """The ``state.db`` of a quick snapshot on its way into a home; see ``restored_snapshot_state``."""

    def __init__(self, whole: bool, copy: Optional[Path], live: Optional[Path], replaced: list[str],
                 unnamed: Iterable[Path] = ()) -> None:
        self.whole, self._copy, self._live, self._replaced, self._unnamed = whole, copy, live, replaced, unnamed

    def source(self, rel: str, src: Path) -> Path:
        return self._copy if rel == "state.db" and self._copy is not None else src

    def set_aside(self) -> bool:
        """After ``state.db`` was restored: set aside the files the replaced one had named, and carry the
        session files the snapshot holds that its ``state.db`` does not name (``_carried``). Whether one is still
        at its place or was not carried (logged)."""
        if self._live is None:
            return False
        left = set_replaced_aside(self._live, self._replaced)
        for src in self._unnamed:
            root, rel = src.parents[2], src.relative_to(src.parents[2]).as_posix()
            if not src.is_file() or src.resolve() != root.resolve() / rel:
                left.append(f"the snapshot's {rel}, a file its state.db does not name, is listed in its manifest and "
                            "is not in the snapshot (or is a link out of it); nothing of it was restored")
                continue
            try:
                kept, proven = _carried(self._live.parent, src)
            except (PersistenceError, OSError) as exc:
                left.append(f"the snapshot's {rel}, a file its state.db does not name, was not carried ({exc})")
                continue
            if kept is None:
                print(f"  ⚠ Snapshot restore: {rel} is another program's database and was left out (session files "
                      "lie at such a place); it is still in the snapshot")
                logger.warning("Restore: the snapshot's %s is another program's database and was left out", rel)
            elif proven:
                print(f"  ⚠ Snapshot restore: {rel} is a session's own file that its state.db does not name; its "
                      f"turns are not in state.db unless that held them already. It is kept as {kept}")
                logger.warning("Restore: the snapshot's %s is a session's own file that its state.db does not "
                               "name; its turns are not in state.db unless that held them already. It is kept "
                               "as %s, which only `hermes sessions purge` removes", rel, kept)
            else:
                left.append(f"the snapshot's {rel}, a file its state.db does not name, cannot be read as a session's "
                            f"file by this release (damaged, or of a newer version). It may hold turns and is kept "
                            f"as {kept}, which nothing removes on its own")
        for line in left:
            print(f"  ⚠ Snapshot restore: {line}")
            logger.error("Restore: %s", line)
        return bool(left)

    @staticmethod
    def files_without_state(files) -> bool:
        """When ``state.db`` was NOT restored (not in the snapshot, or refused): whether the snapshot lists session
        files (logged). They are one unit with it, so the restore of the rest is not a success."""
        if listed := sorted(filter(is_session_file, files)):
            print(f"  ⚠ Snapshot restore: NOT restored, the snapshot's state.db was not and they belong together: "
                  f"{', '.join(listed)}")
            logger.error("The snapshot's session file(s) were not restored: its state.db was not, and they belong "
                         "together. The live session files are as they were: %s", ", ".join(listed))
        return bool(listed)


def _carried(home: Path, src: Path) -> tuple[Optional[Path], bool]:
    """Carry ``src``, a file at a session's place in a snapshot that the snapshot's ``state.db`` does not name,
    into ``home``'s ``sessions/.trash`` by a copy (a snapshot is not written in): ``(where it is, whether it is a
    session's own file by its own word)``. ``(None, False)`` only for a file shown to be another program's
    database. A file that shows neither (damaged, a newer version) may be somebody's turns and is carried too,
    byte for byte when SQLite cannot copy it."""
    with _staging(home, _MEMBER_PREFIX) as work:
        taken = work / src.name
        try:
            copied = _copied_leaving_nothing(src, taken)
        except PersistenceError:
            copied = False
        if not copied:
            shutil.copyfile(src, taken)
        door = _file_door(taken, read_only=False)
        if door.is_other_programs_database():
            return None, False
        proven = door.is_session_file()
        return door.keep_aside(home), proven


def _unnamed_in_snapshot(files, root: Path, state: Path) -> list[Path]:
    """The session files the snapshot in ``root`` lists that its ``state.db`` does not name, held or not (one that
    is missing, or that a link leads to, is said and not restored: ``set_aside``). A snapshot that lists none
    (every default home's) costs no read."""
    listed = [rel for rel in files if is_session_file(rel)]
    named = places_named_by(state) if listed else frozenset()
    return [root / rel for rel in listed if Path(rel).as_posix() not in named]


@contextmanager
def restored_snapshot_state(files, entry_paths, records_session_files: bool = True):
    """Before a snapshot restore changes any file, under the home's reservation: have the snapshot's
    ``state.db`` whole (``whole_state_db``; the files it names are fetched from the snapshot, which is not
    written in), and read which sessions the home's ``state.db`` says are in files. ``whole`` is False, with the
    reason printed, when the snapshot's ``state.db`` cannot be made whole: nothing is restored then. So too when
    it cannot be read at all and the manifest does not record session files (``records_session_files``; a snapshot
    of an earlier release): that ``state.db`` is then the only word on which files are its own."""
    entry = entry_paths("state.db") if "state.db" in files else None
    if entry is None or not entry[0].exists():
        yield _RestoredSnapshotState(True, None, None, [])
        return
    src, dst = entry
    with ExitStack() as held:
        try:
            copy = held.enter_context(whole_state_db(src, dst.parent, fetch_from_snapshot(src.parent),
                                                     strict=not records_session_files))
        except CopyNotWhole as exc:
            from hermes_cli.backup import verify_sqlite_integrity

            if (exc.reason in ("registry", "unread") and records_session_files
                    and not verify_sqlite_integrity(src)["valid"]):
                # Not a file SQLite reads at all: the restore refuses it below in its own words, as before.
                yield _RestoredSnapshotState(True, None, None, [])
                return
            # A snapshot from before its manifest recorded session files has only its state.db to say which
            # it names: one that cannot be read restores nothing, as before.
            why = not_whole_reason("the snapshot's state.db", exc)
            print(f"  ✗ Restore: {why}; nothing was restored")
            logger.error("The snapshot's state.db cannot be made whole; nothing was restored: %s", exc)
            yield _RestoredSnapshotState(False, None, None, [])
            return
        yield _RestoredSnapshotState(True, copy, dst, replaced_registry(dst),
                                     _unnamed_in_snapshot(files, src.parent, src))


def _restore_snapshot_entry(rel: str, src: Path, dst: Path, snap_dir: Path) -> bool:
    """Publish one quick-snapshot file over ``dst``; False (logged) when refused or failed, whatever its kind."""
    try:
        entry = snapshot_entry(rel, src, snap_dir, pages=False)
        if fault := entry.fault or destination_fault(rel, dst):
            logger.error("Failed to restore %s: %s", rel, fault)
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        if entry.kind == "database":
            # Restore through SQLite backup API so live connections
            # (gateway, dashboard, another CLI session) see the
            # restored data instead of continuing to serve stale
            # cached pages from a replaced inode (issue #65942).
            if not _safe_restore_db(src, dst):
                # Refused, failed, or source failed its integrity check:
                # dst left as it was. Count as a failure, not a restore.
                logger.error("Failed to restore %s: refused or source integrity check failed (see previous log)", rel)
                return False
        elif entry.kind == "auth":
            # Refresh tokens for these OAuth providers rotate on use. A historical
            # snapshot can therefore contain a spent pair even though the current
            # auth.json has the live successor. Restore the historical auth state
            # while retaining that live single-use grant under the auth-store lock.
            if not _restore_auth_json(src, dst):
                logger.error("Failed to restore %s safely", rel)
                return False
        elif nixos_manages_config_mode(dst) and dst.is_file():
            # Activation owns the live mode; the snapshot may predate sharing.
            shutil.copyfile(src, dst)
        else:
            shutil.copy2(src, dst)
            if dst.name == "config.yaml":  # the snapshot copy carries the mode it was taken with
                drop_other_access(dst)
            elif dst.name == ".env":  # secrets file: owner-only, as `hermes import` leaves it
                os.chmod(dst, 0o600)
        return True
    except (OSError, PermissionError) as exc:
        logger.error("Failed to restore %s: %s", rel, exc)
        return False


def linked_store_errors(hermes_root: Path) -> list[str]:
    """One line for each of the home's own stores (``state.db``, ``shared-state.db``) that is a symbolic link. A
    full backup follows no link (it would copy data from outside the home), so that store is not in the archive:
    said as an error, the archive is reported incomplete and not as a backup of the conversations."""
    return [f"{name}: is a symbolic link to {os.readlink(hermes_root / name)}; a link is not followed, so this "
            "store is NOT in the archive (back up the file it leads to, or put the file in its place)"
            for name in sorted(_STORE_FILE_NAMES) if (hermes_root / name).is_symlink()]


def _linked_place(home: Path) -> Optional[Path]:
    """``sessions/`` of ``home``, a shard folder of it, or a database in a shard, that is a symbolic link; None
    for none, which is one listing of ``sessions/`` in a home that has no shard."""
    sessions = home / "sessions"
    if sessions.is_symlink():
        return sessions
    for shard in sorted(sessions.glob("[0-9a-f][0-9a-f]")):
        if shard.is_symlink():
            return shard
        if link := next((path for path in sorted(shard.glob("*.db")) if path.is_symlink()), None):
            return link
    return None


def linked_session_files(root: Path, *, profiles: bool = False) -> Optional[str]:
    """Why a command that copies ``root`` out, or imports into it, refuses before it writes anything: a home that
    keeps sessions in files of their own (its ``state.db`` names one) has ``sessions/``, a shard folder or a
    database in a shard that is a symbolic link. Session files and links do not mix: a file behind a link is not
    staged, folded or set aside as one in the home is, and each way of following the link lost or left out turns
    somewhere. None for every other home; one with no such link (every plain ``sessions/`` folder) is not read at
    all, the read leaves nothing beside a ``state.db`` nobody has open, and a ``state.db`` that cannot be asked
    names none here (its copy is then refused as before). With ``profiles`` the named profiles under ``root`` too."""
    named = sorted(path for path in (root / "profiles").glob("*") if path.is_dir()) if profiles else []
    for home in (root, *named):
        link, state, keeps = _linked_place(home), home / "state.db", False
        if link is not None and state.is_file():
            with suppress(PersistenceError, OSError, ValueError):
                keeps = bool(_file_door(state).sessions_named_in_files(live=True, alone=True))
        if keeps:
            return (f"{link} is a symbolic link to {os.readlink(link)}: session files must live inside the home; "
                    "links are not supported (put the folder or file itself there)")
    return None


_LEFT_OUT_HEADER = "Not in this backup: conversation history of named profiles"


def left_out_record(hermes_root: Path) -> bytes:
    """The conversation stores a full backup of *hermes_root* leaves out, as the archive's zip comment; ``b""`` for
    none. A comment, not a member: every release's import would write a member into the restored home.

    Unprintable characters are escaped: raw ``PK\\x05\\x06`` in a comment reads as the zip's end record, and the
    whole archive is then refused."""
    stores = sorted(path.relative_to(hermes_root).as_posix() for name in PROFILE_HISTORY_STORES
                    for path in hermes_root.glob(f"profiles/[!.]*/{name}") if path.is_file())
    lines = ("".join(c if c.isprintable() else ascii(c)[1:-1] for c in store) for store in stores)
    return "\n".join((_LEFT_OUT_HEADER, *lines)).encode() if stores else b""


def print_left_out(record: bytes, limit: int | None = 10) -> None:
    """Tell the user what :func:`left_out_record` recorded; silent for any other zip comment. ``limit``: files
    named before the list points at the archive; None names them all, for an archive the user will not have."""
    header, *stores = record.decode("utf-8", "replace").split("\n")
    if header != _LEFT_OUT_HEADER:
        return
    print(f"\n  {header} ({len(stores)} file(s)):")
    for store in stores[:limit]:
        print(f"    {sanitize_command_for_display(store)}")
    if limit is not None and len(stores) > limit:
        print(f"    ... and {len(stores) - limit} more (full list: unzip -z <archive>)")
    print("  Copy a profile's chats on the source machine with: hermes -p <name> backup --quick")


def _validate_backup_zip(zf: zipfile.ZipFile) -> tuple[bool, str]:
    """Check that a zip looks like a Hermes backup.

    Returns (ok, reason).
    """
    names = zf.namelist()
    if not names:
        return False, "zip archive is empty"

    # Look for telltale files that a hermes home would have
    markers = {"config.yaml", ".env", "state.db"}
    found = set()
    for n in names:
        # Could be at the root or one level deep (if someone zipped the directory)
        basename = Path(n).name
        if basename in markers:
            found.add(basename)

    if not found:
        return False, (
            "zip does not appear to be a Hermes backup "
            "(no config.yaml, .env, or state databases found)"
        )

    return True, ""


def _detect_prefix(zf: zipfile.ZipFile) -> str:
    """Detect if the zip has a common directory prefix wrapping all entries.

    Some tools zip as `.hermes/config.yaml` instead of `config.yaml`.
    Returns the prefix to strip (empty string if none).
    """
    names = [n for n in zf.namelist() if not n.endswith("/")]
    if not names:
        return ""

    # Find common prefix
    parts_list = [Path(n).parts for n in names]

    # Check if all entries share a common first directory
    first_parts = {p[0] for p in parts_list if len(p) > 1}
    if len(first_parts) == 1:
        prefix = first_parts.pop()
        # Only strip if it looks like a hermes dir name
        if prefix in {".hermes", "hermes"}:
            return prefix + "/"

    return ""


class _Undeclared(ValueError):
    """No installed memory provider declares the path."""


class _LocalState(ValueError):
    """Local state an import never restores, whoever declares it."""


_RERUN_REASON = ("left out because no memory provider installed when this import started declares this path; "
                 "this import installed memory provider plugin{} {}, so running the same import again may restore "
                 "this file")
RERUN_LINE = "Run the same import again; it may restore them."  # the closing line when nothing else failed


def display_text(text: str) -> str:
    """Archive-controlled ``text`` as one terminal line: its tabs, line breaks, other control
    characters and text-direction overrides shown as escapes."""
    return sanitize_command_for_display(text.replace("\t", "\\t").replace("\n", "\\n"), prose=True)


def _profile_reproduces(home: Path) -> bool:
    """Whether a profile name alone reaches ``home`` from a shell that sets no ``HERMES_HOME``: its
    root is the platform default (``home=""`` asks for the root without that variable)."""
    return get_default_hermes_root(home=home).resolve() == get_default_hermes_root(home="").resolve()


def rerun_lines(args: Any, archive: Path) -> list[str]:
    """How to run this import again: a POSIX command naming the home it restored into by profile
    (``default`` too, so a saved profile choice cannot redirect it), its flags, and the archive by
    absolute path after ``--``. On Windows, for a home a profile name alone does not reach (under a
    root ``HERMES_HOME`` set), or when an operand would not show as typed, the instruction and the
    archive path instead."""
    from hermes_platform.host.facts import os_family
    home = get_hermes_home()
    profile = profile_name_for_home(home) if _profile_reproduces(home) else None
    flags = [flag for attr, flag in (("keep_host", "--keep-host"), ("messaging_off", "--messaging-off"),
                                     ("routines_paused", "--routines-paused")) if getattr(args, attr, False)]
    argv = ["hermes", "-p", profile or "", "import", "--force", *flags, "--", str(archive)]
    if profile and os_family() != "win32" and all(display_text(arg) == arg for arg in argv):
        return [shlex.join(argv)]
    return ["the same `hermes import` command again, adding --force; the archive:", display_text(str(archive))]


@dataclass(frozen=True)
class ExternalRestoreRoots:
    """Where ``_external/`` members may restore: the paths, relative to the user's home, that the
    memory providers installed on this machine declare in ``backup_paths()``. Built before the
    restore writes anything, so plugins arriving in the archive cannot widen it."""

    home: Path
    roots: frozenset[Path]  # resolved, under ``home``
    hermes_root: Path  # the Hermes home the import restores into; its installation's proxy tokens are never written
    installed: frozenset[str] = frozenset()  # the memory providers installed when the import started

    def target(self, rel: str) -> Path:
        """The path ``_external/<rel>`` is written to, its folder resolved, so the folder judged is
        the one the file lands in; ``ValueError`` naming why it may not be restored. A proxy token is
        judged first (:class:`_LocalState`), so it is never reported as an undeclared path."""
        try:
            lexical = self.home.joinpath(*normalize_archive_parts(rel))
            target = lexical.parent.resolve() / lexical.name
            inside = target.resolve().is_relative_to(self.home)
            token = inside and external_lands_on_proxy_token(target, self.hermes_root)
        except OSError as exc:  # a folder that cannot be resolved: reported with its own error
            raise ValueError(str(exc)) from exc
        except (RuntimeError, ValueError) as exc:
            raise ValueError("path traversal blocked") from exc
        if not inside:
            raise ValueError("path traversal blocked")
        if token:
            raise _LocalState("a profile's proxy token is never restored")
        if protected_destination(target) and target.is_relative_to(self.hermes_root.resolve()):
            raise _LocalState("local import state is never restored")
        if not any(target.is_relative_to(root) for root in self.roots):
            raise _Undeclared("no installed memory provider declares this path; "
                              "install the provider, then re-run the import")
        return target

    def plan(self, members: list[str], prefix: str) -> "ExternalPlan":
        """Judge every ``prefix`` (``_external/``) member once, before the restore writes anything."""
        targets: dict[str, Path] = {}
        refused: dict[str, str] = {}
        undeclared: set[str] = set()
        skipped: set[str] = set()
        for member in (m for m in members if m.startswith(prefix)):
            try:
                targets[member] = self.target(member[len(prefix):])
            except _LocalState:
                skipped.add(member)
            except ValueError as exc:
                refused[member] = str(exc)
                if isinstance(exc, _Undeclared):
                    undeclared.add(member)
        return ExternalPlan(self, prefix, targets, refused, frozenset(undeclared), skipped=frozenset(skipped))


@dataclass(frozen=True)
class ExternalPlan:
    """The ``_external/`` members an import restores, each with the path judged for it, and the ones it
    does not with why. The integrity check, ``--keep-host`` and the writer all use this one plan."""

    roots: ExternalRestoreRoots
    prefix: str
    targets: Mapping[str, Path]  # member -> the path it is written to
    refused: Mapping[str, str]  # member -> why it is not restored
    undeclared: frozenset[str] = frozenset()  # refused: no installed memory provider declares them
    skipped: frozenset[str] = frozenset()  # proxy tokens: left out without a warning, as on a plain restore
    rerun: frozenset[str] = frozenset()  # undeclared members a second run of the same import may restore
    arrived: tuple[str, ...] = ()  # memory provider plugin folders this import added

    def refusal(self, member: str, reason: object) -> str:
        """The warning line for ``member``, which the import does not restore for ``reason``."""
        return f"  {display_text(member)}: {reason}"

    def settled(self, errors: list[str]) -> tuple["ExternalPlan", list[str]]:
        """After the restore: when undeclared members were left out and this import added memory
        provider plugin folders, the plan marking those members for a second run of the same import,
        and ``errors`` with their warning lines naming the folders. The folders are told apart on disk,
        as discovery lists them; no plugin is loaded, so nothing the archive brought runs here. The
        next run loads them as on any start: a provider that declares none of the files leaves them
        out again without asking for another run."""
        if not self.undeclared:
            return self, errors
        from plugins.memory import list_memory_provider_names
        arrived = tuple(name for name in list_memory_provider_names() if name not in self.roots.installed)
        if not arrived:
            return self, errors
        reason = _RERUN_REASON.format("s" if len(arrived) > 1 else "", ", ".join(f"'{display_text(n)}'" for n in arrived))
        lines = {self.refusal(m, self.refused[m]): self.refusal(m, reason) for m in self.undeclared}
        return replace(self, rerun=self.undeclared, arrived=arrived), [lines.get(line, line) for line in errors]

    def incomplete(self, skipped: int, args: Any, archive: Path) -> str:
        """The closing lines of an import that did not restore ``skipped`` members: how to run it again
        when this import added memory provider plugins, ending with :data:`RERUN_LINE` when nothing
        else failed."""
        head = f"Import incomplete: {skipped} file(s) were not restored (see Warnings above)."
        if not self.rerun:
            return f"{head} Fix the cause and re-run the import."
        others = skipped - len(self.rerun)
        plugins = ", ".join(f"'{display_text(name)}'" for name in self.arrived)
        # On an s6 host --keep-host starts the gateway again after each run and pauses it for the next.
        held = "" if getattr(args, "keep_host", False) else ". The gateway service was not started, so it cannot refuse that run"
        return "\n".join([
            f"{head} This import installed memory provider plugin{'s' if len(self.arrived) > 1 else ''} {plugins}; "
            f"running the same import again may restore {len(self.rerun)} of them{held}:",
            *(f"  {line}" for line in rerun_lines(args, archive)),
            f"Fix the cause for the other {others}, then run the same import again; it may restore the "
            f"{len(self.rerun)} left out for now." if others else RERUN_LINE])

    def restorable(self, members: list[str]) -> list[str]:
        """``members`` without the ``_external/`` ones the restore skips."""
        return [m for m in members if not m.startswith(self.prefix) or m in self.targets]

    def confirm(self, member: str) -> Path:
        """The planned path of ``member``, judged again when it is written: ``ValueError`` when it was
        not planned, or its folder no longer resolves to the planned path."""
        planned = self.targets.get(member)
        if planned is None:
            raise ValueError(self.refused.get(member, "not checked before the import started"))
        if self.roots.target(member[len(self.prefix):]) != planned:
            raise ValueError("its folder changed after the import checked it")
        return planned

    def undo_names(self) -> dict[str, Path]:
        """Each planned path under the name an undo point stores its current bytes as: its path
        relative to the home when that name restores to this same path, else the member's own name
        (which the plan resolved to it), e.g. under a declared link to a folder named ``a\\b``."""
        names: dict[str, Path] = {}
        for member, target in self.targets.items():
            name = target.relative_to(self.roots.home).as_posix()
            try:
                same = self.roots.target(name) == target
            except ValueError:
                same = False
            if not same:
                name = "/".join(normalize_archive_parts(member[len(self.prefix):]))
            names.setdefault(self.prefix + name, target)
        return names


def _declared_roots(declared: Any, home: Path) -> set[Path]:
    """A provider's ``backup_paths()`` resolved: each absolute path strictly under ``home`` (never home
    itself: a provider may not claim all of it). ``TypeError`` unless every entry is a path."""
    if isinstance(declared, (str, bytes, Mapping)) or not isinstance(declared, Iterable):
        raise TypeError(f"backup_paths() returned {type(declared).__name__}, not a list of paths")
    paths = [Path(raw).expanduser() for raw in declared]  # TypeError on any entry that is not a path
    return {path.resolve() for path in paths
            if path.is_absolute() and path.resolve() != home and path.resolve().is_relative_to(home)}


def external_restore_roots(has_external: bool) -> ExternalRestoreRoots:
    """Collect the ``backup_paths()`` of every installed memory provider (not only the active one:
    a restore brings back the archive's provider choice, which may differ from this machine's).
    Providers are loaded only when the archive carries ``_external/`` members."""
    from plugins.memory import list_memory_provider_names, load_memory_provider
    home = Path.home().resolve()
    roots: set[Path] = set()
    names = list_memory_provider_names() if has_external else []
    for name in names:
        try:
            provider = load_memory_provider(name, register_skills=False)
            roots |= _declared_roots(provider.backup_paths(), home) if provider else set()
        except Exception as exc:  # one broken plugin must not block the rest of the restore
            logger.warning("backup_paths() of memory provider %r is not used: %s", name, exc, exc_info=True)
    return ExternalRestoreRoots(home, frozenset(roots), get_hermes_home(), frozenset(names))


def _default_new_file_mode() -> Optional[int]:
    """Return the mode ``open(path, "wb")`` gives a file it has to create.

    ``tempfile.mkstemp`` always creates at 0600, so staging an import through a
    temp file would tighten every *newly created* file to owner-only — the same
    hazard ``utils.restore_file_mode`` documents for Docker/NAS volume mounts
    that rely on broader permissions.  The umask can only be read by setting it,
    so this is resolved once per import rather than once per member.  The probe
    installs a *restrictive* mask rather than 0 so that anything another thread
    creates inside the two-syscall window is owner-only, never world-writable.
    Returns ``None`` if the umask cannot be read, in which case the caller
    leaves mkstemp's mode alone.
    """
    try:
        current = os.umask(0o077)
        os.umask(current)
    except OSError:
        return None
    return 0o666 & ~current


_before_member_publish: ContextVar[Callable[[Path, Path], None] | None] = ContextVar("before_member_publish", default=None)


def _refuse_damaged_database(staged: Path, target: Path, member: str) -> None:
    """``OSError`` when the member extracted to ``staged`` fails the integrity check and is a SQLite database by its
    header, or would replace one at ``target``. By the header alone: a provider's ``.db`` need not be SQLite. A
    ``target`` whose header cannot be read is taken for one only at a size a database can have (whole pages of at
    least 512 bytes), so an unreadable ``.env`` is still replaced. Every page is checked, whatever the size: the
    shortcut for large files is for updates."""
    from hermes_cli.backup import verify_sqlite_integrity
    from hermes_cli.backup_integrity import DEFAULT_INTEGRITY_CHECK_MAX_BYTES

    headers = [read_header_bytes_preopen(path, length=16) for path in (staged, target)]
    if b"SQLite format 3\0" not in headers:
        if headers[1] is None and target.is_file() and (size := target.stat().st_size) and size % 512 == 0:
            raise OSError("the file in its place cannot be read and may be a database; it was not replaced")
        return
    if (size := staged.stat().st_size) > DEFAULT_INTEGRITY_CHECK_MAX_BYTES:
        print(f"  Checking every page of {member} ({size / (1 << 30):.1f} GiB) before it is restored; this can take minutes ...",
              flush=True)
    check = verify_sqlite_integrity(staged, max_bytes=0)
    for side in ("-wal", "-shm"):  # what the read of a WAL-mode database leaves
        staged.with_name(staged.name + side).unlink(missing_ok=True)
    if not check["valid"]:
        raise OSError(f"the archived database failed its integrity check ({check['message']}); it was not restored")


def _extract_member_atomically(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    *, content: bytes | None = None, staging_suffix: str = ".partial",
) -> None:
    """Restore one zip member onto *target* with no truncation window.

    ``open(target, "wb")`` truncates the user's existing file to zero *before*
    any replacement bytes exist.  A Ctrl-C, an ENOSPC, a corrupt member, or a
    crash between the truncate and the write therefore leaves that file empty
    with nothing behind it — during ``hermes import``, which is the
    disaster-recovery path a user reaches for *because* they already lost
    something.  Staging into the target's own directory and publishing with a
    rename means the target only ever moves from its old contents to the
    complete new contents.

    ``atomic_replace`` rather than a bare ``os.replace``: it resolves a
    symlinked target first, so a deployment that links ``config.yaml`` into a
    dotfiles repo keeps the link instead of having it silently swapped for a
    regular file (GitHub #16743), and it falls back to copy/fsync/unlink on
    ``EXDEV``/``EBUSY`` for cross-device and bind-mount installs.  That
    fallback uses ``shutil.copyfile``, which does truncate in place, so on the
    cross-device path the guarantee above degrades to today's behaviour rather
    than improving on it; closing that belongs in ``utils.atomic_replace``,
    where every atomic writer in the repo would benefit, not here.

    Permission bits *and* ownership are carried across the replace so routing
    through mkstemp does not change the file the caller would otherwise have
    produced.  ``os.replace`` swaps in a temp file owned by the *writing* user,
    so without the chown a ``sudo hermes import`` would silently re-own every
    restored file to root — on the disaster-recovery path, and on exactly the
    Docker/NAS installs ``utils.restore_file_owner`` documents.  Both concerns
    delegate to the shared ``utils`` helpers rather than being re-derived here.
    The temp file is removed on any failure so a partial import leaves no
    residue.  A SQLite database, by its header and not its name, is published
    only when it passes the integrity check, and nothing else replaces one; ``OSError`` otherwise.

    The one bit of the old file *not* carried across is setuid/setgid.  The
    replacement bytes come out of the zip, so preserving those would let an
    archive take over the identity an existing privileged file executes as —
    and unlike the other ``utils`` writers, which re-serialize content this
    process produced, the trust boundary here is an untrusted archive.  The
    mask is applied once, before the temp file is chmod'd, so neither the
    pre-replace ``fchmod`` nor the post-replace restore can re-elevate the
    target.
    """
    info = zf.getinfo(member)
    archive_mode = info.external_attr >> 16 if info.create_system == 3 else 0
    owner, mode = _restored_file_metadata(target, new_file_mode, archive_mode)
    # Truncate the stem: mkstemp adds ~16 characters, and a member already near
    # NAME_MAX would otherwise fail here on a write that used to succeed.
    fd, tmp_name = mkstemp_beside(target, prefix=f".{target.name[:80]}.", suffix=staging_suffix)
    try:
        with os.fdopen(fd, "wb") as dst:
            if mode is not None:
                # Apply the mode to the temp file BEFORE the replace so the
                # target never transits through mkstemp's 0600, and so
                # ``atomic_replace``'s EXDEV/EBUSY ``shutil.copystat`` fallback
                # copies the intended bits rather than 0600.  fchmod is
                # Unix-only; Windows takes the path-based chmod.
                if hasattr(os, "fchmod"):
                    os.fchmod(dst.fileno(), mode)
                else:
                    os.chmod(tmp_name, mode)
            # Stream instead of ``src.read()``: a multi-gigabyte state.db member
            # must not be held in memory in one piece.
            if content is not None:
                dst.write(content)
            else:
                with zf.open(member) as src:
                    shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        _refuse_damaged_database(Path(tmp_name), target, member)
        if before := _before_member_publish.get():
            before(Path(tmp_name), target)
        real_path = Path(atomic_replace(tmp_name, target))
        _apply_restored_file_metadata(real_path, owner, mode)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _restored_file_metadata(
    target: Path, new_file_mode: Optional[int], archive_mode: int = 0
) -> tuple[Optional[tuple[int, int]], Optional[int]]:
    """The ``(owner, mode)`` a file restored onto *target* gets: the live file's owner and mode
    (setuid/setgid dropped), or no owner and *new_file_mode* plus the archive's execute bits when
    there is no live file. Read it before the replace."""
    # ``preserve_file_mode`` returns None when the target does not exist (or
    # cannot be stat'd), in which case the umask-derived create-mode applies —
    # the same shape as ``atomic_yaml_write``'s ``create_mode`` fallback.
    mode = preserve_file_mode(target)
    owner = preserve_file_owner(target)
    if mode is None:
        if new_file_mode is None:
            return owner, None
        # A fresh home would otherwise lose +x on every script (systemd units
        # then fail 203/EXEC).  Only the execute bits come from the archive,
        # and only where the umask lets the matching read bit through; never
        # setuid/setgid/sticky, for the reason below.
        return owner, new_file_mode | (archive_mode & 0o111 & (new_file_mode >> 2))
    # Deliberately NOT a faithful mode copy: setuid/setgid are dropped.
    # ``preserve_file_mode`` returns ``stat.S_IMODE``, i.e. all twelve
    # bits, and the content replacing this file comes from the archive.
    # Carrying the elevated bits across would let archive-controlled bytes
    # take over an existing setuid/setgid file, so ``hermes import`` would
    # hand whoever produced the zip the identity that file runs as.  Nothing
    # constrains that to Hermes' own state either: the ``_external/`` branch
    # of ``run_import`` publishes members under ``$HOME`` (provider paths).  The
    # sticky bit is kept — it is inert on a regular file.
    return owner, mode & ~(stat.S_ISUID | stat.S_ISGID)


def _apply_restored_file_metadata(path: Path, owner: Optional[tuple[int, int]], mode: Optional[int]) -> None:
    """Put :func:`_restored_file_metadata`'s result on the replaced file."""
    # Owner first, mode second — the ordering ``atomic_yaml_write`` uses,
    # because chown drops setuid/setgid and a mode restore that ran first
    # would be partly undone.  Here ``mode`` no longer carries those bits,
    # so the two agree: neither step can re-elevate the restored file.
    restore_file_owner(path, owner)
    restore_file_mode(path, mode)


def _count_session_rows(path: Path) -> Optional[tuple[int, int]]:
    """Return ``(sessions, messages)`` stored in the session database *path*.

    Read-only and best effort.  ``None`` means "unknown" — a missing file, a
    database that is not a Hermes session store, or one that cannot be read.
    Callers must never read ``None`` as "zero rows": acting on an unreadable
    database would mask the very loss this count exists to surface.  Same
    contract as :func:`_count_cron_jobs`.
    """
    if not path.is_file():
        return None
    admin = open_store_admin(path)
    return None if isinstance(admin, AdminUnsupported) else admin.session_row_counts()


def _count_kanban_rows(path: Path) -> Optional[tuple[int, int]]:
    """Return ``(tasks, task_events)`` stored in a Kanban database *path*.

    Read-only and best effort. ``None`` keeps the import's existing fail-open
    behavior for SQLite files whose schema is not a Kanban board.
    """
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(read_only_db_uri(path), uri=True)  # health: allow HX015 -- read-only row count of an import target, closed before the restore writes
    except sqlite3.Error:
        return None
    try:
        tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        return int(tasks), int(events)
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()


def _print_replaced_data_warnings(
    db_shrunk: list[tuple[str, tuple[int, int], tuple[int, int]]],
    kanban_shrunk: list[tuple[str, tuple[int, int], tuple[int, int]]],
    recovery_hint: Callable[[], str],
) -> None:
    """Report overwritten session and Kanban history without blocking an older restore."""
    # The backup predates work that is now overwritten. Say so: the reported
    # incident was twelve sessions disappearing with nothing logged anywhere
    # (issue #100960); a Kanban board loses cards the same way (#137157).
    for rows, title, units in (
        (db_shrunk, "Session data", ("session(s)", "message(s)")),
        (kanban_shrunk, "Kanban board data", ("task(s)", "event(s)")),
    ):
        if not rows:
            continue
        print(f"\n  ⚠ {title} replaced by older backup contents:")
        for rel, before, after in rows:
            print(f"    {rel}: {before[0]} {units[0]} / {before[1]} {units[1]} -> {after[0]} / {after[1]}")
        print(f"    Anything recorded after the backup was taken is not in it. {recovery_hint()}")


def _not_whole(exc: CopyNotWhole) -> str:
    return f"{not_whole_reason('the archived state.db', exc)}; it was not imported, and the home's state.db is as it was."


def _archived_state_made_whole(staged: Path, fetch: Callable[[str, Path], bool]) -> None:
    """Fold into ``staged``, an archive's ``state.db`` in a folder of its own, every session file it names."""
    try:
        if sessions_named_by(staged):
            _file_door(staged, read_only=False).make_whole(fetch)
    except CopyNotWhole as exc:
        raise OSError(_not_whole(exc)) from exc


class _NamesSessions(Exception):
    """An archive's ``state.db`` names a session in a file of its own."""


def import_staging_leftovers(folder: Path) -> tuple[list[Path], list[Path]]:
    """What bears the name of a ``hermes import``'s staged database directly in ``folder`` (``home_data_layout``'s
    one pattern): the plain files, each of which can be a full copy of a database, and whatever else has such a
    name (a folder, a link), which no import wrote and nothing here removes."""
    files: list[Path] = []
    other: list[Path] = []
    with suppress(OSError):
        for entry in sorted(os.scandir(folder), key=lambda e: e.name):
            if is_import_staging(entry.name):
                (files if entry.is_file(follow_symlinks=False) else other).append(Path(entry.path))
    return files, other


def sweep_import_staging(folder: Path) -> list[Path]:
    """Remove from ``folder`` the files a killed import left there (``import_staging_leftovers``); what was removed.
    The caller holds the folder's ``exclusive_maintenance``, as every import does while it stages there: no
    running import owns a file found now. ``folder`` is reached through no link, or nothing is removed."""
    removed = []
    files, other = import_staging_leftovers(folder) if os.path.realpath(folder) == os.path.abspath(folder) else ([], [])
    for path in files:
        with suppress(OSError):
            path.unlink()
            removed.append(path)
            logger.info("removed what a killed import left: %s", path)
    for path in other:
        logger.warning("%s has the name of an import's staged database but is not a file: left where it is", path)
    return removed


def _extracted_naming_none(zf: zipfile.ZipFile, member: str, target: Path, new_file_mode: Optional[int]) -> bool:
    """Put an archive's ``state.db`` where the home has none, as any member is put, with one read of it before it
    is published. False, with nothing published, when it names a session in a file of its own: that one goes
    through a folder of its own to be made whole."""
    earlier = _before_member_publish.get()

    def judged(staged: Path, dest: Path) -> None:
        if sessions_named_by(staged):
            raise _NamesSessions
        if earlier:
            earlier(staged, dest)

    token = _before_member_publish.set(judged)
    try:
        _extract_member_atomically(zf, member, target, new_file_mode, staging_suffix=IMPORT_STAGING_SUFFIX)
    except _NamesSessions:
        return False
    except CopyNotWhole as exc:
        raise OSError(_not_whole(exc)) from exc
    finally:
        _before_member_publish.reset(token)
    return True


def _is_database_member(zf: zipfile.ZipFile, member: str) -> bool:
    """Whether an archive member is a SQLite database by its header, whatever its name."""
    with zf.open(member) as src:
        return src.read(16) == b"SQLite format 3\0"


def _import_db_member(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    count_staged: Optional[Callable[[Path], Any]] = None,
    session_files: Optional[SessionFileMembers] = None,
) -> Any:
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    # Before the reservation: reserving a session file's folder would leave a lock file in every shard.
    if session_files is not None and (why := session_files.left_out(member, target)) is not None:
        if why:
            raise OSError(why)
        return None
    try:
        with exclusive_maintenance([target.absolute().parent, target.resolve().parent]):
            counted = _import_db_member_exclusive(zf, member, target, new_file_mode, count_staged, session_files)
        if session_files is not None and target.name == "state.db":
            session_files.imported(member)
        return counted
    except OwnershipConflict as exc:
        raise OSError(str(exc)) from exc


def _import_db_member_exclusive(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    count_staged: Optional[Callable[[Path], Any]] = None,
    session_files: Optional[SessionFileMembers] = None,
) -> Any:
    """Publish a SQLite ``.db`` member onto *target* without replacing its inode.

    ``_extract_member_atomically`` publishes with a rename.  For an ordinary
    file that is the safest write available; for a live SQLite database it is
    the #65942 / #90950 corruption class.  A gateway, dashboard, or WebUI
    process holding the database open keeps its descriptor on the now-unlinked
    inode: it goes on serving pre-import pages and writing sessions that no
    other process will ever see, and any sidecar WAL left beside the new file
    describes the database that was just unlinked.  Nothing fails, so nothing
    is reported — the sessions simply are not there afterwards (issue #100960).

    ``hermes import`` is the disaster-recovery path, so that failure mode lands
    on users who have already lost something once.  Route the member through
    the same ``_safe_restore_db`` page copy that ``/backup snapshot restore`` has used
    since #65942: the live inode is preserved, every open connection converges
    on the imported data, and the sidecars are handled there.

    Raises ``OSError`` when the database could not be replaced safely, so the
    caller reports a skipped file instead of counting a silent success. Returns
    ``count_staged`` applied to the restored copy (the archive's bytes, not the
    live file a writer may have refilled since); ``None`` without a counter or
    when no live database was replaced.

    A ``state.db`` member is put into the home only whole (``whole_state_db``): one that names sessions in files
    of their own gets those files folded in from the archive first, in a folder of its own, and one that cannot
    be made whole fails with the home's ``state.db`` untouched. After the home's ``state.db`` was replaced, the
    files ITS registry had named are set aside (``set_replaced_aside``). No session file is written into a home.
    """
    from hermes_cli.backup_integrity import DEFAULT_INTEGRITY_CHECK_MAX_BYTES

    whole = session_files if target.name == "state.db" else None
    for folder in {Path(os.path.realpath(target.parent)), target.resolve().parent}:  # where a staged copy can lie
        sweep_import_staging(folder)
    if not target.exists():
        # "Missing" is not "unheld": a gateway or dashboard that had the database open when it
        # was unlinked still writes the deleted inode (the ``(deleted)`` fingerprint of #90950).
        # Publishing a fresh inode here re-creates the same split brain the branch below exists
        # to prevent, so refuse and name the holders instead (#110179).
        holders = _foreign_db_holder_pids(target)
        if holders:
            raise OSError(
                f"{target.name} was deleted but is still open in PID(s) "
                f"{', '.join(str(pid) for pid in sorted(holders))}; publishing a new file would "
                "leave them writing an invisible database. Stop those processes and re-run the import."
            )
        if target.name != BOARD_NAME and (whole is None or _extracted_naming_none(zf, member, target, new_file_mode)):
            if whole is None:  # a database: staged under the one name a killed import is known by
                _extract_member_atomically(zf, member, target, new_file_mode, staging_suffix=IMPORT_STAGING_SUFFIX)
            return None
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as staging:
            staged = Path(staging) / target.name   # judged before anyone can open it
            _extract_member_atomically(zf, member, staged, new_file_mode)
            if whole is not None:
                _archived_state_made_whole(staged, whole.fetch(member)(Path(staging)))
            elif why := restore_refusal(staged, target):
                raise OSError(why)
            atomic_replace(staged, target)
        return None

    # The database keeps its own mode/ownership: the bytes come from the
    # archive but the file does not, so the archive has no say in either.
    mode = preserve_file_mode(target)
    owner = preserve_file_owner(target)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name[:80]}.", suffix=IMPORT_STAGING_SUFFIX
    )
    held = ExitStack()
    try:
        with os.fdopen(fd, "wb") as dst:
            # Stream: a multi-gigabyte state.db member must not be held in
            # memory in one piece.
            with zf.open(member) as src:
                shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        staged = Path(tmp_name)
        replaced: list[str] = []
        if whole is not None:
            try:
                staged = held.enter_context(whole_state_db(staged, target.parent, whole.fetch(member), take=True))
            except CopyNotWhole as exc:
                raise OSError(_not_whole(exc)) from exc
            replaced = replaced_registry(target)
        if staged.stat().st_size > DEFAULT_INTEGRITY_CHECK_MAX_BYTES:  # _safe_restore_db checks every page only up to it
            _refuse_damaged_database(staged, target, member)
        if not _safe_restore_db(staged, target):
            from hermes_cli.backup import verify_sqlite_integrity

            if why := restore_refusal(staged, target):
                raise OSError(why)
            # Re-check only on failure so the user gets the real cause; the
            # detailed integrity message was already logged by _safe_restore_db.
            if not verify_sqlite_integrity(staged)["valid"]:
                raise OSError(
                    "the archived database failed its integrity check; the existing "
                    "database was left untouched."
                )
            raise OSError(
                "live-safe restore refused or failed; the existing database was "
                "left untouched. Stop the gateway/dashboard processes holding it "
                "open and re-run the import."
            )
        restore_file_owner(target, owner)
        restore_file_mode(target, mode)
        if left := set_replaced_aside(target, replaced):
            whole.imported(member)  # it IS in the home, with the files it names folded in: none of them is carried
            raise OSError(f"it was replaced; {'; '.join(left)}")
        return count_staged(staged) if count_staged else None
    finally:
        held.close()
        # The staged count opens the copy read-only, which can leave its own -shm beside it.
        for leftover in (tmp_name, f"{tmp_name}-wal", f"{tmp_name}-shm"):
            try:
                os.unlink(leftover)
            except OSError:
                pass


def _get_config_path_value(data: dict[str, Any], dotted: tuple[str, ...]) -> Any:
    node: Any = data
    for key in dotted:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _set_config_path_value(data: dict[str, Any], dotted: tuple[str, ...], value: Any) -> None:
    node = data
    for key in dotted[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[dotted[-1]] = value


def _count_cron_jobs(path: Path) -> Optional[int]:
    """Return the number of cron jobs stored in ``path``.

    The canonical on-disk shape is ``{"jobs": [...]}`` (see ``cron/jobs.py``).
    A legacy bare-list shape (``[...]``) is also honoured.

    Returns:
        The job count for any *valid, readable* JSON document, or ``None`` if
        the file is missing or cannot be parsed. ``None`` means "unknown" —
        callers must not treat it as "zero jobs", because acting on an
        unreadable file could mask a real corruption the user needs to see.
    """
    if not path.is_file():
        return None
    try:
        # utf-8-sig: same dialect as cron/jobs.load_jobs — Windows editors
        # may leave a UTF-8 BOM that plain utf-8 json.load rejects. Without
        # it a BOM'd jobs.json counts as "unreadable" (None) and the
        # post-update cron-loss auto-restore safety net silently disables.
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict):
        jobs = data.get("jobs", [])
        return len(jobs) if isinstance(jobs, list) else None
    if isinstance(data, list):
        return len(data)
    return None
