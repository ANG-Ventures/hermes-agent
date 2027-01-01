"""Shared identity helpers for dispatcher-spawned Kanban workers.

Two concerns live here:

* ``resolve_kanban_worker_chat_identity`` — the worker's chat id / display name.
* ``resolve_comment_provenance`` — the *trusted* per-run / per-session
  attribution stamped onto a comment. Two concurrent sessions running the SAME
  profile used to be indistinguishable on the board (both rendered as
  ``apollo``); this resolves the run id and a bounded session fingerprint from
  runtime context so they no longer are.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Optional

from agent import execution
from hermes_cli import kanban_actors, record_switch

_log = logging.getLogger(__name__)

# Coding harnesses a person can use the board from (``tools/kanban_external_session.py``).
HARNESSES = ("claude-code", "codex", "agy", "grok", "pi", "opencode")
_EXTERNAL_SESSION_ID = re.compile(rf"mcp-({'|'.join(HARNESSES)})-[0-9a-f]{{12}}")

# This process is a ``--kanban-only`` server, or answers a call one forwarded. An id alone proves nothing: a client of
# the API server chooses its own session id.
external_server: bool = False


def inherited_card() -> Optional[str]:
    """The card this process runs under, for a guard that refuses on it. A process no entry point of ours described
    (a script that imports our modules) is described from its variables here, so it is refused too.
    Never a grant: only ``owns_card`` is one."""
    undescribed = any(asker.kind == "unknown" for asker in execution.lineage())  # a job started in one names no card
    return execution.current().task_id or (execution.from_process_env().task_id if undescribed else None)


def harness_of(session_id: Optional[str]) -> Optional[str]:
    """The harness the calling session runs in, or None for a session that did not come through the board server."""
    return _harness_named(session_id) if external_server else None


def _harness_named(session_id: Optional[str]) -> Optional[str]:
    match = _EXTERNAL_SESSION_ID.fullmatch(session_id or "")
    return match.group(1) if match else None


#: Login providers whose Session is a shared credential rather than a person
#: (``plugins/dashboard_auth/session_token``: ``HERMES_DASHBOARD_SESSION_TOKEN``).
_NON_PERSON_LOGIN_PROVIDERS = frozenset({"session-token"})


def signed_in_user(session: object) -> str:
    """The name of a dashboard's verified login, or ``""`` when nobody signed in (loopback, or a shared credential)."""
    if session is not None and getattr(session, "provider", "") not in _NON_PERSON_LOGIN_PROVIDERS:
        # Comments are worker task context sent to model providers: never an email address.
        # Self-hosted OIDC falls back to the email for display_name, so strip any to its local part.
        for attr in ("display_name", "user_id"):
            value = str(getattr(session, attr, "") or "").strip().partition("@")[0].strip()
            if value:
                return value
    return ""


def audit_author(session_ids: Iterable[str], profile: Optional[str]) -> str:
    """Who signs the board's own comment about a mutation. A harness session signs as its harness: the profile it was
    started from may be an operator's, and an operator's comment counts as a ruling (``find_ruled_parent``)."""
    return next(filter(None, map(harness_of, session_ids)), None) or profile or "user"


def harness_made(conn: sqlite3.Connection, task_id: str) -> bool:
    """Whether an external session created the card, by the session its ``created`` event was stamped with."""
    from hermes_cli.kanban_db import list_events

    created = next((event for event in list_events(conn, task_id) if event.kind == "created"), None)
    return bool(created and _harness_named(created.actor_session_id))


