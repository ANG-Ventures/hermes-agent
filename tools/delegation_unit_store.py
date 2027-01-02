"""A kanban delegation unit's own session store (``delegation.unit_store: own``).

The unit's children write ``<home>/delegation-units/<attempt>/state.db`` instead of the profile's shared store, so a
unit starved of CPU holds only its own file's write lock. The file is opened by the code that opens any store: a write
is acknowledged after its commit. Resume records and the delegation ledger stay in the home store.

When the unit has ended the gateway's card-end pass imports the file into the home store and deletes the directory
(``import_unit_store``). Until then ``import_pending`` holds the unit's result back at every place that queues one.
The directory is first renamed (``<attempt>.closing``) and the file's write lock taken once. A process that still runs
checks at each commit, under that lock, that its file is where it opened it: a write from before the rename is in the
file that is read, a later one is refused. So the source stands still, and what an import has checked and landed is
remembered between passes (``_importing``); after a restart it is found again by content. The directory goes only after
``moved_sessions_missing`` finds nothing: an ordered comparison of every field of everything the unit's store holds with
the home store, after the last write, in one read snapshot of each. It is then renamed once more
(``<attempt>.<n>.done``); that name means "delete". That rename is made under the home store's write lock,
after a check there that no compared session changed since the snapshot: a home writer that deletes a landed session
during the last look gets it imported again instead of leaving no copy. Every rename of an attempt's directory is made
under one lock and only of the directory the importer began with (``_Rename``): a store opened later for the same
attempt, which another importer moved to the same name meanwhile, is not the one that was compared and stays.

A process can have the file open through all of this and write it with SQLite alone, where no check refuses the write.
So who has it open is asked at the start of every step of an import and before every delete, and what is to be deleted
is compared once more when its file is not as it was before the last look (``_still_needed``). What is held, or has a
row the home store lacks, stays; one line in the log says so and the gateway asks again later.

All of this only while the profile says ``own``. With ``home`` the gateway neither imports, marks nor pages a store that
is still there, and holds no result back; it says once per start how many there are, and an operator imports them.

A file that cannot be imported stays, with a note beside it (``<attempt>.left``); ``hermes sessions import-unit``
imports it once the cause is gone, or sets it aside for good (``<attempt>.<n>.set-aside``, which nothing reads).

No caller waits longer than its deadline (and ``OVERRUN_SECONDS``) for an import: its steps run in a thread of their
own (``import_unit_store``). The three readings that grow with the unit's store and cannot be cut short (the first
check of its file, the comparison after a restart, the last look) go on there when the caller has left, and the next
call takes what they found. The wait for the lock on renames ends with the deadline too, so the home store's write
lock is not held for another importer. What may pass by itself (another process that has the file open, a held lock, no
free file handle) is tried again by the later calls for ``LOCKED_STORE_SECONDS`` before the store is left.

Not moved: ``tool_attempts``, the marks that a tool call had started, and the sessions' rows in ``state_meta``. The first
name message rows by number, and the import numbers the rows anew: in the home store such a call reads as one without a
mark, like any call from before the marks.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, TimeoutError as StepRuns
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Optional

from agent.memory_provider import spawn_context_thread
from hermes_constants import get_default_hermes_root, mkdir_under_hermes_home
from persistence import ProfileScope
from persistence.core.admin import AdminUnsupported, MoveProgress, MoveSourceUnreadable
from persistence.core.errors import CorruptStoreError, StoreContention, StoreReplaced, StoreUnavailable, TransientStoreError
from persistence_assembly import (
    Persistence, open_persistence, open_persistence_reader, open_profile_repair, open_store_admin, profile_scope)
from utils import atomic_json_write

logger = logging.getLogger(__name__)

#: The home store itself is busy or unusable: the unit's file is fine, and a later pass imports it.
HOME_STORE_FAILURES = (TransientStoreError, StoreUnavailable, StoreReplaced, CorruptStoreError)

#: Beside ``state.db``: the parent's session id, by which the import skips the parent's and its ancestors' rows; the
#: unit's card, by which its process is found; and, once an import may have written any of them, the sessions' ids.
_UNIT = "unit.json"
#: How long one write to the home store inserts before it commits and lets the other writers in.
WRITE_HOLD_SECONDS = 0.1
#: How long an import waits for a write to the unit's store that had begun when its directory was renamed.
LAST_WRITE_SECONDS = 5.0
#: How long what may pass by itself keeps an import waiting before the store is left: a process that is not the unit's
#: holding the unit's file open or its write lock, another importer holding the lock on renames, or this process having no
#: free file handle.
LOCKED_STORE_SECONDS = 600.0
_locked_since: dict[str, float] = {}
#: By directory: what the last call that could not go on waits for, for the operator's verb to name.
_waits_for: dict[str, str] = {}
RENAMES_HELD = "another importer holds the lock on renames"
#: How long a call waits past its deadline for the step an import is in: a small store's step ends in that time, so
#: each call still gets something done. Also the least wait for the lock on renames.
OVERRUN_SECONDS = 1.0
#: The file handles one step of an import opens at most: with fewer free, a failure says nothing about the store.
HANDLES_AN_IMPORT_NEEDS = 16
SET_ASIDE = ".set-aside"
#: In every refusal to continue a child whose transcript is not wholly in the home store (``transcript_hold``).
STILL_MOVING = "still being moved into the session store"


def unit_store_dir(home: Path, attempt_id: str) -> Path:
    """The directory of one attempt's store: ``state.db``, its sidecars and the backend's schema cache."""
    return Path(home) / "delegation-units" / re.sub(r"[^A-Za-z0-9_-]", "_", attempt_id)


def open_unit_store(attempt_id: str, parent_session_id: Optional[str]) -> Persistence:
    """The current profile's store for this attempt, holding the parent's row and its ancestors' (the children's
    foreign key and every lineage walk need them). They are rows only: their message counters describe transcripts that
    are in the home store."""
    home = profile_scope()
    directory = unit_store_dir(home.profile_dir, attempt_id)
    mkdir_under_hermes_home(directory)
    (directory / _UNIT).write_text(json.dumps(
        {"parent_session_id": parent_session_id, "task_id": os.environ.get("HERMES_KANBAN_TASK")}), encoding="utf-8")
    store = open_persistence(ProfileScope(profile_dir=home.profile_dir, name=home.name, store_dir=directory), eager=True)
    try:
        source, target = open_profile_repair(home, read_only=True), open_profile_repair(store.scope, read_only=False)
        if isinstance(source, AdminUnsupported) or isinstance(target, AdminUnsupported):
            raise RuntimeError("the configured storage backend cannot copy a session row")
        rows: dict[str, dict[str, Any]] = {}
        sid = parent_session_id
        while sid and sid not in rows and (row := source.export_session_row(sid)) is not None:
            rows[sid], sid = row, row["session"]["parent_session_id"]
        for row in reversed(rows.values()):  # a parent link survives only when the parent is already there
            target.import_moved_session(row, profile_name=row["session"]["profile_name"] or home.name)
    except BaseException:
        store.close()
        raise
    return store


def attempt_of(carrier: Any) -> str:
    """The attempt a registry record, a card body, a spilled result or a completion event names; "" when none."""
    attempt = carrier.get("attempt", carrier) if isinstance(carrier, dict) else None
    return str(attempt.get("attempt_id") or "") if isinstance(attempt, dict) else ""


def _present(directory: Path) -> Optional[Path]:
    """Where the attempt's store is: moved aside by an import that did not finish, or in *directory*, or gone. The
    second look aside: another importer may move it there between the two looks, and that is not gone."""
    closing = Path(f"{directory}.closing")
    return next((path for path in (closing, directory, closing) if path.is_dir()), None)


def imports_on() -> bool:
    """The current profile says ``delegation.unit_store: own``."""
    from agent.subagents.config import _get_unit_store  # health: allow PLC0415 -- agent.subagents imports this module

    return _get_unit_store() == "own"


def waits_for_import(directory: Path) -> bool:
    return _present(directory) is not None and not left_note(directory).exists()


def import_pending(home: str | Path, carrier: Any) -> bool:
    """The gateway will import the attempt's store: until then its result must not be queued. *home* is the current
    profile's."""
    attempt_id = attempt_of(carrier)
    return bool(attempt_id) and waits_for_import(unit_store_dir(Path(home), attempt_id)) and imports_on()


