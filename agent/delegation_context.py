"""Context-local state for delegate_task child execution.

A Hermes process may itself be a Kanban dispatcher worker with HERMES_KANBAN_* in
os.environ. In-process delegate_task children and cron jobs fired via
``cronjob(action="run")`` are NOT dispatcher-owned, so identity gates must fail
closed for them without mutating the process-global environment.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from typing import Callable, Iterator, Mapping, MutableMapping, TypeVar, overload

from agent import execution
from hermes_constants import DELEGATED_CHILD_ENV_MARKER, KANBAN_ENV_KEYS
from hermes_scope import _STATE as _SCOPE_STATE, current_state

_log = logging.getLogger(__name__)
_T = TypeVar("_T", bool, str)

_DELEGATED_CHILD_CONTEXT: ContextVar[bool] = ContextVar("hermes_delegated_child_context", default=False)
# The delegation's own id, fixed at entry: compression rotates the child's session id mid-run, and
# resources scoped to the delegation (execute_code kernels) must keep one owner across rotations.
_DELEGATION_ID: ContextVar[str] = ContextVar("hermes_delegation_id", default="")
# Any in-process execution that is NOT the dispatcher-owned worker (cron jobs). Kept separate
# so delegate_task-specific behaviour (subprocess env scrubbing, its error strings) is unchanged.
_NON_DISPATCHER_OWNED_CONTEXT: ContextVar[bool] = ContextVar("hermes_non_dispatcher_owned_context", default=False)
# Session id of the agent that started the delegate_task tree (set by the outermost child context).
_DELEGATION_ROOT: ContextVar[str] = ContextVar("hermes_delegation_root", default="")
# child session id -> tree root, written by the builder (see register_delegation_root).
_ROOT_BY_CHILD: dict[str, str] = {}
_ROOT_BY_CHILD_LOCK = threading.Lock()  # builders of different sessions run at once

# Records WHICH process the dispatcher's Kanban grant belongs to. See
# ``owns_kanban_worker_authority`` — this is the anchor that makes worker
# authorization non-transitive across an ordinary subprocess boundary.
KANBAN_OWNER_PID_ENV = "HERMES_KANBAN_OWNER_PID"

# Single-use sentinel the dispatcher stamps instead of a pid. ``Popen`` cannot
# know the child's pid before it execs, so the dispatcher writes this and the
# first Hermes CLI process to boot rewrites it to its own pid
# (``claim_kanban_worker_authority``). Because the grant is consumed on the way
# in, every LATER process in that tree inherits a resolved pid that is not its
# own and therefore cannot re-claim it.
KANBAN_OWNER_PID_PENDING = "pending"

# "1" / "0": whether the worker's card decomposes into child cards (prompt_builder.kanban_guidance). Not an
# identity key: it is read only after owned_kanban_task() and every spawn resets it.
KANBAN_DECOMPOSES_ENV = "HERMES_KANBAN_DECOMPOSES"
# "closed" on a worker started cut down (hermes_cli.kanban_worker_loadout). Reset at every spawn, read by closed_worker().
KANBAN_LOADOUT_ENV = "HERMES_KANBAN_LOADOUT"


_LOGGED_MISMATCHES: set[tuple[str, str, str]] = set()
# ``records.executions`` per profile home bound in ``hermes_scope`` (None: the process's own), read at the first question
# and kept: these predicates run on every tool call. _OFF_HOMES repeats the homes that read off, for the hot path.
_MODES: dict[str | None, str] = {}
_OFF_HOMES: set[str | None] = set()
_child_flag, _scope_node = _DELEGATED_CHILD_CONTEXT.get, _SCOPE_STATE.get


def _executions_mode() -> str:
    """Which of its two answers a predicate below gives. ``off``: the variables and context flags. ``shadow``: the
    same, and log where ``agent.execution`` differs. ``on``: ``agent.execution``. A switch that cannot be read is off."""
    home = current_state().home
    mode = _MODES.get(home)
    if mode is None:
        try:
            from hermes_cli.record_switch import active_mode

            mode = active_mode("executions")
        except execution.FAULTS as exc:  # trimmed install, corrupt config, backend down: a question must be answered
            mode = "off"
            execution.warn(_log, "records.executions could not be read, off for this process: %r", exc)
        _MODES[home] = mode
        if mode == "off":
            _OFF_HOMES.add(home)
    return mode


def _answer(old: Callable[[], _T], new: Callable[[], _T]) -> _T:
    mode = _executions_mode()
    if mode == "on":
        return new()
    was = old()
    if mode == "shadow":
        with suppress(*execution.FAULTS):  # shadow only watches: neither the new answer nor the log may reach the caller
            _log_difference(was, new)
    return was


def _log_difference(was: bool | str, new: Callable[[], bool | str]) -> None:
    now: object
    try:
        now = new()
        if now == was:
            return
        kind = execution.current().kind
    except execution.FAULTS as exc:  # the fault is the difference logged below
        now, kind = exc, "error"
    predicate = caller = sys._getframe(2)
    while caller.f_code.co_filename == __file__ and caller.f_back:
        caller = caller.f_back
    where, name = f"{caller.f_code.co_filename}:{caller.f_lineno}", predicate.f_code.co_name
    if (key := (name, where, kind)) not in _LOGGED_MISMATCHES:  # once per call site: some run on every tool call
        _LOGGED_MISMATCHES.add(key)
        _log.warning("record_mismatch name=executions key=%s old=%r new=%r kind=%s pid=%d caller=%s",
                     name, was, now, kind, os.getpid(), where)


def _live_dispatched_worker_roots(procs: list) -> set[int]:
    """Only dispatcher-recorded live runs can escape a caller's tree cleanup.

    Environment and argv are child-controlled, not lifecycle authority. Read every
    board once (a worker dispatched with ``--board <other>`` is recorded only on
    that board), without migrations or writes; an unreadable board contributes
    nothing (fail closed).
    """
    if not procs:
        return set()
    try:
        import sqlite3
        from hermes_cli.kanban_db import (
            _board_db_path_ignoring_pin, _normalize_board_slug, boards_root, kanban_db_path,
            skip_reserved_board_dir,
        )
        from hermes_cli.kanban_db_dispatch import _fingerprints_agree, _process_fingerprint

        paths = {kanban_db_path().resolve()}
        # Prism f67814337e1f: per-directory discovery. list_boards() reads every board.json first and one
        # malformed file would hide every other board; here a bad entry costs only itself.
        try:
            root = boards_root()
            children = sorted(root.iterdir()) if root.is_dir() else []
        except Exception:
            children = []
        for child in children:
            try:
                if not child.is_dir() or skip_reserved_board_dir(child):
                    continue
                paths.add(_board_db_path_ignoring_pin(_normalize_board_slug(child.name)).resolve())
            except Exception:
                continue
        rows = []
        for path in paths:
            try:
                conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)
                try:
                    rows += conn.execute(
                        "SELECT r.worker_pid, r.worker_started_at FROM task_runs r "
                        "JOIN tasks t ON t.current_run_id = r.id "
                        "WHERE r.ended_at IS NULL AND r.worker_pid = t.worker_pid"
                    ).fetchall()
                finally:
                    conn.close()
            except Exception:
                continue
        candidates = {proc.pid for proc in procs}
        return {
            pid for pid, started_at in rows
            if pid in candidates and started_at
            and _fingerprints_agree(str(started_at), _process_fingerprint(pid))
        }
    except Exception:
        return set()


def spare_dispatched_workers(procs: list) -> list:
    """Drop dispatched Kanban workers and their subtrees from a tree-kill snapshot.

    A worker is a child of whatever process ran the dispatcher tick: a
    ``hermes kanban dispatch`` started from a terminal-tool call, a cron script,
    code_execution. ``start_new_session=True`` keeps it out of that process's
    group, but every tree-kill that snapshots ``children(recursive=True)`` still
    finds it by ancestry, so a timed-out dispatch call SIGKILLed the 47 workers it
    had spawned (2026-11-02 07:08, t_4d4b30ff). A worker outlives its spawner;
    its own lifecycle (max_runtime, reclaim, reap) belongs to the board.
    """
    roots = _live_dispatched_worker_roots(procs)
    if not roots:
        return procs

    def protected(proc) -> bool:
        if proc.pid in roots:
            return True
        try:
            if os.getsid(proc.pid) in roots:
                return True
            return any(a.pid in roots for a in proc.parents())
        except Exception:
            return False

    return [proc for proc in procs if not protected(proc)]


@contextmanager
def delegated_child_context(session_id: str | None = None, *, delegation_id: str | None = None) -> Iterator[None]:
    """Mark child execution and isolate its task-local session identity. Even a context
    entered without an id must restore the parent's session ContextVar (child
    construction calls ``set_current_session_id``). ``delegation_id`` (default *session_id*)
    names the delegation for :func:`current_delegation_id` and outlives session id rotations."""
    from gateway.session_context import resolve_current_session_id

    root_token = None
    if not _DELEGATION_ROOT.get():
        # A child running on an executor thread inherits no ContextVar: take the root its builder
        # registered. Else this is the outermost child, and the bound session is still the parent's.
        root = _ROOT_BY_CHILD.get(session_id or "") or resolve_current_session_id() or ""
        root_token = _DELEGATION_ROOT.set(root)
    token = _DELEGATED_CHILD_CONTEXT.set(True)
    id_token = _DELEGATION_ID.set(delegation_id or session_id or "")
    try:
        from gateway.session_context import scoped_current_session_id  # lazy: it calls is_delegated_child_context()

        child = execution.started_or_unknown("delegate_child", session_id=session_id or "",
                                             root_session_id=_DELEGATION_ROOT.get())
        with execution.enter(child), scoped_current_session_id(session_id):
            yield
    finally:
        _DELEGATION_ID.reset(id_token)
        _DELEGATED_CHILD_CONTEXT.reset(token)
        if root_token is not None:
            _DELEGATION_ROOT.reset(root_token)


def register_delegation_root(child_session_id: str) -> None:
    """Record, on the builder's thread, which tree a new child belongs to: contextvars do not cross
    the executor thread the child runs on, so ``delegated_child_context`` looks it up there."""
    if not child_session_id:
        return
    from gateway.session_context import resolve_current_session_id

    root = _DELEGATION_ROOT.get() or resolve_current_session_id() or ""
    if root:
        with _ROOT_BY_CHILD_LOCK:
            if len(_ROOT_BY_CHILD) >= 4096:  # bounded: drop the oldest
                _ROOT_BY_CHILD.pop(next(iter(_ROOT_BY_CHILD)), None)
            _ROOT_BY_CHILD[child_session_id] = root


def delegation_root_session_id() -> str:
    """Session id of the top-level agent whose delegate_task tree this execution runs in; ``""``
    outside a delegated child. Per-tree accounting (web_search budget) keys on it."""
    return _DELEGATION_ROOT.get()


def is_delegated_child_context() -> bool:
    """Return True while code is running for a delegate_task child."""
    node = _scope_node()  # current_state() spelled out: with the switch off this costs under twice the bare flag
    if (None if node is None else node.state.home) in _OFF_HOMES:
        return _child_flag()
    return _answer(_child_flag,
                   lambda: any(e.kind == "delegate_child" for e in execution.lineage()))


def owns_kanban_worker_authority() -> bool:
    """Return True only when THIS process is the dispatcher's granted worker.

    The dispatcher's ``HERMES_KANBAN_*`` vars are ambient process environment,
    and ambient environment is inherited by *every* child process. That makes
    them proof that a Kanban grant exists somewhere in this process tree — not
    proof that it belongs to the process reading them. An ordinary nested
    ``hermes chat`` launched from a worker's own shell inherited the whole set
    and completed its parent's card with an unrelated summary while the owning
    worker was still running (2026-08-12, card ``t_09b90233``).

    ``HERMES_KANBAN_OWNER_PID`` closes that hole. The dispatcher stamps the pid
    it is about to spawn, and this predicate requires that pid to equal
    ``os.getpid()``. A child inherits the *grant* but cannot inherit the
    *identity the grant names*: its pid necessarily differs, so authority stops
    at exactly one process. Authorization becomes explicit and non-transitive
    instead of ambient.

    No ``HERMES_KANBAN_TASK`` means no grant exists, so the answer is False:
    a script or cron ``hermes kanban create`` is an operator, not a worker
    (t_39f5f042; failing open there skipped the boomerang home default).

    Hand-started workers must opt in with ``hermes chat --kanban-worker``.
    """
    return _answer(_env_grant_is_ours, lambda: any(e.owns_card for e in execution.lineage()))


def _env_grant_is_ours() -> bool:
    if not (os.environ.get("HERMES_KANBAN_TASK") or "").strip():
        return False
    owner = (os.environ.get(KANBAN_OWNER_PID_ENV) or "").strip()
    if not owner:
        return False
    if owner == KANBAN_OWNER_PID_PENDING:
        # The grant was issued but never claimed by a booting CLI. Treat it as
        # unowned rather than as everyone's: an unclaimed grant must not become
        # a second authority for an inheriting child.
        return False
    try:
        return int(owner) == os.getpid()
    except (TypeError, ValueError):
        # A corrupt marker is not a grant. Refuse rather than guess.
        return False


def claim_kanban_worker_authority() -> bool:
    """Bind a pending dispatcher grant to THIS process. Idempotent.

    Called once during CLI startup. Converts the dispatcher's single-use
    ``pending`` sentinel into this process's concrete pid, so the grant is
    consumed exactly once by the process the dispatcher actually spawned.
    Every later process in the tree inherits the resolved pid, sees it is not
    its own, and is refused.

    Returns True when this call bound the grant. Re-entrant calls from the
    owning process return True without rewriting; any other state is left
    untouched so a non-worker CLI can never mint authority for itself.
    """
    import os

    owner = (os.environ.get(KANBAN_OWNER_PID_ENV) or "").strip()
    if owner == KANBAN_OWNER_PID_PENDING:
        os.environ[KANBAN_OWNER_PID_ENV] = str(os.getpid())
        return True
    return owner == str(os.getpid())


def current_delegation_id() -> str:
    """The innermost delegation's id as entered (``""`` outside one), unchanged by compression."""
    return _DELEGATION_ID.get()