def resolve_kanban_worker_chat_identity(
    env: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(chat_id, chat_name)`` from the worker's pinned environment."""
    source = os.environ if env is None else env
    task_id = (execution.current().task_id if env is None else (env.get("HERMES_KANBAN_TASK") or "").strip()) or ""
    board = ""
    if task_id:
        # S7: the board is derived from the DB pin, never read from a slug env var.
        pin = (source.get("HERMES_KANBAN_DB") or "").strip()
        if pin:
            from hermes_cli.kanban_db_board_registry import board_named_by_pin

            if env is None:
                board = board_named_by_pin(pin)
            else:
                board = board_named_by_pin(str(_env_path(source, pin)), home=_env_kanban_root(source))
    chat_name = (
        " / ".join(part for part in ("kanban", board, task_id) if part)
        if task_id
        else ""
    )
    return task_id, chat_name


def _env_path(env: Mapping[str, str], raw: str):
    """``raw`` (a path a described env carries) with a leading ``~`` expanded against THAT env's
    ``HOME``, never this process's (Prism 9342cb794d7b, ba00e8f88abd). The ONE expansion every
    env-described path in this module goes through; process ``expanduser`` only when the env has
    no ``HOME``.
    """
    from pathlib import Path

    env_home = (env.get("HOME") or "").strip()
    if env_home and (raw == "~" or raw.startswith("~/")):
        return Path(env_home + raw[1:])
    return Path(raw).expanduser()


def _env_kanban_root(env: Mapping[str, str]):
    """The Hermes root a described env's board registry lives under (Prism f984ec16d458).

    Same order as ``kanban_db.kanban_home``, read from ``env`` instead of the process: an explicit
    ``HERMES_KANBAN_HOME``, else the root of its ``HERMES_HOME``, else the default root under its
    ``HOME`` + ``HERMES_DATA_DIR_SUFFIX`` (Prism 03487e108873, 976039e81f74). ``None`` (use the
    process root) when the env names none of them, or when the root it describes resolves to the
    root the same inputs mean in THIS process: its default root (Prism 2be710857d51), or its own
    ``HERMES_KANBAN_HOME`` for an env that names one. Like is compared with like, never with
    ``kanban_home()``: that is the process's override/sandbox root, which an env naming only HOME
    never matches, so a sandboxed process would be sent to the live registry (Prism 0c5ff7fb032a).
    A resolve error is ``None`` too: the process root carries every isolation guard, the env root
    may be the live one. Paths go through :func:`_env_path`.
    """
    from pathlib import Path

    from hermes_constants import get_default_hermes_root

    explicit = (env.get("HERMES_KANBAN_HOME") or "").strip()
    home = (env.get("HERMES_HOME") or "").strip()
    try:
        if explicit:
            root = _env_path(env, explicit)
        elif home:
            root = get_default_hermes_root(home=_env_path(env, home))
        elif "HOME" in env or "HERMES_DATA_DIR_SUFFIX" in env:
            # An absent key inherits the process value, never "" (Prism 976039e81f74).
            env_home = (env.get("HOME") or "").strip() or str(Path.home())
            suffix = env.get("HERMES_DATA_DIR_SUFFIX", os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))
            root = Path(env_home) / (".hermes" + suffix)
        else:
            return None
        ours = [get_default_hermes_root()]
        process_explicit = os.environ.get("HERMES_KANBAN_HOME", "").strip()
        if explicit and process_explicit:
            ours.append(_env_path(os.environ, process_explicit))
        resolved = os.path.realpath(root)
        if any(resolved == os.path.realpath(p) for p in ours):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return root


def _resolve_current_session_id() -> Optional[str]:
    """Resolve the active session id, contextvar-first with an env fallback.

    Delegates to ``tools.kanban_tools._current_session_id`` so the gateway
    concurrency rules (per-turn contextvar is authoritative; a cleared "" must
    not fall through to a clobbered global) are enforced in exactly one place.
    Falls back to the raw env var when that import is unavailable (a trimmed
    install without the agent toolset).
    """
    try:
        from tools.kanban_tools import _current_session_id

        return _current_session_id()
    except Exception:
        return os.environ.get("HERMES_SESSION_ID") or None


def _owns_dispatcher_run(env: Mapping[str, str] | None) -> bool:
    """True when this process may attest to ``HERMES_KANBAN_RUN_ID``.

    Ambient ``HERMES_KANBAN_*`` is inherited by every descendant process, so a
    nested Hermes subprocess would otherwise stamp its parent worker's run id
    onto its own comments — attributing a write to a run that never made it.
    Only meaningful for the live process env; an explicit ``env`` mapping is a
    caller-supplied snapshot (the dashboard passes one) and keeps its old
    semantics.
    """
    if env is not None:
        return True
    try:
        from agent.delegation_context import is_dispatcher_owned_worker_context

        return is_dispatcher_owned_worker_context()
    except Exception:
        return True


