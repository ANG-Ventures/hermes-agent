"""Per-task and cross-agent file version ledger.

One pure ``FileLedger`` tracks what each task has read or written on a path,
plus per-path locks keyed by ``(scope, path)``. ``FileLedger`` never stats the
target file or reads ``os.environ``; callers at the I/O boundary mint opaque
``Version`` tokens from bytes they read or wrote and pass them in.

Fork: while delegation units run in other processes (``_cross_process_enabled``),
the ledger also takes a per-path ``flock`` and publishes/reads the last writer of
a host path under ``state/file-locks``, so siblings in different processes
coordinate like siblings in one. Hosted (sandbox) scopes stay process-local.

``HERMES_DISABLE_FILE_STATE_GUARD=1`` disables refusal and warning decisions at
the boundary while keeping recording semantics clean.
"""

from collections import defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Mapping, NewType, Optional

from terminal_backends.hosted_scope import current_sandbox_key, hosted_scope

Version = NewType("Version", str)
UNKNOWN = Version("")
_UNSET = object()

# Bounded so long sessions cannot accumulate unbounded state.
_MAX_PATHS_PER_AGENT = 4096
_MAX_GLOBAL_WRITERS = 4096


class Refusal(Enum):
    SIBLING_WROTE = "sibling_wrote"
    CHANGED = "changed"
    PARTIAL = "partial_view"
    UNSEEN = "never_read"
    BLIND_PATCH = "blind_patch"


@dataclass(frozen=True, slots=True)
class View:
    version: Version
    complete: bool
    seq: int
    read_ts: float
    blind_patch: bool = False


def version_from_snapshot(snapshot: tuple) -> Version:
    """Encode ``(dev, ino, size, mtime_ns, ctime_ns, sha256_bytes)`` as an opaque Version."""
    dev, ino, size, mtime_ns, ctime_ns, digest = snapshot
    sha_hex = digest.hex() if isinstance(digest, (bytes, bytearray)) else str(digest)
    return Version(f"{dev}:{ino}:{size}:{mtime_ns}:{ctime_ns}:{sha_hex}")


def version_metadata_prefix(version: Version) -> str | None:
    """Return ``dev:ino:size:mtime_ns:ctime_ns`` prefix if *version* is a host snapshot token."""
    if not version or version.startswith("mtime:"):
        return None
    parts = version.rsplit(":", 1)
    if len(parts) != 2 or len(parts[1]) != 64:
        return None
    return parts[0]


def version_sha256(version: Version) -> str | None:
    """Return the trailing sha256 hex digest of a snapshot Version, else None."""
    if not version or version.startswith("mtime:"):
        return None
    parts = version.rsplit(":", 1)
    if len(parts) == 2 and len(parts[1]) == 64:
        return parts[1]
    return None


def guard_disabled() -> bool:
    """True when the user switched the read-before-write guard off."""
    return os.environ.get("HERMES_DISABLE_FILE_STATE_GUARD", "").strip() == "1"