_CronTokens = tuple[Token[bool], Token[tuple[execution.Execution, ...]]]


def enter_non_dispatcher_owned_context(session_id: str = "") -> _CronTokens:
    """Token form of :func:`non_dispatcher_owned_context` for long try/finally scopes. *session_id*: the cron job's."""
    job = execution.started_or_unknown("cron_job", session_id=session_id)  # first: a flag set before a fault would stay
    return _NON_DISPATCHER_OWNED_CONTEXT.set(True), execution.push(job)


def exit_non_dispatcher_owned_context(tokens: _CronTokens) -> None:
    """Restore what :func:`enter_non_dispatcher_owned_context` saved."""
    flag, entered = tokens
    execution.pop(entered)
    _NON_DISPATCHER_OWNED_CONTEXT.reset(flag)


@contextmanager
def non_dispatcher_owned_context() -> Iterator[None]:
    """Mark in-process execution that does NOT own the dispatcher's Kanban task; without it
    a cron agent run inside a worker is misread as that worker (kanban toolset force-added,
    ``kanban_complete`` defaulting to its task). ContextVar-scoped rather than clearing
    os.environ, which the worker's claim heartbeat and concurrent readers share."""
    token = enter_non_dispatcher_owned_context()
    try:
        yield
    finally:
        exit_non_dispatcher_owned_context(token)