def resolve_comment_provenance(
    task_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Optional[int], Optional[str]]:
    """Return ``(run_id, session_ref)`` for a comment about ``task_id``.

    Both values come from trusted runtime context only — never from tool args
    or comment text — so a model cannot attribute its writes to another run or
    session (see ``kanban_db.add_comment``'s validation for the write-side
    choke point).

    ``run_id`` is only returned when the run is scoped to
    ``task_id`` (same gate ``_worker_run_id`` applies to complete/block/
    heartbeat). A worker's run attests to its OWN card; stamping it on a
    cross-task comment would claim a write the run never made there.

    ``session_ref`` is the bounded fingerprint of the originating session id and
    is always safe to record: it identifies *which session wrote this*, which is
    the whole point on a cross-task handoff.
    """
    from hermes_cli.kanban_db import derive_session_ref

    source = os.environ if env is None else env
    run_id: Optional[int] = None
    # Card and run from one place: the variables may have changed since this process entered its execution.
    now = execution.current() if env is None else None
    card, raw = (now.task_id, now.run_id) if now else (source.get("HERMES_KANBAN_TASK"), source.get("HERMES_KANBAN_RUN_ID"))
    if card == task_id and _owns_dispatcher_run(env):
        if raw:
            try:
                run_id = int(raw)
            except (TypeError, ValueError):
                run_id = None
            else:
                if run_id <= 0:
                    run_id = None
    if env is None:
        session_id = _resolve_current_session_id()
    else:
        session_id = source.get("HERMES_SESSION_ID") or None
    return run_id, derive_session_ref(session_id)


def _ancestry() -> list[int]:
    """This process, its parent chain, then its session id (pids > 1, deduped)."""
    try:
        import psutil

        me = psutil.Process()
        chain = [me.pid] + [p.pid for p in me.parents()]
    except Exception:
        return []
    try:
        chain.append(os.getsid(0))
    except (AttributeError, OSError):
        pass
    return list(dict.fromkeys(pid for pid in chain if pid > 1))


def _worker_rows(chain: list[int]) -> tuple[dict[int, list[tuple[str, str]]], bool]:
    """``{pid: [(profile, worker_started_at), ...]}`` for every ``task_runs`` row
    whose ``worker_pid`` is in ``chain``, on every live board (newest first).

    Every board is read at its PHYSICAL path, not through the caller's
    ``HERMES_KANBAN_DB`` pin, which would collapse every slug onto one DB
    (Prism 9e1b780a6387); the caller's write-target DB is read too. Rows
    without a profile or fingerprint string are dropped.

    Returns ``(rows, complete)``. ``complete`` is False when the board list or
    ANY board was unreadable (an archived board, or a database with no
    ``task_runs`` table, has no runs to miss; one with a bad ``archived`` flag is
    read like a live one): an unread board may hold the worker row, so
    absence is never proven from an incomplete scan (Prism c6316b5d4c3b),
    while a verified match on a readable board still identifies the worker
    (Prism c4bf93c192f3).
    """
    try:
        from hermes_cli import kanban_db as kb

        paths = {str(kb._board_db_path_ignoring_pin(b["slug"]))
                 for b in [*kb.list_boards(include_archived=False, skip_refused=True), *kb.refused_boards()]
                 if b.get("slug")}
        try:
            paths.add(str(kb.kanban_db_path()))
        except Exception:
            pass
    except Exception:
        return {}, False
    import sqlite3
    from pathlib import Path

    found: dict[int, list[tuple[str, str]]] = {}
    complete = True
    if not chain:
        return found, complete
    marks = ",".join("?" * len(chain))
    for raw in sorted(p for p in paths if p):
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    f"SELECT worker_pid, profile, worker_started_at FROM task_runs "
                    f"WHERE worker_pid IN ({marks}) ORDER BY id DESC", tuple(chain),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            complete = complete and kb.board_db_has_no_runs(path)
            continue
        for pid, profile, started in rows:
            if profile and isinstance(started, str) and started:
                found.setdefault(int(pid), []).append((str(profile), started))
    return found, complete


_ASKED = threading.local()   # ``answers``: what this thread's open :func:`ask_once` has found out


@contextlib.contextmanager
def ask_once() -> Iterator[None]:
    """Until it closes, :func:`worker_ancestor_profile` and :func:`_runs_under_operator_gateway` look once per question
    on this thread and then repeat the answer. Put it around a board write that asks before its lock and again under it:
    each look opens every board, and in a busy gateway a create held the lock for 39 s of them (t_837b4158). The operator
    token is one small file and is read every time: one replaced while the write waits proves nothing any more."""
    if getattr(_ASKED, "answers", None) is not None:
        yield       # inside another one: its answers hold
        return
    _ASKED.answers = {}
    try:
        yield
    finally:
        _ASKED.answers = None


def _asked_once(look: Callable) -> Callable:
    @functools.wraps(look)
    def answer(*question):
        answers = getattr(_ASKED, "answers", None)
        if answers is None:
            return look(*question)
        key = (look, *question)
        if key not in answers:
            answers[key] = look(*question)
        return answers[key]
    return answer


