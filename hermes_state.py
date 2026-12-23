#!/usr/bin/env python3
"""SQLite state store for Hermes Agent: session metadata, message history, model
config, FTS5 search. WAL mode (concurrent readers + one writer); compression
splits sessions via parent_session_id chains; sessions are source-tagged
('cli', 'telegram', ...). Batch-runner / RL trajectories live elsewhere.
"""

import asyncio
import atexit
import hashlib
import json
import logging
import os
import queue
import random
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, suppress
from pathlib import Path
from hermes_dir_acl import make_user_dir

from hermes_constants import get_hermes_home, mkdir_under_hermes_home
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar, cast

from hermes_state_common import (
    TITLE_SOURCE_DERIVED as _TITLE_SOURCE_DERIVED, TITLE_SOURCE_LLM as _TITLE_SOURCE_LLM,
    TITLE_SOURCE_USER as _TITLE_SOURCE_USER,
    _BRANCH_CHILD_SQL, _LISTABLE_CHILD_SQL, _placeholders, _source_match_clause, _sql_json_extract,
    escape_like as _escape_like, stat_db_file_identity as _stat_db_file_identity,
)
# Re-exported for back-compat (fork): the schema/FTS constants and the trigram config gate
# moved to hermes_state_common, but fork tests and scripts still read them off hermes_state
# (``from hermes_state import SCHEMA_VERSION``, ``hs._trigram_fts_config_enabled()``).
from hermes_state_common import (
    FTS_STORAGE_VERSION, MAX_FTS5_QUERY_CHARS, SCHEMA_VERSION, _trigram_fts_config_enabled,
)
# Same for the repair helpers upstream split into hermes_state_repair: fork callers and tests
# (tests/test_state_db_recover_hint_pasteable.py) reach them through this facade.
from hermes_state_repair import (
    _MAX_PERSISTENT_REPAIR_ATTEMPTS, _REPAIR_BACKUP_MIN_FREE_BYTES, _backup_db_file, _db_fingerprint,
    _db_opens_cleanly, _persistent_repair_attempts_exhausted, _persistent_repair_exhausted_error,
    _repair_ledger_path,
)
# Fork-only helpers consumed by the fork-only SessionDB methods below (hermes_state_ext is a
# fork module: platform/channel session search + session-list denorm gate).
from hermes_state_ext import (
    _session_list_denorm_enabled,
    _session_title_search_like,
    _session_title_search_platform_sources,
    _session_title_search_score,
    _sql_placeholders,
)
from hermes_state_holders import read_only_db_uri
from hermes_state_pidns import holder_pid_checkable
from hermes_state_health import (
    STORAGE_CORRUPT, mark_storage_corrupt, note_storage_error, storage_corrupt_reason, storage_state,
)
from hermes_state_errors import (
    _DELETED_WAL_GENERATION_MSG, _DISK_IO_ERROR_MARKER, _STATE_DB_CORRUPT_MSG, _STATE_DB_GENERATION_KEY,
    _STATE_DB_REPLACED_MSG, DeletedWalGenerationError, SessionCompressionInProgressError, StateDbCorruptError,
    StateDbReplacedError, _is_no_more_rows, classify_persistence_error, is_malformed_db_error,
    is_malformed_schema_error, is_sqlite_lock_error,
)
from hermes_state_guard import (
    _STATE_DB_GUARD_BYPASS_ENV, _in_test_context, _is_production_state_db, _real_platform_state_root,
    _register_test_instance, _set_last_init_error, get_last_init_error,
)
from hermes_state_readpool import _READ_POOL_MAX, _proc_fd_targets, _read_budget_for
from hermes_state_sessions import SessionSessionsMixin, _cwd_prefix_clause, _delegate_from_json
from hermes_state_fts import SessionFtsSetupMixin, load_fts5_cjk_extension
from hermes_state_portability import SessionPortabilityMixin
from hermes_state_telegram import SessionTelegramTopicsMixin
from hermes_state_profile_repair import SessionProfileRepairMixin
from hermes_state_schema import SessionSchemaMixin, _FTS_TRIGRAM_TRIGGERS
import hermes_state_holders as _state_holders
import hermes_state_lockguard as _lockguard
from hermes_state_lockowners import (
    WAITER_ATTRIBUTION_S, describe_write_lock_holders, ensure_watchdog, hold_committing, hold_ended,
    hold_started, log_write_lock_holders, log_write_lock_waiter,
)
from hermes_state_dbfile import (
    _connect_tracked_db, _fd_is_truly_unlinked, _prepare_connection_retirement,
    _read_sqlite_application_id, _stat_sqlite_sidecar_identity,
    _watched_sqlite_sidecar_paths, has_invalid_sqlite_header_preopen, is_zeroed_state_db, quarantine_cross_process_lock,
    quarantine_invalid_state_db,
    RetiredGenerationCaptureError, capture_retired_wal_generation, refuse_deleted_wal_generation,
    register_live_writer, unregister_live_writer,
)
from hermes_state_messages import SessionMessagesMixin
from hermes_state_prune_rewrite import SessionPruneRewriteMixin
from hermes_state_api_content import SessionApiContentMixin
from hermes_state_coverage import SessionCoverageMixin
from hermes_state_rewind import SessionRewindMixin
from hermes_state_wal import (
    _WAL_INCOMPAT_MARKERS, _apply_macos_checkpoint_barrier, _enforce_macos_synchronous_full, _on_disk_journal_mode,
    apply_database_pragmas, apply_wal_with_fallback, writer_autocheckpoint_enabled,
)
from hermes_state_repair import _claim_repair_attempt, preflight_db_writability, repair_state_db_schema
from hermes_state_titles import SessionTitlesMixin
from hermes_state_prompt_refresh import SessionPromptRefreshMixin
from hermes_state_usage import SessionUsageMixin
from hermes_state_maintenance import SessionMaintenanceMixin
from hermes_state_gateway import SessionGatewayMixin
from hermes_state_compression import SessionCompressionMixin
from hermes_state_search import SessionSearchMixin

try:  # Hard dependency, but tolerate scaffold-phase imports before pip install.
    import psutil
except ImportError:  # pragma: no cover - stripped/scaffold installs only
    psutil = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_MAX_SAFE_MESSAGES = 20_000  # resume/export guard default


def _configured_transcript_limit(key: str, fallback: int = _MAX_SAFE_MESSAGES) -> int:
    """``sessions.<key>`` from config.yaml (lazy import: circular at load), else *fallback*; 0 disables."""
    try:
        from hermes_cli.config import load_config_readonly
        value = (load_config_readonly().get("sessions") or {}).get(key)
        if value is None:
            return fallback
        limit = int(value)
        return limit if limit >= 0 else fallback
    except Exception:
        return fallback


def resolved_max_resume_messages() -> int:
    return _configured_transcript_limit("max_resume_messages")


def resolved_max_export_messages() -> int:
    return _configured_transcript_limit("max_export_messages")


class SessionResumeTooLargeError(ValueError):
    def __init__(
        self, message_count: int, limit: int = _MAX_SAFE_MESSAGES, scope: str = "across its lineage",
    ):
        self.message_count, self.limit = message_count, limit
        self.scope = scope
        super().__init__(
            f"This session is too long to reload safely ({message_count} messages; limit {limit}). "
            "Start a fresh chat and keep a copy with the dashboard Sessions page's Export action or "
            "`hermes sessions export --format md --session-id <id>` (neither is capped), or raise the limit "
            "with `hermes config set sessions.max_resume_messages 0`."
        )


class SessionExportTooLargeError(ValueError):
    def __init__(self, session_id: str, message_count: int, limit: int = _MAX_SAFE_MESSAGES):
        self.session_id, self.message_count, self.limit = session_id, message_count, limit
        # User-facing refusal shared by every in-memory JSON/JSONL export (CLI and console).
        super().__init__(
            f"Session '{session_id}' has more than {limit:,} exportable messages; the JSON/JSONL "
            "backup is built in memory and capped per session. Use the dashboard Sessions page's streaming "
            "Export action, or set sessions.max_export_messages: 0 in config.yaml to disable the guard."
        )


def _compression_lock_holder_process_is_dead(holder: str) -> bool:
    """True only when a ``pid=<n>`` lock holder's local PID is provably gone.
    Reclaim on kernel proof only: unstructured/same-process holders (another
    thread's live lease) and any probe doubt keep the lease until TTL expiry
    (PID reuse must never steal a live lease; a wrongly-kept one self-heals).
    Foreign/unstamped PID namespaces defer to TTL: see ``hermes_state_pidns``."""
    match = re.search(r"(?:^|:)pid=(\d+)(?::|$)", holder or "")
    pid = int(match.group(1)) if match else 0
    if pid <= 0 or pid == os.getpid():
        return False
    if not holder_pid_checkable(holder):
        return False  # foreign / unknown namespace: defer to TTL
    if psutil is not None:
        try:
            return not psutil.pid_exists(pid)  # recycled PIDs read as alive (conservative)
        except Exception:
            return False
    # psutil-less fallback is POSIX-only: on Windows os.kill(pid, 0) maps sig=0 to
    # CTRL_C_EVENT and can kill the target's console group.
    if os.name == "nt":
        return False
    try:
        os.kill(pid, 0)  # windows-footgun: ok — nt early-returns just above
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):  # PermissionError is an OSError: alive but foreign
        return False
    return False


# Billing buckets that aren't a routable provider identity: a session that persisted only
# one of these (never ran /model) falls back to the config default. Shared by
# session_gateway_runtime and tui_gateway.server so they cannot drift.
_BARE_BILLING_PROVIDERS = frozenset({"auto", "custom"})

T = TypeVar("T")

def __getattr__(name: str):
    """Lazy module attributes. ``DEFAULT_DB_PATH`` resolves ``get_hermes_home()`` at ACCESS time, not
    import time: a frozen import-time constant ignores a later ``HERMES_HOME`` redirect (hermetic
    suites opened the production state.db; 2026-07-24 incident). A test ``monkeypatch.setattr`` on the
    module materializes a real global that shadows this, which ``_default_db_path`` honours."""
    if name == "DEFAULT_DB_PATH":
        return get_hermes_home() / "state.db"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Import-time snapshot lets _default_db_path() detect a deliberately re-pointed DEFAULT_DB_PATH
# (a REAL global set by a test monkeypatch; the lazy attribute above creates none).
_IMPORT_DEFAULT_DB_PATH = get_hermes_home() / "state.db"

# Back off from read-only opens after one fails: not per query, but short enough that
# transient fd pressure doesn't strand the read pool.
_READ_OPEN_RETRY_SECONDS = 60.0
# Transient SQLITE_IOERR retry budget for READ-ONLY opens (#100436): a WAL writer's checkpoint/
# reset/frame flush surfaces "disk I/O error" to a concurrent mode=ro reader for a millisecond-
# wide window — the ro connection cannot perform WAL recovery because recovery writes the -shm
# index, which mode=ro refuses. The writer closes the window on its own, so a few short retries
# make the open succeed instead of 500-ing the whole /api/sessions poll (or any other ro opener).
# Deliberately NOT for writable opens: a writer owns the transition, so an IOERR there is a real
# storage/fd problem. A persistent IOERR still exhausts the budget and propagates.
_READ_ONLY_IOERR_RETRY_ATTEMPTS, _READ_ONLY_IOERR_RETRY_BACKOFF_S = 3, 0.05
# SQLite busy handler budget for reads. Under DELETE (rollback-journal) mode a reader needs a SHARED
# lock, which every commit from another process blocks across its journal+db fsyncs; the writer
# connection's 1 s timeout exists for writes (they retry at application level) and starved readers
# into "database is locked" (dashboard 503s, `hermes sessions list` crashes) under a busy gateway.
_READ_BUSY_TIMEOUT_S = 5.0
# A kanban worker's last transcript flush runs after its terminal board call, and the dispatcher reaps a
# worker still alive TERMINAL_WORKER_REAP_GRACE_SECONDS after that call (t_5d2adfad: 180 s patience vs
# a 120 s reap killed finished workers mid-flush). The worker's patience ends this much before the reap,
# leaving room for the final assistant turn between the board call and the flush.
_KANBAN_REAP_MARGIN_S = 30.0


def _transcript_write_patience_s(default_s: float) -> float:
    """*default_s*, or for a kanban worker the reaper's grace less _KANBAN_REAP_MARGIN_S when that is
    shorter, so a slow final write is given up instead of being killed mid-flush."""
    if not (os.environ.get("HERMES_KANBAN_TASK") or "").strip():
        return default_s
    try:
        from hermes_cli.kanban_db_dispatch import TERMINAL_WORKER_REAP_GRACE_SECONDS as grace_s
    except Exception:  # no dispatcher in this install: nothing reaps this worker
        logger.debug("kanban reaper grace unavailable; transcript patience stays %.0fs", default_s, exc_info=True)
        return default_s
    return min(default_s, max(float(grace_s) - _KANBAN_REAP_MARGIN_S, float(grace_s) / 2))


def _default_db_path() -> Path:
    """Default state DB path at CALL time: a re-pointed ``DEFAULT_DB_PATH`` wins, else
    ``get_hermes_home()`` is resolved fresh (a runtime HERMES_HOME redirect works regardless of import)."""
    override = globals().get("DEFAULT_DB_PATH")
    if override is not None and override != _IMPORT_DEFAULT_DB_PATH:
        # A re-pointed module global (the hermetic conftest's per-test pin) is a PROCESS-wide
        # redirect; a context-local profile scope (``_profile_runtime_scope`` on a served turn)
        # is more specific and must still win, or a multiplexed secondary opens the launch
        # profile's state.db (#94590 residue).
        from hermes_constants import get_hermes_home_override
        if not get_hermes_home_override():
            return override
    return get_hermes_home() / "state.db"


# Live-DB guard knobs live HERE (not in hermes_state_guard): the hermetic conftest monkeypatches
# ``hermes_state._STATE_DB_GUARD_BYPASS`` (``@pytest.mark.live_system_guard_bypass`` escape hatch)
# and ``_EXTRA_DENY_ROOTS`` (the pre-sandbox root, so custom-HERMES_HOME deployments are covered).
def _os_account_home() -> Optional[Path]:
    """The OS ACCOUNT's home directory, immune to an in-process ``$HOME`` swap.

    ``$HOME`` is per-process environment state, and redirecting it to a tmpdir
    (``monkeypatch.setenv("HOME", tmp_path)``) is THE hermetic-isolation idiom
    in this repo — 51 test files do it.  The passwd database is a property of
    the UID, so it keeps naming the operator's real home across that redirect.

    That difference is the entire discriminator this guard needs: it is what
    separates "this root is production" from "a test moved ``$HOME`` here".

    Returns ``None`` when ``pwd`` is unavailable (Windows, stripped installs)
    or names a home that does not exist on disk (service accounts with a
    ``/nonexistent`` entry, some container images); callers fall back to
    ``os.path.expanduser`` there, i.e. to the previous behaviour on hosts
    where no better answer exists.  Falling back matters more than being
    clever: an unusable anchor would point the deny-list at a root nothing
    ever resolves to, silently disarming the guard.
    """
    from hermes_state_roots import account_home
    return account_home()


def _deployed_hermes_home_root() -> Optional[Path]:
    """The root ``HERMES_HOME`` names, when it is a real DEPLOYMENT's root.

    Card t_5bfcbf14. :func:`_real_platform_state_root` unconditionally appends
    ``.hermes`` to the account home, but ``hermes_constants.get_default_hermes_root``
    — the resolver that actually PICKS the store — returns ``HERMES_HOME``
    itself when it points outside ``~/.hermes``.  The repo's own container image
    is exactly that shape (``Dockerfile``: ``useradd -u 10000 -m -d /opt/data
    hermes`` + ``ENV HERMES_HOME=/opt/data``), so the live board sits at
    ``/opt/data/kanban.db`` while the deny-list only ever named
    ``/opt/data/.hermes``.  Measured verdict on that host: ALLOWED — the whole
    guard class is structurally unable to fire in the official image, while
    reading green on every developer Mac where ``$HOME/.hermes`` genuinely IS
    the root.

    The deny-list must therefore agree with the resolver.  It cannot simply
    trust ``HERMES_HOME``, though: redirecting it to a tmpdir is the hermetic
    isolation idiom (766 test files), and classifying that as production is the
    t_c64b9d44 false positive — a guard that fires on the standard idiom gets
    disarmed globally, which is how the previous two mitigations died.

    The discriminator is the OS ACCOUNT home, the same one
    :func:`_os_account_home` already provides and the same one a test cannot
    move.  It is matched EXACTLY, not by containment: a real deployment
    declares either the account home itself (``/opt/data`` IS uid 10000's
    passwd ``pw_dir`` in the image) or a profile directly under it
    (``<account>/profiles/<name>``, the Docker profile layout
    ``get_default_hermes_root`` walks up).  A hermetic root is a tmpdir, and a
    tmpdir is never the passwd entry.

    Containment (``account in root.parents``) was tried first and is WRONG: it
    promotes ``~/.hermes/hermes-agent/<worktree>`` and any tmpdir that happens
    to sit under the account home to "a production root", and a mutation run
    showed the false-positive tests then pass only by accident of where
    ``--basetemp`` was placed.  Exact equality has no such dependence.

    Returns ``None`` when ``HERMES_HOME`` is unset, when the account home is
    unknowable (Windows, stripped installs, a container UID with no passwd
    entry), or when the declared root is neither of the two accepted shapes —
    every one of which leaves the previous behaviour exactly as it was.

    Deliberately reimplemented here rather than imported: ``hermes_state``
    avoids ``hermes_constants`` because tests monkeypatch it (and
    ``Path.home``), and a guard that resolves through a patched callable
    misidentifies the patcher's own tmpdir as production.
    """
    from hermes_state_roots import deployed_root
    return deployed_root(_os_account_home())


_STATE_DB_GUARD_BYPASS = False
_STATE_DB_GUARD_EXTRA_DENY_ROOTS: tuple[Path, ...] = ()


def _production_state_roots() -> list[Path]:
    """Every root whose state DB a test-context process must never open (fork).

    Shared by :func:`_ensure_test_isolation`, ``hermes_cli.kanban_db._production_kanban_roots``
    and ``plugins/blackbox/store.py`` so the three guards agree on one deny-list.
    """
    roots: list[Path] = []
    real_root = _real_platform_state_root()
    if real_root is not None:
        roots.append(real_root)
    deployed_root = _deployed_hermes_home_root()
    if deployed_root is not None and deployed_root not in roots:
        roots.append(deployed_root)
    for extra in _STATE_DB_GUARD_EXTRA_DENY_ROOTS:
        try:
            resolved_extra = Path(extra).expanduser().resolve()
        except Exception:
            continue
        if resolved_extra not in roots:
            roots.append(resolved_extra)
    return roots