def is_dispatcher_owned_worker_context() -> bool:
    """The single predicate every ``HERMES_KANBAN_*`` identity gate should use.

    False for delegate_task children, for cron jobs fired in-process from a worker, and
    (fork #586) for ordinary child processes that merely inherited a worker's environment.
    """
    return _answer(_flags_say_worker, lambda: bool(_execution_card()))


def _flags_say_worker() -> bool:
    if (_DELEGATED_CHILD_CONTEXT.get() or os.environ.get(DELEGATED_CHILD_ENV_MARKER)
            or _NON_DISPATCHER_OWNED_CONTEXT.get()):
        return False
    return _env_grant_is_ours()


def _execution_card() -> str:
    """The card the current execution owns, ``""`` for none. A process that carries the descendant marker is never a
    worker, even with a task variable and no owner stamp."""
    now = execution.current()
    return (now.task_id or "") if now.owns_card and not os.environ.get(DELEGATED_CHILD_ENV_MARKER) else ""


def explicit_board_intent_is_pinned() -> bool:
    """Whether an explicit kanban ``board=`` argument must still resolve through
    the dispatcher-injected env pins (``HERMES_KANBAN_DB`` & friends) rather than
    its own board directory.

    True for in-process delegate children, descendants carrying
    :data:`DELEGATED_CHILD_ENV_MARKER`, and dispatched workers
    (``HERMES_KANBAN_TASK`` set). The pins are the "workers physically cannot
    see other boards" isolation, and :func:`kanban_path_is_fenced` checks the
    pinned path / fenced root — an explicit board that resolved elsewhere would
    also escape that fence. Outside these fences an explicit board is the
    caller's own intent and wins.
    """
    if is_delegated_child_context():
        return True
    if os.environ.get(DELEGATED_CHILD_ENV_MARKER):
        return True
    return bool((os.environ.get("HERMES_KANBAN_TASK") or "").strip())