@_asked_once
def worker_ancestor_profile() -> Optional[str]:
    """Profile of the dispatcher-spawned worker this process runs under, or None.

    Read from process identity, not the environment: a worker shell can
    ``env -u HERMES_KANBAN_TASK HERMES_PROFILE=default`` and every env-derived
    identity then reads ``default`` (Prism 41fd439722e6, hermes-agent#1782).
    Candidates are this process, its parent chain, and its SESSION id: workers
    are spawned with ``start_new_session=True`` (worker pid == sid), so a
    double-forked helper that init has adopted still carries the worker's sid
    (Prism d11c14fcd7fe). A run counts only when its recorded ``worker_pid``
    is a candidate AND that pid's spawn fingerprint still matches (a recycled
    pid is never a worker; legacy and ``unverified`` rows are skipped).
    Unreadable psutil/board -> None.
    """
    chain = _ancestry()
    if not chain:
        return None
    found, _complete = _worker_rows(chain)
    if not found:
        return None
    from hermes_cli.kanban_db_dispatch import _fingerprints_agree, _process_fingerprint

    for pid in chain:  # nearest worker ancestor wins; the session id is last
        for profile, started in found.get(pid, ()):
            if "|" in started and _fingerprints_agree(started, _process_fingerprint(pid)):
                return profile
    return None


class _ActorReads:
    """What one :class:`actor_evaluation` has read: the switch once, the registry once, each label once."""

    __slots__ = ("actors", "mode", "open", "registry")

    def __init__(self) -> None:
        self.open = True
        self.mode: Optional[record_switch.Mode] = None
        self.actors: dict[str, kanban_actors.Actor] = {}
        self.registry: Optional[kanban_actors.Registry] = None


_actor_reads: contextvars.ContextVar[Optional[_ActorReads]] = contextvars.ContextVar("actor_reads", default=None)


def _open_reads() -> Optional[_ActorReads]:
    # A task or thread started inside an evaluation keeps the variable after it ended: those answers are old by then.
    reads = _actor_reads.get()
    return reads if reads is not None and reads.open else None


class actor_evaluation:
    """Share one lazy switch read, and one lookup per label, across a synchronous scan, never across ticks.

    A context manager, or a decorator of a plain function: around a coroutine or generator function it would close
    before the body ran."""

    def __enter__(self) -> None:
        self._token = None
        if _open_reads() is None:
            self._reads = _ActorReads()
            self._token = _actor_reads.set(self._reads)

    def __exit__(self, *exc) -> None:
        if self._token is not None:
            self._reads.open = False
            _actor_reads.reset(self._token)

    def __call__(self, fn: Callable) -> Callable:
        if inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            raise TypeError(f"actor_evaluation cannot wrap {fn!r}: its body runs after the call returned")

        @functools.wraps(fn)
        def inside(*args, **kwargs):
            with actor_evaluation():
                return fn(*args, **kwargs)
        return inside


def actor_mode() -> record_switch.Mode:
    reads = _open_reads()
    if reads is None:
        return record_switch.mode("actors")
    if reads.mode is None:
        reads.mode = record_switch.mode("actors")
    return reads.mode


def resolve_actor(label: str) -> kanban_actors.Actor:
    reads = _open_reads()
    if reads is None:
        return kanban_actors.resolve(label)
    if label not in reads.actors:
        reads.actors[label] = kanban_actors.resolve(label)
    return reads.actors[label]


def actor_registry() -> kanban_actors.Registry:
    """:func:`kanban_actors.current_registry`; a failed read is not shared."""
    reads = _open_reads()
    if reads is None:
        return kanban_actors.current_registry()
    if reads.registry is None:
        reads.registry = kanban_actors.current_registry()
    return reads.registry


_DIFFERED: set[tuple] = set()   # (reader, label, answers) this process has logged


def actor_answer(reader: str, label: str, legacy: bool, look: Callable[[], bool], mode: record_switch.Mode,
                 *, about: str = "") -> bool:
    """The rows' answer when *on*, today's in *shadow* and whenever the lookup fails: a reader that raises would lose
    the comment it was asked about. A difference is logged once per process, not once per event read."""
    try:
        candidate = look()
    except Exception as exc:  # health: allow BLE001 -- any lookup fault keeps today's answer, and is logged
        candidate, note = legacy, type(exc).__name__
    else:
        note = "" if candidate != legacy else None
    if note is not None and (key := (reader, label, legacy, candidate, note)) not in _DIFFERED:
        _DIFFERED.add(key)
        _log.warning("records.actors %s label=%r legacy=%r candidate=%r%s%s (logged once)", reader, label, legacy,
                     candidate, about and f" {about}", note and f" lookup failed: {note}")
    return candidate if mode == "on" else legacy


