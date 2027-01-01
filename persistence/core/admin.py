"""The physical admin capability: file-level operations outside the contracts.

The assembly opens a handle with ``open_store_admin(target, *, read_only=True)`` (a profile's store or one database file) or ``open_profile_repair(scope, *, read_only)`` (crossed-profile repair on one profile's store); each handle acts on the one profile or file it was opened for. A backend without the capability answers either door with :class:`AdminUnsupported`, and ``PersistenceCapabilities.physical_admin`` says in advance which answer a backend gives: callers branch on the flag or on the result, never on a backend's name. Path-targeted operations (``verify_file``, ``recover_transcripts``, ``has_runtime_ledger_rows``, ``has_runtime_ledger_table``, ``schema_version_of``, ``table_names_of``, ``state_compat_facts``) address a file with no live store behind it. Returns are plain dicts and tuples; errors are the typed family (``CorruptStoreError``, ``StoreReplaced``, ``StoreContention``, ``DeclarativeDrift``, ``SessionLedgered``).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Collection, ContextManager, Iterable, Literal, Mapping, Optional, Protocol, runtime_checkable

from .errors import PermanentStoreError, PersistenceError, SessionFileRefused

__all__ = [
    "BROWSE_RECONCILE_BUDGET_S", "BROWSE_RECONCILE_PURPOSE", "PHYSICAL_ADMIN", "WRITE_PROBE_SKIPPED", "AdminLockHandle", "AdminUnsupported", "HealthCheckUnavailable", "MoveProgress", "MoveSourceUnreadable", "ProfileRepairAdmin", "RepairGuard", "SESSION_ID_BLOCK",
    "SessionFileFetch", "SessionFileFolded", "SessionFileMove", "SessionFileRecord", "SessionFileRelease", "SessionFileRestored", "SessionCopyDelta", "SessionCopyWhole", "SessionFilesAside", "SessionCopyMarks", "SessionCopyReader", "SessionCopyWentBack", "SessionRecoveryError", "SessionRecoverySafetyError", "SessionRecoverySourceError",
    "StoreAdmin",
]

# The capability both admin doors answer for.
PHYSICAL_ADMIN = "physical_admin"

# What ``StoreAdmin.write_health_reason`` answers when it skipped the probe: the notice the doctor prints for it.
WRITE_PROBE_SKIPPED = ("state.db write-health probe skipped: store is held by a live writer and larger than 1 GB "
                       "(run 'hermes doctor --fix' to probe it)")

# How long ``StoreAdmin.reconcile_drift_for_browse`` may hold a profile's maintenance lock for its schema catch-up,
# and the purpose that lock records; a gateway booting meanwhile waits the budget out.
BROWSE_RECONCILE_BUDGET_S = 3.0
BROWSE_RECONCILE_PURPOSE = "browse_schema_reconcile"

# How many message ids one block of ``ProfileRepairAdmin.take_session_id_block`` holds.
SESSION_ID_BLOCK = 16_777_216

# Session files are for a lab home only until a backup knows them: the one refusal, said by the assembly of the
# ``sqlite-sessions`` provider, by every heat and by ``hermes sessions status``.
SESSION_FILES_LAB_ENV = "HERMES_SESSION_FILES_LAB"
SESSION_FILES_LAB_ONLY = (
    "session files are for a lab home only: no backup, import, snapshot, restore or update guard knows session "
    "files yet, and a backup of this home does not hold the turns of a session in its file. "
    f"Only {SESSION_FILES_LAB_ENV}=1 in the environment lets `persistence.provider: sqlite-sessions` and a heat run")


def require_session_files_lab() -> None:
    """Raise ``SessionFileRefused`` (``lab``) unless this process's environment names a lab home."""
    if os.environ.get(SESSION_FILES_LAB_ENV) != "1":
        raise SessionFileRefused("lab", SESSION_FILES_LAB_ONLY)


class SessionCopyUnprepared(PermanentStoreError):
    """The store holds nothing of the session copy: it never stamped a version, and no loop copies it."""


class SessionCopyIncomplete(PermanentStoreError):
    """The store was prepared for the session copy and a trigger of it is missing or changed: writes may have gone
    unstamped, so what it holds beyond the copy cannot be told."""


class MoveSourceUnreadable(PermanentStoreError):
    """The store a session is moved out of cannot be read; the one it goes to is not at fault."""


@dataclass(slots=True)
class MoveProgress:
    """How far one session's ``land_moved_session`` has come, kept by the caller between calls so that the next one reads nothing again. A new one is always right."""

    landed: int = 0  # so many messages of the source are here, as the session's first
    after_id: int = 0  # the source's number of the last of them
    digest: Any = field(default_factory=hashlib.blake2b)  # of those messages, in order
    seen: tuple | None = None  # what the session here looked like right after; None: look again
    row_in: bool = False
    why: str = ""

    def restart(self) -> None:
        self.landed, self.after_id, self.digest, self.row_in = 0, 0, hashlib.blake2b(), False

    def advance(self, source_id: int, add: Callable[[Any], None]) -> None:
        self.landed, self.after_id = self.landed + 1, source_id
        add(self.digest)


@dataclass(frozen=True, slots=True)
class AdminUnsupported:
    """A door's answer on a backend without the admin capability: ``capability`` names it (:data:`PHYSICAL_ADMIN`), ``backend_kind`` is the backend's provider name."""

    capability: str
    backend_kind: str