def store_size(home: Path, carrier: Any) -> int:
    """By which imports are ordered: the bytes of the attempt's store that is still to be imported, 0 for none."""
    if not import_pending(home, carrier):
        return 0
    path = _present(unit_store_dir(Path(home), attempt_of(carrier)))
    try:
        return 1 + sum(file.stat().st_size for file in path.glob("state.db*")) if path is not None else 0
    except OSError:
        return 1  # another importer just moved it


def proves_owner(directory: Path) -> bool:
    """The unit ran as this process's user, who can tell its processes: it made the directory."""
    path = _present(directory)
    try:
        return path is None or not hasattr(os, "geteuid") or path.stat().st_uid == os.geteuid()
    except OSError:
        return False  # moved just now by another importer: ask again


def store_holders(directory: Path) -> list[str]:
    """Who has the attempt's store open or holds its write lock, a line each; empty when nobody is found. Such a
    process may write the file without the storage layer: what it writes after an import is acknowledged to it and
    lost. A scan that failed is a line too: it proved nothing. With no store left to import, asked of what a finished
    import left behind."""
    path = _present(directory)
    return leftover_holders(directory) if path is None else _holders_of(path)


def leftover_holders(directory: Path) -> list[str]:
    """``store_holders`` of what a finished import of the attempt left behind."""
    return [line for done in _leftovers(directory) if not _refused(done) for line in _holders_of(done)]


def _holders_of(path: Path) -> list[str]:
    file = path / "state.db"
    if not file.is_file():
        return []
    admin = open_store_admin(file)
    if isinstance(admin, AdminUnsupported):
        return ["this storage backend cannot tell who has a store open"]
    files: dict[int, set[str]] = {}
    hidden: set[int] = set()  # only suspected: a Hermes process whose open files cannot be listed
    for pid, held in admin.foreign_holders():
        if pid > 0 and held.startswith("uninspectable") and os.path.realpath(path) not in held:
            if not (proves_owner(path) and _of_another_user(pid)):
                hidden.add(pid)
        else:
            files.setdefault(pid, set()).add(held if pid <= 0 else Path(held).name)
    out = [f"process {pid} ({_command_of(pid)}) has {', '.join(sorted(held))} open" if pid > 0 else "; ".join(sorted(held))
           for pid, held in sorted(files.items())]
    out += [f"process {pid} ({_command_of(pid)}) may have it open: its open files cannot be listed"
            for pid in sorted(hidden - set(files))]
    if not out and _no_free_handles(""):  # the scan passes over a process whose files it could not list
        out.append("this process has no free file handle, so who has the store open is not known")
    if not out:  # a process this one cannot see (another user's, another container's) shows only by its lock
        writer = open_profile_repair(profile_scope(home=path), read_only=False)
        try:
            if not isinstance(writer, AdminUnsupported):
                writer.wait_for_writers(0.0)
        except StoreContention:
            out.append("a process that cannot be seen from here holds its write lock")
        except Exception as exc:  # health: allow BLE001 -- a damaged file answers nothing about a lock
            logger.debug("delegation unit store %s: its write lock was not tried: %s", path, exc)
    return out