def _fmt_ts(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _evict_oldest(container, cap: int) -> None:
    """Pop entries until *container* is within *cap*."""
    for _ in range(len(container) - cap):
        try:
            if isinstance(container, set):
                container.pop()
            else:
                container.pop(next(iter(container)))
        except (StopIteration, KeyError):
            break


def _current_scope_key() -> str:
    return current_sandbox_key() or ""


def _host_version_for_compat(resolved: str) -> Version | None:
    """Stat + hash *resolved* on the host for legacy module-level wrappers.

    Returns None when hosted or absent so compat callers stay host-only.
    """
    if hosted_scope() is not None:
        return None
    try:
        st0 = os.stat(resolved)
        if not stat.S_ISREG(st0.st_mode):
            return None
        fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None
            digest = hashlib.file_digest(stream, "sha256").digest()
            after = os.stat(resolved)
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        snap = tuple(getattr(before, name) for name in fields)
        if snap == tuple(getattr(after, name) for name in fields):
            return version_from_snapshot((*snap, digest))
        return None
    except OSError:
        return None


#: Set by a process that IS a cross-process delegation unit (the kanban-runtime runner,
#: tools/delegation_unit_worker.py): its siblings are other processes whatever the knobs say now.
FORCE_CROSS_PROCESS = False


def _cross_process_enabled() -> bool:
    """The cross-process layer (flock + published last writer) exists only for delegation units that run
    in other processes: detached workers (``delegation.detached_background``) and kanban-runtime units
    (``delegation.background_runtime: kanban``). Off, every process keeps its process-local behaviour:
    no flock, and another process's write never refuses this one's edit."""
    if FORCE_CROSS_PROCESS:
        return True
    try:
        from agent.subagents.config import _get_background_runtime, _get_detached_background

        if bool(_get_detached_background()) or _get_background_runtime() == "kanban":
            return True
    except Exception:
        pass
    # Units outside this gateway PID (including adopted detached fallbacks) still edit after a
    # knob flip: every served profile coordinates while any such unit is live.
    ad = sys.modules.get("agent.subagents.background")
    try:
        return bool(ad is not None and ad.cross_process_active_count())
    except Exception:
        return False


def _lock_roots() -> list[Path]:
    """Lock directories, primary first: ``<kanban root>/state/file-locks`` (the kanban root is the install
    root unless ``HERMES_KANBAN_HOME`` pins it, which the dispatcher does for every kanban-runtime unit so a
    runner under another profile home derives the gateway's directory, spec §8 row 10), then the install
    root's own directory when it differs. A detached worker (or a process from before the kanban root
    took over) coordinates through the install root only; taking and publishing in BOTH keeps every
    generation of sibling in one lock domain (Prism a2f98fb174ac)."""
    roots: list[Path] = []
    try:
        from hermes_cli.kanban_db import kanban_home

        roots.append(kanban_home() / "state" / "file-locks")
    except Exception:
        pass
    try:
        from hermes_constants import get_default_hermes_root

        roots.append(get_default_hermes_root() / "state" / "file-locks")
    except Exception:
        pass
    # Two spellings of ONE directory (a symlink, a bind mount) would open the same lock inode twice, and
    # the second LOCK_EX would wait on the first forever: keep one root per filesystem identity
    # (Prism 66442f47f3d4 / 17c51e65b828).
    out: list[Path] = []
    seen = set()
    for root in roots:
        ident = _dir_identity(root)
        if ident not in seen:
            seen.add(ident)
            out.append(root)
    return out


def _dir_identity(root: Path):
    """``(st_dev, st_ino)`` of *root* (created if missing), else its realpath."""
    real = os.path.realpath(str(root))
    try:
        os.makedirs(real, exist_ok=True)
        st = os.stat(real)
        return (st.st_dev, st.st_ino)
    except OSError:
        return real


def _lock_order_key(lock_file: Path):
    ident = _dir_identity(lock_file.parent)
    return (0, ident[0], ident[1], "") if isinstance(ident, tuple) else (1, 0, 0, str(ident))


def _lock_files_for(resolved: str) -> list[Path]:
    """Every lock file of *resolved* (see ``_lock_roots``), primary first; [] while the layer is off or
    no lock directory can be created."""
    if not _cross_process_enabled():
        return []
    name = hashlib.sha256(resolved.encode("utf-8", "surrogatepass")).hexdigest()
    out = []
    for root in _lock_roots():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        out.append(root / name)
    return out


def _lock_file_for(resolved: str) -> Optional[Path]:
    """The primary lock file shared by every process of this install (all profiles, like the
    process-wide registry): ``<kanban root>/state/file-locks/<sha256 of the path>``. None while the
    cross-process layer is off."""
    files = _lock_files_for(resolved)
    return files[0] if files else None


def cross_process_locks_available() -> bool:
    """A working exclusive ``flock`` can be taken in every lock directory (``_lock_roots``). A kanban-runtime
    unit edits files from another process, so without one its edits and a sibling's would interleave
    unserialized: such a unit must stay in-process (Prism 7bf4070bc0f0). Never raises."""
    try:
        import fcntl
    except ImportError:
        return False
    roots = _lock_roots()
    if not roots:
        return False
    for root in roots:
        try:
            root.mkdir(parents=True, exist_ok=True)
            fd = os.open(root / ".probe", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            pass  # another process holds the probe lock: flock works here
        except OSError:
            return False  # ENOLCK/EOPNOTSUPP: this filesystem has no working flock
        finally:
            os.close(fd)
    return True


@contextmanager
def _cross_process_lock(resolved: str):
    """Exclusive ``flock`` on each of the path's lock files, taken in one global (sorted) order so two
    processes never deadlock; a no-op where it cannot be taken (no fcntl on Windows, where detached
    units run in-process anyway; unwritable state dir)."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    fds = []
    try:
        # Ordered by filesystem identity of the lock directory, not a path string: processes that see the
        # same directories through different (bind-mount) aliases share this order (Prism 2c3a22ac560f).
        for lock_file in sorted(_lock_files_for(resolved), key=_lock_order_key):
            try:
                fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError:
                continue
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                pass  # flock unsupported on this filesystem (ENOLCK/EOPNOTSUPP): the thread lock still holds
        yield
    finally:
        for fd in reversed(fds):
            os.close(fd)  # closing the only descriptor releases the flock


# ── cross-process last writer ──────────────────────────────────────────────
# Detached delegation workers (tools/delegate_detached.py) run sibling subagents in other processes,
# so the process-local ``_writers`` alone would stop refusing a stale sibling overwrite. Every write
# is also published as ``<lock file>.writer`` = {task_id, ts, pid, create_time}; a record from ANOTHER
# process counts only while that process still runs (a finished worker is not a concurrent sibling).
_PROC_START: Optional[float] = None


def _own_start_time() -> Optional[float]:
    global _PROC_START
    if _PROC_START is None:
        try:
            import psutil

            _PROC_START = float(psutil.Process(os.getpid()).create_time())
        except Exception:
            return None
    return _PROC_START


def _publish_writer(resolved: str, task_id: str, ts: float) -> None:
    for lock_file in _lock_files_for(resolved):
        path = lock_file.with_name(lock_file.name + ".writer")
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps({"task_id": task_id, "ts": ts, "pid": os.getpid(),
                                       "create_time": _own_start_time()}), encoding="utf-8")
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            try:
                tmp.unlink()
            except OSError:
                pass


def _foreign_writer(resolved: str) -> Optional[tuple[str, float]]:
    """The latest writer of *resolved* recorded by another, still-running process in any lock
    directory; else None."""
    latest = None
    for lock_file in _lock_files_for(resolved):
        latest = _latest(latest, _foreign_writer_in(lock_file))
    return latest


def _foreign_writer_in(lock_file: Path) -> Optional[tuple[str, float]]:
    try:
        data = json.loads(lock_file.with_name(lock_file.name + ".writer").read_text(encoding="utf-8-sig"))
        pid, task_id, ts = int(data["pid"]), str(data["task_id"]), float(data["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if pid == os.getpid():
        return None  # this process's own writes are tracked (and forgotten) in memory
    create_time = data.get("create_time")
    try:
        import psutil

        alive = create_time is None or abs(psutil.Process(pid).create_time() - float(create_time)) < 0.01
    except Exception as exc:  # noqa: BLE001
        alive = type(exc).__name__ not in {"NoSuchProcess", "ZombieProcess"}  # unknown counts as alive
    return (task_id, ts) if alive else None


def _forget_published(resolved: str, task_id: str) -> None:
    for lock_file in _lock_files_for(resolved):
        path = lock_file.with_name(lock_file.name + ".writer")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if data.get("pid") == os.getpid() and data.get("task_id") == task_id:
                path.unlink()
        except (OSError, ValueError, AttributeError):
            pass


def _latest(local: Optional[tuple[str, float]], foreign: Optional[tuple[str, float]]):
    if local is None or (foreign is not None and foreign[1] > local[1]):
        return foreign
    return local


class FileLedger:
    """Pure coordinator for per-task file views, cross-agent writer claims, and per-path locks."""

    def __init__(self) -> None:
        self._views: dict[tuple[str, str], dict[str, View]] = defaultdict(dict)
        self._writers: dict[tuple[str, str], tuple[str, int, float]] = {}
        self._seq = 0
        self._path_locks: dict[tuple[str, str], threading.Lock] = {}
        self._path_lock_users: dict[tuple[str, str], int] = {}
        self._meta_lock = threading.Lock()
        self._state_lock = threading.Lock()

    @staticmethod
    def _scope(scope: str | None) -> str:
        return _current_scope_key() if scope is None else scope

    @contextmanager
    def lock(self, resolved: str, *, scope: str | None = None):
        """Per-``(scope, path)`` lock; dropped once the last holder/waiter exits. Inside it, an
        advisory ``flock`` serializes a host path across processes (delegation units outside this
        one): the thread lock is taken first, so one process never holds two descriptors on one
        lock file."""
        key = (self._scope(scope), resolved)
        with self._meta_lock:
            lock = self._path_locks.setdefault(key, threading.Lock())
            self._path_lock_users[key] = self._path_lock_users.get(key, 0) + 1
        lock.acquire()
        try:
            with nullcontext() if key[0] else _cross_process_lock(resolved):
                yield
        finally:
            lock.release()
            with self._meta_lock:
                users = self._path_lock_users[key] - 1
                if users:
                    self._path_lock_users[key] = users
                else:
                    self._path_lock_users.pop(key, None)
                    self._path_locks.pop(key, None)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _put_view(self, scope: str, task_id: str, path: str, view: View) -> None:
        agent_views = self._views[(scope, task_id)]
        agent_views[path] = view
        _evict_oldest(agent_views, _MAX_PATHS_PER_AGENT)

    def saw(
        self,
        task_id: str,
        path: str,
        version: Version,
        *,
        complete: bool,
        scope: str | None = None,
    ) -> None:
        """Record that *task_id* read *path* at *version*.

        A narrower reread of unchanged bytes preserves an existing complete view.
        """
        s = self._scope(scope)
        now = time.time()
        with self._state_lock:
            existing = self._views.get((s, task_id), {}).get(path)
            kept_complete = bool(complete) or (
                existing is not None
                and existing.complete
                and version != UNKNOWN
                and existing.version == version
            )
            seq = self._next_seq()
            self._put_view(s, task_id, path, View(version=version, complete=kept_complete, seq=seq, read_ts=now))

    def wrote(
        self,
        task_id: str,
        path: str,
        version: Version,
        *,
        scope: str | None = None,
    ) -> None:
        """Record a successful whole-file or vouched write: complete view + global writer claim."""
        s = self._scope(scope)
        now = time.time()
        with self._state_lock:
            seq = self._next_seq()
            self._writers[(s, path)] = (task_id, seq, now)
            _evict_oldest(self._writers, _MAX_GLOBAL_WRITERS)
            self._put_view(s, task_id, path, View(version=version, complete=True, seq=seq, read_ts=now))
        if not s and version != UNKNOWN:
            _publish_writer(path, task_id, now)

    def note_blind_patch(
        self,
        task_id: str,
        path: str,
        version: Version,
        *,
        scope: str | None = None,
    ) -> None:
        """Record a patch made without a full-content baseline: writer claim + incomplete blind view."""
        s = self._scope(scope)
        now = time.time()
        with self._state_lock:
            seq = self._next_seq()
            self._writers[(s, path)] = (task_id, seq, now)
            _evict_oldest(self._writers, _MAX_GLOBAL_WRITERS)
            self._put_view(
                s,
                task_id,
                path,
                View(version=version, complete=False, seq=seq, read_ts=now, blind_patch=True),
            )
        if not s and version != UNKNOWN:
            _publish_writer(path, task_id, now)

    def invalidate(self, task_id: str, path: str, *, scope: str | None = None) -> None:
        """Drop *task_id*'s view of *path* (for example, after a failed write)."""
        s = self._scope(scope)
        with self._state_lock:
            views = self._views.get((s, task_id))
            if views is not None:
                views.pop(path, None)

    def view_of(self, task_id: str, path: str, *, scope: str | None = None) -> View | None:
        s = self._scope(scope)
        with self._state_lock:
            return self._views.get((s, task_id), {}).get(path)

    def has_complete_view(
        self,
        task_id: str,
        path: str,
        current_version: Version | None,
        *,
        scope: str | None = None,
    ) -> bool:
        if current_version is None or current_version == UNKNOWN:
            return False
        view = self.view_of(task_id, path, scope=scope)
        return view is not None and view.complete and view.version == current_version

    def known_sha256(
        self,
        task_id: str,
        current_versions: Mapping[str, Version | None],
        *,
        scope: str | None = None,
    ) -> dict[str, str]:
        """``{path: sha256_hex}`` for each path whose complete view matches *current_versions*."""
        s = self._scope(scope)
        with self._state_lock:
            views = dict(self._views.get((s, task_id), {}))
        known: dict[str, str] = {}
        for path, current in current_versions.items():
            if current is None or current == UNKNOWN:
                continue
            view = views.get(path)
            if view is not None and view.complete and view.version == current:
                sha = version_sha256(current)
                if sha is not None:
                    known[path] = sha
        return known

    def snapshot_views(
        self,
        task_id: str | None = None,
        *,
        scope: str | None = None,
    ) -> list[tuple[str, str, str, View]]:
        """Return ``[(scope, task_id, path, view), ...]`` for out-of-lock staleness sweeps."""
        with self._state_lock:
            out: list[tuple[str, str, str, View]] = []
            target_scope = self._scope(scope) if task_id is not None else scope
            for (s, tid), paths in self._views.items():
                if task_id is not None and tid != task_id:
                    continue
                if target_scope is not None and s != target_scope:
                    continue
                for path, view in paths.items():
                    out.append((s, tid, path, view))
            return out

    def drop_views_matching(
        self,
        predicate: Callable[[str, View], bool],
        *,
        task_id: str | None = None,
        scope: str | None = None,
    ) -> None:
        """Drop views for which *predicate(path, view)* is True; runs *predicate* outside the lock."""
        candidates = self.snapshot_views(task_id, scope=scope)
        stale = [(s, tid, p, v) for s, tid, p, v in candidates if predicate(p, v)]
        if not stale:
            return
        with self._state_lock:
            for s, tid, p, v in stale:
                views = self._views.get((s, tid))
                if views is not None and views.get(p) == v:
                    views.pop(p, None)

    def decide(
        self,
        task_id: str,
        path: str,
        current_version: Version | None,
        *,
        whole_file: bool,
        scope: str | None = None,
    ) -> tuple[Refusal, str] | None:
        """Return ``(Refusal, model_message)`` if the edit is stale or unread, else ``None``.

        Returns ``None`` whenever *current_version* is ``None`` (net-new file) or
        ``UNKNOWN`` (backend cannot fingerprint yet).
        """
        if current_version is None or current_version == UNKNOWN:
            return None
        s = self._scope(scope)
        with self._state_lock:
            view = self._views.get((s, task_id), {}).get(path)
            writer = self._writers.get((s, path))
        foreign = None if s else _foreign_writer(path)
        if foreign is not None and _latest(writer and (writer[0], writer[2]), foreign) is foreign:
            # Another process has no seq here: its wall-clock write is ordered against our read's.
            newer = view is None or foreign[1] > view.read_ts
            writer = (foreign[0], view.seq + 1 if view is not None and newer else 0, foreign[1])

        if writer is not None:
            writer_tid, writer_seq, writer_ts = writer
            if writer_tid != task_id:
                if view is None:
                    return (
                        Refusal.SIBLING_WROTE,
                        f"{path} was modified by sibling subagent "
                        f"{writer_tid!r} but this agent never read it. "
                        "Read the file before writing to avoid overwriting "
                        "the sibling's changes.",
                    )
                if writer_seq > view.seq:
                    return (
                        Refusal.SIBLING_WROTE,
                        f"{path} was modified by sibling subagent "
                        f"{writer_tid!r} at {_fmt_ts(writer_ts)} — after "
                        f"this agent's last read at {_fmt_ts(view.read_ts)}. "
                        "Re-read the file before writing.",
                    )

        if view is not None:
            if view.version != UNKNOWN and view.version != current_version:
                return (
                    Refusal.CHANGED,
                    f"{path} was modified since you last read it "
                    "on disk (external edit or unrecorded writer). "
                    "Re-read the file before writing.",
                )
            if whole_file and view.blind_patch:
                return (
                    Refusal.BLIND_PATCH,
                    "Your patch changed this file without a full view of its current content. "
                    "Read the current file in full before a whole-file overwrite, or continue "
                    "with targeted patches.",
                )
            if not view.complete and (whole_file or not view.blind_patch):
                return (
                    Refusal.PARTIAL,
                    f"{path} was last read with offset/limit pagination "
                    "(partial view). Read the remaining pages, or use patch, "
                    "before overwriting it.",
                )
            return None

        if whole_file:
            return (
                Refusal.UNSEEN,
                f"{path} exists but this task has not seen its full current content "
                "(never read, patched without a prior full read, or only a redacted/partial view). "
                "Read the file — every page of it, if it needs offset/limit — or use patch for a "
                "targeted edit; a stale conversation copy must not overwrite the current disk content.",
            )
        return None

    def known_reads(self, task_id: str, *, scope: str | None = None) -> list[str]:
        s = self._scope(scope)
        with self._state_lock:
            return list(self._views.get((s, task_id), {}).keys())

    def writes_since(
        self,
        exclude_task_id: str,
        since_ts: float,
        paths: Iterable[str],
        *,
        scope: str | None = None,
    ) -> dict[str, list[str]]:
        s = self._scope(scope)
        paths_set = set(paths)
        out: dict[str, list[str]] = defaultdict(list)
        with self._state_lock:
            for (writer_scope, p), (writer_tid, _seq, ts) in self._writers.items():
                if writer_scope == s and writer_tid != exclude_task_id and ts >= since_ts and p in paths_set:
                    out[writer_tid].append(p)
        return dict(out)

    def forget_task(self, task_id: str, *, scope: str | None = None) -> None:
        """Release read views and writer claims owned by *task_id*.

        When called outside a hosted scope (``scope is None`` and no sandbox is bound),
        clears every scope's entries for *task_id* so cleanup never leaks hosted keys.
        """
        bound = _current_scope_key() if scope is None else scope
        with self._state_lock:
            owned = [] if bound else [p for (s, p), (wt, _s, _t) in self._writers.items() if not s and wt == task_id]
            if scope is not None or bound:
                self._views.pop((bound, task_id), None)
                for key in [k for k, (wt, _s, _t) in self._writers.items() if k[0] == bound and wt == task_id]:
                    del self._writers[key]
            else:
                for key in [k for k in self._views if k[1] == task_id]:
                    del self._views[key]
                for key in [k for k, (wt, _s, _t) in self._writers.items() if wt == task_id]:
                    del self._writers[key]
        for p in owned if _cross_process_enabled() else ():
            # Under the path lock writers publish under, so a sibling's record published between the
            # ownership check and the unlink is never the one removed.
            with self.lock(p, scope=""):
                _forget_published(p, task_id)

    def clear(self) -> None:
        """Reset all state. Intended for tests only."""
        with self._state_lock:
            self._views.clear()
            self._writers.clear()
            self._seq = 0
        with self._meta_lock:
            self._path_locks.clear()
            self._path_lock_users.clear()

    # ── Compatibility methods (delegating to the pure ledger) ───────────────

    def lock_path(self, resolved: str):
        return self.lock(resolved)

    def record_read(
        self,
        task_id: str,
        resolved: str,
        *,
        partial: bool = False,
        mtime: Optional[float] = None,
        version: Optional[Version] = None,
    ) -> None:
        if guard_disabled():
            return
        if version is None:
            version = Version(f"mtime:{float(mtime)}") if mtime is not None else _host_version_for_compat(resolved)
        if version is None:
            return
        self.saw(task_id, resolved, version, complete=not partial)

    def note_write(
        self,
        task_id: str,
        resolved: str,
        *,
        mtime: Optional[float] = None,
        version: Optional[Version] = None,
    ) -> None:
        if guard_disabled():
            return
        if version is None:
            version = Version(f"mtime:{float(mtime)}") if mtime is not None else _host_version_for_compat(resolved)
        if version is None:
            return
        self.wrote(task_id, resolved, version)

    def check_stale(
        self,
        task_id: str,
        resolved: str,
        *,
        current_version: Optional[Version] = None,
    ) -> Optional[str]:
        if guard_disabled():
            return None
        now_ver = _host_version_for_compat(resolved) if current_version is None else current_version
        verdict = self.decide(task_id, resolved, now_ver, whole_file=False)
        return verdict[1] if verdict is not None else None

    def sibling_write_conflict(
        self,
        task_id: str,
        resolved: str,
        *,
        current_version: Version | None | object = _UNSET,
    ) -> Optional[str]:
        """The sibling-subagent staleness message, or None. Card t_f4377203: writes REFUSE on
        this (it used to be a warning attached after the clobber). An absent file is never a
        conflict (the write creates it), nor is one whose backend cannot fingerprint it."""
        if guard_disabled():
            return None
        version = _host_version_for_compat(resolved) if current_version is _UNSET else current_version
        verdict = self.decide(task_id, resolved, version, whole_file=False)  # ty: ignore[invalid-argument-type]  # _UNSET handled above
        return verdict[1] if verdict is not None and verdict[0] is Refusal.SIBLING_WROTE else None


FileStateRegistry = FileLedger

_ledger = FileLedger()


def get_ledger() -> FileLedger:
    return _ledger


def get_registry() -> FileLedger:
    return _ledger


@contextmanager
def use_ledger(ledger: FileLedger):
    """Temporarily swap the process-wide ledger (for isolated tests)."""
    global _ledger
    previous = _ledger
    _ledger = ledger
    try:
        yield ledger
    finally:
        _ledger = previous


# Module-level wrappers used by agent/subagents/child_run.py and tests.
def record_read(task_id: str, resolved_or_path: str | Path, *, partial: bool = False) -> None:
    _ledger.record_read(task_id, str(resolved_or_path), partial=partial)


def note_write(task_id: str, resolved_or_path: str | Path) -> None:
    _ledger.note_write(task_id, str(resolved_or_path))


def check_stale(task_id: str, resolved_or_path: str | Path) -> Optional[str]:
    return _ledger.check_stale(task_id, str(resolved_or_path))


def sibling_write_conflict(
    task_id: str,
    resolved_or_path: str | Path,
    *,
    current_version: Version | None | object = _UNSET,
) -> Optional[str]:
    return _ledger.sibling_write_conflict(task_id, str(resolved_or_path), current_version=current_version)


def lock_path(resolved_or_path: str | Path):
    return _ledger.lock(str(resolved_or_path))


def writes_since(exclude_task_id: str, since_ts: float, paths: Iterable[str | Path]) -> dict[str, list[str]]:
    if guard_disabled():
        return {}
    return _ledger.writes_since(exclude_task_id, since_ts, [str(p) for p in paths])


def known_reads(task_id: str) -> list[str]:
    if guard_disabled():
        return []
    return _ledger.known_reads(task_id)


__all__ = [
    "UNKNOWN",
    "FileLedger",
    "FileStateRegistry",
    "Refusal",
    "Version",
    "View",
    "check_stale",
    "cross_process_locks_available",
    "get_ledger",
    "get_registry",
    "guard_disabled",
    "known_reads",
    "lock_path",
    "note_write",
    "record_read",
    "sibling_write_conflict",
    "use_ledger",
    "version_from_snapshot",
    "version_metadata_prefix",
    "version_sha256",
    "writes_since",
]
