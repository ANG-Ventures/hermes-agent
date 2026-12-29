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
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

# Stale-module bridge: this module binds ``utils.mkstemp_beside`` at import time, so a fresh
# import in a post-pull updater process (pre-handoff purge keeps root modules cached) dies
# unless the stale ``utils`` is dropped first. See hermes_cli.stale_modules.
from hermes_cli.stale_modules import drop_stale_root_modules

drop_stale_root_modules()

from agent.redact_approval_display import sanitize_command_for_display
from hermes_cli.archive_safe import normalize_archive_parts
from hermes_cli.home_data_layout import PROFILE_HISTORY_STORES, external_lands_on_proxy_token
from hermes_cli.import_record import protected_destination
from hermes_cli.kanban_comment_archive import BOARD_NAME, restore_refusal
from hermes_constants import get_default_hermes_root, get_hermes_home, profile_name_for_home
from persistence.core.admin import SESSION_RESTORE_RECORD, AdminUnsupported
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


def _restore_auth_json(src: Path, dst: Path) -> bool:
    """Restore auth.json without rolling back a live single-use OAuth generation.

    The live read and final write share the canonical auth-store lock, so a concurrent refresh
    cannot land between preservation and publish.
    """
    try:
        snapshot_store = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError) as exc:
        logger.error("Refusing auth.json restore from %s: %s", src, exc)
        return False
    if not isinstance(snapshot_store, dict):
        logger.error("Refusing auth.json restore from %s: top level is not an object", src)
        return False
    if not (
        isinstance(snapshot_store.get("providers"), dict)
        or isinstance(snapshot_store.get("credential_pool"), dict)
        or isinstance(snapshot_store.get("systems"), dict)
    ):
        logger.error("Refusing auth.json restore from %s: unrecognized auth-store shape", src)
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
    Callers go through ``_safe_restore_db``, which validates *src* and holds
    the maintenance reservation around this publication.
    """
    from hermes_cli.sqlite_safe_read import connect_tracked

    dst_conn: Optional[sqlite3.Connection] = None
    try:
        dst_conn = connect_tracked(str(dst), tracking_path=dst)
        # This connection checkpoints (TRUNCATE, then again at close) and rewrites every page of a possibly
        # live state.db: it needs the same macOS F_FULLFSYNC barrier as the owner's writer (t_e8c62e86).
        from sqlite_support import _apply_macos_checkpoint_barrier, _enforce_macos_synchronous_full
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
            src_conn.backup(dst_conn)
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


def quick_session_files(home: Path) -> list[str]:
    """Every session's own SQLite file under *home* (``sessions/<2 hex>/<id>.db``, written under
    ``persistence.provider: sqlite-sessions``), relative to it. While a session is in its file ``state.db`` lacks
    every turn since it went there, so a quick snapshot of ``state.db`` alone would lose them on restore. None on
    a home that never had one."""
    return sorted(path.relative_to(home).as_posix() for path in (home / "sessions").glob("[0-9a-f][0-9a-f]/*.db")
                  if path.is_file() and not path.is_symlink())


def quick_snapshot_entries(state_files, home: Path, manifest):
    """What a quick snapshot goes through: ``state_files``, then the session files, which are one unit with
    ``state.db``. They are left out, and that is said, when ``state.db`` did not reach ``manifest`` (over the size
    cap, a failed copy): restored without it, an older copy of a file would take the place of the only copy of the
    turns written since."""
    yield from state_files
    session_files = quick_session_files(home)
    if "state.db" in manifest:
        yield from session_files
    elif session_files:
        print(f"  ⚠ Snapshot: {len(session_files)} session file(s) NOT captured: state.db was not, "
              "and they are restored only with it")
        logger.warning("Quick snapshot left out %d session file(s): state.db was not captured", len(session_files))


def _session_door(home: Path):
    """The door to the session files of the ``state.db`` in ``home`` (a profile, or a snapshot of one); None under
    a backend that has none."""
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_profile_repair, profile_scope

    admin = open_profile_repair(profile_scope(home=home), read_only=True)
    return None if isinstance(admin, AdminUnsupported) else admin


def _session_rel(door, session_id: str) -> Optional[str]:
    """Where a home keeps the file of ``session_id``, relative to the home; None for an id that names no file."""
    from persistence.core.errors import PersistenceError

    try:
        return Path(*door.session_file_path(session_id).parts[-3:]).as_posix()
    except PersistenceError:
        return None


def _open_in(path: Path) -> str:
    """Who has the file at ``path`` open, as far as can be seen: other processes (the Linux scan), else this one;
    empty for nobody. A file that is moved aside while a process has it open goes on being written where it was
    moved to (#90950), so whoever moves one asks this first."""
    from hermes_cli.sqlite_safe_read import has_live_connection

    if holders := _foreign_db_holder_pids(path):
        return f"PID(s) {', '.join(map(str, sorted(holders)))}"
    return "this process" if has_live_connection(path) else ""


def _session_file_whole(path: Path) -> dict:
    """``verify_sqlite_integrity`` of a session file that is about to be kept, certified or installed, with every
    page read whatever its size: above its size cap that check answers valid after a look at the header and the
    schema, which a damaged message page passes."""
    from hermes_cli.backup import verify_sqlite_integrity

    return verify_sqlite_integrity(path, max_bytes=0)


@contextmanager
def _door_of(state: Path) -> Iterator[Any]:
    """The session-file door of the ``state.db`` at ``state``: a live one where it lies, a copy staged under any
    other name through a link in a directory of its own (the door reads ``<home>/state.db``)."""
    if state.name == "state.db":
        yield _session_door(state.parent)
        return
    unit = Path(tempfile.mkdtemp(dir=state.parent, prefix=".unit-"))
    try:
        try:
            os.link(state, unit / "state.db")
        except OSError:  # a destination without hard links (exFAT)
            shutil.copyfile(state, unit / "state.db")
        yield _session_door(unit)
    finally:
        shutil.rmtree(unit, ignore_errors=True)


def _registry_of(state: Path) -> list[tuple[Any, Optional[str]]]:
    """Each session the copy of a ``state.db`` at ``state`` (staged under any name) says is in a file of its own,
    with where its home keeps that file (``_session_rel``)."""
    with _door_of(state) as door:
        return [] if door is None else [(named, _session_rel(door, named.session_id))
                                        for named in door.session_file_registry()]


UNREADABLE = "unreadable"


def _state_hash(state: Path) -> Optional[str]:
    """The content digest of the ``state.db`` at ``state`` (``state_content_hash``: every row, read whole).
    ``UNREADABLE`` for one the store reports corrupt (the damaged ``state.db`` the update guard replaces): it
    holds nothing a turn can be read from or written to, so two of them are the same side of a restore. None
    for one that is not there, or that could not be read for another reason (nothing is concluded from that)."""
    from persistence.core.errors import CorruptStoreError, PersistenceError

    if not state.is_file():
        return None
    try:
        with _door_of(state) as door:
            return door.state_content_hash() if door is not None else None
    except (CorruptStoreError, sqlite3.DatabaseError) as exc:
        return None if isinstance(exc, sqlite3.OperationalError) else UNREADABLE
    except (PersistenceError, OSError):
        return None


def _named_session_files(door, root: Path, files) -> tuple[list[dict], list[str]]:
    """``(the registry of the state.db in root, why it and the session files under root are not one unit)``: one
    entry (session id, block, heat, path, size) for each session that ``state.db`` says is in a file of its own.
    Each such file must be among ``files`` and be the file of the heat ``state.db`` names."""
    from persistence.core.errors import PersistenceError

    registry, why = [], []
    try:
        names = list(door.session_file_registry()) if door is not None else []
    except PersistenceError as exc:  # a damaged state.db: which files it names cannot be told
        return [], [f"state.db cannot be read ({exc})"]
    for named in names:
        # At its own place, not under its name alone: a session's file is opened from the one shard its id
        # gives, so the same file in another shard is, restored, a file that is not there.
        rel = _session_rel(door, named.session_id)
        if rel is None or rel not in files:
            why.append(f"session {named.session_id} is in a file of its own that is not in the snapshot "
                       "(not there, in another shard, a link, over the size cap, or its copy failed)")
            continue
        found = door.session_file_record(root / rel)
        if found is None or (found.generation, found.heat) != (named.generation, named.heat):
            why.append(f"{rel} is not the file state.db names for session {named.session_id} (another heat's, or "
                       "not readable)")
            continue
        registry.append({"session_id": named.session_id, "generation": named.generation, "heat": named.heat,
                         "path": rel, "size": files[rel]})
    return registry, why


def seal_session_unit(manifest: dict, staging_dir: Path, failed_dbs: list, oversized,
                      home: Optional[Path] = None) -> list[dict]:
    """Make ``state.db`` and the session files of a snapshot one unit; the registry the staged ``state.db`` holds
    (``_named_session_files``), which the snapshot's manifest carries as ``session_files``. The unit is published
    only whole: when a file the staged ``state.db`` names is not staged (not there when it was copied, a link, over
    the size cap, a copy that failed) or is another heat's, or any session file was missed, ``state.db`` and the
    session files are taken back out, each reason is printed, and ``state.db`` is added to ``failed_dbs``.
    Restored, such a ``state.db`` would name a file that is not there, or an unrelated later one. The same for a
    ``home`` that is half-changed (``unfinished_unit``)."""
    if "state.db" not in manifest:
        return []
    registry, why = _named_session_files(_session_door(staging_dir), staging_dir, manifest)
    why += [f"{rel} was not copied" for rel in (*failed_dbs, *oversized) if is_session_file(rel)]
    if home is not None and (record := unfinished_unit(home)) is not None:
        why.append(half_changed_line(home, record))  # a copy of it would restore as a whole home
    for rel in [rel for rel in manifest if rel == "state.db" or is_session_file(rel)]:
        for side in ("-wal", "-shm"):  # what reading the staged copy left beside it
            (staging_dir / (rel + side)).unlink(missing_ok=True)
        if why:
            (staging_dir / rel).unlink(missing_ok=True)
            del manifest[rel]
    if not why:
        return registry
    print("  ⚠ Snapshot: state.db and the session files NOT captured, they are restored only together: "
          + "; ".join(why))
    logger.error("Quick snapshot left out state.db and the session files: %s", "; ".join(why))
    failed_dbs.append("state.db")
    return []


def _session_home(rel: str) -> Optional[str]:
    """The home, relative to the root (``""`` for the root itself), whose session file ``rel`` is; None for any
    other path."""
    parts = Path(rel).parts
    return "/".join(parts[:-3]) if len(parts) >= 3 and is_session_file("/".join(parts[-3:])) else None


class ZipSessionUnit:
    """Whether the ``state.db`` and the session files a full backup copied are one unit. A full backup copies its
    databases one after another into one zip, so it cannot take them back out as a quick snapshot does. It copies
    each ``state.db`` FIRST (``ordered``) and a session file only into an archive that holds the ``state.db`` of
    its home (``ordered``): restored without it, an older copy of the file would take the place of the only
    copy of the turns written since. What else is not whole it SAYS (``why``), and the archive is then published
    as incomplete. ``copied`` is told each database copy while it is still staged."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self._root, self._unread = root, ""
        self._registry: list = []
        self._records: dict[str, Optional[tuple]] = {}  # by the place in the archive, not the file's name alone
        self._listed: set[str] = set()  # the homes whose ``state.db`` the backup set out to copy
        self._copied: set[str] = set()  # ... and did
        self._left: dict[str, int] = {}  # home -> session files left out

    def ordered(self, files: list) -> Iterator:
        """The entries to archive, in the order they go in: each ``state.db`` first, and a session file only
        when, by the time it is reached, the ``state.db`` of its home was copied."""
        self._listed |= {"/".join(rel.parts[:-1]) for _, rel in files if rel.name == "state.db"}
        for entry in sorted(files, key=lambda entry: entry[1].name != "state.db"):
            home = _session_home(entry[1].as_posix())
            if home is None or home in self._copied:
                yield entry
            else:
                self._left[home] = self._left.get(home, 0) + 1

    def copied(self, rel: str, staged: Path) -> None:
        if Path(rel).name == "state.db":
            self._copied.add("/".join(Path(rel).parts[:-1]))
        if rel == "state.db":
            from persistence.core.errors import PersistenceError

            try:
                self._registry = _registry_of(staged)
            except PersistenceError as exc:  # which files it names cannot be told
                self._unread = str(exc)
        elif is_session_file(rel) and (door := _session_door(staged.parent)) is not None:
            found = door.session_file_record(staged, Path(rel).stem)
            self._records[rel] = None if found is None else (found.generation, found.heat)

    def why(self, say: Callable[[str], Any]) -> list[str]:
        """One line for each session the archived ``state.db`` says is in a file of its own whose file is not in
        the archive at its place, or is there as another heat's (a fold and a new heat between the two copies);
        and one for each home whose ``state.db`` could not be copied, whose session files were then left out.
        ``say`` is told the session files left out with a ``state.db`` this backup leaves out by design."""
        for home, count in sorted(self._left.items()):
            if home not in self._listed:
                say(f"  Not in this backup: {count} session file(s) of {home or 'the root'}, whose state.db is not in it")
        why = [f"{home + '/' if home else ''}state.db was not copied, so the {count} session file(s) of that home "
               "were left out: a session file is restored only with the state.db that names it"
               for home, count in sorted(self._left.items()) if home in self._listed]
        if self._unread:
            why.append(f"state.db: the session files it names cannot be read ({self._unread}), so it is not known "
                       "whether this backup holds them")
        for home in (sorted(self._root / home for home in self._copied) if self._root is not None else ()):
            if (record := unfinished_unit(home)) is not None:
                why.append(half_changed_line(home, record))
        for named, rel in self._registry:
            if rel not in self._records:
                why.append(f"state.db: session {named.session_id} is in a file of its own that is NOT in this backup "
                           "(not there, in another shard, a link, or its copy failed): restored, state.db names a "
                           "missing file")
            elif self._records[rel] != (named.generation, named.heat):
                why.append(f"state.db: the file of session {named.session_id} in this backup is not the one the "
                           "archived state.db names (another heat's, or not readable): they were copied at "
                           "different moments. Run the backup again")
        return why


def quick_snapshot_unit(snap_dir: Path, home: Path) -> tuple[dict, Callable[[str], Optional[tuple[Path, Path]]]]:
    """``(the manifest, entry_paths)`` of the quick snapshot in ``snap_dir`` for a restore into ``home``, as
    :func:`session_files_restorable` and :func:`snapshot_unit_files` take them; an empty manifest when the
    snapshot has none that can be read. ``entry_paths(rel)`` is None for a path that leaves either directory."""
    try:
        with open(snap_dir / "manifest.json", encoding="utf-8-sig") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        meta = {}
    snap_res, home_res = snap_dir.resolve(), home.resolve()

    def entry_paths(rel: str) -> Optional[tuple[Path, Path]]:
        src, dst = snap_dir / rel, home / rel
        if not src.resolve().is_relative_to(snap_res) or not dst.resolve().is_relative_to(home_res):
            return None
        return src, dst

    return (meta if isinstance(meta, dict) else {}), entry_paths


def is_session_file(rel: str) -> bool:
    """Whether a quick-snapshot entry is one of :func:`quick_session_files`."""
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


def _snapshot_registry(meta: dict, entry_paths) -> tuple[list[dict], list[str]]:
    """``(the snapshot's registry, why its state.db and session files are not one unit)``. The manifest's own
    ``session_files`` is checked against the files in the snapshot; a snapshot taken before the manifest carried it
    is asked through its ``state.db``."""
    files = meta.get("files", {})
    state = entry_paths("state.db")
    if state is None:
        return [], ["its state.db leads outside the snapshot"]
    door, root = _session_door(state[0].parent), state[0].parent
    registry, why = _named_session_files(door, root, files)
    if "session_files" not in meta:
        return registry, why
    listed = meta["session_files"]
    if not isinstance(listed, list) or not all(isinstance(entry, dict) for entry in listed):
        return [], ["the manifest's session_files is not a list of entries"]

    def key(entry: dict) -> tuple:
        return entry.get("session_id"), entry.get("generation"), entry.get("heat"), entry.get("path")

    # The manifest was written from the snapshot's state.db when it was sealed. One that names other files than
    # that state.db does now (an entry taken out, a state.db from another snapshot) is not this unit's.
    if not why and sorted(map(key, listed), key=repr) != sorted(map(key, registry), key=repr):
        why.append("the manifest's session_files are not the files the snapshot's own state.db names")
    for entry in listed:
        rel = entry.get("path")
        if (not isinstance(rel, str) or rel not in files or not is_session_file(rel)
                or Path(rel).stem != entry.get("session_id")):
            why.append(f"the manifest names {rel!r} for session {entry.get('session_id')!r} and does not list it")
            continue
        found = door.session_file_record(root / rel) if door is not None else None
        if (found is None or (found.generation, found.heat) != (entry.get("generation"), entry.get("heat"))
                or (root / rel).stat().st_size != entry.get("size")):
            why.append(f"{rel} in the snapshot is not the file its manifest names for session {entry['session_id']}")
    return ([] if why else list(listed)), why


def session_files_restorable(meta: dict, entry_paths, home: Path) -> bool:
    """False (logged), before a restore changes any file, when the snapshot's ``state.db`` and session files are
    not one unit: a session file the snapshot lists is not in it, or its place in the home leads elsewhere (a
    link, through which the restore would write another database under this home's reservation); a file the
    snapshot's registry names is missing from it or is another heat's (``_snapshot_registry``); a session
    file in it does not read whole, every page of it (``_session_file_whole``); or the live file at the place of
    a named one is another heat's, which the restore moves aside, and a process has it open."""
    files = meta.get("files", {})
    try:
        finish_unit(home)  # what a killed restore left is finished or undone before this one looks at the home
    except OSError as exc:
        print(f"  ✗ {exc}")
        logger.error("%s; nothing was restored", exc)
        return False
    for rel in filter(is_session_file, files):
        entry = entry_paths(rel)
        if entry is None or not entry[0].is_file() or entry[1].resolve() != home.resolve() / rel:
            logger.error("Snapshot session file %s is missing from the snapshot, or its place in the home is a link; "
                         "nothing was restored", rel)
            return False
    if "state.db" not in files:
        return True
    # Before state.db is replaced: a session file found damaged after it would leave the snapshot's state.db
    # naming a file that was refused, with the live state.db (and the turns folded into it) already gone.
    for rel in filter(is_session_file, files):
        if (check := _session_file_whole(entry_paths(rel)[0]))["valid"] is not True:
            logger.error("Snapshot session file %s cannot be read whole (%s); nothing was restored", rel,
                         check["message"])
            return False
    registry, why = _snapshot_registry(meta, entry_paths)
    door = _session_door(home)
    for entry in registry:  # it will be moved aside: not from under a process that has it open
        if _other_heat_is_live(door, home / entry["path"], entry) and (held := _open_in(home / entry["path"])):
            why.append(f"{entry['path']} in the home is the file of another heat and is open in {held}, which "
                       "would go on writing it where it is moved to: stop that process and run the restore again")
    if why:
        logger.error("The snapshot's state.db and session files are not one unit; nothing was restored: %s",
                     "; ".join(why))
    return not why


def _other_heat_is_live(door, dst: Path, entry: dict) -> bool:
    """Whether something is at ``dst`` that is not the file of the heat ``entry`` names: restoring over it would
    write over the only copy of what that other heat was given."""
    if door is None or not os.path.lexists(dst):
        return False
    live = door.session_file_record(dst)
    return live is None or (live.generation, live.heat) != (entry.get("generation"), entry.get("heat"))


def unlisted_session_files(snap_dir: Path, meta: dict) -> list[str]:
    """Why the ``state.db`` in ``snap_dir`` must not be restored on its own, for a caller that restores it whether
    or not the manifest lists it (the update guard): each session it says is in a file of its own. Nothing when
    the manifest lists ``state.db``: ``session_files_restorable`` then checks the unit."""
    if "state.db" in meta.get("files", {}):
        return []
    return _named_session_files(_session_door(snap_dir), snap_dir, {})[1]


#: Written in a home before a restore moves a session file there, removed when the restore ended whole: while it
#: is there the home is half-changed (``unfinished_unit``), and the next restore finishes or undoes it first.
UNIT_RECORD = Path(SESSION_RESTORE_RECORD)


@dataclass(frozen=True)
class UnitFile:
    """One session file a restore brings with a ``state.db``. ``stage`` writes its bytes at the path it is given
    (``OSError``). ``named``: the (block, heat) the incoming ``state.db`` names for the session; None for a file
    that ``state.db`` does not name, which is installed only where no file is."""

    session_id: str
    rel: str
    stage: Callable[[Path], Any]
    named: Optional[tuple] = None


@dataclass
class UnitOutcome:
    """How ``change_unit`` ended when it did not raise: ``state.db`` is the incoming one and every file is in its
    place. ``despite``: what the publish step reported although ``state.db`` was found replaced."""

    value: Any = None
    installed: int = 0
    notes: list = field(default_factory=list)
    despite: str = ""


def _write_unit_record(home: Path, record: dict) -> None:
    path = home / UNIT_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=".restore-unfinished.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unfinished_unit(home: Path) -> Optional[dict]:
    """The record of a restore that began to change ``home``'s ``state.db`` and session files and did not end;
    None for a home that is whole. A record that cannot be read is one too (``{}``): something began."""
    try:
        with open(home / UNIT_RECORD, encoding="utf-8-sig") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _unit_staged(home: Path, record: dict) -> list[Path]:
    token = record.get("token")
    return sorted((home / "sessions").glob(f"[0-9a-f][0-9a-f]/.*.{token}.restoring")) if token else []


def _end_unit(home: Path, record: dict) -> None:
    """Drop the staged copies and then the record. A staged copy that was given a place is that file's second
    name; one that was not is a copy of what the archive still holds, under a name no process opens."""
    for staged in _unit_staged(home, record):
        _drop_staged(staged)
    (home / UNIT_RECORD).unlink(missing_ok=True)


def _file_word(door, path: Path, session_id: str) -> Optional[list]:
    """``[block, heat, version, mark]`` of the session file at ``path`` by its own word; None when nothing there
    reads as one."""
    found = door.session_file_record(path, session_id) if os.path.lexists(path) else None
    return None if found is None else [found.generation, found.heat, found.version, found.mark]


def _plan_state(home: Path, door, plan: dict) -> str:
    """Where one file of a restore's plan stands now: ``installed`` (the incoming file is at its place and was
    not written since: the same version and mark), ``moved`` (the live file is aside and the place is empty),
    ``untouched`` (nothing was moved yet and the place holds the heat that was there), or ``""`` for anything
    else: written since, or not a state this restore leaves."""
    place = home / plan["rel"]
    word = _file_word(door, place, plan["session_id"])
    aside = bool(plan.get("aside")) and os.path.lexists(home / plan["aside"])
    if word is not None and word == plan["heat"] and (aside or not plan.get("aside")):
        return "installed"
    if aside:
        return "" if os.path.lexists(place) else "moved"
    return "untouched" if [os.path.lexists(place), *(word or [None, None])[:2]] == plan["was"] else ""


def _move_back(home: Path, plan: dict) -> None:
    for side in ("", "-wal", "-shm"):
        try:
            os.rename(f"{home / plan['aside']}{side}", f"{home / plan['rel']}{side}")
        except FileNotFoundError:
            pass


def _resolve_unit(home: Path, record: dict, door) -> str:
    """Finish or undo a restore that began and did not end, and only when NOTHING was written since it stopped:
    ``finished`` when ``state.db`` holds exactly what the restore brought (equal content digests) and every file
    of the plan is ``installed``; ``undone`` when ``state.db`` holds exactly what it held before and every file
    is where the restore left it, each put back and then checked. A file the restore had installed is set aside
    in ``sessions/.trash``, not unlinked. In every other case ``OSError`` with ``half_changed_line``: the record
    stays, and ``hermes sessions settle`` is the way out."""
    from persistence.core.errors import PersistenceError

    if record.get("v") != 2 or not record.get("token"):  # not a record this code wrote, or one cut short
        raise UnitError(half_changed_line(home, record))
    if "hash_before" not in record and record.get("files") == []:
        _end_unit(home, record)  # the plan was never written down: only staged copies were made
        return "undone"
    try:
        plans = record["files"]
        states = [_plan_state(home, door, plan) for plan in plans]
        now = _state_hash(home / "state.db")
        if now not in (None, UNREADABLE) and now == record.get("hash_incoming") and all(state == "installed" for state in states):
            _end_unit(home, record)
            return "finished"
        if now is None or now != record["hash_before"] or "" in states:
            raise UnitError(half_changed_line(home, record))
        for plan, state in zip(plans, states):
            if state == "installed":
                door.set_session_file_aside(plan["session_id"])
            if state != "untouched" and plan.get("aside"):
                _move_back(home, plan)
        for plan in plans:
            word = _file_word(door, home / plan["rel"], plan["session_id"])
            if [os.path.lexists(home / plan["rel"]), *(word or [None, None])[:2]] != plan["was"]:
                raise UnitError(half_changed_line(home, record))
    except (KeyError, TypeError, IndexError, PersistenceError) as exc:  # a record that is not whole, a file in use
        raise UnitError(f"{half_changed_line(home, record)} ({exc})") from exc
    _end_unit(home, record)
    return "undone" if now != UNREADABLE else "undone_damaged"


def finish_unit(home: Path) -> None:
    """Before any restore changes ``home``: finish or undo one that began and did not end (``_resolve_unit``),
    and say which. ``OSError`` (``half_changed_line``) when the home was written since: nothing is changed."""
    record = unfinished_unit(home)
    if record is None:
        return
    how = _resolve_unit(home, record, _session_door(home))
    print(f"  ⚠ An earlier {record.get('what', 'restore')} of {home} had stopped half-way and nothing was written "
          "since; it was " + _RESOLVED[how])
    logger.warning("An unfinished %s of %s was %s", record.get("what", "restore"), home, how)


_RESOLVED = {"finished": "finished: state.db holds exactly what it brought, and its session files are in place",
             "undone": "undone: state.db holds exactly what it held before, and the session files are back where "
                       "they were",
             "undone_damaged": "undone: state.db cannot be read as a store, as before it began, and the session "
                               "files are back where they were"}


class UnitError(OSError):
    """``state.db`` and its session files could not be changed as one unit: refused, or failed and settled. What
    the write of ``state.db`` itself raises in a home with no session file to bring is not this, and passes."""


def half_changed_line(home: Path, record: dict) -> str:
    """THE message for a home whose ``UNIT_RECORD`` is there and that no run may finish or undo by itself."""
    what = record.get("what", "restore")
    return (f"{home} is HALF-CHANGED: a {what} began to replace state.db and the session files it names and did "
            "not end, and the home was written to since, or cannot be read as either side. Nothing was deleted. "
            "Settle it with `hermes sessions settle --keep-current` (keep the state.db that is there now and give "
            f"each session the file that state.db names) or `hermes sessions settle --take-archive` (finish what the "
            f"{what} began). Each sets the other side's files aside in sessions/.trash and removes {UNIT_RECORD}")


def _plan_unit(home: Path, door, record: dict, files: list[UnitFile], keep_live: bool) -> list[dict]:
    """Stage each file beside its place and check it, with nothing in the home changed; one entry of
    ``UNIT_RECORD`` for each that is to be given its place: where it is staged, where what is at the place now
    goes (``aside``), what that is (``was``) and which file comes in (``heat``: block, heat, version, mark).
    ``OSError`` for a file that cannot go in."""
    plans = []
    for file in files:
        place = home / file.rel
        there = os.path.lexists(place)
        if file.named is None and there:
            continue
        if not there and (wal := Path(f"{place}-wal")).is_file() and wal.stat().st_size:
            # Put beside another file's WAL, SQLite would read that WAL into this file.
            raise UnitError(f"{file.rel} is not there and its WAL {wal.name} is: what that WAL holds is of a file "
                          "that is gone. Move it out of the way (it is not a file Hermes reads on its own) and "
                          "run this again")
        place.parent.mkdir(parents=True, exist_ok=True)
        staged = place.with_name(f".{place.name}.{record['token']}.restoring")
        if file.stage(staged) is False:
            raise UnitError(f"{file.rel} could not be staged (see the log)")
        if (check := _session_file_whole(staged))["valid"] is not True:
            raise UnitError(f"{file.rel} failed its integrity check ({check['message']})")
        incoming = _file_word(door, staged, file.session_id)
        if file.named is not None and (incoming is None or tuple(incoming[:2]) != tuple(file.named)):
            raise UnitError(f"{file.rel} is not the file state.db names for session {file.session_id} (another "
                          "heat's, or not readable)")
        live = _file_word(door, place, file.session_id)
        if (live is not None and door.session_file_continues(place, staged, file.session_id)
                and (keep_live or door.session_file_continues(staged, place, file.session_id))
                and _session_file_whole(place)["valid"] is True):
            _drop_staged(staged)  # the live file is the incoming one (keep_live: or a later version of it)
            continue
        if there and (held := _open_in(place)):
            raise UnitError(f"{file.rel} in the home is open in {held}, which would go on writing it where it is "
                          "moved to: stop that process and run this again")
        plans.append({"rel": file.rel, "session_id": file.session_id, "staged": staged.relative_to(home).as_posix(),
                      "aside": door.session_file_aside_name(file.session_id).relative_to(home).as_posix() if there else None,
                      "was": [there, *(live or [None, None])[:2]], "heat": incoming or [None, None, None, None]})
    return plans


def _unit_failed(home: Path, record: dict, door, failure: BaseException, outcome: UnitOutcome) -> UnitOutcome:
    """A restore's publish step failed, raised or was interrupted: finish or undo it now (``_resolve_unit``,
    which LOOKS at what ``state.db`` holds), and say what was found. Found replaced: the run ends as done
    (``despite``). Found as before: the ``OSError`` says so. Neither: the record stays and the error is
    ``half_changed_line``. Anything that is not an ``Exception`` (Ctrl-C) is raised again after that."""
    # Never "left untouched" on the step's word: it answers a failure after it replaced the file too. This looks.
    said = str(failure).replace("; the existing database was left untouched", "").rstrip(".")
    try:
        how = _resolve_unit(home, record, door)
    except OSError as half:
        logger.error("%s (%r)", half, failure)
        if not isinstance(failure, Exception):
            print(f"  ✗ {half}")
            raise failure
        raise UnitError(f"{said}. {half}") from failure
    if not isinstance(failure, Exception):
        print(f"  ⚠ Interrupted; the home was {_RESOLVED[how]} (checked by content)")
        raise failure
    if how == "finished":
        outcome.despite = type(failure).__name__
        logger.error("state.db of %s WAS replaced and its session files are in place (checked by content), although "
                     "the step that writes it reported a failure after it: %r", home, failure)
        return outcome
    if how == "undone_damaged":
        raise UnitError(f"{said}. Checked afterwards: state.db cannot be read as a store, as before, and the "
                        "session files are back where they were") from failure
    raise UnitError(f"{said}. Checked afterwards by content: state.db holds exactly what it held before and the "
                    "session files are back where they were") from failure


def change_unit(home: Path, state: Optional[Path], files: list[UnitFile], publish: Callable[[], Any], *,
                keep_live: bool = False, what: str = "restore") -> UnitOutcome:
    """THE way a restore changes ``state.db`` and the session files it names in ``home``: ``hermes import``, the
    quick-snapshot restore and the update guard all call this, under the home's maintenance reservation. One
    order: (1) an unfinished earlier run is finished or undone when nothing was written since, else this one is
    refused (``finish_unit``); (2) a home with no session file to bring is done here: ``publish()`` and no
    record; (3) ``UNIT_RECORD`` is written; (4) each file is staged beside its place and checked, with nothing
    changed (``_plan_unit``: every page; the heat ``state.db`` names; no process has open what it would take the
    place of), and the record gets the plan and the content digests of both ``state.db`` (``_state_hash``); (5)
    each live file that is not the incoming one (with ``keep_live``: not it and not a later version of it) is
    moved into ``sessions/.trash`` as ``*.replaced``, never written over, and the staged file is given the place
    by a hard link; (6) ``publish()`` writes ``state.db`` (``state`` is the copy it writes): the registry is
    last; (7) the record is removed. When ``publish`` fails, raises or is interrupted: ``_unit_failed``."""
    from persistence.core.errors import PersistenceError

    finish_unit(home)
    door = _session_door(home)
    if not files or door is None:  # nothing to move: state.db alone, as before there were session files
        return UnitOutcome(publish())
    record: dict = {"v": 2, "what": what, "token": os.urandom(6).hex(), "files": []}
    _write_unit_record(home, record)
    try:
        plans = _plan_unit(home, door, record, files, keep_live)
        record.update(files=plans, state=str(state) if state is not None else None,
                      hash_incoming=_state_hash(state) if state is not None else None,
                      hash_before=_state_hash(home / "state.db"))
        _write_unit_record(home, record)
    except BaseException as exc:
        _end_unit(home, record)  # only staged copies were made
        if isinstance(exc, (OSError, PersistenceError)):
            raise UnitError(f"state.db and the session files it names are one unit and were not restored: {exc}. "
                          "Nothing in the home was changed") from exc
        raise
    outcome = UnitOutcome()
    try:
        for plan in record["files"]:
            if plan["aside"]:
                kept = door.set_session_file_aside(plan["session_id"], to=home / plan["aside"])
                outcome.notes.append(f"{plan['rel']} in the home was " + (
                    "another version of the file being restored" if plan["was"][1:] == plan["heat"][:2] else
                    "the file of another heat than the one being restored, or could not be read") + f"; it is kept as {kept}")
            os.link(home / plan["staged"], home / plan["rel"])  # never over a file: the place is empty
            outcome.installed += 1
        outcome.value = publish()
        if outcome.value is False:
            raise UnitError("the restore of state.db was refused or failed (see the log)")
    except BaseException as exc:  # health: allow BLE001 -- a Ctrl-C too: the home is settled, then it is raised again
        return _unit_failed(home, record, door, exc, outcome)
    _end_unit(home, record)
    return outcome


def restore_snapshot_file(rel: str, src: Path, dst: Path, meta: dict, entry_paths, home: Path) -> int:
    """Restore one file of a quick snapshot; how many files that put in place, 0 when it was refused or failed
    (logged). ``state.db`` goes with the session files it names, through ``change_unit``."""
    if rel != "state.db":
        return int(_restore_snapshot_entry(rel, src, dst))
    try:
        done = change_unit(home, src, snapshot_unit_files(meta, entry_paths),
                           lambda: _restore_snapshot_entry(rel, src, dst), what="snapshot restore")
    except UnitError as exc:
        logger.error("state.db and the snapshot's session files were not restored: %s", exc)
        print(f"  ✗ {exc}")
        return 0
    for note in done.notes:
        print(f"  ⚠ Restore: {note}")
        logger.error("Restore: %s", note)
    return int(bool(done.value)) + done.installed


def sessions_left_without_state(files, state_restored: bool) -> bool:
    """Whether a snapshot's session files were left out because its ``state.db`` was not restored (logged)."""
    left = [] if state_restored else [rel for rel in files if is_session_file(rel)]
    if left:
        logger.error("The snapshot's %d session file(s) were not restored: its state.db was not, and they belong "
                     "together", len(left))
    return bool(left)


def snapshot_unit_files(meta: dict, entry_paths) -> list[UnitFile]:
    """The session files of a quick snapshot as ``change_unit`` takes them: each the snapshot's registry names,
    and any other (what a fold left behind, or a file kept after an earlier restore: the only copy of its turns),
    which goes only where no file is. ``OSError`` when the snapshot's ``state.db`` and session files cannot be
    read as one unit (they were in the preflight: the snapshot changed since)."""
    rels = [rel for rel in meta.get("files", {}) if is_session_file(rel)]
    if not rels:
        return []
    registry, why = _snapshot_registry(meta, entry_paths)
    if why:
        raise UnitError("the snapshot's state.db and session files could not be read as one unit (" + "; ".join(why) + ")")
    named = {entry["path"]: entry for entry in registry}

    def staging(rel: str) -> Callable[[Path], Any]:
        return lambda staged: _restore_db_pages(entry_paths(rel)[0], staged)

    return [UnitFile(named[rel]["session_id"] if rel in named else Path(rel).stem, rel, staging(rel),
                     (named[rel]["generation"], named[rel]["heat"]) if rel in named else None) for rel in rels]


def _restore_snapshot_entry(rel: str, src: Path, dst: Path) -> bool:
    """Publish one quick-snapshot file over ``dst``; False (logged) when refused or failed."""
    try:
        if dst.suffix == ".db":
            # Restore through SQLite backup API so live connections
            # (gateway, dashboard, another CLI session) see the
            # restored data instead of continuing to serve stale
            # cached pages from a replaced inode (issue #65942).
            if not _safe_restore_db(src, dst):
                # Refused, failed, or source failed its integrity check:
                # dst left as it was. Count as a failure, not a restore.
                logger.error("Failed to restore %s: refused or source integrity check failed (see previous log)", rel)
                return False
        elif rel == "auth.json":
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

    def unless_rerun(self, step: Callable[..., None], *args: Any) -> None:
        """Run ``step`` unless the import has to run again; that run does it."""
        if not self.rerun:
            step(*args)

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


def _extract_member_atomically(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    *, content: bytes | None = None,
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
    residue.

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
    fd, tmp_name = mkstemp_beside(target, prefix=f".{target.name[:80]}.", suffix=".partial")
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


def _import_db_member(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    count_staged: Optional[Callable[[Path], Any]] = None,
    units: Optional["SessionUnits"] = None,
) -> Any:
    from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance
    try:
        with exclusive_maintenance([target.absolute().parent, target.resolve().parent]):
            return _import_db_member_exclusive(zf, member, target, new_file_mode, count_staged, units)
    except OwnershipConflict as exc:
        raise OSError(str(exc)) from exc


def _staged_member(zf: zipfile.ZipFile, member: str, target: Path, suffix: str) -> Path:
    """The member's bytes in a file beside ``target``, synced; the caller removes it (``_drop_staged``)."""
    fd, name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name[:80]}.", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as dst:
            # Stream: a multi-gigabyte state.db member must not be held in memory in one piece.
            with zf.open(member) as src:
                shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
    except BaseException:
        _drop_staged(Path(name))
        raise
    return Path(name)


def _drop_staged(staged: Path) -> None:
    # Reading the staged copy can leave its own -wal and -shm beside it.
    for leftover in (staged, f"{staged}-wal", f"{staged}-shm"):
        try:
            os.unlink(leftover)
        except OSError:
            pass


def _member_staging(zf: zipfile.ZipFile, member: str, place: Path) -> Callable[[Path], None]:
    """Write a session file's bytes from the archive at the path given, as ``UnitFile.stage``: owner-only, as a
    heat makes a session file, and owned as the live file at its place is."""
    def stage(staged: Path) -> None:
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as dst:
            with zf.open(member) as src:
                shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        restore_file_owner(staged, preserve_file_owner(place))

    return stage


def _session_place_but_for_case(member: str) -> bool:
    """Whether an archive member lies where a session's file, its WAL or its shared memory lies but for the case
    of ``sessions``, of the shard or of the suffix: a volume that folds case would write it over the live file."""
    parts = Path(member).parts[-3:]
    if len(parts) != 3:
        return False
    name, side = parts[2], ""
    if name.lower().endswith(("-wal", "-shm")):
        name, side = name[:-4], name[-4:]
    folded = (parts[0].lower(), parts[1].lower(), name[:-3] + name[-3:].lower())
    return is_session_file("/".join(folded)) and (parts[0], parts[1], name, side) != (*folded, side.lower())


class SessionUnits:
    """The ``state.db`` of each home an import carries and the session files that ``state.db`` names: one unit,
    changed through ``change_unit`` as a quick-snapshot restore changes it. A session file of the archive is
    installed only there: when, in this import, the ``state.db`` of its home was in the archive, was published,
    and names it. Any other is left out and said by name (``session_member``): one whose ``state.db`` is not in
    the archive or was not imported fails the import, one the imported ``state.db`` does not name (a file a fold
    left behind) is a note (``left_out``)."""

    def __init__(self, zf: zipfile.ZipFile, members: Iterable[str], prefix: str, root: Path) -> None:
        self._zf, self._members = zf, list(members)
        self._by_target: dict[Path, str] = {}
        for member in self._members:
            rel = member[len(prefix):] if prefix and member.startswith(prefix) else member
            try:
                parts = normalize_archive_parts(rel) if rel.endswith(".db") else ()
            except ValueError:
                continue
            if parts:
                self._by_target[root.joinpath(*parts)] = member
        self.case_only = {member for member in self._members if _session_place_but_for_case(member)}
        self._states = {target.parent for target in self._by_target if target.name == "state.db"}  # homes
        self._named: dict[Path, set[Path]] = {}  # a home whose ``state.db`` was published -> the places it names
        self.left_out: list[str] = []
        # The import's first error lines: the members left out for their case, and what a killed restore left.
        self.unfinished = [f"  {member}: left out, it differs from a session file's place only by case and would "
                           "be written over that file on a volume that folds case" for member in sorted(self.case_only)]
        try:
            finish_unit(root)
        except OSError as exc:
            self.unfinished.append(f"  {exc}")

    def say_left_out(self) -> int:
        """Print each session file that was left out as a note; how many (they are not counted as restored)."""
        for line in self.left_out:
            print(f"  ⚠ Import: {line}")
            logger.warning("Import: %s", line)
        return len(self.left_out)

    def ordered(self) -> list[str]:
        """The members in the archive's order, but for a ``state.db`` that comes after a session file of its
        home: it goes before the first of them, which wait for its unit."""
        states = {target.parent: member for target, member in self._by_target.items() if target.name == "state.db"}
        places = {member: target for target, member in self._by_target.items()}
        ordered: dict[str, None] = {}
        for member in self._members:
            place = places.get(member)
            if place is not None and is_session_file(Path(*place.parts[-3:]).as_posix()) and place.parents[2] in states:
                ordered.setdefault(states[place.parents[2]])
            ordered.setdefault(member)
        return [member for member in ordered if member not in self.case_only]

    def publish_state(self, staged: Path, target: Path, publish: Callable[[], Any]) -> Any:
        """Publish the archived ``state.db`` staged at ``staged`` with the session files it names
        (``change_unit``); what ``publish`` returned. ``OSError`` with the home as ``change_unit`` says."""
        from persistence.core.errors import PersistenceError

        home, files = target.parent, []
        try:
            registry = _registry_of(staged) if _session_door(home) is not None else []
        except PersistenceError as exc:
            from hermes_cli.backup import verify_sqlite_integrity

            if verify_sqlite_integrity(staged)["valid"]:
                # A whole database whose registry cannot be read (its positions table is gone): which session
                # files belong to it cannot be told, so it is as incomplete as an archive without state.db.
                raise OSError(f"the archived {target.name} does not say which session files it names ({exc}), so "
                              "it is incomplete and was not imported. Nothing in the home was changed") from exc
            registry = []  # not readable as a store: the restore's own check of it decides
        for named, rel in registry:
            if rel is None or (member := self._by_target.get(home / rel)) is None:
                raise OSError(f"state.db and the session files it names are one unit and were not imported: it "
                              f"names session {named.session_id} in a file of its own that is not in the archive "
                              "at its place. Nothing in the home was changed")
            files.append(UnitFile(named.session_id, rel, _member_staging(self._zf, member, home / rel),
                                  (named.generation, named.heat)))
        outcome = change_unit(home, staged, files, publish, what="import")
        self._named[home] = {home / file.rel for file in files}
        for note in outcome.notes:
            print(f"  ⚠ Import: {note}")
            logger.error("Import: %s", note)
        if outcome.despite:
            print(f"  ⚠ Import: {target.name} WAS replaced and its session files are in place (checked), although "
                  "the step that writes it reported a failure after it (see the log)")
        return outcome.value

    def session_member(self, target: Path) -> None:
        """One session file of the archive: installed already, with the ``state.db`` that names it
        (``publish_state``), or left out and said by name. ``OSError`` for one whose home's ``state.db`` is not in
        the archive or was not imported: such a file would be an older copy under a ``state.db`` that knows
        nothing of it."""
        home, rel = target.parents[2], Path(*target.parts[-3:]).as_posix()
        if home not in self._states:
            raise OSError(f"left out: {rel}, its state.db is not in the archive (a session file is installed only "
                          "with the state.db that names it)")
        if home not in self._named:
            raise OSError(f"left out: {rel}, its state.db was not imported")
        if target not in self._named[home]:
            self.left_out.append(f"left out: {rel}, the imported state.db does not name it (it holds that session "
                                 "itself, or does not know it)")


def _import_db_member_exclusive(
    zf: zipfile.ZipFile,
    member: str,
    target: Path,
    new_file_mode: Optional[int] = None,
    count_staged: Optional[Callable[[Path], Any]] = None,
    units: Optional[SessionUnits] = None,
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

    A ``state.db`` is published with the session files it names
    (``SessionUnits.publish_state``), and a session's own file only there
    (``SessionUnits.session_member``): with ``units`` None a session file is left out.

    Raises ``OSError`` when the database could not be replaced safely, so the
    caller reports a skipped file instead of counting a silent success. Returns
    ``count_staged`` applied to the restored copy (the archive's bytes, not the
    live file a writer may have refilled since); ``None`` without a counter or
    when no live database was replaced.
    """
    if is_session_file(Path(*target.parts[-3:]).as_posix()) and _session_door(target.parents[2]) is not None:
        return (units or SessionUnits(zf, (), "", target.parents[2])).session_member(target)
    unit = units if units is not None and target.name == "state.db" else None
    if unit is None and not target.exists():
        return _publish_new_db_member(zf, member, target, new_file_mode)
    staged = _staged_member(zf, member, target, ".dbimport")
    try:
        def publish() -> Any:
            return _publish_db_member(zf, member, staged, target, new_file_mode, count_staged)

        return unit.publish_state(staged, target, publish) if unit is not None else publish()
    finally:
        _drop_staged(staged)


def _publish_new_db_member(zf: zipfile.ZipFile, member: str, target: Path, new_file_mode: Optional[int]) -> None:
    """Publish a ``.db`` member where no file is."""
    # "Missing" is not "unheld": a gateway or dashboard that had the database open when it
    # was unlinked still writes the deleted inode (the ``(deleted)`` fingerprint of #90950).
    # Publishing a fresh inode here re-creates the same split brain the live-safe page copy
    # exists to prevent, so refuse and name the holders instead (#110179).
    holders = _foreign_db_holder_pids(target)
    if holders:
        raise OSError(
            f"{target.name} was deleted but is still open in PID(s) "
            f"{', '.join(str(pid) for pid in sorted(holders))}; publishing a new file would "
            "leave them writing an invisible database. Stop those processes and re-run the import."
        )
    if target.name != BOARD_NAME:
        _extract_member_atomically(zf, member, target, new_file_mode)
        return
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as staging:
        staged = Path(staging) / target.name   # judged before anyone can open it
        _extract_member_atomically(zf, member, staged, new_file_mode)
        if why := restore_refusal(staged, target):
            raise OSError(why)
        atomic_replace(staged, target)


def _publish_db_member(zf: zipfile.ZipFile, member: str, staged: Path, target: Path,
                       new_file_mode: Optional[int], count_staged: Optional[Callable[[Path], Any]]) -> Any:
    """Publish a ``.db`` member at ``target``: extracted where no file is, else written from its ``staged`` copy
    through SQLite (``_import_db_member_exclusive``)."""
    if not target.exists():
        return _publish_new_db_member(zf, member, target, new_file_mode)

    # The database keeps its own mode/ownership: the bytes come from the
    # archive but the file does not, so the archive has no say in either.
    mode = preserve_file_mode(target)
    owner = preserve_file_owner(target)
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
    return count_staged(staged) if count_staged else None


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