def _of_another_user(pid: int) -> bool:
    """Such a process is no holder of a store that this user's unit made, as it is not the unit's runner
    (``async_delegation_kanban._may_be_runner``): a host's CI runners and containers would otherwise hold every store
    for as long as they run. One that writes still shows by its lock."""
    import psutil  # health: allow PLC0415 -- only for a process whose files are hidden

    try:
        return hasattr(os, "getuid") and os.getuid() not in psutil.Process(pid).uids()
    except psutil.NoSuchProcess:
        return True  # gone
    except psutil.Error:
        return False


def _command_of(pid: int) -> str:
    import psutil  # health: allow PLC0415 -- only the operator's verb names a process

    try:
        return " ".join(psutil.Process(pid).cmdline())[:80] or "no command line"
    except psutil.Error:
        return "command line not readable"


def transcript_hold(home: Path, subagent_id: str, session_id: str, units: Optional[Collection[Optional[str]]] = ()) -> str:
    """Why the home store may hold only the first part of a child's conversation, or none of it, and what ends that;
    "" when it has all that any unit's store holds of it. *session_id*: the first segment that is asked for. *units*:
    the background units the child's own record says it last ran in (their ids) and the store it says it wrote to (its
    directory's name), which is all that tells whose a store is when neither of its files can be read. None: the record
    does not say where the child wrote, so any such store may be its."""
    root = Path(home) / "delegation-units"
    names = {path.name.partition(".")[0] for path in root.iterdir() if path.suffix != SET_ASIDE} if root.is_dir() else ()
    for name in sorted(names):
        path = _present(root / name)
        if path is None or not _holds_part(home, path, subagent_id, session_id, units):
            continue
        if not left_note(root / name).exists():
            return (f"its transcript is {STILL_MOVING} (background unit {name}). Retry in a minute." if imports_on() else
                    f"its transcript is {STILL_MOVING}: with delegation.unit_store: home the gateway does not import the "
                    f"store of background unit {name}. `hermes sessions import-unit {name}` does.")
        return (f"its transcript is {STILL_MOVING}: the store of background unit {name} could not be imported "
                f"({why_left(root / name)}). When the cause is gone, `hermes sessions import-unit {name}` finishes the "
                f"move; with --set-aside it gives up on it, and the child continues from what the session store has.")
    return ""


def _holds_part(home: Path, path: Path, subagent_id: str, session_id: str, units: Optional[Collection[Optional[str]]]) -> bool:
    from agent.subagents.sessions import stored_child_session  # health: allow PLC0415 -- agent.subagents imports this module

    file, manifest = path / "state.db", _manifest(path)
    try:
        source = open_profile_repair(profile_scope(home=path), read_only=True)
        if isinstance(source, AdminUnsupported) or not file.is_file():
            raise MoveSourceUnreadable(f"no store at {file}")
        with open_persistence_reader(file, record_init_error=False) as store:
            segments = {session_id, stored_child_session(store, subagent_id, [session_id]) or session_id}
        segments = {sid for sid in segments if source.count_messages_all(sid)}
        if not segments:
            return False
        try:
            target = open_profile_repair(profile_scope(home=home), read_only=True)
            return isinstance(target, AdminUnsupported) or bool(target.moved_sessions_missing(source, only=segments))
        except HOME_STORE_FAILURES:
            return True  # unknown is not landed
    except Exception as exc:  # health: allow BLE001 -- a damaged store of some other unit must not stop a continue
        logger.warning("delegation unit store %s cannot be read: %s", path, exc)
    # An import names the sessions before it writes the first: with no names here the home store has none of them. With
    # neither file readable only the directory's name says whose store it is: the one the child wrote to, or an attempt
    # of one of its units.
    if manifest is not None:
        return session_id in manifest.get("sessions", ())
    if units is None:
        return True
    name = path.name.partition(".")[0]
    unit = re.sub(r"_g\d+_[0-9a-f]{8}$", "", name)  # ``async_delegation_store._attempt_id``
    return any(unit_store_dir(home, str(of)).name in (name, unit) for of in units if of)