def _ensure_test_isolation(db_path: Path) -> None:
    """Raise before any connection/mkdir/pragma/byte probe when a pytest-context process
    (env OR ancestry) resolves a production DB.

    Env alone is not enough: a child spawned with a rebuilt environment loses ``PYTEST_*`` and
    ``HERMES_HOME`` together, which is precisely the state in which it writes to production (#82770).
    """
    if _STATE_DB_GUARD_BYPASS or os.environ.get(_STATE_DB_GUARD_BYPASS_ENV) or not _in_test_context():
        return
    try:
        resolved = Path(db_path).expanduser().resolve()
    except Exception:
        return
    # Fork: the deployed `~/.hermes` (or custom HERMES_HOME) root is a production root too, even
    # when the sandboxed HOME hides the platform root (2026-07-24 WAL-storm incident).
    for root in _production_state_roots():
        if _is_production_state_db(resolved, root):
            raise RuntimeError(
                "live-system guard: test attempted to open production "
                f"state.db at {resolved} (under real Hermes root {root}). "
                "Tests must run against a temporary HERMES_HOME — pass an "
                "explicit tmp db_path or let the hermetic conftest redirect "
                "HERMES_HOME. If this test genuinely needs the live database, mark it with "
                "@pytest.mark.live_system_guard_bypass — or, for a spawned "
                f"child process, export {_STATE_DB_GUARD_BYPASS_ENV}=1 in "
                "its environment."
            )