class HealthCheckUnavailable(str):
    """A health-probe reason meaning the probe could not run, not that the store is damaged: callers must neither report the store healthy nor route it to repair."""


class SessionRecoveryError(RuntimeError):
    """Base error for offline session recovery."""


class SessionRecoverySafetyError(SessionRecoveryError):
    """Raised before recovery when a path or overwrite guard fails."""


class SessionRecoverySourceError(SessionRecoveryError):
    """Raised when the source cannot provide the required canonical tables."""


@dataclass(frozen=True, slots=True)
class SessionFileMove:
    """What ``heat_session`` or ``fold_session`` did: ``heated``, ``adopted`` (a heat that found the session's file already there with messages the store has no record of, and named it again instead of making one), ``folded``, or ``busy`` (a fold that found another connection writing the file and changed nothing). ``rows`` is the message rows copied into the file, or changed in the home store; ``longest_hold_s`` the longest one write transaction of a fold held the home store."""

    session_id: str
    status: Literal["heated", "adopted", "folded", "busy"]
    rows: int
    seconds: float
    longest_hold_s: float = 0.0


@dataclass(frozen=True, slots=True)
class SessionFileRelease:
    """What ``release_session_file`` left a session with: the message ``rows`` the store holds for it, the highest of their ids, and the ``version`` of the lost file the store had been brought up to (None when no position row said). Whatever the file was given after that version is lost. For a file that is there and can be read, what it holds: its ``file_rows``, and how many message ids are ``only_in_file`` and ``only_in_store`` (each None when the file is gone or unreadable)."""

    session_id: str
    rows: int
    last_id: Optional[int]
    version: Optional[int]
    file_rows: Optional[int] = None
    only_in_file: Optional[int] = None
    only_in_store: Optional[int] = None


@dataclass(frozen=True, slots=True)
class SessionFileRestored:
    """What ``restore_session_file`` brought into the store, and from which file: the session, its title here, how many ``messages``, tool ``attempts`` and ``usage`` rows, the times of the ``first`` and ``last`` message, and whether the messages kept the ids they have in the file (``kept_ids``; else another session had one of them, and all got new ones)."""

    session_id: str
    path: Path
    title: Optional[str]
    messages: int
    attempts: int
    usage: int
    first: Optional[float]
    last: Optional[float]
    kept_ids: bool


@dataclass(frozen=True, slots=True)
class SessionFileRecord:
    """Which file is a session's: the first id of the message-id block the file was given (``generation``) and the random number of the heat that made it (``heat``; None for a file made before heats were numbered). A block alone does not name a heat: a store put back from before a heat hands the same block to the next one."""

    session_id: str
    generation: Optional[int]
    heat: Optional[int]


@dataclass(frozen=True, slots=True)
class SessionCopyWhole:
    """What ``StoreAdmin.make_whole`` did to a copy of a store: the ``sessions`` whose files it folded into the copy (none for a copy that named none, which was only read) and the message ``rows`` that changed in it."""

    sessions: tuple[str, ...]
    rows: int
    files: tuple["SessionFileFolded", ...] = ()


@dataclass(frozen=True, slots=True)
class SessionFileFolded:
    """One file ``StoreAdmin.make_whole`` folded into a copy, by the file's own word: its ``record`` (session, block, heat) and ``(version, mark, messages)`` for each version it went through that it still keeps a mark of and holds every message of, the one it was folded at among them. A file of the same record that is at one of these with that many messages is that file, as it is or as it was earlier, and the copy holds what it holds (``StoreAdmin.session_file_held_in``)."""

    record: SessionFileRecord
    marks: frozenset[tuple[int, int, int]]


@dataclass(frozen=True, slots=True)
class SessionFilesAside:
    """What ``StoreAdmin.set_session_files_aside`` did: where each file it moved now is (``moved``), and for each session whose file is still at its place the session and why (``left``)."""

    moved: tuple[Path, ...]
    left: tuple[tuple[str, str], ...]


# Puts the file of the session named first at the path named second, which is not there yet, and says whether it did: False when the session has no file at its place. ``StoreAdmin.make_whole`` calls it once for each session a copy names.
SessionFileFetch = Callable[[str, Path], bool]


@dataclass(frozen=True, slots=True)
class SessionCopyDelta:
    """What one session wrote after a version, read in one snapshot.

    ``rows`` is ``(row id, version, row)``; ``complete`` is False when a byte limit cut the list. ``through`` is the
    version a copy is at once it has them: ``version``, the session's own, when complete. ``held`` is how many
    of the session's rows were there at the version asked after: a copy at that version that holds more missed a delete.
    ``new`` is how many of ``rows`` came after it; the others are older rows written again."""

    version: int
    through: int
    held: int
    new: int
    rows: list[tuple[int, int, dict[str, Any]]]
    complete: bool
    session: dict[str, Any]
    system_prompt: Optional[str]
    tool_pin: Optional[str]
    usage: list[dict[str, Any]]


#: What a reader has seen of a store: ``(version, the random mark of that version)``, newest first.
SessionCopyMarks = tuple[tuple[int, int], ...]


class SessionCopyWentBack(PersistenceError):
    """The store was put back from an older copy, or prepared again: a version read before may now name another write.
    ``shared`` are the marks it still holds; up to the newest of them nothing changed."""

    def __init__(self, message: str, shared: SessionCopyMarks) -> None:
        super().__init__(message)
        self.shared = shared