# Machine authors whose card comments are status lines or reads for the card OWNER, never an
# instruction to the running worker: they stay on the card (kanban_show) but are not steered in
# as "from the operator" (t_718e6208: a boomerang child's owner read became an unasked gate change
# on t_949dac2e). Worker-addressed automation (fleetreview-route, pr-only-ci-reds, the dispatcher's
# SOFT DEADLINE, kanban-dispatcher collision warnings) and every human/operator author still deliver.
_MIDRUN_SKIP_AUTHORS = frozenset({
    "boomerang-wake", "kanban", "detached-run", "obligations", "review-failsafe", "ci-dead-run",
})


# A delegated child writes under its parent's label plus `` (subagent)``, whatever that label is, so the name in front is
# not the machine's own word and no reader takes it as one. Except here: the red-CI note is routinely posted by a child
# and moves no card, whoever posted it, so it does not make a verdict stale.
MOVED_NOISE_CHILDREN = frozenset({"pr-only-ci-reds (subagent)"})


def _machine_id(label: str) -> Optional[str]:
    from hermes_cli.kanban_close_on_guard import MACHINE_AUTHORS

    if not kanban_actors.is_label(label):
        return None
    actor = resolve_actor(label)
    # C2 returns unknown for machines when its operator-only fallback is in use.
    if actor.kind == "automation" or (
            actor.kind == "unknown" and (actor.id in MACHINE_AUTHORS or actor.id in _MIDRUN_SKIP_AUTHORS)):
        return actor.id
    return None


def is_machine_author(label: str, *, children: frozenset = frozenset()) -> bool:
    """``children``: the ``(subagent)`` labels this reader also takes as the machine they name."""
    from hermes_cli.kanban_close_on_guard import MACHINE_AUTHORS

    label = label.strip().lower()
    old = label in MACHINE_AUTHORS
    mode = actor_mode()
    if mode == "off":
        return old
    named = label.removesuffix(" (subagent)") if label in children else label
    return actor_answer("machine", label, old, lambda: _machine_id(named) is not None, mode)


def skip_midrun_note(label: str) -> bool:
    old = label in _MIDRUN_SKIP_AUTHORS
    mode = actor_mode()
    if mode == "off":
        return old
    return actor_answer("midrun", label, old, lambda: _machine_id(label) in _MIDRUN_SKIP_AUTHORS, mode)


def is_operator_label(name: Optional[str]) -> bool:
    """An author label operator-trust readers honour: a ruling author, an
    operator profile, or ``human:<name>``."""
    from hermes_cli.kanban_db import OPERATOR_PROFILES
    from hermes_cli.kanban_worker_policy import RULING_AUTHORS

    v = (name or "").strip().lower()
    # This is the kernel proof requirement, not the registry's description of
    # the actor. Omitting a row must never let a bare operator label through.
    return v in RULING_AUTHORS or v in OPERATOR_PROFILES or v.startswith("human:")


def needs_operator_proof(name: Optional[str]) -> bool:
    """A name that is stored as an author only with proof: an operator label, bare ``human``, and every name with a
    slash (``apollo/operator``) that the actor registry does not list as automation. No profile name has a slash, so
    such a name was typed, and the landing gates in hermes-home count several of them as the operator (t_023b87f7).

    For writers only. A reader that asked this instead of :func:`is_operator_label` would start to trust the old
    ``apollo/operator`` rows, which nothing proved."""
    if is_operator_label(name):
        return True
    v = (name or "").strip().lower()
    return v == "human" or ("/" in v and kanban_actors.resolve(v).kind != "automation")


# Prefix on an operator label the caller could not prove it holds (t_3b9dbdb1).
# A PREFIX, so the result can never match an operator label: a suffix left
# ``human:apollo-unverified`` inside the ``human:`` namespace (Prism
# 58ee6155c6e1). No operator-trust reader honours the comment, but the board
# still shows who claimed to write it.
UNVERIFIED_AUTHOR_PREFIX = "unverified:"

# Operator labels that name the ROOT profile's gateway (Apollo runs as ``default``).
_ROOT_PROFILE_LABELS = frozenset({"default", "apollo"})