def _secure_state_db_files(db_path: Path, *, create_main: bool = False) -> None:
    """Create/tighten a writable state database and its sidecars to 0600.

    SQLite otherwise creates ``state.db``, ``-wal``, and ``-shm`` according to
    the process umask (commonly 0644 under 0022). Read-only SessionDB
    attachments never call this helper and remain observational.

    Existing files are tightened with ``chmod(2)`` on the path: opening the
    file and closing that descriptor would drop every POSIX ``fcntl`` lock the
    process holds on its inode — including the locks of an already-open SQLite
    connection to the same database. A lock-losing close in one process lets a
    sibling's connection take the shared-memory DMS exclusively at its own
    close, checkpoint, and unlink the sidecars while long-lived holders
    (gateway, desktop ``hermes serve``) keep using the deleted inodes.
    """
    if os.name == "nt":
        return

    main_path = db_path
    if create_main:
        # O_EXCL: only a brand-new inode gets a descriptor. Opening an existing
        # file here and closing it would drop this process's POSIX locks on it.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = os.open(main_path, flags, 0o600)
        except FileExistsError:
            pass
        except IsADirectoryError:
            # Not a database file at all; sqlite3.connect() raises the
            # canonical error for this, and a directory leaks no row data.
            return
        else:
            os.close(fd)

    for path in (
        main_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        # fchmod on an fd of a pre-existing file cannot be used here: close(fd)
        # would release this process's POSIX locks on that inode, stripping the
        # locks of any live SQLite connection to the same database. chmod(2)
        # never opens the file, so it leaves the lock state untouched.
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            # Refuse a planted symlink exactly like O_NOFOLLOW would.
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        os.chmod(path, 0o600)


# Openings of the background-review harness prompts (agent/background_review.py).
_REVIEW_HARNESS_PREFIXES = (
    "Review the conversation above and update the skill library",
    "Review the conversation above and consider saving to memory",
)


def _is_background_review_harness_message(msg: dict[str, Any]) -> bool:
    """Persisted harness prompt (older builds wrote the forked curator's turns
    into real sessions; replaying them hijacks the session)."""
    if not isinstance(msg, dict) or msg.get("role") not in {"user", "system"}:
        return False
    content = msg.get("content")
    return isinstance(content, str) and content.lstrip().startswith(_REVIEW_HARNESS_PREFIXES)


def _strip_background_review_harness(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop harness messages and the curator-mode assistant reply that immediately followed each."""
    if not messages:
        return messages
    out: list[dict[str, Any]] = []
    skip_next_assistant = False
    previous_was_harness = False
    for msg in messages:
        if _is_background_review_harness_message(msg):
            # A consecutive harness prompt occupies the preceding prompt's
            # immediate reply slot, so it must not arm another assistant skip.
            skip_next_assistant = not previous_was_harness
            previous_was_harness = True
            continue
        if skip_next_assistant:
            skip_next_assistant = False
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                previous_was_harness = False
                continue  # the curator-mode reply to the harness prompt
        previous_was_harness = False
        out.append(msg)
    return out


# Matches a bare protocol/tool-name marker such as "[memory]" or "[skill_manage]".
_STALE_TOOL_CALL_MARKER_RE = re.compile(r"^\[[A-Za-z_][A-Za-z0-9_.-]*\]$")


def _is_stale_tool_call_marker_message(msg: dict[str, Any]) -> bool:
    """Assistant tool-call turn whose content is a bare ``[marker]`` (an older
    conversation_loop persisted a local template's marker as the final response)."""
    if not isinstance(msg, dict) or msg.get("role") != "assistant" or not msg.get("tool_calls"):
        return False
    content = msg.get("content")
    return isinstance(content, str) and bool(_STALE_TOOL_CALL_MARKER_RE.fullmatch(content.strip()))


def _strip_stale_tool_call_markers(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blank stale ``[marker]`` assistant content (replaying it teaches the model
    to keep emitting it); tool_call/result pairing stays intact."""
    repaired = 0
    for msg in filter(_is_stale_tool_call_marker_message, messages):
        msg["content"] = ""
        repaired += 1
    if repaired:
        logger.info(
            "Cleared %d stale tool-call marker message(s) while restoring session (#78148)", repaired,
        )
    return messages


_SESSION_DB_CONSEQUENCE = "Sessions will not be saved until this is fixed."
_NETWORK_DRIVE_HINT = " If the database lives on a network drive, move it to a local disk."
_NETWORK_DRIVE_GLOSS = "the session database could not be opened; it may be on a network or unsupported drive"
_NETWORK_DRIVE_ACTION = (
    "Move it to a local disk (`hermes {profile_arg}doctor` shows where it is), then start Hermes again."
)


_WRITE_PLUMBING_FRAMES = frozenset({
    "_execute_write", "_execute_transcript_write", "_write_sql", "_write_rowcount", "_attempt", "_do", "wrapped",
})


def _write_caller_name() -> str:
    """Name of the SessionDB method that opened this write transaction (for the lock-holder ledger).
    Diagnostic only: an audit hook that denies frame access (test_handle_diagnostics_unavailable_does_not_block_database)
    must never block the write, so any failure here is "write"."""
    frame = None
    try:
        frame = sys._getframe(2)
        for _ in range(6):
            if frame is None:
                break
            if frame.f_code.co_name not in _WRITE_PLUMBING_FRAMES:
                return frame.f_code.co_name
            frame = frame.f_back
        return "write"
    except Exception:
        return "write"  # ledger attribution must not prevent the write
    finally:
        del frame


def format_session_db_unavailable(
    prefix: str = "Hermes can't open its session history right now",
    *,
    details: bool = False,
) -> str:
    """User-facing one-liner: ``<prefix>: <gloss>. <consequence> <action>[ network hint]``.

    The cause table lives in ``hermes_state_user_copy`` so CLI, gateway and TUI agree. Chat
    surfaces (gateway, TUI) get the one-liner; ``details=True`` (the CLI banner) appends a
    ``Details: <raw cause>`` line for the raw SQLite text. Network filesystems (NFS/SMB/FUSE/ZFS)
    cannot host SQLite's write-ahead log: when the raw cause carries one of those markers the
    message names the network-drive suspicion, because ``hermes doctor --fix`` cannot repair a
    mount — only moving the file can."""
    from hermes_constants import profile_cli_selector

    profile_arg = profile_cli_selector()
    cause = get_last_init_error()
    if not cause:
        return (
            f"{prefix}. {_SESSION_DB_CONSEQUENCE} Run `hermes {profile_arg}doctor` to check the "
            "storage location."
        )
    from hermes_state_user_copy import describe_storage_failure
    failure = describe_storage_failure(cause)
    gloss, action, hint = failure.gloss, failure.action, ""
    if any(m in cause.lower() for m in _WAL_INCOMPAT_MARKERS):
        if failure.cause == "unknown":
            gloss, action = _NETWORK_DRIVE_GLOSS, _NETWORK_DRIVE_ACTION.replace("{profile_arg}", profile_arg)
        else:
            hint = _NETWORK_DRIVE_HINT
    text = f"{prefix}: {gloss}. {_SESSION_DB_CONSEQUENCE} {action}{hint}"
    if details:
        from hermes_state_user_copy import storage_failure_details
        text += f"\nDetails: {storage_failure_details(cause)}"
    return text


# Auto-repair at most once per DB path per process (no repair loops; serialises concurrent
# web_server / gateway opens on the same malformed file).
_repair_attempted_paths: set[str] = set()
_repair_attempt_lock = threading.Lock()
# Cross-process schema-surgery lock timeout (``_repair_attempt_lock`` covers one interpreter
# only); sized for the slowest legitimate holder (VACUUM, multi-GB DB).
_REPAIR_LOCK_TIMEOUT_SECONDS = 120.0
_IS_WINDOWS = sys.platform == "win32"


def _close_time_checkpoint_configurable() -> bool:
    """Whether this runtime can switch off SQLite's close-time checkpoint (Python 3.12+ ``setconfig``)."""
    return (getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None) is not None
            and hasattr(sqlite3.Connection, "setconfig"))


def divert_session_transcript_jsonl(session_id: str, messages) -> Optional[Path]:
    """Append pending messages to HERMES_HOME/sessions/<id>.jsonl (state.db was replaced under a
    live process). Returns the path, or None if nothing to write."""
    sid = str(session_id or "").strip()
    if not sid or not messages:
        return None
    sessions_dir = get_hermes_home() / "sessions"
    make_user_dir(sessions_dir, parents=True, exist_ok=True)
    path = sessions_dir / f"{sid}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        for msg in messages:
            if msg is not None:
                record = msg if isinstance(msg, dict) else {"content": str(msg)}
                handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    return path


# Process-wide shared SessionDB registry: long-lived in-process callers share ONE writer
# connection per resolved path via hermes_state_registry.acquire(); one-shots use SessionDB() + close().
def _foreign_state_db_holders(db_path: Path) -> list[tuple[int, str]]:
    """Compatibility delegate to the state-holder authority."""
    return _state_holders.foreign_state_db_holders(db_path)


# ── Process-wide shared SessionDB registry (#90837) ── lives in hermes_state_registry.py (acquire /
# release / close_all / release_or_close). Long-lived in-process callers (gateway, tui_gateway, cron,
# in-process tools) share ONE writer connection per resolved path via hermes_state_registry.acquire(); CLI
# one-shots, recovery flows, and read-only cross-profile opens use SessionDB() directly with their own close().


# ── Fork-only module helpers (state denorm gate, skew history, rewind invariants) ──
_SKEW_RATIO_SANITY_MAX = 100.0


def _sane_skew_ratio(value: float) -> bool:
    """Whether a persisted ratio is structurally usable (not policy-accepted)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    if f != f or f in (float("inf"), float("-inf")):  # NaN / +-inf
        return False
    return 0.0 < f <= _SKEW_RATIO_SANITY_MAX


def _model_skew_key(provider: str, model: str):
    """Normalize a (provider, model) calibration key, or None if unusable."""
    try:
        p = (provider or "").strip()
        m = (model or "").strip()
    except (AttributeError, TypeError):
        return None
    if not m:
        return None
    return (p, m)


def _effective_last_active_visible_clause(alias: str = "s") -> tuple[str, list[str]]:
    """SQL predicate for rows whose denormalized recency should be non-NULL."""
    return (
        f"(({alias}.parent_session_id IS NULL OR {_BRANCH_CHILD_SQL.format(a=alias)}) "
        f"AND {_delegate_from_json(f'{alias}.model_config')} IS NULL)",
        [],
    )


_EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY = "effective_last_active_backfill_version"


_EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION = "5"


class RewindWouldOrphanError(ValueError):
    """A rewind target would orphan an active tool row (deactivate an
    ``assistant(tool_calls)`` while its ``tool`` result stays active).

    Subclasses ``ValueError`` so existing ``except ValueError`` callers still
    catch it. This is a TRANSIENT, self-healing condition: it fires when a
    concurrent turn is mid-flush (the ``assistant(tool_calls)``→``tool`` pair
    is being written), and clears once the flush completes. Callers should
    report it as retryable ("try again in a moment"), NOT a permanent internal
    error — see the 2026-07-15 false-"Nothing to undo" incident.
    """


class TranscriptInvariantError(ValueError):
    """A transcript rewrite would leave two ACTIVE result rows for one tool call.

    Raised inside the write transaction (so it rolls back) by
    :meth:`SessionDB.archive_and_compact`: the live set it publishes must hold
    at most one ``role='tool'`` row per ``(session_id, tool_call_id)``, or the
    next resume replays the same tool exchange twice. Keys that were ALREADY
    duplicated in the pre-compaction live set (legacy rows, providers that
    reuse index-style ids such as ``terminal:0``) are tolerated — the
    invariant is that a compaction never INTRODUCES a duplicate.
    """



class SessionDB(
    SessionSessionsMixin, SessionFtsSetupMixin, SessionSearchMixin, SessionSchemaMixin,
    SessionPortabilityMixin, SessionTelegramTopicsMixin, SessionCompressionMixin,
    SessionGatewayMixin, SessionMaintenanceMixin, SessionUsageMixin, SessionTitlesMixin,
    SessionMessagesMixin, SessionPruneRewriteMixin, SessionApiContentMixin, SessionCoverageMixin, SessionRewindMixin, SessionProfileRepairMixin,
    SessionPromptRefreshMixin,
):
    """SQLite-backed session storage with FTS5 search; many reader threads, one writer (WAL)."""

    # Only these state-owned producers join automatic stale-open reconciliation; messaging/UI
    # sources have their own lifecycle owners; unknown sources fail closed.
    # See #60609.  `recovered` = placeholders `hermes sessions recover` synthesizes for
    # orphaned messages (no live owner, never stamped ended_at); without it they are immortal.
    _AUTO_PRUNE_STALE_OPEN_SOURCES: tuple[str, ...] = (
        "cli", "cron", "kanban", "acp", "api_server", "subagent", "tool", "recovered",
    )

    # ── Write-contention tuning ──
    # SQLite's deterministic busy handler convoys under many hermes processes: keep its
    # timeout short (1s) and retry with random jitter. Patience is TIME-based (a sibling
    # legitimately holds the lock for seconds: checkpoint at close, VACUUM, recovery, FTS
    # optimize); attempt-counted budgets destroyed turns on a healthy store. Transcript
    # writes (failure aborts the turn) get the long budget; observation-only activity
    # writes sit on the response-critical path and get a sub-second one.
    _WRITE_PATIENCE_S, _TRANSCRIPT_WRITE_PATIENCE_S, _ACTIVITY_WRITE_PATIENCE_S = 20.0, 180.0, 0.5
    # Transcript patience is 180s (t_c54736c9, Apollo ruling): a 4.6 GB state.db at load 160 held the
    # write lock for >60s and stopped live turns. The wait stays loud: one WARNING naming the holder
    # once a transcript write has waited _LOCK_WAIT_WARN_S, then the stop message names it too.
    _LOCK_WAIT_WARN_S = 60.0
    # A live compression lock gets a short wait (compression publishes in seconds), but the lease
    # is a correctness boundary: a writer still locked out afterwards is refused.
    # Observation-only activity heartbeat/label writes (#76354 review S1): these run on (or adjacent to) the
    # response-critical path and must never wait out the full routine patience under contention. Sub-second
    # budget; a skipped write is retried naturally at the next heartbeat window.
    # A live compression lock gets its own, much shorter budget than the write lock. Compression publishes
    # in a couple of seconds, so a brief wait saves the overwhelming majority of concurrent turns (#75083).
    # It deliberately stays short: the lease is a correctness boundary, not just a busy signal (see
    # test_compression_lease_blocks_non_owner_but_allows_owner_flush), so a writer that is still locked out
    # after this budget must still be refused rather than allowed to land a stale turn in a session whose
    # compression is genuinely long-running or wedged.
    _COMPRESSION_BUSY_WAIT_S = 5.0
    _WRITE_RETRY_MIN_S, _WRITE_RETRY_MAX_S = 0.020, 0.150  # fast jitter for the first _SLOW_AFTER_S
    _WRITE_RETRY_SLOW_AFTER_S = 2.0
    _WRITE_RETRY_SLOW_MIN_S, _WRITE_RETRY_SLOW_MAX_S = 0.250, 1.000
    # PASSIVE WAL checkpoint every N successful writes.
    _CHECKPOINT_EVERY_N_WRITES = 50
    # Bounded FTS ``'merge'`` (ms of lock each) instead of ``'optimize'`` (9-18s per index on a 10GB
    # DB, longer than a writer's patience); up to _COMMANDS_PER_PASS per index, stopping on no-progress.
    _FTS_MERGE_EVERY_N_WRITES, _FTS_MERGE_MAX_PAGES_PER_INDEX, _FTS_MERGE_COMMANDS_PER_PASS = 1000, 500, 4
    # Imports cap lower than exports: an import holds one BEGIN IMMEDIATE.
    _IMPORT_MAX_SESSIONS, _IMPORT_MAX_MESSAGES_PER_SESSION, _IMPORT_MAX_TOTAL_MESSAGES = 500, 10_000, 50_000
    _IMPORT_MAX_SESSION_BYTES, _IMPORT_MAX_TOTAL_BYTES = 5 * 1024 * 1024, 25 * 1024 * 1024
    # Accounting workers retire when idle so a bound-method target can't keep an abandoned SessionDB alive.
    _TOKEN_WRITER_IDLE_SECONDS = 30.0

    @staticmethod
    def _store_system_prompt(conn, system_prompt: Optional[str]) -> Optional[str]:
        if system_prompt is None:
            return None
        prompt_hash = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO system_prompts (hash, prompt) VALUES (?, ?)",
            (prompt_hash, system_prompt),
        )
        return prompt_hash

    @staticmethod
    def _delete_unreferenced_system_prompts(conn) -> None:
        conn.execute(
            "DELETE FROM system_prompts WHERE NOT EXISTS ("
            "SELECT 1 FROM sessions WHERE sessions.system_prompt_hash = system_prompts.hash) AND NOT EXISTS ("
            "SELECT 1 FROM sessions WHERE sessions.tool_names = system_prompts.hash)"
        )

    @staticmethod
    def _session_row_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for column in ("system_prompt", "tool_names"):
            if f"_{column}_resolved" in data:
                resolved = data.pop(f"_{column}_resolved")
                if column in data:
                    data[column] = resolved
        # Lift /new vs /branch markers out of model_config so list payloads
        # (which strip that heavy field) can still tell a reset sibling from
        # a genuine fork. Keep this a local helper: tests sometimes replace
        # the SessionDB name with a factory lambda.
        if not (data.get("_reset_from") and data.get("_branched_from")):
            raw = data.get("model_config")
            cfg = None
            if isinstance(raw, str) and raw:
                try:
                    cfg = json.loads(raw)
                except (TypeError, ValueError):
                    cfg = None
            elif isinstance(raw, dict):
                cfg = raw
            if isinstance(cfg, dict):
                if not data.get("_reset_from"):
                    value = cfg.get("_reset_from")
                    if isinstance(value, str) and value.strip():
                        data["_reset_from"] = value.strip()
                if not data.get("_branched_from"):
                    value = cfg.get("_branched_from")
                    if isinstance(value, str) and value.strip():
                        data["_branched_from"] = value.strip()
        return data

    @staticmethod
    def _close_connection_quietly(conn: Optional[sqlite3.Connection]) -> None:
        """Close a partially initialized connection without masking its error."""
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            logger.debug("Could not close a SessionDB connection", exc_info=True)

    def _close_conn_logged(self, conn, label: str) -> None:
        """Close *conn*; a failing close leaks a tracked fd: logged at WARNING, never swallowed."""
        try:
            conn.close()
        except Exception as exc:
            logger.warning("%s close failed for %s: %s", label, self.db_path, exc)

    def __init__(self, db_path: Path | None = None, read_only: bool = False):
        self.db_path = db_path or _default_db_path()
        _ensure_test_isolation(self.db_path)  # before any connection/pragma/mkdir
        self.read_only = read_only
        # Keep only the opening call site, never a frame (which pins caller locals).
        self._creation_site = "unknown"
        caller = None
        try:
            caller = sys._getframe(1)
            self._creation_site = (
                f"{caller.f_globals.get('__name__', '?')}.{caller.f_code.co_name}:{caller.f_lineno}"
            )
        except Exception:
            pass  # Diagnostic metadata must not prevent opening the database.
        finally:
            del caller
        self._lock = threading.Lock()
        # Read-path split (WAL only): reads borrow from a BOUNDED read-only pool so they
        # never queue behind writer flushes on self._lock (see _read_ctx); unbounded
        # per-thread connections pinned fds for the process lifetime and hit EMFILE.
        self._read_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=_READ_POOL_MAX)
        # Permits bound PEAK descriptors (the pool bounds only the idle set), shared per
        # DATABASE PATH; acquired non-blocking so a permitless reader degrades to the writer lock.
        # One permit per live read connection, held from before the open in _get_read_conn() until after the
        # close in _close_read_conn(). See _READ_POOL_MAX. Acquired non-blocking on purpose: a reader that
        # cannot get a permit must degrade to the writer lock, not queue here — blocking would convert fd
        # exhaustion into a stall, which is the same outage with a different stack trace. Permits are shared
        # per DATABASE PATH, not per instance: the descriptors they ration belong to the file, and one
        # process holds several SessionDB objects on the same state.db (#98573). See _PathReadBudget.
        self._read_budget = _read_budget_for(self.db_path)
        self._read_permits = self._read_budget.permits
        self._read_conns_lock = threading.Lock()
        # Set when close() begins; an in-flight reader then closes its own connection
        # instead of re-populating a pool nobody will drain again.
        self._read_conns_closed = False
        # Read-open failure backoff is a TIMESTAMP, not a sticky bool: the likeliest trigger
        # is transient EMFILE, and a permanent flag would demote every reader forever.
        self._read_open_failed_at = 0.0
        self._wal_active, self._write_count = False, 0
        # A kanban worker's transcript writes give up before the dispatcher's reaper kills it (t_bd57a584).
        self._TRANSCRIPT_WRITE_PATIENCE_S = _transcript_write_patience_s(self._TRANSCRIPT_WRITE_PATIENCE_S)
        # Periodic PASSIVE checkpoint runs on its OWN connection, off self._lock, in one background thread
        # (single-flight via _ckpt_lock; lock order _ckpt_lock -> _lock). Measured 2026-10-25 on the live
        # gateway: run under self._lock it held every writer for >=42 s on a 6.25 GB state.db.
        self._ckpt_conn: Optional[sqlite3.Connection] = None
        self._ckpt_lock = threading.Lock()
        self._ckpt_thread: Optional[threading.Thread] = None
        self._retired_ckpt_conn: Optional[sqlite3.Connection] = None  # kept open with a retired handle
        # File identity of the opened state.db, compared on every write so an out-of-band
        # replace cannot limp through in-place surgery (inode: mv/new-file; application_id: cp).
        self._db_file_identity: Optional[tuple] = None
        self._db_file_application_id: int = 0
        self._db_sidecar_identity: dict[str, tuple] = {}
        self._db_replaced = self._db_wal_generation_lost = False
        # Durable capture of a lost WAL generation (see _capture_retired_generation): once per handle.
        self._retired_generation_capture: Optional[Path] = None
        self._retired_capture_lock = threading.Lock()
        self._retire_connection: Optional[Callable[[Any], None]] = None
        self._connection_pinned = False  # one unmatched C reference taken at most once per handle
        self._wal_lock_guard: dict = {}  # hermes_state_lockguard.hold() record, see _open_writer
        self._db_corrupt, self._db_corrupt_reason = False, ""  # sticky quarantine (StateDbCorruptError)
        self._fts_usermerge_floor_applied = False  # one-shot usermerge-floor write guard
        self._fts_enabled = self._fts_stale = self._trigram_available = False
        # _fts_cjk_loaded: tokenizer on the writer connection; _fts_cjk_available: messages_fts_cjk
        # is queryable AND not marked stale.
        self._fts_cjk_loaded = self._fts_cjk_available = self._fts_unavailable_warned = False
        self._trigram_unavailable_warned = False
        self._conn = None
        # Async token accounting; distinct from self._lock so enqueue/flush never contends with writes.
        self._token_queue: deque = deque()
        self._token_queue_cond = threading.Condition(threading.Lock())
        self._token_writer_thread: Optional[threading.Thread] = None
        self._token_writer_stop = self._token_writer_busy = False
        self._token_atexit_hook: Optional[Callable[[], None]] = None
        # Opened via hermes_state_registry.acquire(): close() releases a refcount instead.
        # Set True when this instance is opened via hermes_state_registry.acquire(). Makes close() a no-op so the
        # registry (not individual callers) controls the connection lifecycle (#90837).
        self._shared_registry_owned = False
        initialization_complete = False
        try:
            if read_only:
                self._open_read_only()
            else:
                # Where SQLite's close-time checkpoint cannot be switched off, a lost-generation handle
                # is retired unclosed (see close()). Resolve that capability before opening a writer:
                # late cleanup must not import ctypes or look up it in a cleared module dictionary.
                if not _close_time_checkpoint_configurable():
                    self._retire_connection = _prepare_connection_retirement()
                self._open_writer()
            self._record_db_file_identity()
            initialization_complete = True
        except Exception as exc:
            # Surface WHY via /resume and friends; callers keep their ``_session_db = None`` path.
            _set_last_init_error(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            if not initialization_complete:
                conn, self._conn = self._conn, None
                self._close_connection_quietly(conn)
            else:
                # Only a successfully opened handle owns a writer connection. Failed
                # construction must not leave a diagnostic member behind.
                self._read_budget.register(self)
                if not self.read_only:
                    # t_69e10010: the open-path deleted-WAL refusal reads live writers' recorded
                    # sidecar generations from this registry instead of scanning the fd table.
                    register_live_writer(self)
                # Test-isolation runs only (gated inside the helper): register
                # for the suite-level leak sweep in tests/conftest.py.
                _register_test_instance(self)

    def _open_writer(self) -> None:
        """Writable open: preflight, zero-byte quarantine, connect + schema (one in-place repair of a
        malformed sqlite_master), generation stamp."""
        # Never materialize a deleted/archived named profile's home: a multiplexer or Desktop backend
        # still holding the profile's route would otherwise re-scaffold it on the next turn (#94590).
        mkdir_under_hermes_home(self.db_path.parent)
        try:
            # Serialize zero-byte check, quarantine, connect and schema commit so concurrent
            # openers don't race the absent-path -> schema-commit window.
            if not self.db_path.exists() or has_invalid_sqlite_header_preopen(self.db_path):
                # The directory must be writable before the lock file can be created in it; the
                # directory never vanishes mid-quarantine, so checking it unlocked is race-free.
                preflight_db_writability(self.db_path, db_label="state.db", directory_only=True)
                with quarantine_cross_process_lock(self.db_path) as lock_acquired:
                    if not lock_acquired:
                        logger.warning(
                            "startup quarantine lock for %s not acquired within 5s; proceeding",
                            self.db_path,
                        )
                    # Preflight under the lock: unlocked, it can list state.db just before a
                    # concurrent opener renames it aside, and os.access on the vanished path
                    # then reports a writable DB as "read-only for this user".
                    preflight_db_writability(self.db_path, db_label="state.db")
                    self._handle_quarantine_if_invalid(already_locked=lock_acquired)
                    self._connect_and_init_with_lock_patience()
            else:
                # Read-only file/sidecar preflight BEFORE the first connection: an actionable message
                # instead of an opaque "attempt to write a readonly database" from inside _init_schema.
                preflight_db_writability(self.db_path, db_label="state.db")
                self._handle_quarantine_if_invalid(already_locked=False)
                self._connect_and_init_with_lock_patience()
        except sqlite3.DatabaseError as exc:
            # A malformed schema fails on the very first statement (before _init_schema), so the
            # FTS-rebuild layer never sees it: repair sqlite_master in place (backup first), reopen once.
            if not is_malformed_schema_error(exc) or not _claim_repair_attempt(self.db_path):
                raise
            logger.error(
                "state.db schema is malformed (%s) — attempting automatic "
                "repair (a backup copy is made first).", exc,
            )
            self._close_connection_quietly(self._conn)
            if not repair_state_db_schema(self.db_path).get("repaired"):
                raise
            self._connect_and_init_with_lock_patience()
        # FTS optimization is OPT-IN (`hermes db optimize`); no background worker races session lifecycle.
        self._ensure_db_file_generation()
        if self._wal_active:
            # OFD copies of the two POSIX locks that keep a sibling's close from unlinking this WAL
            # generation: any in-process open()/close() of state.db or -shm cancels SQLite's own
            # (howtocorrupt §2.2); these survive it. Lifted in close().
            self._wal_lock_guard = _lockguard.hold(self.db_path)

    def _open_read_only(self) -> None:
        """Read-only attach for cross-profile aggregation: no schema init, NO write
        lock (sidebar polling never contends with that profile's backend); the DB
        must exist. FTS flags are probed with SELECTs only, and the connection is
        closed on ANY probe failure (malformed schema raises DatabaseError) so a
        leaked tracked connection cannot block the forensic backup the writable heal takes next."""
        for attempt in range(_READ_ONLY_IOERR_RETRY_ATTEMPTS + 1):
            try:
                self._conn = conn = self._connect_read_only(timeout=_READ_BUSY_TIMEOUT_S)
                try:
                    apply_database_pragmas(conn, db_label="state.db")
                    cursor = conn.cursor()
                    self._fts_enabled = self._fts_table_probe(cursor, "messages_fts") is True
                    if self._fts_enabled:
                        self._trigram_available = (
                            self._fts_table_probe(cursor, "messages_fts_trigram") is True
                        )
                except BaseException:
                    self._conn = None
                    self._close_connection_quietly(conn)
                    raise
                return
            except sqlite3.OperationalError as ioerr:
                # In-flight WAL checkpoint/reset/frame-flush on the writer side can surface
                # SQLITE_IOERR to a mode=ro reader (it can't do the -shm recovery the read
                # needs). Closes in milliseconds: retry a bounded number of times before
                # classifying the store as failed (#100436; see _READ_ONLY_IOERR_RETRY_ATTEMPTS).
                # A lock is NOT retried here: the connection already waited _READ_BUSY_TIMEOUT_S,
                # and a retry would multiply that wait on blocking callers (TUI, `hermes status`).
                transient = _DISK_IO_ERROR_MARKER in str(ioerr).lower()
                if attempt >= _READ_ONLY_IOERR_RETRY_ATTEMPTS or not transient:
                    raise
                time.sleep(_READ_ONLY_IOERR_RETRY_BACKOFF_S)

    def _connect_read_only(self, timeout: float) -> sqlite3.Connection:
        """``mode=ro`` tracked connection with Row factory. check_same_thread=False: pooled connections
        are borrowed by whichever thread reads next; exclusive ownership is enforced by pool checkout."""
        conn = _connect_tracked_db(
            read_only_db_uri(self.db_path), tracking_path=self.db_path, uri=True,
            check_same_thread=False, timeout=timeout, isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _handle_quarantine_if_invalid(self, already_locked: bool = False) -> None:
        """Quarantine a zero-byte/headerless state.db so a fresh one can open; if quarantine failed,
        raise the clear message instead of opening the zeroed file."""
        if not (self.db_path.exists() and has_invalid_sqlite_header_preopen(self.db_path)):
            return
        try:
            zsize = self.db_path.stat().st_size
        except OSError:
            zsize = -1
        qpath = quarantine_invalid_state_db(self.db_path, already_locked=already_locked)
        where = f"moved aside to {qpath}" if qpath else "left in place (it could not be moved aside)"
        msg = (
            f"state.db was empty or damaged ({zsize} bytes) and has been {where}; Hermes started with a "
            "fresh, empty session database. To bring old sessions back, run "
            f"`hermes sessions recover --source {qpath or self.db_path} --inspect-only`, or restore a "
            "snapshot with `/snapshot list` then `/snapshot restore <id>` (terminal `hermes` chat only)."
        )
        logger.error(msg)
        _set_last_init_error(msg)
        if qpath is None and self.db_path.exists() and has_invalid_sqlite_header_preopen(self.db_path):
            raise sqlite3.DatabaseError(msg)

    def _open_writer_conn(self) -> sqlite3.Connection:
        """Connect + WAL/pragma/tokenizer setup for a writer connection (no schema init). Short timeout:
        jittered application-level retry handles contention, not SQLite's busy handler;
        isolation_level=None: explicit BEGIN IMMEDIATE."""
        conn = _connect_tracked_db(
            str(self.db_path), check_same_thread=False, timeout=1.0, isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            mode = apply_wal_with_fallback(conn, db_label="state.db")
            # "wal" is also the *assumed* mode when the on-disk probe was blocked by a concurrent opener
            # (#86515): the lock-free mode=ro read pool needs a confirmed WAL header, so confirm it here.
            # Unknown -> reads queue on the writer lock (slow but correct) instead of racing SQLITE_BUSY
            # on a file that may really be in rollback-journal mode.
            self._wal_active = mode == "wal" and _on_disk_journal_mode(conn) == "wal"
            # Existing WAL/SHM files may predate the main-file hardening;
            # normalize any sidecars that became visible during WAL setup.
            _secure_state_db_files(self.db_path)
            apply_database_pragmas(conn, db_label="state.db")
            if self._wal_active and not writer_autocheckpoint_enabled():
                # No checkpoint inside COMMIT (it ran under self._lock); _try_wal_checkpoint backfills.
                conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("PRAGMA foreign_keys=ON")
            self._fts_cjk_loaded = load_fts5_cjk_extension(conn)
        except BaseException:
            self._close_connection_quietly(conn)
            raise
        return conn

    def _connect_and_init(self) -> None:
        # Refuse before sqlite3.connect (under the startup lock) so we cannot mint
        # a replacement WAL while a live writer still holds a deleted sidecar inode.
        refuse_deleted_wal_generation(self.db_path)
        # Create/tighten the main database before sqlite3.connect() so a
        # permissive process umask can never expose a fresh profile store.
        _secure_state_db_files(self.db_path, create_main=True)
        self._conn = self._open_writer_conn()
        self._init_schema()

    def _connect_and_init_with_lock_patience(self) -> None:
        """Open + init, waiting out a sibling's write lock with jittered patience:
        _init_schema's DDL runs on a 1s-timeout connection, so a sibling's VACUUM
        or checkpoint used to fail the ENTIRE open and callers disabled
        persistence for the whole run. Non-lock errors propagate immediately."""
        # Lock contention during open: _init_schema's DDL/reconcile statements run on a 1s-timeout
        # connection with no retry, so a sibling process holding the write lock (VACUUM, TRUNCATE checkpoint
        # at close, a long FTS pass from an older still-running install) used to fail the ENTIRE open —
        # callers then disable persistence for the whole run ("Failed to initialize SessionDB ... database
        # is locked", #74478). The store is healthy; wait it out with the same jittered patience the write
        # path uses.
        deadline = time.monotonic() + self._WRITE_PATIENCE_S
        while True:
            try:
                self._connect_and_init()
                return
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock_error(exc):
                    raise
                self._close_connection_quietly(self._conn)
                now = time.monotonic()
                if now >= deadline:
                    log_write_lock_holders(self.db_path, self._WRITE_PATIENCE_S)
                    raise
                jitter = random.uniform(self._WRITE_RETRY_SLOW_MIN_S, self._WRITE_RETRY_SLOW_MAX_S)
                time.sleep(min(jitter, max(deadline - now, 0.001)))

    # ── Read-path split ──

    def _get_read_conn(self) -> Optional[sqlite3.Connection]:
        """Open a fresh read-only connection, or None when unavailable (callers
        return it to self._read_pool). WAL only: WAL readers never block on the
        writer, so reads skip self._lock; under DELETE journal mode (NFS fallback)
        readers hit SQLITE_BUSY storms, so the legacy locked path stays. Autocommit
        reads see everything committed so far (read-your-writes for flush-then-search)."""
        if not self._wal_active or self.read_only:
            return None
        with self._read_conns_lock:
            failed_at = self._read_open_failed_at
            backing_off = failed_at and time.monotonic() - failed_at < _READ_OPEN_RETRY_SECONDS
            if self._read_conns_closed or backing_off:
                return None
        # Permit BEFORE the open: openers race for permits, not descriptors.
        if not self._read_budget.acquire(self):
            logger.debug(
                "read pool at capacity (%d) for %s; serving this read from the "
                "locked writer connection", _READ_POOL_MAX, self.db_path,
            )
            return None
        conn = None  # bound before the try so the handlers can close a half-open one
        try:
            conn = self._connect_read_only(timeout=_READ_BUSY_TIMEOUT_S)
            apply_database_pragmas(conn, db_label="state.db")
            if self._fts_cjk_loaded:  # registers in the connection, not the file: ro is fine
                load_fts5_cjk_extension(conn)
        except BaseException as exc:
            # A half-open connection (open ok, extension load failed) is a live tracked descriptor,
            # the leak shape this pool exists to fix; a stranded permit would shrink the read
            # path by one slot forever. (Not _close_read_conn: callers release their own permit.)
            if conn is not None:
                self._close_conn_logged(conn, "partially-opened read conn")
            self._read_budget.release()
            if not isinstance(exc, sqlite3.Error):
                raise
            with self._read_conns_lock:
                self._read_open_failed_at = time.monotonic()
            logger.debug("read-only connection open failed for %s", self.db_path, exc_info=True)
            return None
        return conn

    def _evict_one_idle_read_conn(self) -> bool:
        """Close one idle pooled connection (a peer on the same file wants its permit); never a live one."""
        try:
            conn = self._read_pool.get_nowait()
        except queue.Empty:
            return False
        self._close_read_conn(conn)
        return True

    def _close_read_conn(self, conn) -> None:
        """Close a pooled read connection and release its permit even when the close fails (withholding
        it would narrow the read path forever). Over-releasing the BoundedSemaphore raises ValueError."""
        try:
            self._close_conn_logged(conn, "read-conn")
        finally:
            self._read_budget.release()

    def _checkout_read_conn(self) -> Optional[sqlite3.Connection]:
        """Borrow a read connection, opening on a miss; None when the read path is unavailable.
        A pool hit costs no permit (the connection already holds one)."""
        if not self._wal_active or self.read_only:
            return None
        try:
            return self._read_pool.get_nowait()
        except queue.Empty:
            return self._get_read_conn()

    @contextmanager
    def _read_ctx(self, *, reopen: bool = True) -> Iterator[sqlite3.Connection]:
        """Yield a connection for read-only statements: a pooled read-only
        connection with NO lock under WAL; otherwise (non-WAL, open failure,
        ceiling reached) the writer connection under self._lock — deliberate
        degradation: slower beats EMFILE, which the supervisor cannot see.
        ``reopen=False``: a read after ``close()`` raises instead of reopening the
        writer (an optional reader must not hold a home that is being deleted)."""
        conn = self._checkout_read_conn()
        if conn is not None:
            try:
                yield conn
            finally:
                returned = False
                with self._read_conns_lock:
                    if not self._read_conns_closed:
                        try:
                            self._read_pool.put_nowait(conn)
                            returned = True
                        except queue.Full:
                            pass
                if not returned:
                    # close() drained the pool (or queue.Full: unreachable while
                    # permits == maxsize, load-bearing if they drift): surplus.
                    self._close_read_conn(conn)
            return
        with self._lock:
            if self._conn is None:  # close() raced a still-unwinding reader
                if not reopen:
                    raise sqlite3.ProgrammingError(f"SessionDB for {self.db_path} is closed")
                self._reopen_after_close_locked(context="read")
            conn = cast(sqlite3.Connection, self._conn)
            if self._wal_active or self.read_only:  # WAL: no SHARED-lock wait; ro: opened with the read budget
                yield conn
                return
            # DELETE-mode writer connection: wait out a sibling's commit like a pooled reader would.
            previous_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            conn.execute(f"PRAGMA busy_timeout={int(_READ_BUSY_TIMEOUT_S * 1000)}")
            try:
                yield conn
            finally:
                with suppress(sqlite3.Error):
                    conn.execute(f"PRAGMA busy_timeout={int(previous_ms)}")

    def _reopen_after_close_locked(self, context: str = "write") -> None:
        """Reopen the writer after ``close()`` raced a live caller (a teardown owner
        set ``_conn = None`` while a worker still had a transcript flush to land).
        Loud (WARNING) and bounded (only after an explicit close()). Caller holds
        ``self._lock``. No _init_schema: no DDL races with siblings during teardown."""
        if self.read_only:
            raise sqlite3.ProgrammingError(
                f"SessionDB for {self.db_path} was closed (read-only handle); "
                f"cannot serve a {context} after close()"
            )
        # A reopen resolves the PATH again: a replaced file would be written through stale WAL/shm
        # assumptions; a quarantined handle must never hand a fresh connection to a damaged file.
        if self._db_corrupt and not (self._db_replaced or self._db_file_was_replaced()):
            raise self._corrupt_error(
                f"state.db connection for {self.db_path} is quarantined after "
                f"structural corruption; refusing to reopen for a {context} "
                "after close(). "
            )
        self._halt_if_db_generation_changed()
        logger.warning(
            "state.db connection for %s was closed while a %s was still in "
            "flight — reopening (teardown/worker race, #94736)", self.db_path, context,
        )
        try:
            self._conn = self._open_writer_conn()
        except Exception as exc:
            raise sqlite3.OperationalError(
                f"state.db connection was closed while a {context} was still "
                f"in flight (a session-teardown path called close() before "
                f"this worker finished — #94736) and the automatic reopen failed: {exc}"
            ) from exc
        if self._wal_active:  # a reopened writer is a live generation holder like the first open
            self._wal_lock_guard = _lockguard.hold(self.db_path)

    def _writer_wait_timer(self):
        """Waiter-side attribution for the in-process writer lock (t_7fe48f0b): when ``self._lock`` is
        already held, arm a daemon timer that logs the ledger's current holder once if this writer has
        not entered ``with self._lock`` within WAITER_ATTRIBUTION_S. The lock itself is still taken by the
        caller's plain ``with self._lock`` (same acquire, same blocking); the caller cancels the timer
        as its first statement inside the lock. Uncontended writes start no thread. Never raises."""
        try:
            locked = getattr(self._lock, "locked", None)
            if not callable(locked) or not locked():
                return None
            t0, db_path = time.monotonic(), self.db_path
            timer = threading.Timer(
                WAITER_ATTRIBUTION_S,
                lambda: log_write_lock_waiter(db_path, time.monotonic() - t0, lock="writer"),
            )
            timer.daemon = True
            timer.name = "state-db-writer-waiter"
            timer.start()
            return timer
        except Exception:
            return None

    def _execute_write(
        self, fn: Callable[[sqlite3.Connection], T], patience_s: Optional[float] = None,
        *, timings: Optional[dict] = None,
    ) -> T:
        """Run *fn(conn)* inside BEGIN IMMEDIATE with jittered lock retry; commit
        is handled here (callers must not commit). Returns *fn*'s result.
        BEGIN IMMEDIATE takes the WAL write lock up front so contention surfaces
        immediately; on locked/busy the Python lock is released, a jitter slept,
        and the WHOLE callback retried — *fn* must stay idempotent under retry."""
        if patience_s is None:
            patience_s = self._WRITE_PATIENCE_S
        deadline = time.monotonic() + patience_s
        write_started = time.monotonic() if timings is not None else None
        compression_deadline: Optional[float] = None  # set on the first compression-busy collision
        # One retry for SQLITE_IOERR raised by BEGIN IMMEDIATE itself (callback not run: nothing
        # replayed). Once fn has started, an IOERR leaves settlement unknown and must propagate.
        # The callback has not run at that point, so there is no durable effect to replay and the retry is
        # exactly-once safe (#99502's contract). Once the callback starts, an IOERR leaves the write's
        # settlement unknown and must propagate — this helper owns non-idempotent transcript/counter
        # mutations, not just idempotent UPSERTs.
        ioerr_begin_retried = False
        lock_wait_warned = False
        waiter_attributed = False  # one waiter-side holder line per write (t_7fe48f0b)
        while True:
            self._raise_if_db_corrupt(storage=True)
            # NOTE: the replaced/generation live probe runs INSIDE the lock below,
            # not here. close() mutates _conn and _db_sidecar_identity under that
            # same lock, ending the WAL generation (SQLite unlinks the -wal/-shm
            # sidecars on a clean close). A lock-free probe that races close() can
            # observe the mid-teardown state — sidecars already unlinked while
            # _db_sidecar_identity is not yet cleared — and misclassify this
            # process's OWN clean close as an externally deleted generation,
            # raising a sticky DeletedWalGenerationError that permanently refuses
            # later writes (#105567). Inside the lock the probe only ever sees the
            # stable post-close state (identity cleared → adopt / reopen path).
            fn_started = False
            # Outside both locks: a watchdog (re)start is a GIL handoff that took ~1 s under load
            # inside BEGIN IMMEDIATE, stalling every other writer (t_6e1c17e7).
            ensure_watchdog()
            try:
                waiter_timer = self._writer_wait_timer()
                with self._lock:
                    if waiter_timer is not None:
                        waiter_timer.cancel()
                    self._raise_if_db_replaced()
                    if self._conn is None:  # close() raced this writer
                        self._reopen_after_close_locked(context="write")
                    hold = None
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        # Inside the rollback try: nothing between BEGIN and fn may leave the
                        # transaction open (hold_started never raises; this is the backstop).
                        hold = hold_started(self.db_path, _write_caller_name())  # holder-side lock ledger
                        fn_started = True
                        if timings is not None:
                            exec_started = time.monotonic()
                            timings["wait_s"] = exec_started - write_started
                        result = fn(self._conn)
                        hold_committing(hold)  # a long hold then says callback vs commit I/O
                        if timings is not None:
                            commit_started = time.monotonic()
                            timings["exec_s"] = commit_started - exec_started
                        self._conn.commit()
                        if timings is not None:
                            timings["commit_s"] = time.monotonic() - commit_started
                    except BaseException:
                        try:
                            self._conn.rollback()
                        except Exception:
                            pass
                        raise
                    finally:
                        hold_ended(hold)
                # Success — periodic best-effort checkpoint + FTS merge.
                self._write_count += 1
                if self._write_count % self._CHECKPOINT_EVERY_N_WRITES == 0:
                    self._kick_wal_checkpoint()
                if self._write_count % self._FTS_MERGE_EVERY_N_WRITES == 0:
                    self._try_incremental_merge_fts()
                return result
            except SessionCompressionInProgressError:
                # Transient (see _COMPRESSION_BUSY_WAIT_S): a steer landing mid-compression must not abort.
                # A live foreign compression lock is transient: the compressor publishes in a couple of
                # seconds. Without any wait, a steer that lands mid-compression aborts the user's turn as
                # session_persistence_failed and sends the operator hunting disk space that was never the
                # problem (#75083). The budget is _COMPRESSION_BUSY_WAIT_S, not the write-lock patience: the
                # lease is a correctness boundary, so a writer still locked out after a short wait must be
                # refused rather than left to land a stale turn once a long-running or wedged compression
                # finally lets go.
                if compression_deadline is None:
                    compression_deadline = min(time.monotonic() + self._COMPRESSION_BUSY_WAIT_S, deadline)
                if self._sleep_before_write_retry(
                    compression_deadline, self._COMPRESSION_BUSY_WAIT_S
                ):
                    continue
                raise
            except SystemError as exc:
                # CPython's sqlite3 layer raises a bare SystemError
                # ("<Connection> returned NULL without setting an exception")
                # when a statement on the shared writer connection races a
                # statement another thread is running on the SAME connection
                # object (check_same_thread=False makes this reachable; an
                # unlocked reader on self._conn was the 2026-08-20 incident).
                # It is transient — the identical write succeeds on retry —
                # but it is NOT a sqlite3.Error, so without this handler it
                # escaped the whole retry net and destroyed the user's turn
                # as session_persistence_failed. Retry like locked/busy;
                # patience exhaustion still propagates.
                if "returned null without setting an exception" in str(exc).lower() \
                        and self._sleep_before_write_retry(deadline, patience_s):
                    logger.warning(
                        "Transient sqlite3 SystemError on the shared writer "
                        "connection (cross-thread statement race); retrying: %s",
                        exc,
                    )
                    continue
                raise
            except sqlite3.Error as exc:
                # 'no more rows' is a transient engine error on contended WAL appends (some builds
                # raise it as InterfaceError, a sibling of DatabaseError): retry like locked/busy.
                if _is_no_more_rows(exc) and self._sleep_before_write_retry(deadline, patience_s):
                    continue
                err_msg = str(exc).lower()
                if isinstance(exc, sqlite3.OperationalError):
                    if is_sqlite_lock_error(exc):
                        waited = time.monotonic() - (deadline - patience_s)
                        if not waiter_attributed and waited >= WAITER_ATTRIBUTION_S:
                            waiter_attributed = True
                            log_write_lock_waiter(self.db_path, waited, lock="sqlite")
                        if not lock_wait_warned and patience_s > self._LOCK_WAIT_WARN_S and waited >= self._LOCK_WAIT_WARN_S:
                            lock_wait_warned = True
                            logger.warning(
                                "state.db write lock still busy after %.0fs; retrying for up to %.0fs more: %s",
                                waited, max(deadline - time.monotonic(), 0.0),
                                describe_write_lock_holders(self.db_path, waited + 5.0))
                        if self._sleep_before_write_retry(deadline, patience_s):
                            continue
                        # Say what actually happened, not disk/permission damage. The holder goes to
                        # the log, not the message: classify_persistence_error() buckets by phrase and
                        # a holder's argv (a worktree named fix-corrupt-db) would flip the bucket.
                        log_write_lock_holders(self.db_path, patience_s)
                        raise sqlite3.OperationalError(
                            f"database is locked (another Hermes process held the "
                            f"state.db write lock for over {patience_s:.0f}s — "
                            "likely a long maintenance operation such as VACUUM, "
                            "a large WAL checkpoint, or an older pre-update "
                            "process; the database itself is healthy)"
                        ) from exc
                    if (
                        _DISK_IO_ERROR_MARKER in err_msg and not fn_started and not ioerr_begin_retried
                        and self._sleep_before_write_retry(deadline, patience_s)
                    ):
                        # Retry on the SAME connection: close()+reopen would cancel this process's
                        # POSIX locks for every sibling (howtocorrupt §2.2).
                        ioerr_begin_retried = True
                        continue
                    raise  # non-lock error, callback already ran, or patience exhausted
                if isinstance(exc, sqlite3.DatabaseError):
                    # An out-of-band replace surfaces as this same corruption class; in-file repair
                    # on a NEW generation amplifies the damage.
                    if (
                        "not a database" in err_msg or is_malformed_db_error(exc)
                        or self._is_fts_write_corruption_error(exc)
                    ):
                        with self._lock:
                            self._raise_if_db_replaced()
                    # Corrupt FTS shadow tables fail every write via the sync triggers while canonical
                    # rows are intact: detach the derived indexes atomically and retry (never rebuild here).
                    if self._enter_fts_fail_open(exc, deadline=deadline, patience_s=patience_s):
                        continue
                    # What survives both checks is structural damage: quarantine.
                    if self._is_structural_corruption_error(exc):
                        self._halt_db_corrupt(exc)
                raise

    def _write_sql(
        self, sql: str, params: Any = (), *, many: bool = False, patience_s: Optional[float] = None,
    ) -> None:
        """Run one INSERT/UPDATE/DELETE through ``_execute_write``."""
        def _do(conn):
            (conn.executemany if many else conn.execute)(sql, params)
        self._execute_write(_do, patience_s=patience_s)

    def _write_rowcount(self, sql: str, params: Any = (), *, patience_s: Optional[float] = None) -> int:
        """Run one UPDATE/DELETE through ``_execute_write``; return rows changed
        (``SELECT changes()`` when the driver reports None / negative)."""
        def _do(conn):
            rowcount = conn.execute(sql, params).rowcount
            if rowcount is None or rowcount < 0:
                rowcount = conn.execute("SELECT changes()").fetchone()[0]
            return rowcount
        return self._execute_write(_do, patience_s=patience_s)

    def _read_one(self, sql: str, params: Any = ()) -> Optional[sqlite3.Row]:
        """``fetchone()`` of one read-only statement via ``_read_ctx``."""
        return self._read_retrying_ioerr(lambda conn: conn.execute(sql, params).fetchone())

    def _read_all(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        """``fetchall()`` of one read-only statement via ``_read_ctx``."""
        return self._read_retrying_ioerr(lambda conn: conn.execute(sql, params).fetchall())

    def _read_retrying_ioerr(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run an idempotent SELECT through ``_read_ctx``, retrying a transient SQLITE_IOERR.

        A warm ``mode=ro`` pooled reader can hit the same millisecond-wide WAL transition window as a
        read-only OPEN (#100436) when its statement executes or steps: a sibling process's checkpoint /
        WAL reset / frame flush surfaces ``disk I/O error`` because a read-only connection cannot rewrite
        the -shm index (#100871, WSL2 ext4-on-vhdx, multi-process). The window closes on its own, so
        the statement is replayed on the SAME connection within the read-only IOERR budget -- never
        closed and reopened (close() cancels this process's POSIX locks for every sibling connection),
        never quarantined (busy is not broken). A persistent IOERR exhausts the budget and propagates."""
        for attempt in range(_READ_ONLY_IOERR_RETRY_ATTEMPTS + 1):
            try:
                with self._read_ctx() as conn:
                    return fn(conn)
            except sqlite3.OperationalError as exc:
                if attempt >= _READ_ONLY_IOERR_RETRY_ATTEMPTS or _DISK_IO_ERROR_MARKER not in str(exc).lower():
                    note_storage_error(self.db_path, exc)
                    raise
                time.sleep(_READ_ONLY_IOERR_RETRY_BACKOFF_S)
            except sqlite3.DatabaseError as exc:
                # A reader is often the only observer (the sidebar poll on a store nobody is
                # writing to): publish structural damage so the list is not read as empty.
                note_storage_error(self.db_path, exc)
                raise

    def _ensure_db_file_generation(self) -> None:
        """Mint a once-per-file generation stamp (state_meta + application_id). First opener wins (INSERT
        OR IGNORE); application_id is written only while 0 so racers converge. PASSIVE checkpoint only.

        See #45383.
        """
        if self.read_only or self._conn is None:
            return
        token = uuid.uuid4().hex
        try:
            with self._lock:
                # Read first: the stamp is minted once per file, and a no-op INSERT OR IGNORE
                # still takes the write lock — under a sibling's transaction it blocked for the
                # busy timeout and the except below then dropped the token entirely. First
                # opener still wins via INSERT OR IGNORE; racers converge on the re-read.
                row = self._conn.execute(
                    "SELECT value FROM state_meta WHERE key = ?", (_STATE_DB_GENERATION_KEY,),
                ).fetchone()
                if not (row and row[0]):
                    self._conn.execute(
                        "INSERT OR IGNORE INTO state_meta (key, value) VALUES (?, ?)",
                        (_STATE_DB_GENERATION_KEY, token),
                    )
                    row = self._conn.execute(
                        "SELECT value FROM state_meta WHERE key = ?",
                        (_STATE_DB_GENERATION_KEY,),
                    ).fetchone()
                if row and row[0]:
                    token = str(row[0])
                pragma_row = self._conn.execute("PRAGMA application_id").fetchone()
                current = int(pragma_row[0] or 0) if pragma_row else 0
                if current == 0:
                    current = (int(token[:8], 16) & 0x7FFFFFFF) or 1
                    self._conn.execute(f"PRAGMA application_id={current}")
                self._db_file_application_id = current
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass
        except sqlite3.Error as exc:
            logger.debug("state.db generation stamp skipped: %s", exc)

    def _record_db_file_identity(self) -> None:
        """Snapshot inode plus the on-disk generation header when present."""
        self._db_file_identity = _stat_db_file_identity(self.db_path)
        self._db_sidecar_identity = _stat_sqlite_sidecar_identity(self.db_path)
        disk_id = _read_sqlite_application_id(self.db_path)
        if disk_id:
            self._db_file_application_id = disk_id
        elif self._conn is not None and not self._db_file_application_id:
            try:
                pragma_row = self._read_one("PRAGMA application_id")
            except sqlite3.Error:
                pragma_row = None
            if pragma_row and pragma_row[0]:
                self._db_file_application_id = int(pragma_row[0])

    def _db_file_was_replaced(self) -> bool:
        """True when the path no longer names the file this instance opened."""
        recorded = self._db_file_identity
        if recorded is not None and _stat_db_file_identity(self.db_path) != recorded:
            return True
        recorded_app = int(self._db_file_application_id or 0)
        if not recorded_app:
            return False
        # Header 0 = WAL not yet checkpointed, not a replace; a real replacement is nonzero.
        disk_app = _read_sqlite_application_id(self.db_path)
        return bool(disk_app and disk_app != recorded_app)

    def _wal_generation_was_lost(self) -> bool:
        """True when the WAL/SHM generation this handle opened is gone. Recorded
        generation: pure stat (no /proc walk on healthy writes). Empty identity
        (WAL appeared after open, or cleared by a clean close()): probe
        /proc/self/fd for deleted sidecars and adopt the current ones once clean."""
        recorded = self._db_sidecar_identity or {}
        base = os.fspath(self.db_path)
        if recorded:
            return any(
                _stat_db_file_identity(Path(base + suffix)) != ident for suffix, ident in recorded.items()
            )
        if not self._wal_active:  # no sidecar generation to lose; keep /proc off the hot path
            return False
        if sys.platform.startswith("linux"):
            watched = _watched_sqlite_sidecar_paths(self.db_path)
            try:
                for target, fd_path in _proc_fd_targets(os.getpid()):
                    canonical = _state_holders.canonical_sqlite_path(target)
                    if (" (deleted)" in target and canonical in watched
                            and _fd_is_truly_unlinked(fd_path, watched[canonical])):
                        return True
            except OSError:
                return False
        # Probe clean (or unavailable): adopt the current sidecar generation.
        current_identity = _stat_sqlite_sidecar_identity(self.db_path)
        if current_identity:
            self._db_sidecar_identity = current_identity
        return False

    def _halt_if_db_generation_changed(self) -> None:
        """Stop writes (logging once) when the file was replaced or its WAL/SHM generation
        is gone: never run in-file repair on a new generation, never keep committing on a
        split WAL. Both flags are sticky."""
        # A reopen resolves the PATH again — if the file at that path is no longer the one this instance
        # originally opened (out-of-band restore/cp/mv), reconnecting would write into the new generation
        # through stale WAL/shm assumptions (#89332). Refuse instead.
        if self._db_replaced or self._db_file_was_replaced():
            self._db_replaced = True
            self._disable_close_time_checkpoint()
            logger.error(_STATE_DB_REPLACED_MSG)
            raise StateDbReplacedError(_STATE_DB_REPLACED_MSG)
        if self._db_wal_generation_lost or self._wal_generation_was_lost():
            self._db_wal_generation_lost = True
            self._disable_close_time_checkpoint()
            try:
                self._capture_retired_generation("halt")
            except RetiredGenerationCaptureError as exc:
                logger.error(
                    "Could not capture the retired WAL generation of %s at halt: %s. close() retries "
                    "the capture and refuses to settle without it.", self.db_path, exc,
                )
            logger.error(_DELETED_WAL_GENERATION_MSG)
            raise DeletedWalGenerationError(_DELETED_WAL_GENERATION_MSG)

    def _capture_retired_generation(self, trigger: str) -> Path:
        """Durably capture the lost WAL generation this handle still holds open, once per handle.

        The quarantine keeps the retired frames from being checkpointed under wrong page numbers,
        but they live only in an unlinked inode that dies with this process's last descriptor, and
        the canonical DeletedWalGenerationError remediation is to stop the writers. Capturing at the
        first halt (or at close(), whichever sees the loss first) makes "preserve" outlive the
        process. Raises RetiredGenerationCaptureError; nothing is mutated on failure."""
        with self._retired_capture_lock:
            if self._retired_generation_capture is not None:
                return self._retired_generation_capture
            artifact = capture_retired_wal_generation(
                self.db_path, sidecar_identity=dict(self._db_sidecar_identity or {}), trigger=trigger,
            )
            self._retired_generation_capture = artifact
        logger.warning(
            "Captured the retired WAL generation of %s at %s to %s; read its manifest.json before deciding "
            "whether those frames belong on top of the file now at the path.", self.db_path, trigger, artifact,
        )
        return artifact

    def _raise_if_db_replaced(self) -> None:
        """Sticky-flag fast path (no log spam on every write), then the live probe."""
        if self._db_replaced:
            raise StateDbReplacedError(_STATE_DB_REPLACED_MSG)
        if self._db_wal_generation_lost:
            raise DeletedWalGenerationError(_DELETED_WAL_GENERATION_MSG)
        self._halt_if_db_generation_changed()

    @classmethod
    def _is_structural_corruption_error(cls, exc: BaseException) -> bool:
        """Bare SQLITE_CORRUPT/NOTADB with no FTS provenance: canonical B-tree/schema/freelist damage,
        never repairable from the live write path."""
        return (
            isinstance(exc, sqlite3.DatabaseError)
            and not isinstance(exc, StateDbCorruptError)
            and not cls._is_fts_write_corruption_error(exc)
            and classify_persistence_error(exc) == "corrupt"
        )

    def _corrupt_error(self, prefix: str = "") -> StateDbCorruptError:
        """Build the quarantine error for this handle (message assembled once)."""
        return StateDbCorruptError(f"{prefix}{_STATE_DB_CORRUPT_MSG} (cause: {self._db_corrupt_reason})")

    def _halt_db_corrupt(self, exc: BaseException) -> None:
        """Quarantine this handle and raise; never run in-file repair here."""
        self._db_corrupt = True
        self._db_corrupt_reason = str(exc)
        # Publish the profile-level state first: readiness, /api/status and the session list
        # endpoints read it, and every other handle in this process refuses writes on it.
        mark_storage_corrupt(self.db_path, exc)
        # Under the lock: every path here is lock-free (the _execute_write except arm,
        # _raise_if_db_corrupt), and setconfig on the shared writer connection while
        # another thread is mid-statement is the cross-thread race this handle's
        # thread-safety audit exists for (tests/state/test_writer_conn_thread_safety.py).
        with self._lock:
            self._disable_close_time_checkpoint()
        logger.error(
            "state.db %s reported structural corruption outside the FTS "
            "indexes (%s); quarantining this handle: no further writes, no "
            "automatic reopen, no explicit WAL checkpoint at close. Stop the "
            "gateway and run `hermes sessions recover --source %s --inspect-only`.", self.db_path, exc,
            self.db_path,
        )
        err = self._corrupt_error()
        for attr in ("sqlite_errorcode", "sqlite_errorname"):
            if getattr(exc, attr, None) is not None:
                setattr(err, attr, getattr(exc, attr))
        raise err from exc

    def _disable_close_time_checkpoint(self) -> bool:
        """Best-effort SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE (Python 3.12+): sqlite3's
        close() otherwise runs the internal last-connection checkpoint that wrote
        the incident's pages under wrong page numbers (see StateDbCorruptError and
        the generation-loss halts).
        <3.12 has no setconfig, so a lost-generation handle is retired unclosed
        instead (see close()): closing its last descriptor could both run that
        checkpoint and discard committed data present only in an unlinked WAL."""
        flag = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
        conn = self._conn
        setconfig = getattr(conn, "setconfig", None)
        if flag is None or setconfig is None:
            # Same predicate as _close_time_checkpoint_configurable() plus the per-instance
            # getattr: __init__ binds no retirement capability when either half is missing,
            # and close() must agree with that decision or the lost handle would neither
            # setconfig nor pin.
            return False
        try:
            setconfig(flag, True)
        except Exception:
            # No retention capability is bound on this runtime, so close() will let SQLite run the
            # checkpoint over the newer generation: say so where an operator can see it.
            logger.error(
                "Could not disable SQLite's close-time checkpoint on the quarantined handle for %s; "
                "closing it may checkpoint retired frames over the newer generation.",
                self.db_path, exc_info=True,
            )
            return False
        return True

    def _pin_connection(self, conn) -> None:
        """Retain the exact quarantined connection past GC and interpreter teardown (once per handle).

        Takes the connection as a parameter: callers are lock-held close paths, and the
        writer-conn thread-safety audit flags self._conn in functions outside `with self._lock`."""
        if not self._connection_pinned:
            self._retire_connection(conn)
            self._connection_pinned = True

    def _settle_lost_generation_locked(self) -> bool:
        """Capture the retired generation; return whether the handle must be retired unclosed.

        Where SQLite's close-time checkpoint cannot be switched off (no setconfig, Python < 3.12),
        sqlite3_close would write the retired frames over the newer generation, so the exact
        connection is retired unclosed instead. A failed capture leaves the handle open for a retry
        -- but the pin is taken FIRST on such a runtime: every production caller reaches close()
        through hermes_state_registry.release_or_close, which swallows the error, so an interpreter
        exit before the retry must not be able to checkpoint the stale frames either."""
        self._db_wal_generation_lost = True
        retire_without_close = not self._disable_close_time_checkpoint() and self._retire_connection is not None
        try:
            artifact = self._capture_retired_generation("close")
        except RetiredGenerationCaptureError as exc:
            if retire_without_close:
                self._pin_connection(self._conn)
            logger.error(
                "Could not capture the retired WAL generation of %s at close: %s. The handle stays open "
                "and close() retries the capture; those frames are NOT yet preserved.", self.db_path, exc,
            )
            raise
        logger.warning(
            "Skipping the close-time WAL checkpoint for %s: this handle's WAL/SHM generation "
            "was deleted or replaced; the retired generation is captured at %s. Stop the other "
            "writers before reopening and inspect the capture before deciding its disposition.",
            self.db_path, artifact,
        )
        if retire_without_close:
            logger.warning(
                "Retaining the quarantined connection for %s unclosed: this runtime cannot "
                "switch off SQLite's close-time checkpoint.", self.db_path,
            )
        return retire_without_close

    def _raise_if_db_corrupt(self, *, storage: bool = False) -> None:
        if self._db_corrupt:
            raise self._corrupt_error()
        if storage and storage_state(self.db_path) == STORAGE_CORRUPT:
            # Another handle in this process already saw structural damage on this file.
            # Quarantine this one before it touches SQLite; the error type is the same
            # StateDbCorruptError, so every transcript-diversion owner handles it unchanged.
            self._halt_db_corrupt(sqlite3.DatabaseError(
                "database disk image is malformed (reported earlier in this process: "
                f"{storage_corrupt_reason(self.db_path)})"))

    def _sleep_before_write_retry(self, deadline: float, patience_s: float) -> bool:
        """Sleep one jitter interval if the budget allows; True = retry, False = deadline passed. Small
        jitter for the first _WRITE_RETRY_SLOW_AFTER_S, then slow; never overshoots the deadline."""
        now = time.monotonic()
        if now >= deadline:
            return False
        slow = now - (deadline - patience_s) >= self._WRITE_RETRY_SLOW_AFTER_S
        jitter = random.uniform(*(
            (self._WRITE_RETRY_SLOW_MIN_S, self._WRITE_RETRY_SLOW_MAX_S) if slow
            else (self._WRITE_RETRY_MIN_S, self._WRITE_RETRY_MAX_S)
        ))
        time.sleep(min(jitter, max(deadline - now, 0.001)))
        return True

    def _foreign_state_db_holders(self) -> list[tuple[int, str]]:
        """Foreign processes holding this DB or its WAL sidecars (see hermes_state_holders)."""
        return _foreign_state_db_holders(self.db_path)

    def _quarantine_reason(self) -> Optional[str]:
        """Why this handle must not checkpoint or run in-file repair, or None. A corrupted image has
        torn B-trees; a replaced file or a deleted/replaced WAL generation would checkpoint under
        wrong page numbers into the main DB -- the shutdown-time cause of #105670. Precedence note:
        close() evaluates generation loss BEFORE calling this (and skips it entirely when lost —
        a lost generation settles through the capture path, not the quarantine advisory), while
        the halt path checks replaced first."""
        if self._db_corrupt:
            return f"structural corruption ({self._db_corrupt_reason})"
        if self._db_replaced:
            return "a replaced state.db file"
        if self._db_wal_generation_lost:
            return "a deleted WAL generation (split-brain)"
        return None

    def _kick_wal_checkpoint(self) -> None:
        """Start the periodic checkpoint in the background; a checkpoint already running absorbs this
        kick. The writer that hit the interval returns at once instead of waiting out the checkpoint."""
        t = self._ckpt_thread
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=self._try_wal_checkpoint, name="state-db-wal-checkpoint", daemon=True)
        self._ckpt_thread = t
        t.start()

    def _checkpoint_conn_locked(self) -> sqlite3.Connection:
        """The dedicated checkpoint connection (opened once, closed in close()). Caller holds self._lock,
        so its open/close is ordered against the writer's own open/close and the WAL lock guard."""
        if self._ckpt_conn is None:
            conn = _connect_tracked_db(
                self.db_path, tracking_path=self.db_path, check_same_thread=False, timeout=1.0,
                isolation_level=None,
            )
            # Per-connection pragmas: the writer's barrier does not reach the connection that actually
            # checkpoints. Without F_FULLFSYNC a panic after the WAL reset can lose the copied pages (t_e8c62e86).
            _apply_macos_checkpoint_barrier(conn)
            _enforce_macos_synchronous_full(conn)
            self._ckpt_conn = conn
        return self._ckpt_conn

    def _try_wal_checkpoint(self) -> None:
        """Best-effort PASSIVE WAL checkpoint; never raises. PASSIVE never blocks writers;
        TRUNCATE corrupted B-trees on 65K+ page databases under exclusive-lock I/O pressure.

        Previous TRUNCATE strategy caused B-tree corruption on large databases (65K+ pages) due to the
        exclusive-lock I/O pressure from checkpointing thousands of frames at once (issue #45383).

        The PRAGMA runs on a dedicated connection OUTSIDE self._lock: SQLite's PASSIVE mode does not block
        writers, but holding the process-wide Python write lock around it did (every writer queued for the
        whole checkpoint). Only the guard refresh and the connection lookup take self._lock.
        The guard refresh (an fd-table scan) runs only on the checkpoint conn's first use or a new -shm inode.
        """
        if self._quarantine_reason() is not None:
            return
        with self._ckpt_lock:
            try:
                try:  # stat outside _lock: under GIL load one syscall pays a full handoff
                    st = os.stat(f"{self.db_path}-shm")
                    shm_ident = (st.st_dev, st.st_ino)
                except OSError:
                    shm_ident = None
                with self._lock:
                    if self._conn is None or self._db_replaced:
                        return  # closed or replaced underneath the timer: nothing to checkpoint
                    first_use = self._ckpt_conn is None
                    conn = self._checkpoint_conn_locked()
                    guard = self._wal_lock_guard
                    if guard and (first_use or (shm_ident is not None and shm_ident not in guard)):
                        # a -shm minted after open, and/or the checkpoint conn's new fds
                        _lockguard.hold(self.db_path, guard)
                result = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if result and result[1] > 0:
                    logger.debug("WAL checkpoint: %d/%d pages checkpointed", result[2], result[1])
            except Exception as exc:
                logger.warning("WAL checkpoint (PASSIVE) failed: %s", exc)

    def __enter__(self) -> "SessionDB":
        """``with SessionDB(path) as db:`` closes on exit; owners must release deterministically.

        Ownership of a SessionDB should be released explicitly. Historically an instance with a started
        token writer pinned ITSELF (bound-method writer target plus a strong ``atexit`` drain hook), so
        ``__del__`` never ran for exactly the instances that leaked descriptors (#88033). The writer now
        retires after an idle window and the atexit hook holds only a weak reference, so abandoned handles
        are eventually collectible — but "eventually, after the idle window and a GC cycle" is not a release
        policy. Call sites owning a handle are still expected to close it deterministically (see the
        ownership comments in ``run_agent.py`` and ``tui_gateway/methods_session.py``).
        """
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False  # never suppress the caller's exception

    def close(self):
        """Drain queued token deltas, then a PASSIVE checkpoint on writable handles
        (NOT TRUNCATE: a full WAL reset races the gateway's live writer, tearing
        B-tree pages). A registry-shared instance RELEASES one refcount instead.

        Drains queued token deltas first (the background writer needs the connection). Read-only connections
        never request a checkpoint. See #45383.
        When this instance is shared (opened via ``hermes_state_registry.acquire``), ``close()`` RELEASES one
        refcount instead of tearing down the connection: the registry owns the lifecycle and only closes on
        the final release (#90837). This prevents one caller's close from tearing down the writer connection
        that other callers in the same process are still using — while still letting legacy ``close()`` call
        sites return their reference instead of leaking it.
        """
        if self._shared_registry_owned:
            from hermes_state_registry import release
            release(self)
            return
        self._stop_token_writer()
        hook, self._token_atexit_hook = self._token_atexit_hook, None
        if hook is not None:
            atexit.unregister(hook)
        # Closed flag first: an in-flight reader then closes its own connection.
        with self._read_conns_lock:
            self._read_conns_closed = True
        while self._evict_one_idle_read_conn():
            pass
        with self._ckpt_lock, self._lock:
            if self._conn:
                generation_lost = not self.read_only and (
                    self._db_wal_generation_lost
                    or (bool(self._db_sidecar_identity) and self._wal_generation_was_lost())
                )
                # Loss is settled here, not at exit: the unlinked WAL inode dies with this process's
                # last descriptor (the capture raises and the handle stays open when it fails).
                retire_without_close = generation_lost and self._settle_lost_generation_locked()
                quarantine_reason = None if generation_lost else self._quarantine_reason()
                if quarantine_reason is not None:
                    logger.warning(
                        "Skipping the close-time WAL checkpoint for %s: this "
                        "handle observed %s. Take a snapshot of state.db, -wal and -shm "
                        "before restarting, then run `hermes sessions recover --source %s --inspect-only`.",
                        self.db_path, quarantine_reason, self.db_path,
                    )
                elif not self.read_only and not generation_lost:  # PASSIVE, not TRUNCATE (see docstring)
                    try:
                        # Every cron run_agent opens+closes a transient SessionDB, so a TRUNCATE here fires
                        # a full WAL reset many times/hour, racing the gateway's long-lived writer on large
                        # WAL databases and tearing hot B-tree pages -- the #45383 corruption this class's
                        # own periodic checkpoint was already made PASSIVE to avoid. TRUNCATE belongs only
                        # on a sole-opener/quiescent connection.
                        self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except Exception as exc:
                        logger.debug("WAL checkpoint (PASSIVE) at close failed: %s", exc)
                ckpt, self._ckpt_conn = self._ckpt_conn, None
                if ckpt is not None:  # closed while the guard still holds (a close() cancels POSIX locks)
                    if retire_without_close:
                        self._retired_ckpt_conn = ckpt  # keep its fds with the retired generation
                    else:
                        self._close_connection_quietly(ckpt)
                _lockguard.release(self._wal_lock_guard)  # before the close: see release()
                if retire_without_close:
                    self._pin_connection(self._conn)
                    self._conn = None
                else:
                    conn, self._conn = self._conn, None
                    self._close_connection_quietly(conn)
                    # Only a clean close ends the generation; retain the recorded
                    # identity when retiring an unsafe handle.
                    self._db_sidecar_identity = {}
        self._read_budget.unregister(self)  # idempotent: a never-registered (failed-init) handle is a no-op
        # t_69e10010 (sibling t_aeae3fe7 owns the lockguard release above): idempotent; a handle
        # retired unclosed keeps its recorded generation in the deleted-WAL registry.
        unregister_live_writer(self)

    def __del__(self, _finalizing=sys.is_finalizing,
                _no_ckpt_on_close=getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)) -> None:
        """Safety net: close() if the caller forgot. Attribute access stays
        guarded: module teardown order is undefined.

        Skipped during interpreter finalization: sys.modules is already being
        torn down there, so close()'s lazy imports block forever on the import
        lock (a gateway boot hung at exit this way, t_a29b8266). The connections
        are still finalized afterwards, and sqlite3's destructor would run the
        last-connection checkpoint that writes a lost generation's frames over
        the newer database, so retire them here instead, import-free."""
        if _finalizing():
            self._retire_connections_at_finalization(_no_ckpt_on_close)
            return
        if self.__dict__.get("_conn") is not None:
            try:
                self.close()
            except Exception:
                pass

    def _retire_connections_at_finalization(self, no_ckpt_on_close) -> None:
        """Keep a writer's teardown finalization from checkpointing stale frames (Prism 24f888f2a0c1).

        Import-free and lock-free, reading only ``__dict__`` (teardown order is undefined): the
        flag arrives bound at definition time and the pin callable (ctypes Py_IncRef) at __init__.

        - 3.12+ (setconfig): SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE on the writer and checkpoint
          connections. A healthy WAL left behind is replayed by the next open.
        - < 3.12: when the handle already recorded a lost WAL generation, pin the exact writer
          connection once, as close() does. Retained unclosed, it keeps the process from ever being
          the last connection, so no close-time checkpoint runs. The durable capture
          (_settle_lost_generation_locked / _capture_retired_generation) is NOT attempted here: it
          imports, logs and writes files. That capture is lost for this exit; the pin is what
          prevents the corruption. A loss not yet detected (flag still False) is not probed for:
          no stat calls in a finalizer."""
        d = self.__dict__
        if d.get("read_only", True):
            return
        if no_ckpt_on_close is not None:
            for name in ("_conn", "_ckpt_conn"):
                setconfig = getattr(d.get(name), "setconfig", None)
                if setconfig is not None:
                    try:
                        setconfig(no_ckpt_on_close, True)
                    except BaseException:
                        pass
        conn, retire = d.get("_conn"), d.get("_retire_connection")
        if (conn is None or retire is None or d.get("_connection_pinned")
                or not d.get("_db_wal_generation_lost")):
            return
        try:
            retire(conn)
            d["_connection_pinned"] = True
        except BaseException:
            pass

    # ── Async token accounting (SessionUsageMixin) ──
    # queue_token_counts() is a deque append; a single-writer thread applies deltas in
    # order, coalescing consecutive deltas whose route fields are EQUAL (so the merged
    # UPDATE equals applying them sequentially). Exact readers call flush_token_counts().
    _TOKEN_DELTA_SUM_FIELDS = (
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
        "api_call_count",
    )
    _TOKEN_DELTA_COST_FIELDS = ("estimated_cost_usd", "actual_cost_usd")
    # UNKNOWN != 0 discriminators: ROUTE fields (part of the merge KEY) — two adjacent deltas merge only
    # when their unknown state is identical, so the merged ``flag = MAX(flag, ?)`` write equals applying
    # them in sequence; disagreeing deltas apply one by one and the store's MAX() latches. Not a sum (a
    # bool is not additive) and not last-wins (that would clear a latched unknown).
    _TOKEN_DELTA_FLAG_FIELDS = (
        "input_tokens_unknown", "output_tokens_unknown", "cache_read_tokens_unknown",
        "cache_write_tokens_unknown", "usage_unknown",
    )
    # Snapshot fields: NOT summed. "The last turn's usage", written COALESCE(?, existing) — last non-None
    # wins; a merged run must keep the newest turn's snapshot, else every later turn's is dropped.
    _TOKEN_DELTA_SNAPSHOT_FIELDS = (
        "last_turn_input_tokens", "last_turn_output_tokens", "last_turn_cache_read_tokens",
        "last_turn_cache_write_tokens", "last_turn_reasoning_tokens",
        "last_turn_input_tokens_unknown", "last_turn_output_tokens_unknown",
        "last_turn_cache_read_tokens_unknown", "last_turn_cache_write_tokens_unknown",
        "last_turn_usage_unknown",
    )
    _TOKEN_DELTA_ROUTE_FIELDS = (
        "model", "cost_status", "cost_source", "pricing_version", "billing_provider", "billing_base_url",
        "billing_mode", "source", "task",
    ) + _TOKEN_DELTA_FLAG_FIELDS

    MAX_TITLE_LENGTH = 100

    # Title provenance, lowest to highest authority: auto-titling may only replace a
    # strictly lower-authority title (``derived`` -> ``llm`` once; never a user-typed name).
    TITLE_SOURCE_DERIVED = _TITLE_SOURCE_DERIVED
    TITLE_SOURCE_LLM = _TITLE_SOURCE_LLM
    TITLE_SOURCE_USER = _TITLE_SOURCE_USER
    _TITLE_SOURCE_RANK = {TITLE_SOURCE_DERIVED: 0, TITLE_SOURCE_LLM: 1, TITLE_SOURCE_USER: 2}

    # Bot Mode's canonical chat is resolved by exact-title lookup: the title IS the identity,
    # so _set_session_title refuses renames of a hidden row holding it.
    # Bot Mode's forever-chat registry: the session titled exactly this, on a bot's profile, IS the bot's
    # canonical chat — resolved by exact-title lookup on every open (no session-id pointer exists). See
    # #92473.
    CANONICAL_BOT_CHAT_TITLE = "Bot Chat"

    # ── Message storage constants (SessionMessagesMixin) ──
    # Prefix marking JSON-encoded structured content; NUL cannot collide with text.
    _CONTENT_JSON_PREFIX = "\x00json:"
    #: Reactions live inside ``display_metadata`` so they survive row rewrites.
    REACTIONS_METADATA_KEY = "reactions"
    # Columns every conversation projection decodes; ``active`` rides along so a display read
    # can split compaction-archived rows without a second query. Contract: must include every
    # ``agent.transcript_repair._OWNED_COLUMNS`` column, because replay stamps
    # ``transcript_row_snapshot(row)`` from these rows (token_count is hashed there, not decoded).
    _CONVERSATION_ROW_COLUMNS = (
        "id, role, content, tool_call_id, tool_calls, tool_name, effect_disposition, "
        "finish_reason, reasoning, reasoning_content, reasoning_details, "
        "codex_reasoning_items, codex_message_items, platform_message_id, observed, "
        "_compressed_summary, timestamp, token_count, active, api_content, display_kind, display_metadata, message_uid, "
        "absorbed_message_uids, tool_call_uids, tool_call_uid"
    )

    # ── Meta key/value (scheduler bookkeeping) ──

    def get_meta(self, key: str) -> Optional[str]:
        """Read state_meta[key] on self._lock (not _read_ctx): fts_rebuild_step reads progress before its
        write transaction and a WAL reader would not see it."""
        with self._lock:
            row = self._conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def get_meta_committed(self, key: str) -> Optional[str]:
        """``get_meta`` via ``_read_ctx``: under WAL a pooled reader, never queued behind this process's
        writers on ``self._lock`` (t_04b5d027: a goal pin / loop load waited out writer retries while
        a foreign process held the write lock). For keys no in-flight write transaction reads back."""
        row = self._read_one("SELECT value FROM state_meta WHERE key = ?", (key,))
        return None if row is None else row[0]

    def set_meta(self, key: str, value: str, *, cursor: Optional[sqlite3.Cursor] = None) -> None:
        """Upsert state_meta[key]; with ``cursor`` the write is inline (the caller already holds a
        transaction — nesting BEGIN IMMEDIATE would deadlock)."""
        sql = (
            "INSERT INTO state_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        if cursor is not None:
            cursor.execute(sql, (key, value))
        else:
            self._write_sql(sql, (key, value))

    def compare_and_set_meta(self, key: str, expected: Optional[str], value: str) -> bool:
        """Write state_meta[key] only while it still holds ``expected`` (None = no row); True if written."""
        if expected is None:
            sql, params = "INSERT OR IGNORE INTO state_meta (key, value) VALUES (?, ?)", (key, value)
        else:
            sql, params = "UPDATE state_meta SET value = ? WHERE key = ? AND value = ?", (value, key, expected)
        return self._write_rowcount(sql, params) > 0

    def retag_kanban_worker_sessions(self, workspaces_root: str) -> int:
        """Retag legacy kanban worker rows from ``cli`` to ``kanban`` by cwd under the board's workspaces
        root; gated once per root via state_meta. Returns rows retagged."""
        prefix = str(workspaces_root).rstrip("/\\")
        if not prefix:
            return 0
        gate = f"kanban_worker_source_retagged:{prefix}"
        if self.get_meta(gate) == "1":
            return 0
        def _do(conn):
            esc = _escape_like(prefix)
            cursor = conn.execute(
                "UPDATE sessions SET source = 'kanban' "
                "WHERE source = 'cli' AND (cwd = ? OR cwd LIKE ? ESCAPE '\\' "
                "OR cwd LIKE ? ESCAPE '\\')",
                (prefix, f"{esc}/%", f"{esc}\\\\%"),
            )
            # rowcount BEFORE set_meta reuses this cursor for its INSERT.
            retagged = cursor.rowcount or 0
            self.set_meta(gate, "1", cursor=cursor)
            return retagged
        return self._execute_write(_do)

    def is_kanban_owned_session(self, session_id: str) -> bool:
        """True when this session — or any segment of the compression lineage a resume would
        materialize — belongs to the Kanban dispatcher (``source``/``created_source`` =
        ``'kanban'``): the transcript of a worker run, not a human conversation (#68779).

        Both columns are checked: ``source`` is live routing state the dispatcher tags
        (``HERMES_SESSION_SOURCE=kanban``) and the legacy retag rewrites, while immutable
        ``created_source`` survives later surface flips. The lineage is the VERIFIED
        compression chain (``_resume_lineage_ids``) — exactly the rows a resume loads — so a
        worker transcript stays kanban-owned across rotations, while a delegate/branch child
        of a worker (a DIFFERENT conversation) is not swept in. Plain classification, not a
        gate: the resume-time guard (``hermes_cli/kanban_resume_guard.py``) owns the decision
        and the dispatcher-owned exemption."""
        lineage = self._resume_lineage_ids(session_id)
        if not lineage:
            return False
        rows = self._read_all(
            f"SELECT 1 FROM sessions WHERE id IN ({_placeholders(lineage)}) "
            "AND (source = 'kanban' OR created_source = 'kanban') LIMIT 1",
            tuple(lineage))
        return bool(rows)

    def list_meta_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """``[(key, value), ...]`` for state_meta keys starting with the literal
        ``prefix`` (LIKE wildcards escaped) — e.g. ``loop:<session_id>`` rows."""
        if not prefix:
            return []
        rows = self._read_all(
            "SELECT key, value FROM state_meta WHERE key LIKE ? ESCAPE '\\'", (_escape_like(prefix) + "%",),
        )
        return [(row[0], row[1]) for row in rows]

    # ── Fork-only methods (parity 2026-10-01, lane L13): effective_last_active denorm gate,
    # compression/model skew history, desktop auto-resume markers, interrupt_close re-persist,
    # /undo-/redo restore, platform/channel session search, trigram config gate. Upstream's
    # decomposition has no sibling for these; candidates for a hermes_state_fork_ext.py mixin. ──

    def _sqlite_supports_trigram(self, cursor: sqlite3.Cursor) -> bool:
        """Probe whether the trigram tokenizer is available. FTS5 can be present
        while the trigram tokenizer is not (some older/odd SQLite builds, e.g.
        an anaconda python). Returns False (no raise) when unsupported."""
        try:
            cursor.execute(
                "CREATE VIRTUAL TABLE temp._hermes_trigram_probe "
                "USING fts5(x, tokenize='trigram')"
            )
            cursor.execute("DROP TABLE temp._hermes_trigram_probe")
            return True
        except sqlite3.OperationalError as exc:
            if self._is_trigram_unavailable_error(exc):
                return False
            # FTS5-entirely-missing is handled by _sqlite_supports_fts5; anything
            # else is a real error worth surfacing.
            if self._is_fts5_unavailable_error(exc):
                return False
            raise

    @staticmethod
    def _drop_trigram_triggers(cursor: sqlite3.Cursor) -> None:
        for trigger in _FTS_TRIGRAM_TRIGGERS:
            try:
                cursor.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            except sqlite3.OperationalError:
                pass

    def _row_exists(self, conn: sqlite3.Connection, session_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sessions WHERE id = ? LIMIT 1",
            (session_id,),
        ).fetchone() is not None

    def _is_effective_last_active_visible(self, conn: sqlite3.Connection, session_id: str) -> bool:
        visible_sql, visible_params = _effective_last_active_visible_clause("s")
        return conn.execute(
            f"SELECT 1 FROM sessions s WHERE s.id = ? AND {visible_sql} LIMIT 1",
            (session_id, *visible_params),
        ).fetchone() is not None

    def _resolve_effective_last_active_root(
        self,
        conn: sqlite3.Connection,
        session_id: str,
    ) -> Optional[str]:
        """Walk child→parent compression edges and return the recency root."""
        row = conn.execute(
            f"""
            WITH RECURSIVE ancestors(id, depth) AS (
                SELECT s.id, 0 FROM sessions s WHERE s.id = ?
                UNION
                SELECT parent.id, ancestors.depth + 1
                FROM ancestors
                JOIN sessions child ON child.id = ancestors.id
                JOIN sessions parent ON parent.id = child.parent_session_id
                WHERE parent.end_reason = 'compression'
                  AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
                  AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
            )
            SELECT id FROM ancestors ORDER BY depth DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
        return row["id"] if row else None

    def _expected_effective_last_active(
        self,
        conn: sqlite3.Connection,
        session_id: str,
    ) -> Optional[float]:
        """Fresh CTE oracle for one row's stored recency/visibility value."""
        if not self._row_exists(conn, session_id):
            return None
        if not self._is_effective_last_active_visible(conn, session_id):
            return None
        row = conn.execute(
            f"""
            WITH RECURSIVE chain(cur_id, depth) AS (
                SELECT s.id, 0 FROM sessions s WHERE s.id = ?
                UNION
                SELECT child.id, chain.depth + 1
                FROM chain
                JOIN sessions parent ON parent.id = chain.cur_id
                JOIN sessions child ON child.parent_session_id = chain.cur_id
                WHERE parent.end_reason = 'compression'
                  AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
                  AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
            )
            SELECT MAX(COALESCE(
                (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = chain.cur_id),
                (SELECT ss.started_at FROM sessions ss WHERE ss.id = chain.cur_id)
            )) AS value
            FROM chain
            """,
            (session_id,),
        ).fetchone()
        return row["value"] if row else None

    def _recompute_effective_last_active(
        self,
        conn: sqlite3.Connection,
        session_id: Optional[str],
    ) -> Optional[float]:
        """Single scoped recompute chokepoint for the denormalized recency value."""
        if not session_id or not self._row_exists(conn, session_id):
            return None
        value = self._expected_effective_last_active(conn, session_id)
        conn.execute(
            "UPDATE sessions SET effective_last_active = ? WHERE id = ?",
            (value, session_id),
        )
        return value

    def _recompute_effective_last_active_for_session(
        self,
        conn: sqlite3.Connection,
        session_id: Optional[str],
    ) -> None:
        if not session_id:
            return
        root_id = self._resolve_effective_last_active_root(conn, session_id)
        for sid in dict.fromkeys([session_id, root_id]):
            self._recompute_effective_last_active(conn, sid)

    def _bump_effective_last_active_for_message(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        message_timestamp: float,
    ) -> None:
        root_id = self._resolve_effective_last_active_root(conn, session_id)
        if not root_id:
            return
        # The legacy CTE uses the latest message timestamp when a session has
        # messages, falling back to started_at only for empty rows. A first
        # persisted message can legitimately carry a timestamp older than the
        # pre-created session row (gateway/desktop replay path), so a pure
        # monotonic bump would leave effective_last_active stuck at started_at.
        # Bounded probe (upstream's append-work contract): we only need "0/1 row vs more".
        message_count = len(conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? LIMIT 2",
            (session_id,),
        ).fetchall())
        if message_count <= 1:
            self._recompute_effective_last_active_for_session(conn, session_id)
            return
        if not self._is_effective_last_active_visible(conn, root_id):
            self._recompute_effective_last_active(conn, root_id)
            return
        conn.execute(
            """
            UPDATE sessions
            SET effective_last_active = CASE
                WHEN effective_last_active IS NULL OR effective_last_active < ? THEN ?
                ELSE effective_last_active
            END
            WHERE id = ?
            """,
            (message_timestamp, message_timestamp, root_id),
        )

    def _collect_orphan_effective_last_active_targets(
        self,
        conn: sqlite3.Connection,
        parent_ids: list[str],
    ) -> tuple[list[str], list[str]]:
        if not parent_ids:
            return [], []
        from hermes_state_common import _id_chunks
        # Chunked like every other IN-list over session ids: a bulk prune/delete hands this
        # thousands of parents at once (SQLITE_LIMIT_VARIABLE_NUMBER, legacy ceiling 999).
        children: list[str] = []
        for chunk in _id_chunks(parent_ids):
            children.extend(row["id"] for row in conn.execute(
                f"SELECT id FROM sessions WHERE parent_session_id IN ({_sql_placeholders(chunk)})",
                chunk,
            ).fetchall())
        roots: list[str] = []
        for child_id in children:
            root_id = self._resolve_effective_last_active_root(conn, child_id)
            if root_id and root_id not in roots:
                roots.append(root_id)
        return children, roots

    def _recompute_effective_last_active_many(
        self,
        conn: sqlite3.Connection,
        session_ids: list[str],
    ) -> None:
        for session_id in dict.fromkeys(sid for sid in session_ids if sid):
            self._recompute_effective_last_active(conn, session_id)

    def _backfill_effective_last_active(self, conn: sqlite3.Connection) -> None:
        """Recompute the denormalized list recency column for every session."""
        visible_sql, visible_params = _effective_last_active_visible_clause("s")
        hidden_sql, hidden_params = _effective_last_active_visible_clause("sessions")
        conn.execute(
            f"""
            WITH RECURSIVE chain(root_id, cur_id, depth) AS (
                SELECT s.id, s.id, 0
                FROM sessions s
                WHERE {visible_sql}
                UNION
                SELECT chain.root_id, child.id, chain.depth + 1
                FROM chain
                JOIN sessions parent ON parent.id = chain.cur_id
                JOIN sessions child ON child.parent_session_id = chain.cur_id
                WHERE parent.end_reason = 'compression'
                  AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
                  AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
            ),
            chain_max AS (
                SELECT root_id,
                       MAX(COALESCE(
                           (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = cur_id),
                           (SELECT started_at FROM sessions ss WHERE ss.id = cur_id)
                       )) AS value
                FROM chain
                GROUP BY root_id
            )
            UPDATE sessions
            SET effective_last_active = (
                SELECT value FROM chain_max WHERE chain_max.root_id = sessions.id
            )
            WHERE id IN (SELECT root_id FROM chain_max)
            """,
            visible_params,
        )
        conn.execute(
            f"UPDATE sessions SET effective_last_active = NULL WHERE NOT ({hidden_sql})",
            hidden_params,
        )

    def _record_effective_last_active_backfill(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            (
                _EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY,
                _EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION,
            ),
        )
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
                ("effective_last_active_migration_journal_mode", str(journal_mode)),
            )
        except sqlite3.OperationalError:
            pass

    def _needs_effective_last_active_backfill(self, conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?",
                (_EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY,),
            ).fetchone()
        except sqlite3.OperationalError:
            return True
        if row is None:
            return True
        value = row["value"] if isinstance(row, sqlite3.Row) else row[0]
        return value != _EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION

    def expected_effective_last_active(self, session_id: str) -> Optional[float]:
        with self._lock:
            return self._expected_effective_last_active(self._conn, session_id)

    def recompute_effective_last_active(self, session_id: str) -> None:
        def _do(conn):
            self._recompute_effective_last_active_for_session(conn, session_id)
        self._execute_write(_do)

    def backfill_effective_last_active(self) -> None:
        def _do(conn):
            self._backfill_effective_last_active(conn)
            self._record_effective_last_active_backfill(conn)
        self._execute_write(_do)

    def audit_effective_last_active(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._read_ctx() as conn:
            rows = conn.execute(
                "SELECT id, effective_last_active FROM sessions ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            drift: list[dict[str, Any]] = []
            for row in rows:
                expected = self._expected_effective_last_active(conn, row["id"])
                stored = row["effective_last_active"]
                if stored != expected:
                    drift.append({"id": row["id"], "stored": stored, "expected": expected})
            if drift:
                logger.warning("effective_last_active drift: %s", drift)
            return drift

    # Snapshot for the single-route save (t_5351bc6b). The scope's rows are read as ONE aggregate value,
    # both for the authoritative check outside the writer and for the exact recheck inside it. One
    # sqlite3_step matters: a per-row fetch releases and re-takes the GIL each row, and with one
    # runnable Python thread a 929-row fetchall took ~4.5 s (held under BEGIN IMMEDIATE before this).
    # Each value is framed by its exact UTF-8 byte length (CAST AS BLOB counts every byte; length() of
    # text stops at a NUL), so the string is a lossless encoding of the ordered pairs. Non-text values
    # (NULL, BLOB, number) are counted, never framed: their framing could equal a text twin's. The
    # byte counts are in the DATABASE encoding, so a non-UTF-8 database never takes this path.
    _GATEWAY_ROUTE_SNAPSHOT_SQL = (
        "SELECT (SELECT encoding FROM pragma_encoding), count(*), "
        "total(typeof(session_key) <> 'text' OR typeof(entry_json) <> 'text'), "
        "group_concat(length(CAST(session_key AS BLOB)) || ':' || session_key"
        " || length(CAST(entry_json AS BLOB)) || ':' || entry_json, '') "
        "FROM (SELECT session_key, entry_json FROM gateway_routing WHERE scope = ? ORDER BY session_key)")

    @staticmethod
    def _gateway_route_snapshot_pairs(row):
        """Decode one _GATEWAY_ROUTE_SNAPSHOT_SQL row into its ordered (key, entry_json) pairs; None
        when the scope holds a non-text value or the framing does not parse exactly."""
        encoding, count, unsupported, encoded = row
        if encoding != "UTF-8" or unsupported != 0:
            return None
        data, pairs, pos = (encoded or "").encode("utf-8"), [], 0
        try:
            while pos < len(data):
                fields = []
                for _ in range(2):
                    colon = data.index(b":", pos)
                    end = colon + 1 + int(data[pos:colon])
                    if end > len(data):
                        return None
                    fields.append(data[colon + 1:end].decode("utf-8"))
                    pos = end
                pairs.append(tuple(fields))
        except ValueError:
            return None
        return pairs if len(pairs) == count else None

    def _prevalidate_gateway_route(self, entries, scope):
        """Run the authoritative check on a pooled-reader snapshot, outside the writer.

        Returns the snapshot row only when the check PASSED; None on a conflict, a read failure or an
        unsupported row. A negative result is never reused: the caller runs the full in-transaction
        check, which raises the original error in the original order."""
        try:
            rows = self._read_all(self._GATEWAY_ROUTE_SNAPSHOT_SQL, (scope,))
            snapshot = tuple(rows[0])
            pairs = self._gateway_route_snapshot_pairs(snapshot)
            if pairs is None:
                return None
            self._assert_unique_gateway_route_rows(entries, dict(pairs))
        except Exception:
            return None
        return snapshot

    @classmethod
    def _gateway_route_snapshot_current(cls, conn, scope, snapshot) -> bool:
        """Inside the write transaction: are the scope's durable rows exactly the validated snapshot?"""
        if snapshot is None:
            return False
        try:
            return tuple(conn.execute(cls._GATEWAY_ROUTE_SNAPSHOT_SQL, (scope,)).fetchone()) == snapshot
        except Exception:
            # SQLite may have rolled the write transaction back (e.g. SQLITE_NOMEM): the full check would
            # then run in autocommit, unlocked. Fall back only while the transaction is still ours.
            if not conn.in_transaction:
                raise
            return False

    @classmethod
    def _assert_unique_gateway_routes(cls, conn, entries, scope, *, retired_keys=()):
        durable = dict(conn.execute(
            "SELECT session_key, entry_json FROM gateway_routing WHERE scope = ?", (scope,)
        ).fetchall())
        cls._assert_unique_gateway_route_rows(entries, durable, retired_keys=retired_keys)

    @staticmethod
    def _assert_unique_gateway_route_rows(entries, durable, *, retired_keys=()):
        """The authoritative decode + routing-identity uniqueness check over raw rows."""
        from gateway.routing_identity import assert_unique_routing_entries

        def decode(rows):
            decoded = {}
            for key, value in rows.items():
                try:
                    decoded[key] = json.loads(value)
                except (ValueError, TypeError):
                    decoded[key] = {}  # Key-only ownership still guards legacy rows.
            return decoded

        assert_unique_routing_entries(decode(entries), decode(durable), retired_keys=retired_keys)

    def record_compression_skew_history(
        self,
        session_id: str,
        skew_history: "list[float]",
    ) -> None:
        """Persist the P2 skew-calibration history for a session (JSON list).

        The skew median lives in process memory on the singleton engine; a
        gateway restart wipes it, so the first post-restart preflight ran with
        skew=1.0 (raw rough) and could false-fire compression on a large
        session whose rough estimate over-counts (2026-07-10 live incident:
        raw ~767k vs real ~476k on a 1M window, 750k threshold). Persisting
        the last-k ratios lets a resumed session seed its calibration instead
        of re-learning from scratch.
        """
        if not session_id:
            return
        try:
            payload = json.dumps([round(float(r), 6) for r in (skew_history or [])])
        except (TypeError, ValueError):
            return

        def _do(conn):
            conn.execute(
                "UPDATE sessions SET compression_skew_history = ? WHERE id = ?",
                (payload, session_id),
            )

        try:
            self._execute_write(_do)
        except sqlite3.Error as exc:
            logger.debug(
                "record_compression_skew_history(%s) failed: %s", session_id, exc,
            )

    def get_compression_skew_history(self, session_id: str) -> "list[float]":
        """Return the persisted skew history for ``session_id`` ([] if none)."""
        if not session_id:
            return []
        try:
            with self._read_ctx() as conn:
                row = conn.execute(
                    "SELECT compression_skew_history FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
        except sqlite3.Error:
            return []
        if row is None:
            return []
        raw = row["compression_skew_history"] if isinstance(row, sqlite3.Row) else row[0]
        if not raw:
            return []
        try:
            vals = json.loads(raw)
        except (TypeError, ValueError):
            return []
        out = []
        for v in vals if isinstance(vals, list) else []:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if _sane_skew_ratio(f):
                out.append(f)
        return out

    def clear_compression_skew_history(self, session_id: str) -> None:
        """Delete the persisted skew history (real session boundary)."""
        if not session_id:
            return

        def _do(conn):
            conn.execute(
                "UPDATE sessions SET compression_skew_history = NULL WHERE id = ?",
                (session_id,),
            )

        try:
            self._execute_write(_do)
        except sqlite3.Error as exc:
            logger.debug(
                "clear_compression_skew_history(%s) failed: %s", session_id, exc,
            )

    def record_model_skew_history(
        self,
        provider: str,
        model: str,
        skew_history: "list[float]",
    ) -> None:
        """Persist the skew history for one (provider, model) pair.

        Best-effort by contract: calibration is an optimization, never a
        correctness requirement, so every failure path is swallowed. An empty
        ``model`` is not a usable key (the ratio would be unattributable) and
        is dropped; an empty ``provider`` is legal and normalizes to "".
        """
        key = _model_skew_key(provider, model)
        if key is None:
            return
        try:
            payload = json.dumps(
                [round(float(r), 6) for r in (skew_history or [])]
            )
        except (TypeError, ValueError):
            return

        def _do(conn):
            conn.execute(
                "INSERT INTO compression_skew_calibration "
                "(provider, model, skew_history, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(provider, model) DO UPDATE SET "
                "skew_history = excluded.skew_history, "
                "updated_at = excluded.updated_at",
                (key[0], key[1], payload, time.time()),
            )

        try:
            self._execute_write(_do)
        except sqlite3.Error as exc:
            logger.debug(
                "record_model_skew_history(%s/%s) failed: %s",
                provider, model, exc,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(
                "record_model_skew_history(%s/%s) failed (non-sqlite): %s",
                provider, model, exc,
            )

    def get_model_skew_history(self, provider: str, model: str) -> "list[float]":
        """Return the learned skew history for ``(provider, model)``.

        Returns ``[]`` for an UNSEEN pair — the negative control that keeps a
        fresh session on a new model uncalibrated (1.0) instead of inheriting
        another model's tokenizer skew.

        Storage stays policy-free: it filters only structurally-impossible
        values and leaves the accept BAND (``_SKEW_SCALE_UP_MAX`` vs the 1.0
        ceiling when scale-up is disabled) to ``seed_skew_calibration``, which
        is the single place that knows the live config.
        """
        key = _model_skew_key(provider, model)
        if key is None:
            return []
        try:
            with self._read_ctx() as conn:
                if conn is None:
                    return []
                row = conn.execute(
                    "SELECT skew_history FROM compression_skew_calibration "
                    "WHERE provider = ? AND model = ?",
                    key,
                ).fetchone()
        except sqlite3.Error:
            return []
        if row is None:
            return []
        raw = row["skew_history"] if isinstance(row, sqlite3.Row) else row[0]
        if not raw:
            return []
        try:
            vals = json.loads(raw)
        except (TypeError, ValueError):
            return []
        out = []
        for v in vals if isinstance(vals, list) else []:
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if _sane_skew_ratio(f):
                out.append(f)
        return out

    def clear_model_skew_history(self, provider: str, model: str) -> None:
        """Drop the learned calibration for one (provider, model) pair."""
        key = _model_skew_key(provider, model)
        if key is None:
            return

        def _do(conn):
            conn.execute(
                "DELETE FROM compression_skew_calibration "
                "WHERE provider = ? AND model = ?",
                key,
            )

        try:
            self._execute_write(_do)
        except sqlite3.Error as exc:
            logger.debug(
                "clear_model_skew_history(%s/%s) failed: %s", provider, model, exc,
            )

    def update_message_finish_reason(
        self, session_id: str, row_id: int, finish_reason: str
    ) -> None:
        """Update the ``finish_reason`` of an already-persisted message row.

        The incremental flush (:meth:`AIAgent._flush_messages_to_session_db`)
        writes each live message dict exactly once, keyed by object identity.
        A message whose ``finish_reason`` is later mutated *in place* (e.g.
        ``close_interrupted_tool_sequence`` flagging a plain-text assistant tail
        with ``interrupt_close`` when a turn is interrupted) would otherwise
        never reach the DB, silently losing the resume-discriminator. This
        targeted UPDATE re-persists just that column so the flag survives reload.
        """
        def _do(conn):
            conn.execute(
                "UPDATE messages SET finish_reason = ? WHERE id = ? AND session_id = ?",
                (finish_reason, row_id, session_id),
            )
        self._execute_write(_do)

    def most_recent_interrupt_close_session(
        self, *, source: str = "cli", within_seconds: Optional[float] = None,
        local_created_sources: Optional[list[str]] = None,
    ) -> Optional[dict[str, Any]]:
        """Return the most-recent human-facing session whose LAST active message
        was closed by an interrupted turn (``finish_reason='interrupt_close'``),
        or ``None``.

        Used by the CLI launch banner to nudge ``hermes chat -c`` when a prior
        turn was cut off mid-flight by a restart/reboot/terminal-close — the
        tool+API work is already persisted (the incremental flush +
        :meth:`update_message_finish_reason` re-persist the marker), so the user
        can resume without re-running it. Only the session whose newest message
        carries the marker qualifies; a session that was interrupted but then
        resumed and completed normally will have a later non-marker tail and is
        correctly skipped.

        ``within_seconds`` bounds recency (skip a stale interrupt from days ago).
        ``local_created_sources`` also matches gateway rows stored as ``local`` that one of
        those surfaces created (as in ``list_sessions_rich``).
        Returns ``{"id", "title", "last_ts"}`` for the newest qualifying session.
        """
        source_clause, source_params = _source_match_clause([source], local_created_sources)
        try:
            with self._read_ctx() as conn:
                row = conn.execute(
                    f"""
                    SELECT s.id AS id, s.title AS title, m.timestamp AS last_ts
                    FROM sessions s
                    JOIN messages m ON m.id = (
                        SELECT m2.id FROM messages m2
                        WHERE m2.session_id = s.id AND m2.active = 1
                        ORDER BY m2.timestamp DESC, m2.id DESC
                        LIMIT 1
                    )
                    WHERE {source_clause}
                      AND s.archived = 0
                      AND m.finish_reason = ?
                    ORDER BY m.timestamp DESC, m.id DESC
                    LIMIT 1
                    """,
                    (*source_params, "interrupt_close"),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        if not row:
            return None
        last_ts = row["last_ts"] if isinstance(row, sqlite3.Row) else row[2]
        if within_seconds is not None and last_ts is not None:
            if (time.time() - float(last_ts)) > float(within_seconds):
                return None
        return {
            "id": row["id"] if isinstance(row, sqlite3.Row) else row[0],
            "title": row["title"] if isinstance(row, sqlite3.Row) else row[1],
            "last_ts": last_ts,
        }

    def get_last_turn_usage(self, session_id: str) -> Optional[dict[str, int]]:
        """Return the most recent turn's token split for a session, or None.

        The per-turn snapshot is persisted to the sessions row by
        update_token_counts(), so it survives idle-sweep eviction of the
        in-memory AIAgent instance (unlike agent.last_turn_usage). Returns
        None if the session is unknown or no turn has been recorded yet.
        """
        def _do(conn):
            row = conn.execute(
                """SELECT last_turn_input_tokens, last_turn_output_tokens,
                          last_turn_cache_read_tokens, last_turn_cache_write_tokens,
                          last_turn_reasoning_tokens,
                          last_turn_input_tokens_unknown,
                          last_turn_output_tokens_unknown,
                          last_turn_cache_read_tokens_unknown,
                          last_turn_cache_write_tokens_unknown,
                          last_turn_usage_unknown
                   FROM sessions WHERE id = ?""",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            vals = tuple(row)[:5]
            flags = tuple(row)[5:]
            # No turn recorded yet (all snapshot columns still NULL).
            if all(v is None for v in vals):
                return None
            keys = (
                "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "reasoning_tokens",
            )
            snapshot = {k: (v or 0) for k, v in zip(keys, vals)}
            # UNKNOWN != 0: carry the discriminators back out so a consumer
            # reading a persisted snapshot (post idle-sweep eviction) sees the
            # same unmeasured state the live agent had.
            #
            # Added ONLY when something is actually unknown. Absent already
            # means "measured" everywhere in this contract (every reader goes
            # through ``_usage_get(usage, key, False)``), so a fully-measured
            # turn — and every legacy row, whose flag columns are NULL — keeps
            # returning the exact 5-key dict it always has.
            flag_keys = (
                "input_tokens_unknown", "output_tokens_unknown",
                "cache_read_tokens_unknown", "cache_write_tokens_unknown",
                "usage_unknown",
            )
            if any(flags):
                snapshot.update({k: bool(v) for k, v in zip(flag_keys, flags)})
            return snapshot
        with self._lock:
            return _do(self._conn)

    def upsert_desktop_resume_marker(
        self,
        session_id: str,
        *,
        reason: str,
        prompt: str = "",
        created_at: float | None = None,
        ttl_seconds: float = 48 * 3600,
        reason_priority: int = 0,
    ) -> Optional[dict[str, Any]]:
        """Persist a desktop/TUI restart-resume marker.

        Repeated writers are monotonic toward non-continuation: callers pass a
        larger ``reason_priority`` for self/consumed reasons than for external
        auto-continue reasons.  A lower-priority later write cannot downgrade a
        consumed marker back into an auto-continuing marker.
        """
        if not session_id or not reason:
            return None
        now = float(created_at if created_at is not None else time.time())
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = 48 * 3600
        ttl = max(1.0, ttl)
        priority = int(reason_priority or 0)

        def _do(conn):
            conn.execute(
                """
                INSERT INTO desktop_resume_markers (
                    session_id, reason, reason_priority, prompt,
                    created_at, expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    reason = CASE
                        WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                        THEN excluded.reason
                        ELSE desktop_resume_markers.reason
                    END,
                    reason_priority = MAX(
                        desktop_resume_markers.reason_priority,
                        excluded.reason_priority
                    ),
                    prompt = CASE
                        WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                        THEN excluded.prompt
                        ELSE desktop_resume_markers.prompt
                    END,
                    created_at = CASE
                        WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                        THEN excluded.created_at
                        ELSE desktop_resume_markers.created_at
                    END,
                    expires_at = CASE
                        WHEN excluded.reason_priority >= desktop_resume_markers.reason_priority
                        THEN excluded.expires_at
                        ELSE desktop_resume_markers.expires_at
                    END,
                    updated_at = excluded.updated_at
                """,
                (session_id, reason, priority, prompt or "", now, now + ttl, now),
            )
            row = conn.execute(
                "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(row) if row else None

        return self._execute_write(_do)

    def get_desktop_resume_marker(self, session_id: str) -> Optional[dict[str, Any]]:
        if not session_id:
            return None
        with self._read_ctx() as conn:
            row = conn.execute(
                "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return dict(row) if row else None

    def clear_desktop_resume_marker(
        self,
        session_id: str,
        *,
        marker_created_at: float | None = None,
    ) -> bool:
        if not session_id:
            return False

        def _do(conn):
            if marker_created_at is None:
                cur = conn.execute(
                    "DELETE FROM desktop_resume_markers WHERE session_id = ?",
                    (session_id,),
                )
            else:
                cur = conn.execute(
                    """
                    DELETE FROM desktop_resume_markers
                    WHERE session_id = ? AND created_at = ?
                    """,
                    (session_id, float(marker_created_at)),
                )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    def claim_desktop_auto_resume(
        self,
        session_id: str,
        *,
        marker_created_at: float,
        now: float | None = None,
        freshness_window_seconds: float = 3600,
        replay_window_seconds: float = 300,
        replay_threshold: int = 3,
    ) -> dict[str, Any]:
        """Atomically consume an eligible marker and record its replay mark.

        The durable breaker is checked before incrementing: threshold=3 allows
        three auto-continues inside the window and suspends the fourth.  The
        suspended marker is consumed so a reconnect loop cannot repeatedly try
        the same unsafe continuation.
        """
        if not session_id:
            return {"claimed": False, "reason": "missing_session"}
        timestamp = float(now if now is not None else time.time())
        try:
            freshness = float(freshness_window_seconds)
        except (TypeError, ValueError):
            freshness = 3600.0
        try:
            window = float(replay_window_seconds)
        except (TypeError, ValueError):
            window = 300.0
        window = max(1.0, window)
        try:
            threshold = int(replay_threshold)
        except (TypeError, ValueError):
            threshold = 3
        threshold = max(1, threshold)

        def _do(conn):
            marker = conn.execute(
                "SELECT * FROM desktop_resume_markers WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if marker is None:
                return {"claimed": False, "reason": "missing_marker"}
            marker_dict = dict(marker)
            if float(marker_dict.get("created_at") or 0.0) != float(marker_created_at):
                return {"claimed": False, "reason": "marker_changed", "marker": marker_dict}
            created = float(marker_dict.get("created_at") or 0.0)
            expires = float(marker_dict.get("expires_at") or 0.0)
            reason = str(marker_dict.get("reason") or "")
            if "consumed" in reason or "excluded" in reason:
                return {"claimed": False, "reason": reason, "marker": marker_dict}
            if (freshness > 0 and (timestamp - created) > freshness) or expires <= timestamp:
                return {"claimed": False, "reason": "stale", "stale": True, "marker": marker_dict}

            breaker = conn.execute(
                "SELECT * FROM desktop_resume_breakers WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if breaker is None:
                window_started = timestamp
                replay_count = 0
            else:
                b = dict(breaker)
                window_started = float(b.get("window_started_at") or timestamp)
                replay_count = int(b.get("replay_count") or 0)
                if (timestamp - window_started) > window:
                    window_started = timestamp
                    replay_count = 0

            if replay_count >= threshold:
                conn.execute(
                    "DELETE FROM desktop_resume_markers WHERE session_id = ? AND created_at = ?",
                    (session_id, float(marker_created_at)),
                )
                conn.execute(
                    """
                    INSERT INTO desktop_resume_breakers (
                        session_id, window_started_at, replay_count, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        window_started_at = excluded.window_started_at,
                        replay_count = excluded.replay_count,
                        updated_at = excluded.updated_at
                    """,
                    (session_id, window_started, replay_count, timestamp),
                )
                return {
                    "claimed": False,
                    "reason": "breaker_suspended",
                    "suspended": True,
                    "replay_count": replay_count,
                    "marker": marker_dict,
                }

            cur = conn.execute(
                "DELETE FROM desktop_resume_markers WHERE session_id = ? AND created_at = ?",
                (session_id, float(marker_created_at)),
            )
            if cur.rowcount <= 0:
                return {"claimed": False, "reason": "marker_changed", "marker": marker_dict}
            replay_count += 1
            conn.execute(
                """
                INSERT INTO desktop_resume_breakers (
                    session_id, window_started_at, replay_count, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    window_started_at = excluded.window_started_at,
                    replay_count = excluded.replay_count,
                    updated_at = excluded.updated_at
                """,
                (session_id, window_started, replay_count, timestamp),
            )
            return {
                "claimed": True,
                "reason": "claimed",
                "replay_count": replay_count,
                "marker": marker_dict,
            }

        return self._execute_write(_do)

    def clear_desktop_auto_resume_breaker(self, session_id: str) -> bool:
        if not session_id:
            return False

        def _do(conn):
            cur = conn.execute(
                "DELETE FROM desktop_resume_breakers WHERE session_id = ?",
                (session_id,),
            )
            return cur.rowcount > 0

        return bool(self._execute_write(_do))

    def sweep_desktop_auto_resume_state(
        self,
        *,
        ttl_seconds: float = 48 * 3600,
        now: float | None = None,
    ) -> int:
        timestamp = float(now if now is not None else time.time())
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError):
            ttl = 48 * 3600
        cutoff = timestamp - max(1.0, ttl)

        def _do(conn):
            marker_cur = conn.execute(
                "DELETE FROM desktop_resume_markers WHERE expires_at <= ?",
                (timestamp,),
            )
            breaker_cur = conn.execute(
                "DELETE FROM desktop_resume_breakers WHERE updated_at <= ?",
                (cutoff,),
            )
            return int(marker_cur.rowcount or 0) + int(breaker_cur.rowcount or 0)

        return int(self._execute_write(_do) or 0)

    def _finish_session_list_rows(
        self,
        rows: list[sqlite3.Row],
        *,
        project_compression_tips: bool,
        include_children: bool,
    ) -> list[dict[str, Any]]:
        """Shared tail of the denorm fast path: the SAME row projection, tip projection and
        ``unread`` stamp as the CTE path in ``list_sessions_rich`` (``_list_row`` /
        ``project_compression_tips``), so the two paths produce byte-identical rows."""
        sessions = [self._list_row(row) for row in rows]
        if project_compression_tips and not include_children:
            from hermes_state_session_list import project_compression_tips as _project_tips
            sessions = _project_tips(self, sessions, False)
        for s in sessions:
            s["unread"] = self.session_unread(s)
        return sessions

    def _list_sessions_rich_denorm(
        self,
        *,
        source: str | None = None,
        exclude_sources: list[str] | None = None,
        cwd_prefix: str | None = None,
        limit: int = 20,
        offset: int = 0,
        min_message_count: int = 0,
        project_compression_tips: bool = True,
        include_archived: bool = False,
        archived_only: bool = False,
        id_query: str | None = None,
    ) -> list[dict[str, Any]]:
        """Indexed two-stage order_by_last_active path gated by config."""
        where_clauses = ["s.effective_last_active IS NOT NULL"]
        params: list[Any] = []
        if source:
            where_clauses.append("s.source = ?")
            params.append(source)
        if exclude_sources:
            placeholders = ",".join("?" for _ in exclude_sources)
            where_clauses.append(f"s.source NOT IN ({placeholders})")
            params.extend(exclude_sources)
        if cwd_prefix:
            clause, clause_params = _cwd_prefix_clause(cwd_prefix)
            where_clauses.append(clause)
            params.extend(clause_params)
        if min_message_count > 0:
            where_clauses.append("s.message_count >= ?")
            params.append(min_message_count)
        if archived_only:
            where_clauses.append("s.archived = 1")
        elif not include_archived:
            where_clauses.append("s.archived = 0")

        id_needle = (id_query or "").strip().lower()
        if id_needle:
            like_pattern = (
                "%"
                + id_needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%"
            )
            where_clauses.append(
                "(LOWER(s.id) LIKE ? ESCAPE '\\' "
                "OR EXISTS ("
                "  WITH RECURSIVE id_chain(cur_id, depth) AS ("
                "    SELECT child.id, 1 "
                "    FROM sessions parent "
                "    JOIN sessions child ON child.parent_session_id = parent.id "
                "    WHERE parent.id = s.id "
                "      AND parent.end_reason = 'compression' "
                f"      AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL "
                f"      AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL "
                "      AND COALESCE(child.source, '') != 'tool' "
                "    UNION ALL "
                "    SELECT child.id, id_chain.depth + 1 "
                "    FROM id_chain "
                "    JOIN sessions parent ON parent.id = id_chain.cur_id "
                "    JOIN sessions child ON child.parent_session_id = id_chain.cur_id "
                "    WHERE parent.end_reason = 'compression' "
                f"      AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL "
                f"      AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL "
                "      AND COALESCE(child.source, '') != 'tool' "
                "  ) "
                "  SELECT 1 FROM id_chain WHERE LOWER(cur_id) LIKE ? ESCAPE '\\' LIMIT 1"
                "))"
            )
            params.extend([like_pattern, like_pattern])

        where_sql = f"WHERE {' AND '.join(where_clauses)}"
        query = f"""
            WITH selected AS (
                SELECT s.id, s.effective_last_active AS _effective_last_active,
                       s.started_at AS _selected_started_at
                FROM sessions s
                {where_sql}
                ORDER BY s.effective_last_active DESC, s.started_at DESC, s.id DESC
                LIMIT ? OFFSET ?
            )
            SELECT s.*,
                COALESCE(
                    (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                     FROM messages m
                     WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                     ORDER BY m.timestamp, m.id LIMIT 1),
                    ''
                ) AS _preview_raw,
                COALESCE(
                    (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                    s.started_at
                ) AS last_active,
                selected._effective_last_active AS _effective_last_active
            FROM selected
            JOIN sessions s ON s.id = selected.id
            ORDER BY selected._effective_last_active DESC,
                     selected._selected_started_at DESC,
                     selected.id DESC
        """
        with self._read_ctx() as conn:
            rows = conn.execute(query, params + [limit, offset]).fetchall()
        return self._finish_session_list_rows(
            rows,
            project_compression_tips=project_compression_tips,
            include_children=False,
        )

    @staticmethod
    def _active_duplicate_tool_result_ids(conn, session_id: str) -> dict:
        """``{tool_call_id: count}`` for ids with more than one ACTIVE ``role='tool'``
        row in *session_id*. A count, not a set: a THIRD copy of an id that was
        already duplicated is still an introduced duplicate (FleetReview #1054)."""
        return {
            row[0]: int(row[1])
            for row in conn.execute(
                "SELECT tool_call_id, COUNT(*) FROM messages "
                "WHERE session_id = ? AND active = 1 AND role = 'tool' "
                "AND tool_call_id IS NOT NULL AND tool_call_id != '' "
                "GROUP BY tool_call_id HAVING COUNT(*) > 1",
                (session_id,),
            ).fetchall()
        }

    def _clone_message_tail_rows(
        self,
        conn,
        row_ids: list[int],
        session_id: str,
        *,
        retarget: bool = False,
    ) -> None:
        """Re-insert existing message rows as fresh active rows (pure SQL clone).

        Column-exact except ``id``/``active``/``compacted`` (and
        ``session_id`` when *retarget* redirects the clone into
        *session_id*): new id, active=1, compacted=0, all other fields exact
        — no decode/re-encode round trip, no field drift. Used by the
        compression rotation and archive paths to re-sequence a concurrent
        tail after the compacted set.

        Denorm contract (test_session_list_denorm_reland): every message
        INSERT path must keep ``effective_last_active`` correct, so this
        always ends with _recompute_effective_last_active_for_session for
        the receiving session.
        """
        if not row_ids:
            return
        placeholders = ",".join("?" for _ in row_ids)
        excluded = ("id", "active", "compacted") + (
            ("session_id",) if retarget else ()
        )
        clone_cols = [
            c for c in self._message_column_names(conn) if c not in excluded
        ]
        col_list = ", ".join(clone_cols)
        if retarget:
            conn.execute(
                f"INSERT INTO messages ({col_list}, session_id, active, compacted) "
                f"SELECT {col_list}, ?, 1, 0 FROM messages "
                f"WHERE id IN ({placeholders}) ORDER BY id",
                [session_id, *row_ids],
            )
        else:
            conn.execute(
                f"INSERT INTO messages ({col_list}, active, compacted) "
                f"SELECT {col_list}, 1, 0 FROM messages "
                f"WHERE id IN ({placeholders}) ORDER BY id",
                row_ids,
            )
        self._recompute_effective_last_active_for_session(conn, session_id)

    def _raise_if_rewind_would_orphan_tool(
        self, session_id: str, target_message_id: int, conn=None
    ) -> None:
        """Fail before an id-range rewind can leave a tool row without owner.

        ``conn``: when supplied, the read runs on the caller's live write
        connection. rewind_to_message now calls this from INSIDE
        ``_execute_write``, which already holds ``self._lock``; re-acquiring
        that non-reentrant lock here would deadlock.
        """
        if conn is not None:
            rows = conn.execute(
                "SELECT id, role, tool_call_id, tool_calls FROM messages "
                "WHERE session_id = ? AND active = 1 ORDER BY id",
                (session_id,),
            ).fetchall()
        else:
            with self._read_ctx() as read_conn:
                rows = read_conn.execute(
                    "SELECT id, role, tool_call_id, tool_calls FROM messages "
                    "WHERE session_id = ? AND active = 1 ORDER BY id",
                    (session_id,),
                ).fetchall()

        assistant_call_ids: set[str] = set()
        for row in rows:
            if row["id"] < target_message_id or row["role"] != "assistant":
                continue
            raw = row["tool_calls"]
            if not raw:
                continue
            try:
                calls = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                calls = []
            if isinstance(calls, dict):
                calls = [calls]
            if not isinstance(calls, list):
                continue
            for call in calls:
                if isinstance(call, dict) and call.get("id"):
                    assistant_call_ids.add(str(call["id"]))

        if not assistant_call_ids:
            return

        for row in rows:
            if row["id"] >= target_message_id or row["role"] != "tool":
                continue
            call_id = row["tool_call_id"]
            if call_id and str(call_id) in assistant_call_ids:
                raise RewindWouldOrphanError(
                    "rewind would orphan active tool row "
                    f"id={row['id']} by deactivating its assistant owner "
                    f"at or after target id={target_message_id}"
                )

    def restore_ids(self, session_id: str, ids: list[int]) -> int:
        """Reactivate the inactive rows in ``ids`` for ``session_id``.

        Idempotent: rows that are already active, from another session, or
        absent are skipped. ``redo_count`` is intentionally not bumped here;
        the shared undo/redo core owns that single command-level counter.
        """
        bounded_ids = [int(i) for i in ids]
        if not bounded_ids:
            return 0

        def _do(conn):
            placeholders = ",".join("?" for _ in bounded_ids)
            cursor = conn.execute(
                f"UPDATE messages SET active = 1 "
                f"WHERE session_id = ? AND id IN ({placeholders}) AND active = 0",
                (session_id, *bounded_ids),
            )
            return cursor.rowcount

        return self._execute_write(_do)

    def bump_redo_count(self, session_id: str) -> None:
        """Increment ``sessions.redo_count`` by one (once per /redo command).

        Public helper so the shared undo/redo core doesn't reach into the
        private ``_execute_write``. Counter asymmetry is intentional:
        ``rewind_count`` bumps per low-level ``rewind_to_message`` call;
        ``redo_count`` bumps once per /redo command, regardless of M.
        """
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET redo_count = COALESCE(redo_count, 0) + 1 "
                "WHERE id = ?",
                (session_id,),
            )

        self._execute_write(_do)

    def search_sessions_by_title(
        self,
        query: str,
        limit: int = 20,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        """Search surfaced sessions by title, channel/thread name, and platform.

        Titles are human-assigned intent (``/title`` on any platform, the
        desktop rename action, auto-titling), so a title hit should outrank a
        message-content hit in cross-surface search. Beyond titles, sessions
        born on messaging platforms carry ``display_name`` (the gateway's
        presentation path, e.g. ``"Daemonarchy / #general / My Thread"``) and
        ``source`` (the platform id) — both are searched so a query like
        ``"general discord"`` surfaces that channel's sessions even when no
        title mentions it.

        Matching is per-token with partial credit: every whitespace token that
        hits the title, the display path, or the platform name/alias counts.
        Rows matching more tokens rank first; ties break on where the best
        match landed (whole-phrase title exact > prefix > substring > token in
        title > token in channel/thread path > platform-only), then recency
        (``started_at`` DESC). Only listable rows are returned (sub-agent runs
        and compression continuations excluded — same visibility contract as
        the sidebar).

        A plain ``LIKE`` scan is deliberate: ``sessions`` is a small table
        (tens of thousands of rows), so no FTS index is warranted.
        """
        needle = (query or "").strip().lower()
        if not needle or limit <= 0:
            return []

        tokens = [t for t in needle.split() if t]

        # Candidate fetch: any token substring-hits title or display_name, or
        # names a platform. Python does the real ranking; SQL just narrows.
        or_clauses: list[str] = []
        params: list[Any] = []
        for tok in tokens:
            or_clauses.append("LOWER(COALESCE(s.title, '')) LIKE ? ESCAPE '\\'")
            params.append(_session_title_search_like(tok))
            or_clauses.append(
                "LOWER(COALESCE(s.display_name, '')) LIKE ? ESCAPE '\\'"
            )
            params.append(_session_title_search_like(tok))
        platform_sources = _session_title_search_platform_sources(tokens)
        if platform_sources:
            marks = ",".join("?" for _ in platform_sources)
            or_clauses.append(f"s.source IN ({marks})")
            params.extend(platform_sources)

        where = [
            f"({' OR '.join(or_clauses)})",
            # Findable rows carry human-facing text: a title or a display path.
            "(COALESCE(TRIM(s.title), '') != '' OR "
            " COALESCE(TRIM(s.display_name), '') != '')",
            _LISTABLE_CHILD_SQL,
            f"{_delegate_from_json('s.model_config')} IS NULL",
        ]
        if not include_archived:
            where.append("s.archived = 0")

        with self._read_ctx() as conn:
            rows = conn.execute(
                "SELECT s.id, s.title, s.display_name, s.source, s.model, "
                "s.started_at, "
                "(SELECT m.content FROM messages m "
                " WHERE m.session_id = s.id AND m.role = 'user' "
                " ORDER BY m.timestamp ASC LIMIT 1) AS preview "
                f"FROM sessions s WHERE {' AND '.join(where)} "
                "ORDER BY s.started_at DESC "
                "LIMIT ?",
                params + [max(limit * 8, 80)],
            ).fetchall()

        ranked = sorted(
            enumerate(rows),
            key=lambda item: (
                *_session_title_search_score(item[1], tokens, needle),
                item[0],
            ),
        )
        out: list[dict[str, Any]] = []
        for _, row in ranked[:limit]:
            if _session_title_search_score(row, tokens, needle)[0] == 0:
                continue  # candidate row that no token actually scored on
            d = dict(row)
            preview = (d.get("preview") or "").strip()
            d["preview"] = preview[:200] if preview else ""
            out.append(d)
        return out

    def session_counts_by_source(
        self,
        include_archived: bool = False,
        archived_only: bool = False,
        include_children: bool = False,
    ) -> dict[str, int]:
        """Count sessions by source without hydrating session rows.

        Mirrors the picker/listing surface by hiding non-listable child rows
        unless ``include_children`` is set. Empty/NULL sources retain the legacy
        dashboard stats fallback of ``"cli"``.
        """
        where_clauses = []

        if not include_children:
            where_clauses.append(_LISTABLE_CHILD_SQL)
            where_clauses.append(f"{_delegate_from_json('s.model_config')} IS NULL")
        if archived_only:
            where_clauses.append("s.archived = 1")
        elif not include_archived:
            where_clauses.append("s.archived = 0")

        where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        query = f"""
            SELECT COALESCE(NULLIF(s.source, ''), 'cli') AS source, COUNT(*) AS count
            FROM sessions s{where_sql}
            GROUP BY COALESCE(NULLIF(s.source, ''), 'cli')
            ORDER BY source
        """
        with self._read_ctx() as conn:
            rows = conn.execute(query).fetchall()
        return {str(row["source"] or "cli"): int(row["count"]) for row in rows}


class AsyncSessionDB:
    """Async door onto SessionDB: every call runs via asyncio.to_thread so a blocking SQLite call
    never freezes the event loop (no method returns a live cursor)."""

    def __init__(self, db: SessionDB) -> None:
        self._db = db

    def __getattr__(self, name: str):
        attr = getattr(self._db, name)
        if not callable(attr):
            return attr
        async def _offloaded(*args, **kwargs):
            return await asyncio.to_thread(attr, *args, **kwargs)
        return _offloaded