def _manifest(path: Path) -> Optional[dict[str, Any]]:
    try:
        manifest = json.loads((path / _UNIT).read_text(encoding="utf-8-sig"))
        return manifest if isinstance(manifest, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning("delegation unit %s: its %s cannot be read: %s", path, _UNIT, exc)
        return None


def left_note(directory: Path) -> Path:
    """Beside the directory, which may itself be unreadable."""
    return Path(f"{directory}.left")


def card_of_store(directory: Path) -> str:
    """The card the unit wrote beside its store; "" when it cannot be read."""
    try:
        return str(json.loads(((_present(directory) or directory) / _UNIT).read_text(encoding="utf-8-sig"))["task_id"] or "")
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def left_for_process(directory: Path) -> str:
    """The card whose process kept this left store from being imported; "" when it was left for another reason."""
    try:
        note = json.loads(left_note(directory).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""  # an operator's own empty note, for one
    return str(note.get("task_id") or "") if isinstance(note, dict) else ""


def why_left(directory: Path) -> str:
    try:
        return str(json.loads(left_note(directory).read_text(encoding="utf-8-sig"))["why"])
    except (OSError, ValueError, KeyError, TypeError):
        return "an operator's note"


def leave_unit_store(directory: Path, why: str, task_id: str = "") -> None:
    """Give up on importing: the store stays and no longer holds the unit's result back. The note is on disk so
    that a restart neither retries nor pages again. *task_id*: the card whose process may still write the file; the
    import is tried again when that process is gone. Nothing to leave when another importer has finished it."""
    if (path := _present(directory)) is None:
        return
    logger.error("delegation unit transcripts not imported, left in %s: %s", path, why)
    first = not left_note(directory).exists()
    left_note(directory).write_text(json.dumps({"why": why, "task_id": task_id}) + "\n", encoding="utf-8")
    if first:
        _pager("page", directory, "--text", f"A finished background unit's transcripts are not in the session store: "
               f"{why}. They are kept in {path}. Its result was delivered. When the cause is gone: "
               f"hermes sessions import-unit {directory.name}")


def _pager(verb: str, directory: Path, *args: str, producer: str = "delegation-unit-left") -> None:
    """The fleet's episode pager, one episode per directory; a no-op on an install without it."""
    script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        return
    try:
        subprocess.run([sys.executable, str(script), verb, "--producer", producer, "--key", directory.name,
                        *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("delegation unit pager %s for %s failed: %s", verb, directory.name, exc)


def page_dropped_result(directory: Path, delegation_id: str) -> None:
    """The unit's result waited for its import past the age limit for completions, and nobody will be told in chat."""
    _pager("page", directory, "--text", f"The result of background unit {delegation_id} was dropped: its transcripts "
           "could not be moved into the session store for more than 48 hours. They are there now. "
           "hermes sessions import-unit --list names it.", producer="delegation-unit-dropped")


def unit_stores(home: Path) -> dict[str, str]:
    """Every attempt whose store is still under ``delegation-units/`` and where it stands."""
    waits = "its unit runs, or its import has not begun" if imports_on() else (
        "its unit runs, or it has ended and nothing imports it: delegation.unit_store is home, so the gateway leaves it "
        "alone; `hermes sessions import-unit <name>` imports it")
    root, out = Path(home) / "delegation-units", {}
    for path in sorted(root.iterdir()) if root.is_dir() else ():
        name = path.name.partition(".")[0]
        if path.suffix == SET_ASIDE:
            out[path.name] = "set aside"
        elif left_note(root / name).exists():
            out[name] = f"left: {why_left(root / name)}"
        elif path.suffix == ".done":
            out.setdefault(name, "imported, but its files are not deleted yet")
        else:
            out[name] = "being imported" if path.suffix == ".closing" else waits
    return out


def set_aside(directory: Path, leftover: Optional[Path] = None) -> Path:
    """Give up on a store, or on what *leftover* (``leftover_to_import``) holds more than the home store: its files are
    kept under a name that nothing reads. ``FileNotFoundError``: it is gone.
    ``RenameLockHeld``: another importer did not let go of the lock on renames; nothing was changed."""
    with _renaming(directory, _rename_until()):
        kept = (leftover or _present(directory) or directory).rename(f"{directory}.{time.time_ns()}{SET_ASIDE}")
    _resolve_left(directory, f"The transcripts of background unit {directory.name} were set aside in {kept}.")
    return kept


def _resolve_left(directory: Path, text: str) -> None:
    if left_note(directory).exists():
        left_note(directory).unlink(missing_ok=True)
        _pager("clear", directory, "--resolve-text", text)


def stays_out(home: Path, directory: Path) -> list[str]:
    """What the home store lacks of the unit's: a line for each session with the rows both have. Raises one of
    ``HOME_STORE_FAILURES`` when the home store cannot be read."""
    path = _present(directory) or directory
    target = open_profile_repair(profile_scope(home=home), read_only=True)
    if isinstance(target, AdminUnsupported):
        raise StoreUnavailable("the configured storage backend compares no sessions")
    try:
        rows, copies, gaps = _against_home(target, path)
    except HOME_STORE_FAILURES:
        raise
    except Exception as exc:  # health: allow BLE001 -- a damaged store is what an operator gives up on
        named = (_manifest(path) or {}).get("sessions", ())
        return [f"The unit's store cannot be read ({type(exc).__name__}: {exc}): how much it holds is unknown.",
                *(f"{sid}: {target.count_messages_all(sid)} rows in the session store, unknown in the unit's" for sid in named)]
    return [f"{sid}: {target.count_messages_all(sid)} rows in the session store, {count} in the unit's. "
            + (f"Stays out: {gaps[sid]}" if sid in gaps else "Nothing stays out")
            for sid, count in rows.items() if sid in gaps or sid not in copies]


def _against_home(target: Any, path: Path) -> tuple[dict[str, int], set[str], dict[str, str]]:
    """The unit's sessions with their row counts, which of them are copies it was given, and what is missing at home."""
    source, file = open_profile_repair(profile_scope(home=path), read_only=True), path / "state.db"
    if isinstance(source, AdminUnsupported) or not file.is_file():
        raise MoveSourceUnreadable(f"no store at {file}")
    try:
        with open_persistence_reader(file, record_init_error=False) as store:
            ids = _session_ids(store)
        rows, copies = {sid: source.count_messages_all(sid) for sid in ids}, set()
        copy = (_manifest(path) or {}).get("parent_session_id")
        while copy in rows and copy not in copies:
            copies.add(copy)
            copy = (source.export_session_row(copy) or {"session": {}})["session"].get("parent_session_id")
    except HOME_STORE_FAILURES as exc:  # this is the unit's file, not the home store
        raise MoveSourceUnreadable(f"{type(exc).__name__}: {exc}") from exc
    return rows, copies, target.moved_sessions_missing(source, copies=copies)


def _session_ids(store: Persistence) -> list[str]:
    from persistence.conversation.sessions import SessionWindow  # health: allow PLC0415 -- the registry imports this module

    return [e.session.session_id for e in store.sessions.search_sessions(window=SessionWindow(limit=None))]


@dataclass
class _UnitImport:
    """One unit's store while it is imported: what was read and proven once, and how far each session has come."""

    identity: Any  # of the file the rest was read from
    unread: str  # what else the directory holds that an import does not read
    source: Any = None  # None: the unit never had a store
    sessions: list[dict[str, Any]] = field(default_factory=list)  # rows, parents first, without the copies
    copies: set[str] = field(default_factory=set)  # the rows the unit was given
    moves: dict[str, MoveProgress] = field(default_factory=dict)
    landed: set[str] = field(default_factory=set)
    again: bool = False
    check_s: float = 0.0  # what reading the whole file once took: about what the last look will take


#: The imports this process has begun, by directory.
_importing: dict[str, _UnitImport] = {}


def import_begun(directory: Path) -> bool:
    """This process imported a part of the attempt's store and can go on at once."""
    return f"{directory}.closing" in _importing


def _identity(file: Path) -> list[Any]:
    found = [os.stat(path) if os.path.exists(path) else None for path in (file, f"{file}-wal")]
    return [(st.st_ino, st.st_size, st.st_mtime_ns) if st and st.st_size else None for st in found]


def _read_unit(path: Path) -> _UnitImport:
    """Check the file, which nobody writes any more, and list its sessions."""
    from hermes_cli.sessions_repair_profiles import _parents_first  # health: allow PLC0415 -- the registry imports this module; only an import needs the repair code

    if _manifest(path) is not None:  # whole, so what a kill left of rewriting it (``_name_sessions``) is of no use
        for cut_short in path.glob(".unit_*.tmp"):
            cut_short.unlink(missing_ok=True)
    names, file = set(os.listdir(path)), path / "state.db"
    if file.name not in names:  # killed before it had a store, or, when anything else is here, the store is lost
        return _UnitImport(_identity(file), ", ".join(sorted(names - {_UNIT})))
    # What the storage layer set aside when it found the file damaged may be the only copy of some rows.
    # ``.lockholders``: who held the write lock for long, for a reader of the logs.
    known = {"cache", _UNIT, *(file.name + suffix for suffix in ("", "-wal", "-shm", "-journal", ".lockholders"))}
    unread = ", ".join(sorted(n for n in names - known if not n.endswith(".lock")))
    scope, admin = profile_scope(home=path), open_store_admin(file)
    source, writer = open_profile_repair(scope, read_only=True), open_profile_repair(scope, read_only=False)
    if isinstance(admin, AdminUnsupported) or isinstance(source, AdminUnsupported) or isinstance(writer, AdminUnsupported):
        raise ValueError("this storage backend moves no session")
    writer.wait_for_writers(LAST_WRITE_SECONDS)
    if (check := admin.verify_file(file))["valid"] is not True:
        raise ValueError(check["message"])
    with open_persistence_reader(file, record_init_error=False) as store:
        ids = _session_ids(store)
    rows = {sid: row for sid in ids if (row := source.export_session_row(sid)) is not None}
    if len(rows) != len(ids):
        raise ValueError(f"{len(ids) - len(rows)} of {len(ids)} sessions could not be read")
    copies: set[str] = set()
    copy = json.loads((path / _UNIT).read_text(encoding="utf-8-sig"))["parent_session_id"]
    while copy in rows:  # importing a copy could bring back a parent deleted meanwhile
        payload = source.export_session_for_move(copy)
        if payload is None or payload["messages"] or payload["usage"]:
            raise ValueError(f"{_UNIT} makes {copy} a copy of a session in the home store, but the unit wrote to it")
        copies.add(copy)
        copy = rows.pop(copy)["session"]["parent_session_id"]
    return _UnitImport(_identity(file), unread, source, _parents_first(list(rows.values())), copies)


#: The step each import of this process is in, by directory.
_steps: dict[str, Future] = {}
_steps_lock = threading.Lock()


def import_unit_store(home: Path, directory: Path, *, deadline: Optional[float] = None, even_if_held: bool = False) -> bool:
    """Move an ended unit's sessions into *home*'s store, parents first, then delete its directory; when one cannot
    land, the directory is left. False: *deadline* (monotonic) passed first, or a process still writes the unit's file,
    or what keeps it from being read may pass by itself (``why_waiting``); the next call goes on, and each gets something
    done. Raises one of ``HOME_STORE_FAILURES`` when the home store cannot take them now. A store that another process
    has open is not begun with, unless *even_if_held*: what that process writes later would be lost.

    The work is done in a thread of its own, for which this waits until *deadline* and ``OVERRUN_SECONDS`` more: a
    reading of a large store that is not done by then goes on there until it can stop, and a later call takes its
    answer."""
    return _in_step(str(directory), deadline, lambda: _import_now(home, directory, deadline, even_if_held))


def delete_leftovers(home: Path, directory: Path, *, deadline: Optional[float]) -> bool:
    """``delete_imported`` with the wait of ``import_unit_store``: it may have to read a large store. False: some stays."""
    return _in_step(f"{directory}.done", deadline, lambda: not delete_imported(home, directory))


def _in_step(key: str, deadline: Optional[float], work: Callable[[], bool]) -> bool:
    name = Path(key).name
    until = None if deadline is None else max(deadline, time.monotonic()) + OVERRUN_SECONDS
    while True:
        with _steps_lock:
            step = _steps.get(key)
            began = step is None or step.done()
            if began:
                if step is not None and step.exception() is None and step.result():
                    del _steps[key]
                    return True
                if step is not None and step.exception() is not None:  # nobody waited for it any more
                    logger.warning("async_delegation_unit_import_waiting unit=%s: %s", name, step.exception())
                # None, or one that stopped at the deadline it was given, or met a busy home store: go on from there
                step = _steps[key] = Future()
                spawn_context_thread(_step, name=f"unit-import-{name}", args=(step, work)).start()
        try:
            done = step.result(None if until is None else max(until - time.monotonic(), 0.0))
        except StepRuns:
            logger.info("async_delegation_unit_import_goes_on unit=%s: a reading of its store takes longer than this pass", name)
            return False
        finally:
            with _steps_lock:
                if step.done() and _steps.get(key) is step:
                    del _steps[key]
        if done or began or _passed(deadline):
            return done  # else it was an earlier call's step, which ended at that call's deadline: this one has time


def _step(step: Future, work: Callable[[], bool]) -> None:
    try:
        step.set_result(work())
    except BaseException as exc:  # health: allow BLE001 -- the caller that waits for the step raises it
        step.set_exception(exc)


def _import_now(home: Path, directory: Path, deadline: Optional[float] = None, even_if_held: bool = False) -> bool:
    """``import_unit_store`` in the calling thread."""
    scope, renames = profile_scope(home=home), f"{directory}.renames"
    if renames in _locked_since and _renames_free(directory):
        del _locked_since[renames]  # a later hold is another one, also when no rename was tried in between
    if not even_if_held and (held := _held_too_long(directory)) is not None:  # also of an import that has begun
        if held:
            _importing.pop(f"{directory}.closing", None)
            leave_unit_store(directory, held)
        return bool(held)
    while (path := _present(directory)) is not None:
        landed, moved, done = path != directory, _Rename(path), f"{directory}.{time.time_ns()}.done"
        try:
            if landed and not _land(scope, path, deadline, lambda: moved.to(done, deadline)):
                return False
            why = ""
        except _CannotLand as exc:
            why = str(exc)
        finally:
            if landed:
                moved.release()
        if not why and not landed:
            moved.to(f"{directory}.closing", deadline)
            moved.release()
        if isinstance(moved.failed, RenameLockHeld):
            if _may_pass(path, str(moved.failed), renames):
                return False  # nothing was renamed, and what was compared is compared again
            why = f"another importer has held the lock on renames for {LOCKED_STORE_SECONDS / 60:.0f} minutes"
        else:
            _locked_since.pop(renames, None)
            if isinstance(moved.failed, FileNotFoundError):
                continue  # another importer (the gateway, the operator's verb) took it from here
            if moved.failed is not None:
                why = f"it could not be moved aside: {moved.failed}"
        if landed or why:
            unit = _importing.pop(str(path), None)
            if unit is not None and not why:
                _compared[done] = unit.identity
        if why and _no_free_handles(why) and _may_pass(path, "this process has no free file handle"):
            return False
        if why and path.is_dir():
            leave_unit_store(directory, why)
            return True
    _importing.pop(f"{directory}.closing", None)
    delete_imported(home, directory, even_if_held=even_if_held)
    _resolve_left(directory, f"The transcripts of background unit {directory.name} are imported.")
    return True


def _held_too_long(directory: Path) -> Optional[str]:
    """None: nobody has the store open. Else why it is left now, "" while that may still pass by itself."""
    path, clock = _present(directory), f"{directory}.holders"
    holders = _holders_of(path) if path is not None else []
    if path is None or not holders:
        _locked_since.pop(clock, None)
        return None
    if _may_pass(path, "; ".join(holders), clock):
        return ""
    return (f"for {LOCKED_STORE_SECONDS / 60:.0f} minutes another process has had it open or held the write lock of its "
            f"file, and what that writes after an import is lost: {'; '.join(holders)}")


#: By directory (``.done``): its file as it was before a comparison found all of it in the home store.
_compared: dict[str, Any] = {}
#: By directory (``.done``): why it was not deleted, as the log says.
_kept: dict[str, str] = {}


def _leftovers(directory: Path) -> list[Path]:
    return sorted(directory.parent.glob(f"{directory.name}.*.done"))


def _refused(done: Path) -> str:
    """Why *done* is not a leftover, whatever its name says: only a real directory in ``delegation-units/`` is one.
    Through a link its files would be another store's, the profile's own for one: nothing in it is read or deleted."""
    try:
        real = stat.S_ISDIR(os.lstat(done).st_mode) and done.resolve() == done.parent.resolve() / done.name
    except FileNotFoundError:
        return ""  # another importer has deleted it
    return "" if real else f"{done} is a link or a file, not a directory that an import left; remove it by hand"


def refused_leftovers(directory: Path) -> str:
    return "; ".join(filter(None, map(_refused, _leftovers(directory))))


def only_leftovers(directory: Path) -> bool:
    """Nothing of the attempt is there but what finished imports have not deleted."""
    return _present(directory) is None and bool(_leftovers(directory))


def why_kept(directory: Path) -> str:
    """Why this process did not delete what is left of the attempt's finished imports; "" when it did."""
    return "; ".join(_kept[str(done)] for done in _leftovers(directory) if str(done) in _kept)


def delete_imported(home: Path, directory: Path, *, even_if_held: bool = False) -> str:
    """Delete what imports of the attempt have finished with, also when an earlier delete was cut short. Why some of
    it stays, "" when none does."""
    for done in _leftovers(directory):
        why = _refused(done) or _still_needed(home, done, even_if_held) or _refused(done)  # as it is at the delete
        if not why:
            with contextlib.suppress(OSError):  # first: a delete that is cut short leaves nothing to compare
                (done / "state.db").unlink()
            shutil.rmtree(done, ignore_errors=True)
            why = "it could not be deleted"
        if not done.exists():  # or another importer has deleted it
            _compared.pop(str(done), None)
            _kept.pop(str(done), None)
        elif _kept.get(str(done)) != why:
            _kept[str(done)] = why
            logger.warning("async_delegation_unit_leftover_kept unit=%s: the import is finished, but %s stays: %s",
                           directory.name, done, why)
    if _present(directory) is None and not _leftovers(directory):
        _resolve_left(directory, f"The transcripts of background unit {directory.name} are imported.")
    return why_kept(directory)


def _still_needed(home: Path, done: Path, even_if_held: bool) -> str:
    """Why the store of a finished import must not go yet: a process has it open, or it holds what the home store does
    not. The last look has seen it as it is now, unless its file changed since."""
    file = done / "state.db"
    for _ in range(3):
        if not file.is_file():
            return ""  # the unit never had one, or a delete was cut short
        try:
            if not even_if_held and (holders := _holders_of(done)):
                return "; ".join(holders)
            if _compared.get(str(done)) == (seen := _identity(file)):
                return ""
            if why := _not_at_home(home, done):
                return why
        except (*HOME_STORE_FAILURES, OSError) as exc:  # OSError: another importer deletes it now, for one
            return f"it cannot be compared with the session store now: {exc}"
        _compared[str(done)] = seen  # and who opened it during the comparison is asked once more
    return "its file keeps changing"


def _not_at_home(home: Path, done: Path) -> str:
    """What the store at *done* holds and the home store does not. Raises one of ``HOME_STORE_FAILURES``."""
    target = open_profile_repair(profile_scope(home=home), read_only=True)
    if isinstance(target, AdminUnsupported):
        return "the configured storage backend compares no sessions"
    try:
        gaps = _against_home(target, done)[2]
    except HOME_STORE_FAILURES:
        raise
    except Exception as exc:  # health: allow BLE001 -- a damaged file is not a compared one
        return f"it cannot be compared with the session store ({type(exc).__name__}: {exc})"
    return f"the session store does not have all of it ({_reasons(gaps)})" if gaps else ""


def leftover_to_import(home: Path, directory: Path) -> Optional[tuple[Path, str]]:
    """The first leftover that holds what the home store does not, and what that is, for the operator's verb. Changes
    nothing. Raises one of ``HOME_STORE_FAILURES``, or ``OSError``."""
    for done in _leftovers(directory):
        if not _refused(done) and (done / "state.db").is_file() and (why := _not_at_home(home, done)):
            return done, why
    return None


def reopen_leftover(directory: Path, done: Path) -> None:
    """Make the leftover *done* a store to be imported again. From then on the gateway imports it too, so only when
    the operator's verb is about to. Raises ``OSError``."""
    with _renaming(directory, _rename_until()):
        if _present(directory) is not None:
            raise FileExistsError(f"{directory} was opened again meanwhile")
        done.rename(f"{directory}.closing")


class _CannotLand(Exception):
    """Why a unit's store cannot be imported, whatever the state of the home store."""


class RenameLockHeld(OSError):
    """Another importer kept the lock on renames for as long as this one could wait."""


def _no_free_handles(why: str) -> bool:
    """*why* a store could not be read or moved says nothing about the store: the process is short of file handles.
    Asked now, and of the words of a shortage that is over already (SQLite's and the system's)."""
    if "unable to open database file" in why or os.strerror(errno.EMFILE) in why or os.strerror(errno.ENFILE) in why:
        return True
    held: list[int] = []
    try:
        for _ in range(HANDLES_AN_IMPORT_NEEDS):
            held.append(os.open(os.devnull, os.O_RDONLY))
    except OSError as exc:
        return exc.errno in (errno.EMFILE, errno.ENFILE)
    finally:
        for fd in held:
            os.close(fd)
    return False


def _may_pass(path: Path, what: str, clock: str = "") -> bool:
    """*what* keeps the store at *path* from being imported and may pass by itself: a later call tries again, until
    it has lasted ``LOCKED_STORE_SECONDS`` over all the calls. False: that long, the store is left now. *clock*: its
    own time, for what a successful reading of the store (which ends the wait under *path*) does not end."""
    clock = clock or str(path)
    _waits_for[str(path).removesuffix(".closing")] = what
    waited = time.monotonic() - _locked_since.setdefault(clock, time.monotonic())
    if waited < LOCKED_STORE_SECONDS:
        logger.warning("delegation unit store %s is not imported yet, a later pass tries again: %s", path, what)
        return True
    del _locked_since[clock]
    return False


def why_waiting(directory: Path) -> str:
    """What kept this process's last import of the store from going on."""
    return _waits_for.get(str(directory), "its import is not finished")


def _lock_now(lock: Any) -> bool:
    """Take the lock on renames without waiting; False when another has it."""
    try:
        if os.name == "nt":
            import msvcrt  # health: allow PLC0415 -- Windows only

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # health: allow PLC0415 -- not on Windows

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
            return False
        raise
    return True


@contextlib.contextmanager
def _renaming(directory: Path, until: Optional[float] = None) -> Iterator[None]:
    """Alone, among the processes and threads that rename the directory of any attempt of this home: between one's
    look at what a name holds and its rename, no other puts another directory under that name. ``RenameLockHeld``
    when another still has the lock at *until* (monotonic); with None this waits for it."""
    with open(f"{directory.parent}.lock", "a+b") as lock:
        pause = threading.Event()
        while not _lock_now(lock):
            if until is not None and time.monotonic() >= until:
                raise RenameLockHeld(f"{RENAMES_HELD} ({directory.parent}.lock)")
            pause.wait(0.02)
        yield  # closing the file gives the lock back


def _rename_until(deadline: Optional[float] = None) -> float:
    """When a wait for the lock on renames ends: with *deadline*, ``OVERRUN_SECONDS`` from now at least; 10 times that
    without one."""
    now = time.monotonic()
    return now + OVERRUN_SECONDS * 10 if deadline is None else max(deadline, now + OVERRUN_SECONDS)


def _renames_free(directory: Path) -> bool:
    try:
        with _renaming(directory, 0.0):
            return True
    except OSError:  # held, or no free file handle to ask with
        return False


@dataclass
class _Rename:
    """One rename of the unit's directory as it was when this was made, which the last look runs under the home store's
    write lock. Whatever else has that name by then (a store opened again for the attempt, after another importer
    finished this one) was not compared and is not renamed: ``failed`` then says the directory is gone."""

    path: Path
    failed: Optional[OSError] = None
    _held: Optional[int] = field(default=None, init=False)  # open, so that the directory's number names no later one
    _was: Optional[tuple] = field(default=None, init=False)

    def __post_init__(self) -> None:
        try:  # Windows opens no directory: there the time it was made tells them apart
            self._held = os.open(self.path, os.O_RDONLY)
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE):
                self.failed = exc  # with a handle free it would be open: renamed without it, the number may be reused
                return
        self._was = self._now()

    def _now(self) -> Optional[tuple]:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino) if os.name != "nt" else (st.st_dev, st.st_ino, st.st_ctime_ns)

    def to(self, name: str, deadline: Optional[float] = None) -> None:
        """Rename it. The wait for the lock on renames ends (``_rename_until``): the caller may hold the home store's
        write lock."""
        if self.failed is not None:
            return
        try:
            with _renaming(self.path, _rename_until(deadline)):
                if self._was is None or self._now() != self._was:
                    raise FileNotFoundError(f"{self.path} is not the directory this import began with")
                self.path.rename(name)
        except OSError as exc:
            self.failed = exc

    def release(self) -> None:
        if self._held is not None:
            os.close(self._held)
            self._held = None


def _land(scope: ProfileScope, path: Path, deadline: Optional[float], done: Callable[[], None]) -> bool:
    """Every session of the unit's store at *path* is in *scope*'s store, the last look at both says so, and *done*
    (it marks the directory for deletion) ran while no writer of that store could take a compared session away again.
    False: the next call goes on."""
    started, unit = time.monotonic(), _importing.get(str(path))
    known = unit is not None and unit.identity == _identity(path / "state.db")
    try:
        if not known:
            unit = _read_unit(path)
            unit.check_s = time.monotonic() - started
    except StoreContention as exc:  # a process that is not gone after all is writing it, or another one holds its lock
        if _may_pass(path, f"a process holds the write lock of the unit's store ({exc})"):
            return False
        raise _CannotLand(f"a process that is not the unit's has held the write lock of its file for "
                          f"{LOCKED_STORE_SECONDS / 60:.0f} minutes") from exc
    except Exception as exc:  # health: allow BLE001 -- whatever this file does, it must not stop another unit's result
        raise _CannotLand(f"{type(exc).__name__}: {exc}") from exc
    _locked_since.pop(str(path), None)
    if not known and unit.sessions:
        _name_sessions(path, [row["session"]["id"] for row in unit.sessions])
    _importing[str(path)] = unit
    before = sum(move.landed for move in unit.moves.values())
    target = open_profile_repair(scope, read_only=False)
    if isinstance(target, AdminUnsupported):
        raise _CannotLand("the configured storage backend takes no moved session")
    try:
        while True:
            if not _land_sessions(target, unit, scope.name, deadline):
                return False
            if unit.source is None:
                done()
                return True
            # ``done`` runs under the home store's write lock, after a check there that what was compared still stands.
            gaps = target.moved_sessions_missing(unit.source, copies=unit.copies, then=done, deadline=deadline)
            if not gaps:
                return True
            if unit.again:
                raise _CannotLand(_reasons(gaps))
            unit.again = True  # something went from the home store since it landed: import it once more
            unit.moves.clear()
            unit.landed.clear()
    except (_CannotLand, *HOME_STORE_FAILURES):
        raise
    except Exception as exc:  # health: allow BLE001 -- the unit's file: no use waiting
        raise _CannotLand(f"{type(exc).__name__}: {exc}") from exc
    finally:
        logger.info("async_delegation_unit_import unit=%s sessions=%d rows=%d seconds=%.2f", path.name, len(unit.sessions),
                    max(sum(move.landed for move in unit.moves.values()) - before, 0), time.monotonic() - started)


def _land_sessions(target: Any, unit: _UnitImport, profile_name: str, deadline: Optional[float]) -> bool:
    missed, wrote = {"the directory": f"it holds {unit.unread}, which was not read"} if unit.unread else {}, False
    for row in unit.sessions:
        sid = row["session"]["id"]
        if row["session"]["parent_session_id"] in missed:
            missed[sid] = "its parent did not land"  # imported now it would lose the link for good
            continue
        if sid in unit.landed:
            continue
        if wrote and _passed(deadline):
            return False
        move = unit.moves.setdefault(sid, MoveProgress())
        try:
            outcome = target.land_moved_session(
                unit.source, sid, move, profile_name=row["session"]["profile_name"] or profile_name,
                hold_s=WRITE_HOLD_SECONDS, deadline=deadline)
        except HOME_STORE_FAILURES:
            raise
        except Exception as exc:  # health: allow BLE001 -- the unit's file or its rows: no use waiting
            missed[sid] = f"{type(exc).__name__}: {exc}"
            continue
        if outcome == "partial":
            return False
        if outcome == "differs":
            missed[sid] = f"the home store has another session of this id: {move.why}"
        else:
            unit.landed.add(sid)
        wrote = wrote or outcome == "imported"
    if missed:
        raise _CannotLand(_reasons(missed))
    # The last look takes its time, about as long as the first check did: after a write it is the next pass's when this
    # one has not that much left.
    return not (wrote and deadline is not None and time.monotonic() + unit.check_s >= deadline)


def _reasons(sessions: dict[str, str]) -> str:
    return "; ".join(f"{sid}: {why}" for sid, why in sessions.items())


def _passed(deadline: Optional[float]) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _name_sessions(path: Path, ids: list[str]) -> None:
    """Before the first of them is written at home: ``transcript_hold`` asks when the store cannot be read any more."""
    unit = json.loads((path / _UNIT).read_text(encoding="utf-8-sig"))
    if unit.get("sessions") != ids:
        atomic_json_write(path / _UNIT, {**unit, "sessions": ids})