def given_with_the_card(name: str) -> bool:
    """Whether *name* is a ``HERMES_KANBAN_*`` variable this process holds below a card: the dispatcher's board and
    workspace pins, which no ``.env`` load may replace. (``KANBAN_ENV_KEYS`` never come from a ``.env`` at all.) Without
    a card these are ordinary settings, and the ``.env`` wins over the shell. Reads the variables only: it runs while
    the environment is loaded, before any config may be read. Any letter case, as ``is_launch_only_env_key``: on Windows
    ``hermes_kanban_db=`` sets ``HERMES_KANBAN_DB``."""
    name = name.upper()
    return (name.startswith("HERMES_KANBAN_") and name in os.environ
            and bool(os.environ.get("HERMES_KANBAN_TASK") or os.environ.get(DELEGATED_CHILD_ENV_MARKER)))


def owned_kanban_task() -> str:
    """The board task this execution OWNS: ``HERMES_KANBAN_TASK`` for the dispatcher-owned
    worker, ``""`` otherwise. Tool access is not worker identity — a profile can expose the
    kanban toolset interactively, and children/cron runs inherit the env var — so every
    reader that turns the task id into worker behaviour (guidance, stop nudge, terminal
    outcomes) goes through this one helper."""
    return _answer(lambda: (os.environ.get("HERMES_KANBAN_TASK") or "").strip() if _flags_say_worker() else "",
                   _execution_card)