def is_root_profile(label: str) -> bool:
    """The two fixed names of the root profile. A registry that disagrees is logged, never obeyed: without them the
    operator's gateway proof is gone. Other Apollo aliases (notably user) do not name a gateway home."""
    if label not in _ROOT_PROFILE_LABELS:
        return False
    if actor_mode() != "off":
        def agrees() -> bool:
            actor = resolve_actor(label)
            return actor.operator and actor.id == "apollo"
        actor_answer("root", label, True, agrees, "shadow")
    return True


def _operator_gateway_pids(name: str) -> frozenset[int]:
    """Verified pids of the live gateway(s) that serve operator profile
    ``name``: the gateway that home owns, and the host multiplexer when it
    serves that profile (a served profile owns no gateway.pid, and a
    multiplexer launched from a named profile records its identity there, not
    at the root; Prism cfdcb98d4fbe). Empty for ``human:*``, ``ace``/``user``
    and unknown profiles."""
    from pathlib import Path

    from hermes_constants import get_default_hermes_root

    v = (name or "").strip().lower()
    root = Path(get_default_hermes_root())
    if is_root_profile(v):
        home = root
    else:
        from hermes_cli.kanban_db import OPERATOR_PROFILES

        if v not in OPERATOR_PROFILES:
            return frozenset()
        home = root / "profiles" / v
        if not home.is_dir():
            return frozenset()
    pids: set[int] = set()
    try:
        from gateway.status import live_gateway_pid_for_home

        pid = live_gateway_pid_for_home(home)
        if pid:
            pids.add(int(pid))
    except Exception:
        _log.debug("kanban: operator gateway pid lookup failed", exc_info=True)
    try:
        from gateway.status import multiplexer_liveness_for_profile

        served = multiplexer_liveness_for_profile(home)
        if served and served[0]:
            pids.add(int(served[0]))
    except Exception:
        _log.debug("kanban: operator multiplexer lookup failed", exc_info=True)
    return frozenset(pids)


@_asked_once
def _runs_under_operator_gateway(name: str) -> bool:
    """True when this process IS, or descends from, the live gateway of
    operator profile ``name`` with no dispatched worker in between.

    The gateway's in-process ``/kanban`` and tool calls, its cron scripts and
    the terminal shells of its own sessions all sit under it. A worker's
    helper either still sits under its worker (a worker row on the path) or
    was reparented to init (the gateway is no longer an ancestor). A worker
    row counts here even when its fingerprint is ``unverified``: authorship
    fails closed, unlike kill/reap (t_3b9dbdb1).
    """
    gws = _operator_gateway_pids(name)
    if not gws:
        return False
    try:
        import psutil

        me = psutil.Process()
        path = [me.pid] + [p.pid for p in me.parents()]
    except Exception:
        return False
    at = next((i for i, pid in enumerate(path) if pid in gws), None)
    if at is None:
        return False
    gw = path[at]
    below = path[:at]
    try:
        below.append(os.getsid(0))
    except (AttributeError, OSError):
        pass
    below = [pid for pid in dict.fromkeys(below) if pid > 1 and pid != gw]
    found, complete = _worker_rows(below)
    if not complete:  # an unreadable board is indeterminate, never "no worker"
        return False
    if not found:
        return True
    from hermes_cli.kanban_db_dispatch import (
        UNVERIFIED_WORKER_FINGERPRINT,
        _fingerprints_agree,
        _process_fingerprint,
    )

    for pid, rows in found.items():
        for _profile, started in rows:
            if started == UNVERIFIED_WORKER_FINGERPRINT or (
                "|" in started and _fingerprints_agree(started, _process_fingerprint(pid))):
                return False
    return True


def routing_profile_identity(name: str) -> str:
    """``name`` for ROUTING and FILTERS (notify subscription owner, ``list
    --mine``): a dispatched worker's own profile when one is an ancestor, else
    ``name`` unchanged. Never persisted as an author, so it needs no operator
    proof and never takes the ``unverified:`` prefix, which would route to no
    gateway and match no card (Prism 7c91838738d2 / 6c97e67077d9).
    """
    if not is_operator_label(name):
        return name
    return worker_ancestor_profile() or name


def operator_label_proven(name: str) -> bool:
    """The caller may PERSIST operator label ``name`` as itself: it presents the
    operator token, or it runs under that operator profile's live gateway with
    no dispatched worker in between. The env name alone proves nothing."""
    from hermes_cli import kanban_db as kb

    if kb._operator_token_state() == "ok":
        return True
    return _runs_under_operator_gateway(name)