class SessionCopyReader(Protocol):
    """Reads what changed in a store prepared by ``ProfileRepairAdmin.prepare_session_copy``. Every read raises
    ``SessionCopyWentBack`` when the store is not at a later state of the one ``marks`` were read from, and
    ``StoreReplaced`` when another file is in its place. ``marks`` then names what the read saw."""

    marks: SessionCopyMarks

    def session_versions(self, after: Optional[int] = None) -> dict[str, int]:
        """Session id -> the version of its last write: every session, or those written after version ``after``, oldest write first (a session deleted since may be named)."""
        ...

    def answer_row(self, session_id: str) -> Optional[int]:
        """The id of the session's last live row when that is an assistant's answer that calls no tool: the turn has ended. Else None."""
        ...

    def session_delta(self, session_id: str, *, after: int, max_bytes: Optional[int] = None) -> Optional[SessionCopyDelta]:
        """What the session wrote after version ``after`` (0: all of it), inactive and compacted rows included; None when it is not there. ``max_bytes`` ends the list at the first row that passes it, never before one row. Unlike ``export_session_for_move`` it serves a session the gateway's ledger references: nothing is taken from this store."""
        ...


class AdminLockHandle(Protocol):
    """An acquired auto-maintenance lock, opaque to the caller; it goes back to the handle that acquired it."""


class RepairGuard(Protocol):
    """The operations a caller runs on the exclusive repair connection while it holds the guard."""

    def wal_checkpoint_passive(self) -> None:
        """Copy the WAL's committed frames into the store file without waiting on anyone."""
        ...