def closed_worker() -> bool:
    """Whether this process is a worker started cut down: its prompt holds no built-in memory and no auto-loaded skill."""
    return bool(owned_kanban_task()) and os.environ.get(KANBAN_LOADOUT_ENV) == "closed"


def is_delegated_child_process_context() -> bool:
    """Return True in this process or a subprocess spawned by a child."""
    return is_delegated_child_context() or bool(os.environ.get(DELEGATED_CHILD_ENV_MARKER))


def _fenced_kanban_root() -> str:
    """The board root this process's Kanban lineage lives under (``kanban_home()``); ``"1"`` when it
    cannot be resolved, which readers treat as "fence every board" (the pre-path marker)."""
    try:
        from hermes_cli.kanban_db import kanban_home
        return str(kanban_home())
    except Exception:
        return "1"


#: A card-event helper's grant for its own card on a board that is on another computer (``hermes_cli.kanban_helper_door``);
#: set around the helper's start, and only then.
KANBAN_HELPER_DOOR: ContextVar[str] = ContextVar("kanban_helper_door", default="")
KANBAN_HELPER_DOOR_ENV = "HERMES_KANBAN_HELPER_DOOR"


def scrub_kanban_env(env: Mapping[str, str] | MutableMapping[str, str]) -> dict[str, str]:
    """Remove worker identity, retaining board/location and an inherited write fence.

    TASK absence alone would promote a descendant to an orchestrator. The marker
    survives later execs, including scripts that remove TASK themselves. This is
    cooperative runtime scoping, not confinement of code with direct SQLite access.

    The marker's value is the fenced board ROOT, so the fence applies to the lineage's
    board and not to every Kanban DB the descendant touches: a child running a repro
    against a temp ``HERMES_HOME`` got a silently read-only board there. An inherited
    path-valued marker is kept (a grandchild that moved HERMES_HOME must not re-fence
    onto its scratch root and unfence the real one).
    """
    cleaned = {k: v for k, v in env.items() if k not in KANBAN_ENV_KEYS}
    # Only the gateway mints ``kanban`` sessions: a descendant ``hermes chat`` sending it is refused.
    if cleaned.get("HERMES_SESSION_SOURCE") == "kanban":
        del cleaned["HERMES_SESSION_SOURCE"]
    inherited = str(env.get(DELEGATED_CHILD_ENV_MARKER) or "")
    cleaned[DELEGATED_CHILD_ENV_MARKER] = inherited if inherited and inherited != "1" else _fenced_kanban_root()
    cleaned.pop(KANBAN_HELPER_DOOR_ENV, None)       # an inherited one is another child's
    if door := KANBAN_HELPER_DOOR.get():
        cleaned[KANBAN_HELPER_DOOR_ENV] = door
    return cleaned