def verified_profile_author(name: str) -> str:
    """The author label to persist for env-derived profile identity ``name``.

    Only names that :func:`needs_operator_proof` are checked, so a worker's
    ordinary identity costs nothing:

    * inside a dispatched worker: that worker's own profile (Prism 41fd439722e6);
    * outside one: ``name`` only with :func:`operator_label_proven`, else
      ``unverified:<name>``. An orphaned, setsid'd helper of a worker has no
      worker in its ancestry and could otherwise write ``apollo`` by setting
      ``HERMES_PROFILE`` (Prism e8be54683982 / 05c79d97284b, t_3b9dbdb1).
    """
    if not needs_operator_proof(name):
        return name
    worker = worker_ancestor_profile()
    if worker:
        return worker
    if operator_label_proven(name):
        return name
    return f"{UNVERIFIED_AUTHOR_PREFIX}{name.strip()}"


# Env names the scheduler sets on a cron script child (cron/scheduler_script.py
# ``SCRIPT_RUN_TOKEN_ENV`` and ``HERMES_CRON_JOB_ID``). Literals here so the
# comment path never imports the scheduler; a test pins them equal.
CRON_SCRIPT_RUN_TOKEN_ENV = "_HERMES_CRON_SCRIPT_RUN"
CRON_JOB_ID_ENV = "HERMES_CRON_JOB_ID"


def cron_comment_receipt() -> Optional[tuple[str, str]]:
    """``(cron_job, cron_execution_id)`` when this process is proven to run inside
    the scheduler-spawned script child of a RUNNING, opted-in cron attempt, else None.

    The env only says which row to look at; it proves nothing on its own. A row
    counts only when ALL hold (t_9a759526):

    * the executions ledger row whose ``script_token_sha256`` equals
      sha256(env run token) is ``running`` and belongs to the env job id; the
      scheduler writes that digest only for a job with
      ``kanban_comment_receipt: true`` (``record_script_receipt``);
    * the row's ``script_pid`` is in this process's PARENT chain (not merely its
      session: a reparented setsid escapee is out) and its start fingerprint
      still matches the row (a recycled pid is out);
    * no dispatched worker sits between this process and that child, and every
      board was readable (an unread board is never "no worker").

    Anything unreadable fails closed to None. Never raises.
    """
    try:
        return _cron_comment_receipt()
    except Exception:
        _log.debug("kanban: cron comment receipt resolution failed", exc_info=True)
        return None


#: Upper bound a scheduled script's comment waits, BEFORE its write transaction, for the
#: scheduler to finish recording the child it announced (Prism dc3374f870f1).
CRON_RECEIPT_WAIT_SECONDS = 10.0


def _cron_env_digest() -> Optional[tuple[str, str]]:
    import hashlib

    job = (os.environ.get(CRON_JOB_ID_ENV) or "").strip()
    token = os.environ.get(CRON_SCRIPT_RUN_TOKEN_ENV) or ""
    if not job or not token:
        return None
    return job, hashlib.sha256(token.encode("utf-8")).hexdigest()


#: Set by the scheduler on an opted-in script child only (cron.scheduler_script.RECEIPT_LEDGER_ENV).
CRON_RECEIPT_LEDGER_ENV = "_HERMES_CRON_RECEIPT_LEDGER"
_UNSET = object()