@runtime_checkable
class StoreAdmin(Protocol):
    """Physical operations on one store file."""

    def stats(self) -> dict[str, Any]:
        """Row counts and file facts of the store."""
        ...

    def holder_count(self) -> Optional[int]:
        """How many processes hold the store file open; None when it cannot be told."""
        ...

    def deleted_sidecar_holders(self) -> list[tuple[int, str]]:
        """``(pid, path)`` of each process holding a deleted WAL or shared-memory sidecar of the store."""
        ...

    def foreign_holders(self) -> list[tuple[int, str]]:
        """``(pid, path)`` of each other process holding the store or a sidecar."""
        ...

    def held_refusal(self, *, command: str, force_hint: Optional[str] = "--force") -> Optional[str]:
        """The refusal text for running ``command`` while other processes hold the store, or None when none does."""
        ...

    def live_writer_holds(self) -> bool:
        """Whether a live writer process holds the store."""
        ...

    def opens_cleanly(self) -> Optional[str]:
        """None when the store opens and reads; else the failure text, a :class:`HealthCheckUnavailable` when the probe itself could not run (a probe copy that cannot be made, written, checked or reopened)."""
        ...

    def has_structural_damage(self) -> bool:
        """Whether the store file reports structural damage."""
        ...

    def exclusive_repair_guard(self) -> ContextManager[RepairGuard]:
        """Hold one connection that excludes every other opener of the file for the block, yielding the :class:`RepairGuard` operations that run on it; ``StoreContention`` when exclusion cannot be taken."""
        ...

    def write_health_reason(self, *, should_fix: bool) -> Optional[str]:
        """Why a rolled-back write probe of the store fails, or None when it passes, or a :class:`HealthCheckUnavailable` when the probe could not run; a store a live writer holds is probed on a snapshot. Answers :data:`WRITE_PROBE_SKIPPED` without probing when such a held store is over 1 GB and ``should_fix`` is False. A failed snapshot copy raises the typed store errors (``CorruptStoreError`` for a malformed file)."""
        ...

    def integrity_check(self, *, deadline_s: Optional[float] = None) -> str:
        """The integrity check's answer, ``"ok"`` for a sound file."""
        ...

    def integrity_findings(self, *, deadline_s: Optional[float] = None, limit: int = 100, quick: bool = True) -> tuple[str, ...]:
        """Every problem the integrity check reports, up to ``limit``: ``("ok",)`` for a sound file, else one entry per problem, or the single answer ``integrity_check`` gives when the check could not run or finish. ``quick=False`` also compares every index with its table."""
        ...

    def journal_mode(self) -> Optional[str]:
        """The store's journal mode on disk."""
        ...

    def set_journal_mode(self, mode: str, *, force: bool = False) -> tuple[str, str]:
        """Switch the file to journal mode ``mode`` (``delete`` or ``wal``) while no other process holds it; returns the mode its header reported before and the one it reports after, the same mode twice when it already was ``mode``. ``force`` waives only an incomplete holder scan, never a holder the scan found. A holder, or an opener that appears before the switch, raises ``StoreContention``; every other refusal raises ``PermanentStoreError`` with the reason."""
        ...

    def repair_schema(self, *, backup: bool = True) -> dict[str, Any]:
        """Rebuild a malformed schema, with a backup first by default."""
        ...

    def schema_drift_reason(self) -> Optional[str]:
        """The read error naming a declared table or column the stored schema lacks, or None; read on a connection that never creates or migrates the file. Any other read error raises its typed store error."""
        ...

    def repair_declarative_schema(self, *, backup: bool = True) -> dict[str, Any]:
        """Bring the stored schema back to the declared one."""
        ...

    def reconcile_drift_for_browse(self) -> bool:
        """Reconcile schema drift so a read-only browse can proceed; whether it did."""
        ...

    def fts_optimize_available(self) -> bool:
        """Whether ``optimize_fts_storage`` has work: an older search index layout, an interrupted optimize, or an empty index beside stored messages. False when full-text search is unavailable or the handle is read-only; read errors raise the typed store errors."""
        ...

    def optimize_fts_storage(self, *, progress_cb: Optional[Callable[[dict[str, Any]], None]] = None, vacuum: bool = True) -> dict[str, Any]:
        """Rebuild the search index storage; ``progress_cb`` is called between its transactions, never inside one."""
        ...

    def fts_rebuild_interrupted(self) -> bool:
        """Whether a rebuild started by ``rebuild_fts_indexes`` has not finished."""
        ...

    def rebuild_fts_indexes(self, *, restart: bool = True, expected_identity: Optional[tuple[int, int]] = None, progress_cb: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
        """Rebuild every search index from the stored messages in short transactions while the store stays in use (an older layout moves to the current one on the way); ``restart=False`` resumes an interrupted rebuild from its saved progress. ``StoreReplaced`` when the file is not ``expected_identity`` (device, inode); ``StoreContention`` when another process holds the rebuild authority or the store's own index recovery is pending. Returns ``optimize_fts_storage``'s answer."""
        ...

    def fts_layout_drift(self) -> list[str]:
        """The search index objects whose layout differs from the current one."""
        ...

    def fts_storage_notice(self) -> dict[str, Any]:
        """What the optimize-storage notice reads, on one read-only connection that never creates or migrates the file: ``drift`` (as :meth:`fts_layout_drift`), ``legacy_inline`` (whether the index still stores message text inline) and ``interrupted`` (whether an optimize or its trash tables were left unfinished). Read errors raise the typed store errors."""
        ...

    def vacuum(self) -> int:
        """Rewrite the file to reclaim free pages; returns the number of search indexes optimized first."""
        ...

    def freelist_ratio(self) -> Optional[float]:
        """Fraction of pages a vacuum would give back; None when it cannot be read."""
        ...

    def logical_size_bytes(self) -> Optional[int]:
        """The file's logical size (page count times page size); None when it cannot be read."""
        ...

    def vacuum_blockers(self) -> tuple[tuple[int, str], ...]:
        """``(pid, path)`` of each other holder that makes a vacuum unsafe now."""
        ...

    def try_acquire_auto_maintenance_lock(self) -> Optional[AdminLockHandle]:
        """The auto-maintenance lock, or None when another process holds it."""
        ...

    def release_auto_maintenance_lock(self, handle: AdminLockHandle) -> None:
        """Release a lock :meth:`try_acquire_auto_maintenance_lock` returned."""
        ...

    def backup_to(self, dst: Path, *, timeout_seconds: float = 10.0) -> bool:
        """Write a consistent copy of the store to ``dst``; whether it completed."""
        ...

    def preflight_backup(self) -> dict:
        """Publish an emergency snapshot beside the store and keep the newest two; returns ``{path, bytes}``, or ``{path: None, message}`` when the store file does not exist. Raises ``RuntimeError`` when the copy or its integrity check fails, keeping the earlier snapshots."""
        ...

    @staticmethod
    def verify_file(path: Path, *, max_bytes: int = 2 << 30) -> Any:
        """``{valid, message, size}`` for a database file with no live store behind it: its size, its header, then a full integrity check, or a cheap structural probe instead for a file over ``max_bytes`` (2 GiB by default)."""
        ...

    def restore_from(self, snapshot: Path, *, before_publish: Optional[Callable[[], None]] = None) -> bool:
        """Replace the store's pages with ``snapshot``'s; the snapshot is never modified. ``before_publish`` runs once
        right before the store first changes, while no other writer can commit; if it raises, nothing is published."""
        ...

    def restore_epoch_floor(self) -> int:
        """The runtime epoch a restore over the file must keep, read on a read-only connection: 0 when the file or its epoch row is absent. Raises ``OSError`` naming the transcript salvage when the epoch cannot be read."""
        ...

    def session_row_counts(self) -> Optional[tuple[int, int]]:
        """``(sessions, messages)`` row counts, or None when they cannot be read."""
        ...

    def session_row_count(self) -> int:
        """Every session row of the store, archived and hidden ones included, read on a read-only connection; read errors raise the typed store errors with the database's message as their text."""
        ...

    @staticmethod
    def recover_transcripts(
        source: Path, output: Path, *, inspect_only: bool = False, work_dir: Optional[Path] = None,
        chunk_size: int = 1_000, progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        """Recover the readable transcripts of a damaged file at ``source`` into the new file ``output`` without opening ``source`` itself: the snapshot lies under ``work_dir`` (a temporary folder by default), rows are copied ``chunk_size`` at a time with ``progress_cb`` called between chunks, and ``allow_partial`` keeps what can be salvaged instead of refusing a source that is not fully recoverable. ``inspect_only`` reports which tables are readable and writes nothing. Raises ``SessionRecoveryError`` (a ``RuntimeError``; ``SessionRecoverySafetyError`` when a path or overwrite guard fails, ``SessionRecoverySourceError`` when the source lacks a readable table recovery needs) or ``OSError``."""
        ...

    @staticmethod
    def has_runtime_ledger_rows(path: Path) -> bool:
        """Whether the file at ``path`` holds runtime ledger rows."""
        ...

    @staticmethod
    def has_runtime_ledger_table(path: Path) -> bool:
        """Whether the file at ``path`` holds the runtime admission ledger table, rows or not, read on a read-only connection that never modifies the file; read errors raise the typed store errors (``CorruptStoreError`` for a file that is not a database)."""
        ...

    @staticmethod
    def schema_version_of(path: Path, *, timeout_s: float) -> Optional[int]:
        """The schema version recorded in the file at ``path``, read on a read-only connection that waits at most ``timeout_s`` seconds for a lock; None when the file records no version or a value that is not an integer. A missing, locked or unreadable file, or one without the version table, raises the typed store errors."""
        ...

    @staticmethod
    def table_names_of(path: Path, *, timeout_s: float) -> frozenset[str]:
        """The names of the tables the file at ``path`` holds, read on a read-only connection that waits at most ``timeout_s`` seconds for a lock; a missing, locked or unreadable file raises the typed store errors."""
        ...

    @staticmethod
    def state_compat_facts(path: Path, *, timeout_s: float = 5.0) -> dict[str, Any]:
        """Saved-state compatibility facts of the file at ``path`` (``declared``, ``schema_version``, ``writer_raw``, ``runtime_epoch``), read on one read-only connection waiting at most ``timeout_s`` seconds for a lock. Absent legacy tables yield empty markers and ``None`` values without creating or migrating the file; a missing, locked or unreadable file raises the typed store errors."""
        ...

    def change_stamp(self) -> Optional[int]:
        """A value that changes whenever the store's content changes; None when it cannot be read."""
        ...

    def make_whole(self, fetch: "SessionFileFetch | Path", *, since_ns: int | None = None) -> SessionCopyWhole:
        """Fold into this file, a COPY of a store with no live store behind it in a folder of its own, every session it says is in a file of its own, so that it holds every message and names no file: what a backup, a snapshot or an import does with a copy before it keeps it or puts it into a home. The copy's own registry says which sessions (``sessions.file_state``), never a directory listing or a config file. ``fetch`` puts each named file beside the copy (``SessionFileFetch``); a folder (a home, a snapshot) stands for copying the file from its place under it with the backup API, which only reads it. With ``since_ns`` (the time, in nanoseconds, just before the copy was begun) that folder is a home that goes on meanwhile: a named file that is no longer at its place is taken from where a sweep moved it since. Every named file is fetched before the first is folded, and what was fetched is taken away again. A copy that names none is only read, in one statement, and nothing is left beside it: one with no ``sessions.file_state`` column or no ``sessions`` table, and a file no schema can be read from. ``CopyNotWhole`` when the copy cannot be made whole, and then it must not be kept: ``session_id`` and ``reason`` say why, and ``retry`` that the home went on between the two copies (the file is not at its place, or is another heat's or an older one), so a fresh copy of the store may do. Once the registry column is seen, a registry that cannot be read is that error too (``registry``), never "names none"."""
        ...

    def sessions_named_in_files(self, *, live: bool = False, strict: bool = False, alone: bool = False) -> list[str]:
        """The sessions this file says are in files of their own, in one statement on a read-only connection: what an import, a snapshot restore or the update guard asks a copy it is about to put into a home, and with ``live`` the store it is about to replace. Nothing is left beside a copy; beside a live store the ``-wal`` and ``-shm`` of the read stay, as any reader's do (another process may hold them by then). With ``alone`` a live store that has no ``-wal``, ``-shm`` or ``-journal`` beside it (no connection is open on it) is read as that one file, and nothing is made beside it. None for a file with no ``sessions.file_state`` column or no ``sessions`` table and for one no schema can be read from. With ``strict`` a file no schema can be read from is ``CopyNotWhole`` (``unread``) instead: for a snapshot whose manifest does not record its session files, so that this file is the only word on them. ``CopyNotWhole`` (``registry``) for every other failure: a caller holding a COPY does not publish it; a caller asking the store it is about to replace takes the error for "names none"."""
        ...

    def set_session_files_aside(self, session_ids: Iterable[str]) -> SessionFilesAside:
        """Move the file of each of ``session_ids`` from its place beside this store into ``sessions/.trash`` as ``*.replaced``, which nothing deletes on its own: what an import, a snapshot restore and the update guard do, after they replaced this store, with the files the store they replaced had named. The caller holds the home's maintenance reservation. No row changes, a session with no file at its place is passed over, and one whose file cannot be moved (it is in use, it cannot be written, there is no trash, its place is a link out of the home) is left where it is and named with the reason."""
        ...

    def keep_aside(self, home: Path) -> Path:
        """Move this file, a session's own file that lies at no session's place and that no registry names (an import took it out of an archive, a restore copied it out of a snapshot), into ``sessions/.trash`` of ``home`` as ``*.replaced`` and say where it is: it may hold the only copy of its turns, so it is carried, never dropped, and never put at a session's place, where the registry of the home does not name it. ``sessions/.trash`` is made when the home has none. Nothing deletes it but ``hermes sessions purge``. ``OSError`` when it cannot be moved; the file is then as it was."""
        ...

    def why_not_a_copy(self, home: Path) -> str:
        """Why this file, a session's own file taken out of an archive that lies at no session's place, is not shown to be a copy of what ``home`` holds: "" only when the store of ``home`` or the session's live file holds its every message and tool attempt alike (the compare ``purge_session_files`` deletes on), read without a write lock. Otherwise the reason (no store there among them). ``SessionFileRefused`` when it could not be told (a store locked or unreadable now), with the reason as its text: an import then keeps the file (``keep_aside``), never says its turns are in no store, and does not ask that home again."""
        ...

    def session_files_set_aside(self, since_ns: int) -> list[tuple[Path, Path]]:
        """For the ``state.db`` of a home: ``(where it is now, where it was)`` for each session file moved into ``sessions/.trash`` since ``since_ns`` (nanoseconds), the last one first. A copy-out that listed the file at its place finds it again by this. ``SessionFileRefused`` (``in_use``) while a move has not ended, since the file may lack its last turns until then. One listing; ``state.db`` is not opened."""
        ...

    def session_file_held_in(self, folded: SessionFileFolded, *, live: bool = False) -> bool:
        """Whether this file is the one ``folded`` names, as it was folded into a copy or as it was at an earlier version: the same session, block and heat by this file's own word, at a version and mark the folded file went through, with no message the folded file deleted or rewrote since. Then the copy holds every message this file holds, and a copy-out that keeps the copy may leave this file out. False for every other file and for one that cannot show it (another heat's, a later version, an earlier one with a message dropped since, an older copy written again since, damaged, in use, not a session's file): that file may hold turns the copy lacks and is carried. A read. With ``live`` the file lies in a home and the ``-wal`` and ``-shm`` of the read stay beside it, as any reader's do; beside any other file nothing is left."""
        ...

    def is_session_file(self) -> bool:
        """Whether this file is a session's own file by the file's own word (it holds the record a heat writes, for the session it is named after), wherever it lies. A read."""
        ...

    def is_other_programs_database(self) -> bool:
        """Whether this file is shown to be another program's database: SQLite reads its schema and it has no table of the record a heat writes. False for every file that cannot show it (damaged, not a database, a session file of a newer version): such a file at a session's place may be somebody's turns and is carried, never dropped. A read."""
        ...

    def session_place(self, session_id: str) -> Path:
        """Where the file of ``session_id`` lies beside this store, whether or not one is there. A file with the session's name anywhere else (another shard) is not that session's file by any registry. ``SessionFileRefused`` for an id that cannot name a file."""
        ...


@runtime_checkable
class ProfileRepairAdmin(Protocol):
    """Crossed-profile repair on the one profile's store the handle was opened for."""

    def find_crossed_profile_sessions(self, owner: str) -> dict[str, list[dict[str, Any]]]:
        """The rows whose key or label names a profile other than ``owner``, by kind."""
        ...

    def list_gateway_routing_rows(self) -> list[dict[str, Any]]:
        """Every gateway routing row."""
        ...

    def gateway_routing_row(self, scope: str, keys: Iterable[str]) -> dict[str, Any] | None:
        """The first of the keys, in order, holding a routing row under the scope; None when none does."""
        ...

    def stale_legacy_receipt_ids(self, profile: str) -> list[str]:
        """Sessions already keyed to the profile whose stored receipt still routes the legacy namespace."""
        ...

    def find_profile_less_telegram_topic_rows(self) -> list[dict[str, Any]]:
        """Telegram topic rows that carry no profile."""
        ...

    def count_messages_all(self, session_id: str) -> int:
        """Every message row of the session, whatever its state."""
        ...

    def relabel_sessions_to_key_profile(self, ids: Iterable[str]) -> int:
        """Set each session's profile label to the profile its key names; returns the rows changed."""
        ...

    def sever_crossed_parents(self, ids: Iterable[str]) -> int:
        """Clear the parent link of each session whose parent belongs to another profile; returns the rows changed."""
        ...

    def export_session_for_move(self, session_id: str) -> dict[str, Any] | None:
        """The session with its messages, for import into another profile's store; None when absent."""
        ...

    def export_session_row(self, session_id: str) -> dict[str, Any] | None:
        """The session's row alone, for ``import_moved_session`` into a store that lacks the session, so rows there can name it as their parent; a session the gateway's ledger references is served too. None when absent."""
        ...

    def prepare_session_copy(self, *, remove: bool = False) -> bool:
        """Make the store stamp every message and session write with a version, or with ``remove`` stop it and drop the stamps; whether anything changed. No other verb does this and no open does: an operator asks for it."""
        ...

    def session_copy_reader(self, marks: SessionCopyMarks = ()) -> ContextManager[SessionCopyReader]:
        """A reader of those versions on its own read-only connection, going on from ``marks``; ``PermanentStoreError`` for a store not prepared."""
        ...

    def take_session_id_block(self, session_id: str) -> int:
        """Hand ``session_id`` the next block of :data:`SESSION_ID_BLOCK` message ids, for a file of its own, and return the block's first id: a multiple of the block size above every message id the store has given out and above every block handed out before. One write transaction; no row of the store's own ``messages`` changes, and the next row it numbers lies above the block. ``SessionFileRefused`` (``unprepared``) on a store ``prepare_session_files`` has not been run on."""
        ...

    def session_for_message_id(self, message_id: int) -> Optional[str]:
        """The session whose block (``take_session_id_block``) holds ``message_id``; None when no block does, as for every row the store numbered itself."""
        ...

    def prepare_session_files(self) -> int:
        """Make the directories session files live in under this store's home, once, each synced to disk, and add the store's own pieces of session files (``sessions.file_state`` and two tables; no row changes); how many directories were made. Only this verb and the open of a ``sqlite-sessions`` profile add those pieces: every other session-file verb refuses a store without them (``unprepared``). ``SessionFileRefused`` (``host``), before anything is made, on a network file system, where the interpreter's SQLite is not given WAL, or with fewer than 400 free descriptors."""
        ...

    def session_file_descriptors(self) -> tuple[Optional[int], Optional[int]]:
        """``(this process's descriptor limit, descriptors open now)``; None where the system does not tell."""
        ...

    def sessions_in_files(self) -> list[str]:
        """The sessions whose turn data is in a file of their own (``sessions.file_state = 'file'``)."""
        ...

    def session_file_registry(self) -> list[SessionFileRecord]:
        """``sessions_in_files`` with the file the store names for each: its block and its heat."""
        ...

    def session_file_record(self, path: Path) -> Optional[SessionFileRecord]:
        """Which heat's file is at ``path``, by the file's own word, wherever it lies (this home, a snapshot); None when nothing there can be read as the file of the session it is named for. A read."""
        ...

    def set_session_file_aside(self, session_id: str) -> Optional[Path]:
        """Move whatever is at the session's path into the trash as ``*.replaced``, which no sweep deletes, and return where it went; None when nothing is there. No row of the store changes. For a restore about to put another heat's file at that path, under the home's maintenance reservation. ``SessionFileRefused`` (``in_use``, ``unprepared``) with nothing moved."""
        ...

    def heat_session(self, session_id: str, *, source: Optional[str] = None,
                     on_step: Optional[Callable[[str], None]] = None) -> SessionFileMove:
        """Move a session's turn data from the store into a file of its own, the only way such a file is made. With ``source`` a session the store does not hold is created first; without, ``NotFound``. A file already at the session's path that holds messages the store has no record of (the store was put back from before the heat that made it) is never replaced: it is named as the session's file again (``adopted``) when the store holds no message of the session the file lacks. ``SessionFileRefused``: ``state`` (it already has a file), ``unprepared``, ``host``, ``name``, ``changed`` (it was written while it was copied; nothing changed), ``differs`` (such a file and the store each hold messages the other lacks, or the store gave the file's ids to another session: ``release_session_file(discard_file=True)`` keeps the file). ``on_step`` is called after each step (``heat:1`` to ``heat:3``). Outside a lab home (``require_session_files_lab``) it is refused (``lab``) before anything."""
        ...

    def fold_session(self, session_id: str, *, offline: bool = False,
                     on_step: Optional[Callable[[str], None]] = None) -> SessionFileMove:
        """Check a session's file back into the store, in write transactions of a bounded number of message rows each, the registry's last. ``busy`` when the file is being written: the fold holds the file's write lock throughout, ``offline`` too. ``offline`` does not mark the file, for a home whose processes are stopped. ``SessionFileRefused``: ``state`` (the registry does not name this file as the session's), ``home_written`` (the store holds a message of the session written after the heat, which only a store that lost its guard triggers can; nothing is changed), ``differs`` (the store and the file did not compare equal, or an id of the file is another session's in the store); in each the session stays in its file and ``release_session_file(discard_file=True)`` is the way out. ``SessionFileMissing``: the file is not there, and is not made again. ``SessionFileDamaged``: the file cannot be read; the session keeps what the store holds and the file is kept in the trash. ``on_step``: ``fold:1`` to ``fold:4``."""
        ...

    def release_session_file(self, session_id: str, *, dry_run: bool = False,
                             discard_file: bool = False) -> SessionFileRelease:
        """Give a session whose file is gone, or holds 0 bytes, back to the store, with what the store holds: the one way out of ``SessionFileMissing`` and of an ``empty`` file (which goes to the trash). With ``discard_file`` also a session whose file is there: the one way out of a fold that refuses; the file is kept in the trash as ``.released``. Its WAL is brought into it first, and the release is refused (``in_use``) while another connection keeps the WAL from emptying. With ``discard_file`` also a session the store holds whose path has a file no registry row names: that file is kept the same way and the registry is not changed. With ``dry_run`` nothing changes and the answer is what a release would leave and what each side holds, so a caller can say what is lost before it is. ``SessionFileRefused``: ``state`` (the registry does not say ``file``), ``present`` (the file is there and holds data: fold it), ``unknown`` (whether the file is there could not be told, or its directory is on another volume than the file was made on)."""
        ...

    def sweep_session_files(self, *, now: Optional[float] = None) -> dict[str, int]:
        """Set aside in the trash each session file no registry row names (ten minutes after a fold, 24 hours otherwise), and only one whose every message the store holds: ``trashed``. One that fails that compare is ``kept`` in its shard, where one ERROR line says what to run (``heat_session`` names it again). Nothing in the trash is deleted (``purge_session_files``); ``deleted`` counts the staging files of killed heats that held no message. ``session_retention.run_auto_prune_and_vacuum`` is its one caller."""
        ...

    def kept_session_files(self) -> dict[str, int]:
        """What nothing deletes on its own: ``kept`` session files in the shards that hold messages state.db lacks; the ``files`` and ``bytes`` set aside in ``sessions/.trash``; and the ``staging`` files (``staging_bytes``) killed heats left in the shards. A read."""
        ...

    def carried_session_files(self) -> list[tuple[Path, str]]:
        """``(path, session id)`` of each session file in the trash or in its shard whose session the store has no row of: what ``restore_session_file`` can bring back. A read."""
        ...

    def restore_session_file(self, which: str) -> SessionFileRestored:
        """Bring the session of one carried file (``which``: its session id or the file's path) into the store, which has no row of it: the row, messages, tool attempts, usage and prompts, in one write transaction that is undone unless the store then holds the file's messages. The file is only read; one at the session's place then goes to the trash as ``.restored``. ``NotFound`` for no such file. ``SessionFileRefused``, with nothing changed: ``several`` files of the session (name one by path), ``present`` (the store has the session), ``deleting``, ``damaged``, ``in_use``, ``differs``."""
        ...

    def purge_session_files(self, *, dry_run: bool = False) -> list[dict[str, Any]]:
        """Go through every file set aside in ``sessions/.trash`` and delete those that hold no message, or that read whole and whose every message the store or the session's live file holds: the one place a session file that holds messages is deleted, run by a person (``hermes sessions purge``, under the home's maintenance reservation). Each file is compared and unlinked inside one write transaction of the store, so no heat or fold changes what the store holds in between. A file with a WAL or journal that holds bytes (beside it, or left in its shard without it) is kept, at 0 bytes too. One entry per file: ``path``, ``bytes``, ``why`` it is there, ``deleted`` (with ``dry_run``: would be; no write lock is taken) and why it was ``kept``. A file under a name the store does not give is not opened."""
        ...

    def remove_session_files(self, session_ids: Iterable[str]) -> int:
        """Move into the trash the file of each of these sessions, which were deleted: the file a fold left behind and the file a deleted session was in both hold its transcript. Only a file no registry row names; how many were moved. The sweep deletes them 24 hours later. ``session_retention.after_sessions_removed`` calls it after every delete and prune."""
        ...

    def import_moved_session(self, payload: Mapping[str, Any], *, profile_name: str,
                             replace: bool = False) -> Literal["present", "imported", "replaced"]:
        """Import a moved session; ``present`` when it is already here, or with ``replace`` its row, messages and usage become the payload's (``replaced``); ``ValueError`` for ``replace`` with a payload that carries no ``messages``. A long session goes in in short writes that nobody sees until the last one; ``Conflict`` when the session here was written to or deleted before that one, and nothing was replaced."""
        ...

    def wait_for_writers(self, patience_s: float) -> None:
        """Return once every write that had begun on this store is committed or gone; ``StoreContention`` when one lasts longer than ``patience_s``, ``CorruptStoreError`` for an empty or foreign file. With the store's directory renamed first, a handle opened before commits nothing after this."""
        ...

    def land_moved_session(self, source: "ProfileRepairAdmin", session_id: str, progress: "MoveProgress", *, profile_name: str,
                           hold_s: float, deadline: float | None = None) -> Literal["present", "imported", "partial", "differs"]:
        """Bring a session of ``source``, which nobody writes any more, here in several writes that each insert for about ``hold_s`` seconds, one message at least, so other writers get in between. ``present`` when all of it was here, ``imported`` when all is now, ``partial`` when ``deadline`` (``time.monotonic``) passed first (call again with the same ``progress``, or a new one after a restart), ``differs`` when the session here is another than the source's or its beginning: ``progress.why`` says where, and nothing here is lowered or replaced. :class:`MoveSourceUnreadable` when the source cannot be read."""
        ...

    def moved_sessions_missing(self, source: "ProfileRepairAdmin", *, copies: Collection[str] = (), only: Collection[str] | None = None, then: Callable[[], None] | None = None, deadline: float | None = None) -> dict[str, str]:
        """Each session of ``source`` (of ``only`` when given) that is not wholly here, with the first thing that is missing or different: its messages in order with every field, its usage, its row. Read in one snapshot of each store. A session in ``copies`` was given to the source and must have no messages and no usage there. Not compared: what each store numbers or derives itself, and what is set on a session in the store that lists it (title, pin, archive, read mark, project). Empty: the source can go. ``then`` (a writable handle only) is what the caller does to let it go: it is called when nothing is missing, under this store's write lock and after a check there that no compared session changed since the snapshot, so no writer here can remove one between the comparison and the call; the wait for that lock ends about ``deadline`` (``time.monotonic``). That check does not read the messages again: a write between the snapshot and the call that changes only a message's ``finish_reason``, ``platform_message_id``, ``effect_disposition`` or ``observed``, or undoes one message while it redoes another, is not seen, and this store keeps its newer value. When one changed meanwhile, :class:`TransientStoreError` and ``then`` was not called: the next call compares again."""
        ...

    def delete_moved_session(self, session_id: str) -> bool:
        """Delete a session after its move; whether it was removed. Its messages leave the store in short writes after that, and its id is taken here until they are gone; the call stays for up to two minutes to see to that, and the gateway does the rest."""
        ...

    def rekey_legacy_main_sessions(self, ids: Iterable[str], profile: str) -> int:
        """Rewrite the legacy main-profile keys of the sessions to ``profile``; returns the rows changed."""
        ...

    def delete_gateway_routing_rows(self, rows: Iterable[tuple[str, str]]) -> int:
        """Delete the routing rows; returns how many went."""
        ...

    def insert_gateway_routing_rows_if_absent(self, rows: Iterable[tuple[str, str, str, float]]) -> int:
        """Insert the routing rows not already present; returns how many were added."""
        ...

    def relabel_telegram_topic_rows(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
        """Relabel the topic rows to their profiles; returns counts by outcome."""
        ...

    def key_profiles_for_chat(self, platform: str, chat_id: str) -> set[str]:
        """The profiles that route keys for the chat."""
        ...