def kanban_path_is_fenced(path: os.PathLike[str] | str) -> bool:
    """Whether Kanban mutations at *path* (a board DB or board-metadata root) are denied for this
    process: always for an in-process delegate child (the parent's own board); for a spawned
    descendant only when *path* is the dispatcher-pinned ``HERMES_KANBAN_DB`` or lies under the
    fenced root the marker carries. A legacy ``"1"`` marker fences everything."""
    if is_delegated_child_context():
        return True
    marker = os.environ.get(DELEGATED_CHILD_ENV_MARKER, "")
    if not marker:
        return False
    if marker == "1":
        return True
    from pathlib import Path
    target = Path(path).expanduser().resolve()
    pinned = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pinned and target == Path(pinned).expanduser().resolve():
        return True
    try:
        target.relative_to(Path(marker).expanduser().resolve())
    except ValueError:
        return False
    return True


@overload
def delegated_child_subprocess_env(env: Mapping[str, str]) -> dict[str, str]: ...


@overload
def delegated_child_subprocess_env(env: None = None) -> dict[str, str] | None: ...


def delegated_child_subprocess_env(
    env: Mapping[str, str] | MutableMapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Carry worker/delegate descendant denial across a real process spawn.

    Location and credentials are untouched; callers retain their existing secret policy.
    Dispatcher workers and supervised tool transports grant their own explicit scope.
    """
    if not (is_delegated_child_process_context() or os.environ.get("HERMES_KANBAN_TASK")
            or (env and (env.get("HERMES_KANBAN_TASK") or env.get(DELEGATED_CHILD_ENV_MARKER)))):
        return None if env is None else dict(env)
    return scrub_kanban_env(os.environ if env is None else env)