def _receipt_ledger_path():
    """The ledger the receipt lookup reads: ``_UNSET`` when no pin is present (this process's
    own ledger), the pinned path when it is a ``cron/executions.db`` under this root or one of
    its ``profiles/<name>`` homes, else None (a bad pin fails closed, it never falls back).

    The pin exists because a plain ``hermes`` call in a default-profile script follows the
    user's sticky ``active_profile`` and would otherwise read that profile's ledger. It only
    selects the ledger; :func:`_cron_comment_receipt` still proves the writer."""
    import re
    from pathlib import Path

    raw = os.environ.get(CRON_RECEIPT_LEDGER_ENV)
    if raw is None:
        return _UNSET
    try:
        from hermes_constants import get_default_hermes_root

        pinned = Path(raw)
        if not pinned.is_absolute():
            return None
        pinned = pinned.resolve()
        if pinned.name != "executions.db" or pinned.parent.name != "cron":
            return None
        home = pinned.parent.parent
        root = get_default_hermes_root().resolve()
        if home == root or (home.parent == root / "profiles"
                            and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", home.name)):
            return pinned
    except Exception:
        _log.debug("kanban: cron receipt ledger pin unreadable", exc_info=True)
    return None


def _find_receipt_row(digest: str, *, wait_seconds: float = 0.0):
    from cron.executions import find_script_receipt

    ledger = _receipt_ledger_path()
    if ledger is None:
        return None
    return find_script_receipt(digest, wait_seconds=wait_seconds,
                               path=None if ledger is _UNSET else ledger)


def await_cron_comment_receipt(wait_seconds: Optional[float] = None) -> None:
    """Let the scheduler finish recording this script child before the comment is written.

    The scheduler announces the attempt's token digest before ``Popen`` and records the child
    right after it; a first comment can get here in between. This waits (bounded, outside any
    board transaction) only while that announced attempt is running with no child recorded. It
    grants nothing: :func:`cron_comment_receipt` still proves the writer inside the write
    transaction. No cron env, nothing announced, or any error returns at once. Never raises.
    """
    try:
        env = _cron_env_digest()
        if env is None:
            return
        _find_receipt_row(env[1], wait_seconds=(
            CRON_RECEIPT_WAIT_SECONDS if wait_seconds is None else wait_seconds))
    except Exception:
        _log.debug("kanban: cron comment receipt wait failed", exc_info=True)


@contextlib.contextmanager
def comments_inside(comment: object) -> Iterator[None]:
    """Around a board write that comments inside its own transaction (``comment`` is None: it will not). What
    ``add_comment`` loads and waits for comes first, not under the write lock: in a scheduled script
    ``cron.executions`` is 800 modules, and other writers waited up to 2.8 s for it (t_de07374d)."""
    if comment is None:
        yield
        return
    from hermes_cli.kanban_ruling_citation import checker_loaded

    if os.environ.get(CRON_JOB_ID_ENV):
        await_cron_comment_receipt()
    with checker_loaded():
        yield


def _cron_comment_receipt() -> Optional[tuple[str, str]]:
    env = _cron_env_digest()
    if env is None:
        return None
    job, digest = env
    row = _find_receipt_row(digest)
    if row is None:
        return None
    exec_id, row_job, status = row["id"], row["job_id"], row["status"]
    script_pid, started = row["script_pid"], row["script_started_at"]
    if status != "running" or str(row_job) != job or not script_pid or started is None:
        return None
    try:
        import psutil

        me = psutil.Process()
        path_pids = [me.pid] + [p.pid for p in me.parents()]
    except Exception:
        return None
    script_pid = int(script_pid)
    if script_pid not in path_pids:
        return None
    from gateway import status as _status

    # Provenance, not liveness: the kernel start fingerprint must be EXACTLY the one the
    # scheduler recorded. No drift tolerance (one tick is another process); unreadable or
    # non-integer on either side fails closed.
    current = _status.get_process_start_time(script_pid)
    if (type(current) is not int or type(started) is not int
            or current <= 0 or current != started):
        return None
    below = [pid for pid in path_pids[:path_pids.index(script_pid)] if pid > 1]
    found, complete = _worker_rows(below)
    if not complete:
        return None
    if found:
        from hermes_cli.kanban_db_dispatch import (
            UNVERIFIED_WORKER_FINGERPRINT,
            _fingerprints_agree,
            _process_fingerprint,
        )

        for pid, worker_rows in found.items():
            for _profile, worker_started in worker_rows:
                if worker_started == UNVERIFIED_WORKER_FINGERPRINT or (
                    "|" in worker_started
                    and _fingerprints_agree(worker_started, _process_fingerprint(pid))):
                    return None
    return str(row_job), str(exec_id)


def safe_comment_provenance(
    task_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Optional[int], Optional[str]]:
    """:func:`resolve_comment_provenance`, but it can never fail a write.

    Provenance is an ANNOTATION on a comment, never an admission gate. Comments
    are the coordination channel this whole change exists to protect, so if
    resolution raises for any reason — a trimmed install, a contextvar backend
    change, an unexpected env shape — the correct outcome is an unattributed
    comment, not a lost one. Degrades to ``(None, None)``, which every read
    surface renders as an explicit unknown rather than a guess.

    Use this at call sites. Use :func:`resolve_comment_provenance` when you
    actually want the failure.
    """
    try:
        return resolve_comment_provenance(task_id, env=env)
    except Exception:
        _log.debug("kanban: comment provenance resolution failed", exc_info=True)
        return None, None
