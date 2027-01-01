"""Persistent session goals — the Ralph loop for Hermes.

A goal is a free-form objective that stays active across turns; after each turn an auxiliary-model
judge decides whether it is satisfied. The continuation prompt is a normal user message appended via
``run_conversation`` (no system-prompt mutation or toolset swap — prompt caching stays intact). Judge
failures are fail-OPEN (``continue``); the turn budget is the backstop.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, UTC
from uuid import uuid4
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli.goals import pre_turn_probe, rotation
from hermes_cli.goals.pre_turn_probe import RECHECK, PreTurnProbe, ProbeAnswer, ProbeMemory, WakeStart
from hermes_cli.goals.prompts import (BLOCKER_VERIFY_PROMPT_TEMPLATE, CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE,
    CONTINUATION_PROMPT_TEMPLATE, CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE, CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    DRAFT_CONTRACT_SYSTEM_PROMPT, GOAL_GATE_FAILED_PREFIX)
from hermes_cli.goals.status_due import (GOAL_CHECKIN_PREFIX, GOAL_CHECKIN_PROMPT_TEMPLATE, GOAL_PARK_EXPIRED_LINE,
    GOAL_REPORT_LINE, GOAL_REPORT_PROMPT_TEMPLATE, GOAL_STUCK_CHECKIN_PROMPT_TEMPLATE, note_status, wait_again, wait_of)
from hermes_cli.goals.progress import PROGRESS_RULES, _truncate, numbered_report, objective_changed_only, progress_prompt, reconcile, report_excerpt
from hermes_cli._subprocess_compat import noninteractive_git_env
from hermes_time import safe_strftime
from session_rules.automation import DEFAULT_MAX_TURNS, goal_round_key

logger = logging.getLogger(__name__)


DEFAULT_JUDGE_TIMEOUT = 30.0
# Judge output budget. Reasoning models burn hidden-reasoning tokens before the visible one-line
# JSON verdict; 200 (the original) reliably truncated it and tripped the auto-pause. 4096 covers
# every model live-tested; override via auxiliary.goal_judge.max_tokens.
DEFAULT_JUDGE_MAX_TOKENS = 4096
# Cap how much of the last response we send to the judge.
_JUDGE_RESPONSE_SNIPPET_CHARS = 4000
# Consecutive judge *parse* failures (empty / non-JSON) before the loop auto-pauses and points at
# the goal_judge config. API/transport errors do NOT count — those are tracked separately below.
# Guards against small models that cannot follow the strict JSON contract burning the whole budget.
DEFAULT_MAX_CONSECUTIVE_PARSE_FAILURES = 3
# Consecutive transport failures (401, timeout, DNS) before auto-pause: a broken API key returns
# 401 every call and must not spend every turn on an unreachable judge.
DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES = 5

# Quality gates: deterministic shell commands that must pass before the judge may declare DONE. A
# failed gate short-circuits the judge — its output IS the continuation prompt, so the agent works
# on concrete evidence instead of a vibe check.
DEFAULT_GATE_TIMEOUT_SECONDS = 300
DEFAULT_GATE_MAX_RETRIES = 3
# Longest a pid/session wait barrier may hold the loop before judging resumes. Timed barriers
# (``waiting_until``) carry their own deadline and are exempt.
_MAX_BARRIER_WAIT_S = 30 * 60
# Bounded tail of a failed gate's combined stdout/stderr fed back to the agent.
_GATE_OUTPUT_TAIL_CHARS = 3000
# Idle wakes (gateway safety net, Claude Code /goal parity). A parked goal whose barrier lifts, or an
# active goal left quiet with no queued continuation, gets a turn started for it instead of sitting
# until an unrelated message arrives. Quiet check-ins back off: first after ``checkin_minutes``, then
# 2x, then 4x (capped); at most ``max_idle_checkins`` idle wakes between real events (a user message,
# a worker/process result, any turn the goal loop did not start itself). ``checkin_minutes: 0`` turns
# idle wakes off. Goals idle longer than ``_IDLE_WAKE_HORIZON_S`` are never woken (stale/abandoned).
DEFAULT_CHECKIN_MINUTES = 30
DEFAULT_MAX_IDLE_CHECKINS = 3
_CHECKIN_BACKOFF_CAP = 4
_IDLE_WAKE_HORIZON_S = 6 * 3600
# The gateway idle scan polls every 15 s (gateway/run_goals.py _goal_idle_wake_watcher): a check-in
# due later than the horizon minus this slack may meet no poll before the stale gate drops the goal.
_IDLE_WAKE_POLL_SLACK_S = 60


def _within_idle_horizon(at: float, since: float) -> bool:
    """The idle scan's stale gate: a goal quiet since ``since`` may still be woken at ``at``. One
    predicate for ``idle_wake_prompt`` (the gate) and ``_idle_checkin_can_follow`` (the prediction)."""
    return at - since <= _IDLE_WAKE_HORIZON_S
# No-progress stop: this many judged-``continue`` turns in a row with no tool call (the agent is only
# answering the judge) pauses the goal. 0 disables.
DEFAULT_NO_PROGRESS_TURNS = 4
DEFAULT_MAX_INCOMPLETE_TURNS = 3
# Turn effects (hermes_cli.goal_turn_effects) after which no continuation is queued unless the user
# spoke: a wake/page/NO_REPLY answered with reads only changed nothing the next turn could act on.
_NO_NUDGE_TURN_EFFECTS = frozenset({"read", "none"})
# ``/goal gate add --freeze <path>``: the cache directories a check regenerates on every run are the
# only entries left out of the digest (their contents are never read by a frozen gate, which gets a
# private bytecode prefix); everything else, stray ``.pyc`` files included, is hashed. A tree holding
# a repository (``.git``) is refused at add time: its hooks and config run code yet change on every
# commit. The entry cap keeps one hash pass bounded at every turn boundary.
_FREEZE_SKIP_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_FREEZE_MAX_FILES = 10_000


def is_goal_synthetic_text(text: Any) -> bool:
    """True for turns the goal loop started itself (continuations, quality-gate retries, idle check-ins)."""
    t = str(text or "")
    return t.startswith(("[Continuing toward your standing goal]\nGoal:", GOAL_GATE_FAILED_PREFIX, GOAL_CHECKIN_PREFIX))


def is_goal_synthetic_event(event: Any) -> bool:
    """Gateway turns carry producer identity. A pasted prompt is still a person's message."""
    return getattr(event, "wake_kind", None) == "goal" or bool(getattr(event, "_goal_round", None))


_JUDGE_POLICY = (
    "You are a strict judge evaluating whether an autonomous agent has "
    "achieved a user's stated goal. You receive the goal text and the agent's "
    "most recent response. Decide one of six verdicts.\n\n"
    "DONE — the goal is fully satisfied:\n"
    "- The response explicitly confirms the goal was completed, OR\n"
    "- The response clearly shows the final deliverable was produced.\n"
    "DONE requires the deliverable to actually exist. If the response only "
    "explains why the goal cannot be reached, the verdict is BLOCKED or "
    "NEEDS_USER, not DONE.\n\n"
    "BLOCKED — the goal cannot be satisfied as stated: the response explains "
    "it is genuinely unachievable (impossible, out of scope, no valid path to "
    "the deliverable), or refuses to fabricate a deliverable that cannot exist.\n"
    "NEEDS_USER — the user must answer, decide, give permission or provide input. "
    "Use this for ANY approval or stop condition, mixed blockers, or an uncertain blocker type.\n"
    "NEEDS_EXTERNAL — the only blocker is a change the agent can independently "
    "verify with a read-only tool (e.g. a sign-in or missing file). Never use "
    "for a decision, permission or consent. Describe the check in the reason.\n"
    "When the block is an error the agent hit (an HTTP status, an API, "
    "sign-in or token failure), quote the error text verbatim in the reason "
    "and attribute it only to a provider, service or credential the response "
    "itself names. Never infer one the response does not name — an unnamed "
    "401 belongs to the model provider the agent was calling, not to some "
    "other service's token.\n\n"
    "WAIT — the goal is NOT done and the agent says it is rate-limited / "
    "backing off / must wait a fixed period before it can act again: return "
    "seconds in ``wait_for_seconds``. Never pick WAIT for running commands, "
    "builds or background jobs: the agent checks on those itself.\n\n"
    "CONTINUE — not done, and there is a concrete next step the agent can "
    "take right now. This is the default when in doubt.\n\n"
)

JUDGE_SYSTEM_PROMPT = _JUDGE_POLICY + (
    "Reply ONLY with a single JSON object on one line. Shapes:\n"
    '{"verdict": "done", "reason": "<one sentence>"}\n'
    '{"verdict": "blocked", "reason": "<one sentence>"}\n'
    '{"verdict": "needs_user", "reason": "<one sentence: what the user must do>"}\n'
    '{"verdict": "needs_external", "reason": "<one independently observable condition>"}\n'
    '{"verdict": "continue", "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_for_seconds": <int>, "reason": "<one sentence>"}\n'
    "The legacy shape {\"done\": <true|false>, \"reason\": \"...\"} is still "
    "accepted (true=done, false=continue)."
)

JUDGE_USER_PROMPT_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "Agent's most recent response:\n{response}\n\n"
    "Current time: {current_time}\n\n"
    "Is the goal satisfied — done, blocked, needs_user, needs_external, continue, or wait?"
)

# With /goal add criteria: the judge must see ALL of them met, not just the original goal.
JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "Additional criteria and goal checklist (all must also be "
    "satisfied for the goal to be DONE):\n{subgoals_block}\n\n"
    "Agent's most recent response:\n{response}\n\n"
    "Current time: {current_time}\n\n"
    "Decision: For each numbered criterion above, find concrete "
    "evidence in the agent's response that the criterion is "
    "satisfied. Do not accept generic phrases like 'all requirements "
    "met' or 'implying it was done' — require specific evidence (a "
    "file contents excerpt, an output line, a command result). If "
    "ANY criterion lacks specific evidence in the response, the goal "
    "is NOT done — return CONTINUE.\n\n"
    "Is the goal AND every additional criterion satisfied?"
)

# With a contract: DONE strictly against the Verification criterion; a violated constraint refuses.
JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "Completion contract (the authoritative definition of done):\n"
    "{contract_block}\n\n"
    "Agent's most recent response:\n{response}\n\n"
    "Current time: {current_time}\n\n"
    "Decision rules:\n"
    "- The goal is DONE only when the Verification criterion is satisfied AND "
    "the response shows concrete evidence of it (a command result, file "
    "contents excerpt, test/benchmark output) — not a claim like 'done' or "
    "'all tests pass' without evidence.\n"
    "- If any stated Constraint was violated, the goal is NOT done — CONTINUE.\n"
    "- If the response explains the work is genuinely unachievable, the goal "
    "is NOT done — return BLOCKED; if it hits the stated Stop condition or "
    "otherwise needs the user to act or answer, return NEEDS_USER (with the reason).\n"
    "- Otherwise the goal is NOT done — CONTINUE.\n\n"
    "Is the goal satisfied per its completion contract — done, blocked, needs_user, needs_external, continue, or wait?"
)



# ── Completion contract ───────────────────────────────────────────────

# The five contract fields, in display order (after OpenAI Codex's "strong goal" guidance: what
# "done" means, how to prove it, what must not regress, what is in bounds, when to stop and ask).
# A bare free-form goal stays fully supported — empty fields are omitted from every prompt.
_CONTRACT_FIELDS = ("outcome", "verification", "constraints", "boundaries", "stop_when")

_CONTRACT_LABELS = {
    "outcome": "Outcome", "verification": "Verification", "constraints": "Constraints",
    "boundaries": "Boundaries", "stop_when": "Stop when blocked",
}

# Inline-input aliases the user may type before a value (`verify: tests pass`, `done when: ...`).
_CONTRACT_ALIASES = {
    "outcome": "outcome", "goal": "outcome", "done": "outcome", "done when": "outcome",
    "verification": "verification", "verify": "verification", "verified by": "verification",
    "evidence": "verification", "proof": "verification",
    "constraints": "constraints", "constraint": "constraints", "preserve": "constraints",
    "must not": "constraints", "do not change": "constraints",
    "boundaries": "boundaries", "boundary": "boundaries", "scope": "boundaries",
    "allowed": "boundaries", "files": "boundaries",
    "stop when": "stop_when", "stop_when": "stop_when", "blocked": "stop_when",
    "stop if blocked": "stop_when", "give up when": "stop_when",
}


@dataclass
class GoalContract:
    """Optional structured completion contract; empty fields are omitted everywhere."""
    outcome: str = ""
    verification: str = ""
    constraints: str = ""
    boundaries: str = ""
    stop_when: str = ""

    def is_empty(self) -> bool:
        return not any(getattr(self, f).strip() for f in _CONTRACT_FIELDS)

    def to_dict(self) -> dict[str, str]:
        return {f: getattr(self, f) for f in _CONTRACT_FIELDS}

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> GoalContract:
        if not isinstance(data, dict):
            return cls()
        return cls(**{f: str(data.get(f) or "").strip() for f in _CONTRACT_FIELDS})

    def render_block(self) -> str:
        """Non-empty fields as a labelled block; empty contract → empty string."""
        return "\n".join(f"- {_CONTRACT_LABELS[f]}: {getattr(self, f).strip()}" for f in _CONTRACT_FIELDS if getattr(self, f).strip())


def parse_contract(text: str) -> tuple[str, GoalContract]:
    """Split user-typed goal text into a headline + contract from inline ``field: value`` lines.

    A headline without an explicit ``outcome:`` IS the outcome — it is not duplicated into the
    contract block (the goal text already carries it), so outcome stays empty in that case.
    """
    if not text:
        return "", GoalContract()
    headline_parts: list[str] = []
    fields: dict[str, list[str]] = {f: [] for f in _CONTRACT_FIELDS}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" in line:
            prefix, _, value = line.partition(":")
            key = _CONTRACT_ALIASES.get(prefix.strip().lower())
            if key is not None and value.strip():
                fields[key].append(value.strip())
                continue
        headline_parts.append(line)
    contract = GoalContract(**{f: " ".join(v).strip() for f, v in fields.items()})
    return " ".join(headline_parts).strip(), contract


def _render_extra_criteria(subgoals: list[str]) -> str:
    return "\n".join(f"- Extra criterion {i}: {text}" for i, text in enumerate(subgoals, start=1))


# ── Quality gates ─────────────────────────────────────────────────────

@dataclass
class GoalGate:
    """A deterministic shell command that must pass before a goal can be done.

    Gates run at turn boundary BEFORE the LLM judge; a failing gate short-circuits judging and its
    bounded output becomes the continuation prompt.
    """
    command: str
    timeout_seconds: int = DEFAULT_GATE_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_GATE_MAX_RETRIES
    attempts: int = 0
    last_exit_code: Optional[int] = None
    last_output_tail: str = ""
    # Path (relative to the gate workspace) -> digest taken when the gate was added. The agent can
    # make any test pass by editing the test; a frozen path that no longer matches fails the gate.
    frozen: dict[str, str] = field(default_factory=dict)

    def failure_prompt(self, goal: str) -> str:
        return CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE.format(
            goal=goal, command=self.command, exit_code=self.last_exit_code, attempt=self.attempts,
            max_retries=self.max_retries, output=self.last_output_tail or "(no output)")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> GoalGate:
        if not isinstance(data, dict):
            return cls(command="")
        frozen = data.get("frozen")
        return cls(
            command=str(data.get("command") or ""),
            timeout_seconds=int(data.get("timeout_seconds") or DEFAULT_GATE_TIMEOUT_SECONDS),
            max_retries=int(data.get("max_retries") or DEFAULT_GATE_MAX_RETRIES),
            attempts=int(data.get("attempts") or 0),
            last_exit_code=(int(data["last_exit_code"]) if data.get("last_exit_code") is not None else None),
            last_output_tail=str(data.get("last_output_tail") or ""),
            frozen={str(k): str(v) for k, v in frozen.items()} if isinstance(frozen, dict) else {},
        )

    def changed_frozen_paths(self, cwd: Optional[str]) -> list[str]:
        """Frozen paths whose content differs from the add-time digest (a vanished one included)."""
        changed = []
        for path, digest in self.frozen.items():
            try:
                now = freeze_digest(path, cwd)
            except (OSError, ValueError):
                now = None
            if now != digest:
                changed.append(path)
        return changed


def _file_sha256(path: Path) -> str:
    # Non-blocking open + fstat: an entry swapped for a FIFO after the type scan must not hang the
    # hash pass; anything but a regular file reads as changed.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"{path} is no longer a regular file")
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _freeze_entries(root: Path, path: str, adding: bool):
    """``(kind, relative path, value)`` for every entry under ``root``, read with ``lstat`` so
    nothing is followed and only regular files are opened (a FIFO would block the hash pass).
    A symlink records its target text; at add time one is refused, because what it points to
    lies outside the snapshot and could be rewritten without changing it."""
    stack, count = [root], 0
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = Path(entry.path).relative_to(root).as_posix()
            count += 1
            if count > _FREEZE_MAX_FILES:
                raise ValueError(f"{path} holds more than {_FREEZE_MAX_FILES} entries; freeze a narrower path")
            if adding and entry.name == ".git":
                raise ValueError(f"{path} contains a repository ({rel}); freeze the test files, not the repo")
            if entry.is_symlink():
                if adding:
                    raise ValueError(f"{path} contains a symlink ({rel}); freeze the path it points to instead")
                yield "link", rel, os.readlink(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                if entry.name not in _FREEZE_SKIP_DIRS:
                    yield "dir", rel, ""
                    stack.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                yield "file", rel, _file_sha256(Path(entry.path))
            else:
                yield "special", rel, ""


def freeze_digest(path: str, cwd: Optional[str], *, adding: bool = False) -> str:
    """SHA-256 of a file, or of every entry under a directory (names, types, file contents,
    symlink targets), so an added, removed, retyped or edited entry anywhere changes the digest.
    Raises ``FileNotFoundError`` for a missing path, ``ValueError`` past ``_FREEZE_MAX_FILES``
    entries or, when ``adding``, for a symlink or repository inside the tree."""
    root = (Path(cwd or ".") / Path(path).expanduser()).resolve()
    if root.is_file():
        return _file_sha256(root)
    if not root.is_dir():
        raise FileNotFoundError(f"no such file or directory: {path}")
    h = hashlib.sha256()
    for kind, rel, value in _freeze_entries(root, path, adding):
        h.update(f"{kind}\0{rel}\0{value}\n".encode())
    return h.hexdigest()


def _gate_workspace() -> tuple[Optional[str], Optional[str]]:
    """``(cwd, refusal)`` for this check's gates. A multi-session backend's process directory is not
    the session's project, so gates run in the scoped session workspace (#125369). A declared
    workspace that is not a directory on this host (deleted, remote, container) is a refusal: a
    relative gate run anywhere else would check a different project and could pass a failing goal,
    and no agent turn can fix it, so the caller pauses instead of retrying.
    No declared workspace keeps the classic resolution (TERMINAL_CWD, else the launch directory)."""
    from agent.runtime_cwd import resolve_agent_cwd, scoped_session_cwd

    declared = scoped_session_cwd()
    if declared:
        path = Path(declared).expanduser()
        if path.is_dir():
            return str(path), None
        return None, (f"the session workspace {declared} is not a directory on this host, "
                      "and running gates anywhere else would check a different project")
    try:
        return str(resolve_agent_cwd()), None
    except OSError:
        return None, None  # deleted launch directory: subprocess reports it per gate


@contextlib.contextmanager
def _gate_env(gate: GoalGate):
    """``None`` (inherit) for a plain gate. A frozen gate gets a fresh private
    ``PYTHONPYCACHEPREFIX``: bytecode caches are outside the digest (the check writes them itself),
    so without it Python and pytest would load a ``__pycache__`` entry the agent planted beside the
    unchanged source instead of the source."""
    if not gate.frozen:
        yield None
        return
    from hermes_constants import get_scratch_dir
    from terminal_backends.local import build_subprocess_env

    with tempfile.TemporaryDirectory(prefix="goal-gate-pycache-", dir=get_scratch_dir(prune=False)) as cache:
        # Same env a plain gate inherits (secrets kept, home untouched), plus the private prefix.
        yield build_subprocess_env(scrub_secrets=False, inherit_profile_home=False,
                                   extra={"PYTHONPYCACHEPREFIX": cache})


def run_gate(gate: GoalGate, *, cwd: Optional[str] = None) -> tuple[bool, int, str]:
    """Run one gate through the shell. Returns ``(passed, exit_code, output_tail)``; a timeout kills
    the process and counts as exit code -1."""
    try:
        # Inside the try: a cache dir that cannot be made or removed (full disk, unwritable scratch)
        # is a failed gate the loop reports, not an exception that ends the goal check.
        with _gate_env(gate) as env:
            # utf-8/replace: operator-configured output is arbitrary bytes; strict codepage decoding
            # of one unmappable byte (emoji/CJK on a non-UTF-8 Windows console) kills the reader
            # thread and the tail the agent needs arrives empty.
            proc = subprocess.run(  # noqa: S602 -- goal gates are user-authored shell commands
                gate.command, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(1, int(gate.timeout_seconds)), cwd=cwd or None, env=env,
                check=False,
            )
        combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return proc.returncode == 0, proc.returncode, combined[-_GATE_OUTPUT_TAIL_CHARS:]
    except subprocess.TimeoutExpired as exc:
        out = "".join(c if isinstance(c, str) else c.decode("utf-8", "replace") for c in (exc.stdout, exc.stderr) if c)
        return False, -1, (out + f"\n[gate timed out after {gate.timeout_seconds}s]")[-_GATE_OUTPUT_TAIL_CHARS:]
    except Exception as exc:
        return False, -1, f"[gate could not run: {type(exc).__name__}: {exc}]"


# ── Goal state ────────────────────────────────────────────────────────

@dataclass
class GoalState:
    """Serializable goal state stored per session."""
    goal: str
    status: str = "active"          # active | paused | done | cleared
    turns_used: int = 0
    max_turns: int = DEFAULT_MAX_TURNS
    created_at: float = 0.0
    last_turn_at: float = 0.0
    last_verdict: Optional[str] = None        # "done" | "blocked" | "needs_user" | "continue" | "wait" | "skipped"
    last_reason: Optional[str] = None
    paused_reason: Optional[str] = None       # why we auto-paused (budget, etc.)
    consecutive_incomplete_turns: int = 0     # agent turns that failed before completion
    incomplete_retry_wait: bool = False       # only the retry loop owns this wait barrier
    idle_wake_attempt: Optional[str] = None   # survives compatible edits, revoked by new waits
    woken_from: Optional[dict[str, Any]] = None  # the wait that wake took off; a silent turn puts it back
    consecutive_parse_failures: int = 0       # judge-output parse failures in a row
    # Tracked separately from parse failures: a broken API key returns 401 every call and must
    # auto-pause instead of burning the budget on an unreachable judge.
    consecutive_transport_failures: int = 0   # judge API/transport errors in a row
    # Manual criteria and verbatim goal excerpts, in stable display/removal order.
    subgoals: list[str] = field(default_factory=list)
    # Wait barrier (judge ``wait`` verdict or ``/goal wait``): parks the loop instead of re-poking the
    # agent into busy-work. pid → until exit; session → until that process_registry session's OWN
    # trigger fires (exit OR watch_patterns match — preferred for watchers that signal mid-run);
    # until → wall-clock deadline. While ANY is active evaluate_after_turn returns
    # should_continue=False without burning a turn; cleared lazily when satisfied or by unwait/pause/
    # resume/clear. Defaults empty so old state_meta rows load unchanged.
    waiting_on_pid: Optional[int] = None
    waiting_on_session: Optional[str] = None
    waiting_until: float = 0.0
    # Live delegation batches when a timed WAIT was set because of them; the barrier lifts as soon
    # as that count drops (a batch returned), not only when the timer runs out.
    waiting_on_delegations: int = 0
    waiting_reason: Optional[str] = None
    waiting_since: float = 0.0
    # Idle wakes since the last real event (see DEFAULT_CHECKIN_MINUTES) and when the last one fired.
    idle_wakes: int = 0
    last_idle_wake_at: float = 0.0
    # Per-goal check-in interval in minutes (-1 = use goals.checkin_minutes; 0 = off for this goal). Also
    # how long a pid/session park may hold before the gateway checks on the process.
    checkin_minutes: int = -1
    # Goal status floor: longest the owner goes without one in minutes (0 = off), when one was last asked for and
    # last sent, and whether the agent found nothing out (quiet until a real event later than ``report_quiet_at``).
    report_minutes: int = 0
    last_report_at: float = 0.0
    last_status_at: float = 0.0
    report_quiet: bool = False
    report_quiet_at: float = 0.0
    # Judged-continue turns in a row that made no tool call (no-progress stop).
    toolless_turns: int = 0
    probe: ProbeMemory = field(default_factory=ProbeMemory)  # goals.pre_turn_probe: schedule step, own park, own settings
    contract: GoalContract = field(default_factory=GoalContract)
    # /goal gate add <cmd>: ALL must pass before the judge may declare done.
    gates: list[GoalGate] = field(default_factory=list)
    # Bumped by every GoalManager save; GoalManager._save compares the stored row before writing.
    revision: int = 0
    # Bumped by every save an evaluate_after_turn makes: a row another evaluation advanced is not the row
    # this one judged, so same_active_goal is false and the older evaluation never retries onto it.
    evaluation_writes: int = 0
    # The park reason (``_park_key``) whose "⏳ Goal parked" chat line was sent: one line per park,
    # none for later turns, check-ins or a re-park on the same reason (owner ruling 2026-12-07).
    # Stored on the row, so a restart does not re-announce. Cleared when the goal continues.
    announced_park: Optional[str] = None
    # Needs-user pause: automatic blocker checks spent (MAX_BLOCKER_CHECKS, then a plain hold), when the
    # next idle verify turn is due, and whether the turn just queued is that verify turn.
    blocker_checks: int = 0
    next_blocker_check_at: float = 0.0
    blocker_verify_pending: bool = False
    # Captured when the blocker is saved, not when its turn or slow judge began.
    blocker_since: float = 0.0
    blocker_seq: int | None = None
    # Bumped by each fresh round (/goal resume|continue): a judge that read the previous round must not
    # save over it (``GoalManager._save``'s compare-and-set keys on it with created_at + goal).
    round: int = 0
    # Stamped by resume(): part of the active goal's identity (same_active_goal), so a pause+resume
    # (which enqueues its own continuation) is not mistaken for a nonterminal edit.
    resumed_at: float = 0.0
    # A queued wake belongs to this round even after an in-place change of objective.
    edited_round_key: str = ""
    criteria_initialized: bool = False
    evidence: dict[str, list[str]] = field(default_factory=dict)

    def accepts_reply_at(self, submitted_at: float | None) -> bool:
        """Unsequenced input must have been submitted strictly after this blocker."""
        return bool(self.blocker_since and isinstance(submitted_at, (int, float)) and submitted_at > self.blocker_since)

    def display_subgoals(self) -> list[str]:
        if not self.evidence:
            return list(self.subgoals)
        return [("✓ " if self.evidence.get(text, [""])[0] == "done" else "○ ") + text for text in self.subgoals]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> GoalState:
        data = json.loads(raw)
        raw_subgoals = data.get("subgoals") or []
        ints = {k: int(data.get(k) or 0) for k in (
            "turns_used", "consecutive_incomplete_turns", "consecutive_parse_failures", "consecutive_transport_failures",
            "waiting_on_delegations", "idle_wakes", "toolless_turns", "revision", "evaluation_writes", "blocker_checks", "round",
            "report_minutes")}
        floats = {k: float(data.get(k) or 0.0) for k in (
            "created_at", "last_turn_at", "waiting_until", "waiting_since", "last_idle_wake_at", "next_blocker_check_at",
            "last_report_at", "last_status_at", "report_quiet_at")}
        return cls(
            goal=data.get("goal", ""),
            status=data.get("status", "active"),
            max_turns=int(data.get("max_turns") or DEFAULT_MAX_TURNS),
            last_verdict=data.get("last_verdict"),
            last_reason=data.get("last_reason"),
            paused_reason=data.get("paused_reason"),
            resumed_at=float(data.get("resumed_at") or 0),
            edited_round_key=str(data.get("edited_round_key") or ""),
            blocker_since=float(data.get("blocker_since") or 0),
            blocker_seq=data.get("blocker_seq"),
            criteria_initialized=bool(data.get("criteria_initialized")),
            evidence=data.get("evidence") or {},
            subgoals=[str(s).strip() for s in raw_subgoals if str(s).strip()] if isinstance(raw_subgoals, list) else [],
            waiting_on_pid=(int(data["waiting_on_pid"]) if data.get("waiting_on_pid") else None),
            waiting_on_session=(str(data["waiting_on_session"]) if data.get("waiting_on_session") else None),
            waiting_reason=data.get("waiting_reason"),
            announced_park=data.get("announced_park"),
            report_quiet=bool(data.get("report_quiet", False)),
            incomplete_retry_wait=bool(data.get("incomplete_retry_wait", False)),
            idle_wake_attempt=data.get("idle_wake_attempt"),
            woken_from=data.get("woken_from"),
            probe=ProbeMemory.from_dict(data.get("probe")),
            checkin_minutes=int(data["checkin_minutes"]) if data.get("checkin_minutes") is not None else -1,
            blocker_verify_pending=bool(data.get("blocker_verify_pending")),
            contract=GoalContract.from_dict(data.get("contract")),
            gates=[
                GoalGate.from_dict(g) for g in (data.get("gates") or [])
                if isinstance(g, dict) and str(g.get("command") or "").strip()
            ],
            **ints, **floats,
        )

    def has_contract(self) -> bool:
        return self.contract is not None and not self.contract.is_empty()

    def render_subgoals_block(self) -> str:
        """Numbered ``- N. text`` block; empty when there are no subgoals."""
        return "\n".join(f"- {i}. {text}" for i, text in enumerate(self.display_subgoals(), start=1))

    def clear_wait(self) -> None:
        self.idle_wake_attempt = self.woken_from = None
        self.incomplete_retry_wait = False
        self.waiting_on_pid = None
        self.waiting_on_session = None
        self.waiting_until = 0.0
        self.waiting_on_delegations = 0
        self.waiting_reason = None
        self.waiting_since = 0.0
        self.probe = replace(self.probe, parked=False)


# ── Persistence (state_meta) ──────────────────────────────────────────

# GoalState fields an idle wake mutates (accounting + the wait barrier it consumes).
_IDLE_WAKE_FIELDS = (
    "idle_wakes", "last_idle_wake_at", "waiting_on_pid", "waiting_on_session", "waiting_until",
    "waiting_on_delegations", "waiting_reason", "waiting_since", "incomplete_retry_wait", "idle_wake_attempt",
    "last_report_at", "woken_from", "probe",
)


def _meta_key(session_id: str) -> str:
    return f"goal:{session_id}"


_DB_CACHE: dict[str, Any] = {}
_DB_BOOTSTRAP_LOCK = threading.Lock()
_DB_BOOTSTRAP_INFLIGHT: dict[str, threading.Event] = {}

# How long a loop-thread caller waits for an ALREADY-RUNNING bootstrap before degrading to None.
# A normal store open is ~10-100ms so a mid-bootstrap call usually picks the cached handle up;
# a contended init (locked state.db mid-migration) exceeds it and degrades. Far under the
# watchdog's probe window.
_DB_BOOTSTRAP_LOOP_WAIT_S = 0.25

# The call that STARTS the bootstrap (cold cache) waits this long instead. A fresh state.db init
# (schema DDL, FTS tables, first hermes_cli.config import) measures ~300ms warm and more on slow
# CI — well past 0.25s, which used to drop the first /goal write ("Goal set" but nothing
# persisted). Only the kick call pays this one-time stall; later calls keep the short window.
_DB_BOOTSTRAP_INIT_WAIT_S = 1.5


def _bootstrap_session_db(home: str, done: threading.Event) -> None:
    """Open the store handle off-loop and populate the cache (worker thread)."""
    try:
        db = _acquire_session_db(home)
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: background store open raised (%s)", exc)
        db = None
    with _DB_BOOTSTRAP_LOCK:
        if db is not None and home not in _DB_CACHE:
            _DB_CACHE[home] = db
            db = None
        _DB_BOOTSTRAP_INFLIGHT.pop(home, None)
    if db is not None:  # lost the race; drop our reference
        _release_session_db(db)
    done.set()


def _get_session_db() -> Optional[Any]:
    """Cached store handle per HERMES_HOME (profile switches pick the right store); None on any failure.

    Never opens the store on an event-loop thread: a cache miss there kicks a one-shot background
    bootstrap and waits a bounded grace window (the kick call waits ``_DB_BOOTSTRAP_INIT_WAIT_S`` so a
    healthy cold init completes and the first write isn't dropped).
    """
    try:
        from hermes_constants import get_hermes_home

        home = str(get_hermes_home())
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: store bootstrap failed (%s)", exc)
        return None

    # ``hermes profile delete`` force-closes every store under the profile home before rmtree; a
    # cached handle opens the store again on its next touch, so a same-name recreate writes a live store.
    cached = _DB_CACHE.get(home)
    if cached is not None:
        return cached

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        on_loop_thread = False
    else:
        on_loop_thread = True

    if on_loop_thread:
        with _DB_BOOTSTRAP_LOCK:
            # Re-check under the lock: a bootstrap may have finished since the unlocked read.
            cached = _DB_CACHE.get(home)
            if cached is not None:
                return cached
            done = _DB_BOOTSTRAP_INFLIGHT.get(home)
            wait = _DB_BOOTSTRAP_LOOP_WAIT_S   # already running: brief grace window only
            if done is None:
                done = _DB_BOOTSTRAP_INFLIGHT[home] = threading.Event()
                threading.Thread(target=_bootstrap_session_db, args=(home, done), name="goals-sessiondb-bootstrap", daemon=True).start()
                wait = _DB_BOOTSTRAP_INIT_WAIT_S   # kick call pays the one-time init cost
        done.wait(wait)
        return _DB_CACHE.get(home)

    try:
        db = _acquire_session_db(home)
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: store open raised (%s)", exc)
        return None
    with _DB_BOOTSTRAP_LOCK:
        existing = _DB_CACHE.get(home)
        if existing is not None:
            # A concurrent bootstrap won the race; drop our reference so connections don't leak.
            _release_session_db(db)
            return existing
        _DB_CACHE[home] = db
    return db


def _acquire_session_db(home: str):
    """A handle on ``home``'s process-shared store, the one writer per profile every handle shares (a
    second writer beside the gateway's carries its own close-time checkpoint, the #90837 corruption
    shape). The store opens here, on the calling thread, so an unopenable store raises here."""
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=Path(home)), eager=True)


def _release_session_db(db) -> None:
    try:
        db.close()
    except Exception:
        pass


def _warn_dropped_write(manager: str, kind: str, session_id: str) -> None:
    """WARN on a dropped state write — the reply already told the user the state was set. One shared
    message keeps goal, loop and heartbeat logs greppable as one bug class."""
    logger.warning(
        "%s: %s for %s not persisted — session DB unavailable "
        "(bootstrap window exceeded, in-memory state still active)",
        manager, kind, session_id,
    )


def load_goal(session_id: str) -> Optional[GoalState]:
    """Load the goal for a session, or None if none exists."""
    return _load_goal_raw(session_id)[0]


def _load_goal_raw(session_id: str, *, strict: bool = False) -> tuple[Optional[GoalState], Optional[str]]:
    """``(state, stored row text)``; the text is the revision GoalManager._save compares against.
    ``strict``: a failed read raises instead of reading as "no goal" (a locked DB is not a cleared goal)."""
    if not session_id:
        return None, None
    db = _get_session_db()
    if db is None:
        return None, None
    try:
        raw = db.state_meta.get_committed(_meta_key(session_id))
    except Exception as exc:
        if strict:
            raise
        logger.debug("GoalManager: get_meta failed: %s", exc)
        return None, None
    if not raw:
        return None, None
    try:
        return GoalState.from_json(raw), raw
    except Exception as exc:
        logger.warning("GoalManager: could not parse stored goal for %s: %s", session_id, exc)
        return None, raw


def list_active_goal_session_ids() -> list[str]:
    """Session ids with an ACTIVE goal row; ``[]`` on any DB error (gateway idle-wake scan)."""
    db = _get_session_db()
    if db is None:
        return []
    try:
        rows = db.state_meta.list_prefix("goal:")
    except Exception as exc:
        logger.debug("GoalManager: list_prefix failed: %s", exc)
        return []
    out = []
    for entry in rows:
        try:
            if entry.value and json.loads(entry.value).get("status") == "active":
                out.append(entry.key[len("goal:"):])
        except Exception:
            continue
    return out


def _replace_row(db: Any, key: str, expected: Optional[str], value: str) -> bool:
    """Write *key* only while it still holds *expected* (None = no row yet); True if written."""
    if expected is not None:
        return db.state_meta.replace(key, expected, value)

    def create(txn) -> bool:
        if txn.get(key) is not None:
            return False
        txn.set(key, value)
        return True

    return db.state_meta.transact(create)


def _write_goal(db, key: str, state: GoalState, new_blocker: bool, *, expected: str | None = None) -> bool:
    if new_blocker:
        def encode(seq: int) -> str:
            state.blocker_since, state.blocker_seq = time.time(), seq
            return state.to_json()
        return db.state_meta.set_at_admission_boundary(key, encode, expected=expected)
    if expected is not None:
        return db.state_meta.replace(key, expected, state.to_json())
    db.state_meta.set(key, state.to_json())
    return True


def save_goal(session_id: str, state: GoalState, *, new_blocker: bool = False) -> None:
    """Persist a goal to the session store. No-op if the store is unavailable."""
    if not session_id:
        return
    db = _get_session_db()
    if db is None:
        _warn_dropped_write("GoalManager", "goal", session_id)
        return
    try:
        _write_goal(db, _meta_key(session_id), state, new_blocker)
    except Exception as exc:
        logger.debug("GoalManager: set_meta failed: %s", exc)


def undo_idle_wake(session_id: str, before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Give back a recorded idle wake that was never dispatched (the session turned busy or was
    /stop-ped meanwhile), so it does not consume a check-in. Read, compare and write run in ONE
    write transaction, so a pause/clear from any surface either lands first (and the goal is left
    alone) or after (and sees the restored fields). The activation and unique wake-attempt token
    own the refund, not the whole row: compatible edits survive. New waits, unwait, replacement,
    resume or another evaluation revoke ownership and are left alone.
    Returns True when anything changed."""
    db = _get_session_db() if session_id and before else None
    if db is None:
        return False
    key = _meta_key(session_id)

    def _refund(txn) -> bool:
        raw = txn.get(key)
        if not raw or not after.get("_row"):
            return False
        state = GoalState.from_json(raw)
        owner = GoalState.from_json(after["_row"])
        if (not same_active_goal(owner, state) or not owner.idle_wake_attempt
                or state.idle_wake_attempt != owner.idle_wake_attempt
                or any(getattr(state, f) != after.get(f) for f in _IDLE_WAKE_FIELDS)):
            return False
        changed = [f for f in _IDLE_WAKE_FIELDS if f in before and getattr(state, f) == after.get(f) != before[f]]
        for field in changed:
            setattr(state, field, before[field])
        if changed:
            state.revision += 1
            txn.set(key, state.to_json())
        return bool(changed)

    try:
        return bool(db.state_meta.transact(_refund))
    except Exception as exc:
        logger.debug("GoalManager: idle-wake undo failed for %s: %s", session_id, exc)
        return False


def clear_goal(session_id: str) -> None:
    """Mark a goal cleared in the DB (preserved for audit, status=cleared)."""
    state = load_goal(session_id)
    if state is None:
        return
    state.status = "cleared"
    save_goal(session_id, state)


def migrate_goal_to_session(old_session_id: str, new_session_id: str, *, reason: str = "") -> bool:
    """Carry a persistent /goal from a parent session to its continuation. Best-effort, never raises
    (a failure here must not block compression). Returns True when a goal was migrated.

    Context compression rotates ``session_id`` to a fresh child session, but ``load_goal`` does a flat
    ``goal:<session_id>`` lookup with no parent-lineage walk — so an active goal silently dies at the
    compaction boundary (#33618). Copy the goal onto the new session and archive the old row as ``cleared``
    so exactly one active goal row exists per logical conversation (avoids the "two active goals" hazard of
    a pure copy).
    """
    if not old_session_id or not new_session_id or old_session_id == new_session_id:
        return False
    try:
        state = load_goal(old_session_id)
        if state is None or state.status == "cleared":
            return False
        # Don't clobber a goal already set on the child (e.g. a resumed lineage).
        if load_goal(new_session_id) is not None:
            return False
        save_goal(new_session_id, state)
        # Archive the parent's row so it isn't double-counted as active.
        clear_goal(old_session_id)
        logger.debug("GoalManager: migrated goal %s -> %s (%s)", old_session_id, new_session_id, reason or "rotation")
        return True
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("GoalManager: goal migration failed: %s", exc)
        return False


# ── Orphan GC (t_92fc3ff0) ────────────────────────────────────────────
# A goal row is keyed by session id. When the gateway replaces a routed conversation (/new, /reset,
# an auto-reset) the old id stops being routed, and an ACTIVE row left on it never wakes anyone but
# is loaded by every 15 s idle-wake scan. Rotations retire it (``superseded``); the hourly reaper
# retires what any other path leaves behind (``orphaned``). Retire, never delete: ``/goal resume``
# (or ``save_goal``) restores the row.

DEFAULT_ORPHAN_GC_DAYS = 7   # goals.orphan_gc_days; 0 disables the reaper


def _retired_goal_json(raw: Optional[str], status: str, reason: str) -> Optional[str]:
    """*raw* re-stamped *status* / *reason*, or None when it is not an ACTIVE goal (never revive or
    re-stamp a done, paused or /stop-latched goal: Ace 2026-10-19)."""
    state = GoalState.from_json(raw) if raw else None
    if state is None or state.status != "active":
        return None
    state.status, state.paused_reason = status, reason
    state.clear_wait()
    state.revision += 1
    return state.to_json()


def retire_goal(session_id: str, status: str, reason: str, *, db: Any = None) -> bool:
    """Flip an ACTIVE goal row to *status* (``superseded``) with ``paused_reason`` *reason*.
    Compare-and-set against the row read here, so a concurrent edit wins. Never touches a non-active
    row. *db*: the store holding the row (gateway rotations pass the routing key's profile store).
    The reaper does NOT use this: it retires through :func:`_retire_if_still_orphaned`, which re-checks
    eligibility inside the write. Best-effort, never raises; True when this call retired it."""
    if not session_id:
        return False
    db = db if db is not None else _get_session_db()
    if db is None:
        return False
    key = _meta_key(session_id)
    try:
        raw = db.state_meta.get_committed(key)
        new = _retired_goal_json(raw, status, reason)
        return new is not None and _replace_row(db, key, raw, new)
    except Exception as exc:
        logger.debug("GoalManager: retiring goal %s failed: %s", session_id, exc)
        return False


def orphaned_goal_and_loop_ids(
    now: float, routing: Any, session_activity: dict[str, float], *, gc_days: int = DEFAULT_ORPHAN_GC_DAYS,
) -> list[str]:
    """Pure: the session ids in *session_activity* (``{sid: last activity epoch}`` for every session
    with an active goal or loop) that are NOT routed (*routing*: current session ids of every routed
    key, all served profiles) AND idle for >= *gc_days*. CLI/TUI sessions are never routed, so the
    idle test alone protects them. ``gc_days <= 0`` returns nothing."""
    if gc_days <= 0:
        return []
    routed = set(routing or ())
    cutoff = now - gc_days * 86400
    return sorted(sid for sid, last in session_activity.items() if sid not in routed and (last or 0.0) <= cutoff)


# Every clock that says a goal/loop row is live: set/resume, last turn, last idle wake, park start; a
# loop's last tick and the ``next_due_at`` that ``LoopManager.resume()`` re-arms to now.
_ORPHAN_GC_ROW_CLOCKS = (
    ("goal:", ("created_at", "resumed_at", "last_turn_at", "last_idle_wake_at", "waiting_since")),
    ("loop:", ("created_at", "last_fired_at", "next_due_at")),
)


def _active_row_clock(prefix: str, raw: Optional[str]) -> Optional[float]:
    """Latest liveness clock of an ACTIVE goal/loop row, or None when the row is absent or not active."""
    try:
        data = json.loads(raw) if raw else None
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("status") != "active":
        return None
    clocks = dict(_ORPHAN_GC_ROW_CLOCKS)[prefix]
    return max(float(data.get(c) or 0.0) for c in clocks)


def _goal_loop_session_activity(db: Any) -> tuple[dict[str, float], dict[str, str], dict[str, str]]:
    """``(activity, goal_rows, loop_rows)`` for sessions with an ACTIVE goal or loop row in *db*.
    Activity is the latest of the rows' clocks and the session store's recency. This scan only picks
    CANDIDATES; :func:`_retire_if_still_orphaned` re-decides each one inside the write. A failed read
    raises: an unreadable store must not look idle."""
    activity: dict[str, float] = {}
    rows_by_prefix: dict[str, dict[str, str]] = {"goal:": {}, "loop:": {}}
    for prefix, _clocks in _ORPHAN_GC_ROW_CLOCKS:
        for entry in db.state_meta.list_prefix(prefix):
            sid, raw = entry.key[len(prefix):], entry.value
            last = _active_row_clock(prefix, raw)
            if not sid or last is None:
                continue
            rows_by_prefix[prefix][sid] = raw
            activity[sid] = max(activity.get(sid, 0.0), last)
    for sid, last in db.state_meta.sessions_last_active(sorted(activity)).items():
        activity[sid] = max(activity[sid], last)
    return activity, rows_by_prefix["goal:"], rows_by_prefix["loop:"]


def _retire_if_still_orphaned(
    db: Any, prefix: str, sid: str, cutoff: float, scanned: dict[str, Optional[str]], retire: Callable,
) -> Optional[tuple[str, str]]:
    """Retire ``<prefix><sid>`` only if, read inside ONE write transaction (BEGIN IMMEDIATE, so no
    writer can land between the check and the write), nothing about the session changed since the
    candidate scan:
    - fence: each of the session's goal/loop rows that the scan saw ACTIVE is byte-identical to the
      scanned row, so any edit (a turn, ``/goal`` subgoal/gate/contract edits that move no clock, a
      loop re-arm) keeps BOTH rows;
    - a sibling row the scan did NOT see active (e.g. a paused loop resumed since) has every clock
      <= *cutoff*;
    - the session store's recency (activity heartbeat, messages, start) is <= *cutoff*.
    Routing is NOT read here: the caller checks it outside the transaction (a routing lookup can
    re-enter this SessionDB's non-reentrant write lock). *scanned*: ``{prefix: raw | None}``.
    *retire*: ``raw -> new raw | None``. Returns ``(old_raw, new_raw)`` when written, else None.
    Raises on a read failure (the caller counts nothing)."""
    key = f"{prefix}{sid}"

    def _recheck(txn) -> Optional[tuple[str, str]]:
        raw = txn.get(key)
        if raw is None or raw != scanned.get(prefix):
            return None
        for p, _clocks in _ORPHAN_GC_ROW_CLOCKS:
            if p == prefix:
                continue
            sibling = txn.get(f"{p}{sid}")
            if scanned.get(p) is not None:
                if sibling != scanned[p]:
                    return None
                continue
            last = _active_row_clock(p, sibling)
            if last is not None and last > cutoff:
                return None
        if (txn.session_last_active(sid) or 0.0) > cutoff:
            return None
        new = retire(raw)
        if new is None:
            return None
        txn.set(key, new)
        return raw, new

    return db.state_meta.transact(_recheck)


def reap_orphaned_goals_and_loops(
    routed_session_ids: Any, *, gc_days: int = DEFAULT_ORPHAN_GC_DAYS, now: Optional[float] = None, db: Any = None,
    is_routed: Optional[Callable[[str], bool]] = None,
) -> dict[str, int]:
    """Retire (status ``orphaned``) every active goal and loop in this profile's store that
    :func:`orphaned_goal_and_loop_ids` selects AND that is still orphaned when re-checked inside the
    retiring write. *routed_session_ids*: the routing snapshot for the candidate scan. *is_routed*: the
    live routing lookup re-read per row inside the write (gateway: ``SessionStore.lookup_by_session_id``);
    defaults to membership in the snapshot. Returns ``{"scanned", "orphaned", "loops"}`` (scanned =
    sessions holding an active goal or loop). Any read failure reaps nothing."""
    counts = {"scanned": 0, "orphaned": 0, "loops": 0}
    if gc_days <= 0:
        return counts
    db = db if db is not None else _get_session_db()
    if db is None:
        return counts
    now = time.time() if now is None else now
    try:
        activity, goal_sids, loop_sids = _goal_loop_session_activity(db)
    except Exception as exc:
        logger.debug("goal-gc: activity read failed, nothing reaped: %s", exc)
        return counts
    counts["scanned"] = len(activity)
    routed = set(routed_session_ids or ())
    live_routed = is_routed if is_routed is not None else routed.__contains__
    cutoff = now - gc_days * 86400
    stamp = time.strftime("%Y-%m-%d", time.localtime(now))
    reason = f"orphan-gc: unrouted and idle >= {gc_days}d (retired {stamp})"
    from hermes_cli.loops import _retired_loop_json

    for sid in orphaned_goal_and_loop_ids(now, routed, activity, gc_days=gc_days):
        scanned = {"goal:": goal_sids.get(sid), "loop:": loop_sids.get(sid)}
        for prefix, counter, retire in (
            ("goal:", "orphaned",
             functools.partial(_retired_goal_json, status="orphaned", reason=f"{reason}; /goal resume restores")),
            ("loop:", "loops",
             functools.partial(_retired_loop_json, session_id=sid, status="orphaned",
                               reason=f"{reason}; /loop resume restores")),
        ):
            if scanned[prefix] is None:
                continue
            try:
                # Live routing is read OUTSIDE the write transaction: a SessionStore lookup may load
                # routing from this same SessionDB, whose write lock is not reentrant (Prism 0d90dba2499b).
                if live_routed(sid):
                    continue
                written = _retire_if_still_orphaned(db, prefix, sid, cutoff, scanned, retire)
                if not written:
                    continue
                # A /resume that routed the session between the check above and the commit: give the
                # row back (CAS, so a newer edit is never clobbered).
                if live_routed(sid):
                    _replace_row(db, f"{prefix}{sid}", written[1], written[0])
                    continue
                scanned[prefix] = written[1]  # our own write is not a concurrent edit for the sibling's fence
                counts[counter] += 1
            except Exception as exc:
                logger.debug("goal-gc: retiring %s%s failed, left active: %s", prefix, sid, exc)
    return counts


# ── Judge ─────────────────────────────────────────────────────────────

# Identifies this process in retry claims: a claim from a dead claimant can be recovered.
_PROCESS_INSTANCE = uuid4().hex[:12]


def _process_start_time(pid: int) -> Optional[int]:
    try:
        from gateway.status import get_process_start_time
        return get_process_start_time(pid)
    except Exception:
        return None


def _new_retry_claim() -> str:
    pid = os.getpid()
    start = _process_start_time(pid)
    fingerprint = str(start) if start is not None else "unknown"
    return f"retry:{pid}:{fingerprint}:{_PROCESS_INSTANCE}:{uuid4().hex}"


def _orphaned_retry_claim(token: Optional[str]) -> bool:
    """Recover proven-dead/replaced claimants; unknown identity stays fenced."""
    parts = (token or "").split(":")
    if len(parts) not in (4, 5) or parts[0] != "retry":
        return False
    instance = parts[-2]
    if instance == _PROCESS_INSTANCE:
        return False
    try:
        pid = int(parts[1])
    except ValueError:
        return False
    if pid == os.getpid() or not _pid_alive(pid):
        return True
    if len(parts) == 5:
        current = _process_start_time(pid)
        if current is not None and parts[2] != "unknown":
            try:
                recorded = int(parts[2])
                return recorded > 0 and int(current) > 0 and recorded != int(current)
            except (ValueError, TypeError):
                return False
    return False


def _pid_alive(pid: int) -> bool:
    """Liveness via ``gateway.status._pid_exists`` (psutil + ctypes/POSIX fallback). Never uses
    ``os.kill(pid, 0)``: on Windows that routes to CTRL_C_EVENT and hard-kills the target's console
    group (bpo-14484)."""
    if not pid or pid <= 0:
        return False
    try:
        from gateway.status import _pid_exists

        return bool(_pid_exists(int(pid)))
    except Exception:
        pass
    try:
        import psutil  # type: ignore

        return bool(psutil.pid_exists(int(pid)))
    except Exception:
        return False


def _require_completion_turn(*, session_id: str | None = None, pid: int | None = None) -> None:
    """A parked goal resumes on the process's completion turn — make sure the
    gateway delivers it even when display.background_process_agent_notify
    suppresses model-requested completion turns. Best effort."""
    try:
        from terminal_backends.process_registry import process_registry
        process_registry.require_completion(session_id=session_id, pid=pid)
    except Exception:
        pass


def _session_waiting(session_id: str) -> bool:
    """True while the process_registry session is running and its trigger hasn't fired. Fail-safe:
    any import/registry error yields False so a stale barrier can never wedge the loop."""
    if not session_id:
        return False
    try:
        from terminal_backends.process_registry import process_registry

        return bool(process_registry.is_session_waiting(session_id))
    except Exception:
        return False


_JSON_OBJECT_RE = re.compile(r"\{.*?\}", re.DOTALL)


def _goal_judge_setting(key: str, default, cast):
    """Resolve ``auxiliary.goal_judge.<key>``; non-positive/garbage falls back to ``default``
    rather than crashing the loop. ``load_config()`` is cached on (mtime, size) so this is cheap."""
    try:
        from hermes_cli.config import load_config

        value = cast((load_config().get("auxiliary") or {}).get("goal_judge", {}).get(key, default))
        if value > 0:
            return value
    except Exception:
        pass
    return default


def _goal_judge_max_tokens() -> int:
    return _goal_judge_setting("max_tokens", DEFAULT_JUDGE_MAX_TOKENS, int)


def _goal_judge_timeout() -> float:
    return _goal_judge_setting("timeout", DEFAULT_JUDGE_TIMEOUT, float)


def _extract_json_object(raw: str) -> Optional[dict[str, Any]]:
    """Best-effort: strip code fences, parse the blob, else pull the first ``{...}`` out."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        nl = text.find("\n")   # peel off leading json/JSON tag
        if nl != -1:
            text = text[nl + 1:]
    try:
        data = json.loads(text)
    except Exception:
        match = _JSON_OBJECT_RE.search(text)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _parse_judge_response(raw: str) -> tuple[str, str, bool, Optional[dict[str, Any]]]:
    """Parse the judge's reply, fail-open. Returns ``(verdict, reason, parse_failed, wait_directive)``.

    ``parse_failed`` flags non-JSON output so callers can auto-pause after N in a row.
    ``wait_directive`` is ``{"session_id"}`` / ``{"pid"}`` / ``{"seconds"}`` for a ``wait``
    verdict; a wait with no target is downgraded to ``continue``. Accepts ``{"verdict": ...}`` and
    the legacy ``{"done": <bool>}`` shape.
    """
    if not raw:
        return "continue", "judge returned empty response", True, None
    data = _extract_json_object(raw)
    if data is None:
        return "continue", f"judge reply was not JSON: {_truncate(raw, 200)!r}", True, None

    known = {"done", "blocked", "needs_user", "needs_external", "continue", "wait"}
    if not (isinstance(data.get("verdict"), str)
            and data["verdict"].strip().lower().replace("-", "_").replace(" ", "_") in known):
        if "verdict" in data or not isinstance(data.get("done"), bool):
            return "continue", "judge reply did not match verdict schema", True, None
    if "reason" in data and not isinstance(data["reason"], str):
        return "continue", "judge reason did not match verdict schema", True, None
    reason = str(data.get("reason") or "").strip() or "no reason provided"
    verdict_raw = data.get("verdict")
    if isinstance(verdict_raw, str):
        verdict = verdict_raw.strip().lower().replace("-", "_").replace(" ", "_")
    else:
        done_val = data.get("done")
        done = done_val.strip().lower() in {"true", "yes", "1", "done"} if isinstance(done_val, str) else bool(done_val)
        verdict = "done" if done else "continue"
    if verdict != "wait":
        return verdict, reason, False, None

    def _first_int(*keys: str) -> Optional[int]:
        for k in keys:
            try:
                iv = int(data[k]) if data.get(k) is not None else 0
            except (TypeError, ValueError):
                continue
            if iv > 0:
                return iv
        return None

    # Only a timed back-off: the judge never parks the goal on a process (a pid/session target is a
    # heuristic process wait; explicit ``/goal wait <pid|session>`` from the user is the only one).
    seconds = _first_int("wait_for_seconds", "seconds", "wait_seconds")
    if seconds is not None:
        return "wait", reason, False, {"seconds": seconds}
    # A process target is a usable reply that is refused, not unparseable output: counting it as a parse
    # failure would auto-pause the goal of a judge that keeps naming the CI process it sees.
    if any(data.get(key) for key in ("wait_on_session", "session_id", "wait_session", "wait_on_pid", "pid", "wait_pid")):
        return "continue", f"{reason} (wait verdict had no target — continuing)", False, None
    return "continue", "judge wait verdict had no valid target", True, None


def _call_goal_judge_llm(call_llm, system_prompt: str, user_prompt: str, timeout: Optional[float]) -> str:
    """Route through call_llm so auxiliary.goal_judge.* config (provider/model, extra_body,
    reasoning_effort, retries) all apply. Returns the raw reply text."""
    # See #35566.
    resp = call_llm(
        task="goal_judge",
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        temperature=0, max_tokens=_goal_judge_max_tokens(), timeout=timeout,
    )
    try:
        return resp.choices[0].message.content or ""
    except Exception:
        return ""


def judge_goal(
    goal: str,
    last_response: str,
    *,
    timeout: Optional[float] = None,
    subgoals: Optional[list[str]] = None,
    contract: Optional[GoalContract] = None,
    progress_state: Optional[GoalState] = None,
    completion_handoff: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
    max_total_s: Optional[float] = None,
) -> tuple[str, str, bool, Optional[dict[str, Any]], bool]:
    """Ask the auxiliary model whether the goal is satisfied. ``max_total_s`` caps this whole call
    (every fallback route together) below the configured limits; None = the configured limits.

    Returns ``(verdict, reason, parse_failed, wait_directive, transport_failed)``; verdict is done /
    blocked / needs_user / needs_external / continue / wait / skipped. ``parse_failed`` means unusable output; transport
    errors set ``transport_failed`` instead and fail-open to ``continue``.
    """
    if not goal.strip():
        return "skipped", "empty goal", False, None, False
    if not last_response.strip():
        return "continue", "empty response (nothing to evaluate)", False, None, False
    if timeout is None:
        timeout = _goal_judge_timeout()   # the declared default is the config key, not the constant

    try:
        from agent.auxiliary_client import call_llm
        from agent.auxiliary_unavailable import AuxiliaryClientUnavailable
    except Exception as exc:
        logger.debug("goal judge: auxiliary client import failed: %s", exc)
        return "continue", "auxiliary client unavailable", False, None, False

    # Prompt priority: contract > subgoals > plain. With both, subgoals fold into the contract
    # block as extra criteria so the judge sees a single source of truth.
    clean_subgoals = [s.strip() for s in (subgoals or []) if s and s.strip()]
    common = dict(
        goal=_truncate(goal, 2000),
        response=report_excerpt(last_response, _JUDGE_RESPONSE_SNIPPET_CHARS),
        current_time=safe_strftime(datetime.now(tz=UTC).astimezone(), "%Y-%m-%d %H:%M:%S %Z"),
    )
    if progress_state is not None:
        common["response"] = numbered_report(common["response"])
    if contract is not None and not contract.is_empty():
        contract_block = contract.render_block()
        if clean_subgoals:
            contract_block = f"{contract_block}\n{_render_extra_criteria(clean_subgoals)}"
        prompt = JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE.format(contract_block=_truncate(contract_block, 2500), **common)
    elif clean_subgoals:
        subgoals_block = "\n".join(f"- {i}. {text}" for i, text in enumerate(clean_subgoals, start=1))
        prompt = JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE.format(subgoals_block=_truncate(subgoals_block, 2000), **common)
    else:
        prompt = JUDGE_USER_PROMPT_TEMPLATE.format(**common)

    system_prompt = JUDGE_SYSTEM_PROMPT
    if progress_state is not None:
        system_prompt = _JUDGE_POLICY + PROGRESS_RULES
        prompt += progress_prompt(progress_state)
    if completion_handoff:
        system_prompt += (
            "\nKANBAN COMPLETION HANDOFF: This is the first attempt to complete "
            "the task. Judge only the deliverables and verification evidence "
            "in the proposed summary against the task criteria. Do not require "
            "a prior kanban_complete call, a completed board state, or a "
            "completion receipt; those cannot exist until after your verdict. "
            "Ignore lifecycle-call requirements in the goal text when deciding "
            "whether the substantive work is done.\n"
        )
    try:
        from hermes_cli.goal_judge_chain import chain_config, judge_chain
        policy = chain_config(timeout)
        if max_total_s is not None:
            timeout = min(timeout, max_total_s)
            if policy is not None:
                policy = (policy[0], min(policy[1], max_total_s))
        if policy is not None:
            answered: list[str] = []  # the winning rung's reply: its criteria updates feed ``reconcile`` below

            def parse(text: str):
                parsed = _parse_judge_response(text)
                if not parsed[2]:
                    answered[:] = [text]
                return parsed

            result = judge_chain(policy, system_prompt, prompt, _goal_judge_max_tokens(), parse, cancel_check=cancel_check)
            if progress_state is not None and answered:
                reconcile(progress_state, report_excerpt(last_response, _JUDGE_RESPONSE_SNIPPET_CHARS),
                          _extract_json_object(answered[0]) or {})
            return result
        raw = _call_goal_judge_llm(call_llm, system_prompt, prompt, timeout)
    except AuxiliaryClientUnavailable as exc:
        # No client at all (e.g. a dead Nous refresh token): name the cause so the user is sent to
        # re-authenticate, not to context-length / model debugging (#42177). Still fails open.
        logger.info("goal judge: auxiliary client unavailable (%s) — falling through to continue", exc)
        return "continue", f"goal_judge auxiliary client unavailable: {exc}", False, None, True
    except Exception as exc:
        logger.info("goal judge: API call failed (%s) — falling through to continue", exc, exc_info=True)
        return "continue", f"judge error: {type(exc).__name__}", False, None, True

    verdict, reason, parse_failed, wait_directive = _parse_judge_response(raw)
    if progress_state is not None and not parse_failed:
        reconcile(progress_state, report_excerpt(last_response, _JUDGE_RESPONSE_SNIPPET_CHARS),
                  _extract_json_object(raw) or {})
    logger.info("goal judge: verdict=%s reason=%s%s", verdict, _truncate(reason, 120),
                f" wait={wait_directive}" if wait_directive else "")
    return verdict, reason, parse_failed, wait_directive, False



def goal_judge_available() -> bool:
    """True when an auxiliary client is configured for the goal judge.

    ``judge_goal`` is fail-open at the source: with no reachable auxiliary
    model it returns a ``"continue"`` verdict indistinguishable from a real
    "not done yet". Kanban handoff gates probe this first so an unconfigured
    judge never wedges a ``goal_mode`` worker out of closing its own task.
    """
    try:
        from agent.auxiliary_client import get_text_auxiliary_client
        from hermes_cli.goal_judge_chain import chain_config
        try:
            policy = chain_config(_goal_judge_timeout())
        except (ValueError, TypeError):
            return True  # configured but invalid: judge must report failure, never bypass the gate
        if policy is not None:
            # Explicit chain exists even when its primary cannot currently resolve. Let
            # the bounded judge report exhaustion rather than silently bypassing it.
            return True
        client, model = get_text_auxiliary_client("goal_judge")
    except Exception:
        return False
    return client is not None and bool(model)


# Both judge passes of one handoff share this budget. It must stay under the 420 s tool deadline with room
# for the block write: the 75+45+45+45 s fallback chain run twice is exactly 420 s, so the worker got a bare
# "timed out" while its card was being blocked behind it (34 calls on 2026-12-23, t_a930ac05). 300 s still
# gives the second pass a full primary-route attempt after a first pass that timed out on every route.
_HANDOFF_JUDGE_BUDGET_S = 300.0


def kanban_handoff_rejection(
    task: Any,
    evidence: str,
    *,
    conn: Any = None,
    task_id: Optional[str] = None,
    worker_run_id_for: Callable[[str], Optional[int]],
    judge_available: Callable[[], bool],
    judge: Optional[Callable[..., tuple[Any, ...]]] = None,
) -> Optional[str]:
    """The ONE goal-mode gate for kanban complete / request-review handoffs.

    Shared by ``tools.kanban_tools`` and ``hermes_cli.kanban`` (the CLI) so the two
    surfaces cannot drift (Issue #38367 was two copies of one gate). Each
    surface injects only its own seams: its run-ownership resolver, its judge
    availability probe, and optionally the judge callable it exposes for tests.

    Contract:
      * The judge grades the proposed deliverables with
        ``completion_handoff=True`` — it must never demand a prior
        kanban_complete receipt (that receipt cannot exist before this call).
      * A real verdict gates: ``done`` -> None, anything else -> the reason.
      * A judge ERROR (transport failure / exception / unparseable reply):
          - the owning worker (resolver returns a run id) retries once inside
            ``_HANDOFF_JUDGE_BUDGET_S``, then the card is blocked
            ``transient`` with the error named;
          - an operator (no owned run) fails open, with a ``judge_error``
            event recorded on the caller's ``conn`` for audit.
    Uses the caller's ``conn``; never opens its own.
    """
    if not task or not getattr(task, "goal_mode", False) or not judge_available():
        return None
    from hermes_cli import kanban_close_dry_run as _dry, kanban_db as kb

    if judge is None:
        judge = judge_goal
    worker_run_id = worker_run_id_for(task_id) if task_id else None
    reason = "judge unavailable"
    deadline = time.monotonic() + _HANDOFF_JUDGE_BUDGET_S
    for attempt in range(2 if worker_run_id is not None else 1):
        left = deadline - time.monotonic()
        if attempt and left <= 0:
            break
        try:
            verdict, reason, parse_failed, _, transport_failed = judge(
                goal=f"{task.title}\n\n{task.body or ''}".strip(),
                last_response=(evidence or "").strip(),
                completion_handoff=True,
                max_total_s=left,
            )
        except Exception as exc:
            logger.info("goal judge: handoff judge raised", exc_info=True)
            verdict, parse_failed, transport_failed = "continue", False, True
            reason = f"judge error: {type(exc).__name__}"
        if not (parse_failed or transport_failed):
            return reason if verdict != "done" else None
    if _dry.active() and worker_run_id is not None:
        return f"{reason}; the real handoff would block the task transient"
    if conn is not None and task_id and not _dry.active():
        kb._append_event(conn, task_id, "judge_error", {"reason": reason}, run_id=worker_run_id)
        conn.commit()
        if worker_run_id is not None:
            blocked = kb.block_task(conn, task_id, reason=reason, kind="transient", expected_run_id=worker_run_id)
            return f"{reason}; task {'blocked transient after judge retry' if blocked else 'not blocked (run ownership changed)'}"
    # A goal-mode worker handing off through the CLI runs it as a CHILD of
    # its terminal tool: it inherits the card's task env but is never the run
    # owner, so the resolver above returns None. That is the worker's lineage,
    # not an operator -- a judge error must not let its handoff through
    # (FleetReview #960). Refuse without blocking (run ownership is unproven).
    from hermes_cli.kanban_identity import inherited_card

    if worker_run_id is None and task_id and inherited_card() == task_id:
        return f"{reason}; handoff refused (caller inherits this card's worker env; judge errors fail closed)"
    return None



def count_active_delegations(session_id: Optional[str]) -> int:
    """Async delegation units of this session whose result is still owed (fail-safe 0). A unit stops
    counting the moment its completion is handed to the parent's delivery queue, so the turn that
    delivers the LAST result always sees 0 here and the goal resumes (no lost wake)."""
    if not session_id:
        return 0
    try:
        from agent.subagents.background import owed_result_count
        return owed_result_count(parent_session_id=str(session_id))
    except Exception:
        return 0


# `/goal <text>` kicks the loop by sending the goal as the next user turn. When that text IS what
# the user just said (a pasted handoff note, a plan the agent already has), re-sending it makes the
# agent spend a turn deciding it is a replay (11 API calls, 6 min, in one run) and duplicates ~2k
# tokens of context. The pointer is used only when the goal is substantially the WHOLE last
# message: a short goal that merely appears inside a longer one ("ship the API" after a message
# offering API or UI work) selects one option, and two different goals must not kick identically.
GOAL_ALREADY_SEEN_KICK = "[Goal set] Continue with the goal you were just given; there is no need to re-read it."
_GOAL_REPASTE_MIN_CHARS = 400
_GOAL_REPASTE_MIN_SHARE = 0.8


def goal_kick_prompt(goal: str, last_user_message: Any) -> str:
    """The goal text, or ``GOAL_ALREADY_SEEN_KICK`` when ``last_user_message`` is essentially that text."""
    content = last_user_message
    if isinstance(content, list):
        content = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    goal_norm, last_norm = " ".join(str(goal or "").split()), " ".join(str(content or "").split())
    if (
        len(goal_norm) >= _GOAL_REPASTE_MIN_CHARS
        and goal_norm in last_norm
        and len(goal_norm) >= _GOAL_REPASTE_MIN_SHARE * len(last_norm)
    ):
        return GOAL_ALREADY_SEEN_KICK
    return goal


def last_user_message_content(history: Any) -> Any:
    """Content of the newest ``role == "user"`` message in an OpenAI-shaped history, else ``""``."""
    for msg in reversed(history or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return msg.get("content")
    return ""


def last_user_message_from_db(session_id: Optional[str]) -> Any:
    """Newest user message of ``session_id`` from the session store (gateway/TUI surfaces have no live
    history object at slash-command time); ``""`` on any error."""
    if not session_id:
        return ""
    try:
        from persistence.conversation.messages import TranscriptRead

        db = _get_session_db()
        if db is None:
            return ""
        rows = db.messages.read_transcript(str(session_id), TranscriptRead(limit=20, latest=True))
        return last_user_message_content([row.as_wire_row() for row in rows])
    except Exception:
        return ""


def gather_background_processes(task_id: Optional[str] = None, *, owner_task_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Fail-safe snapshot of RUNNING ``process_registry`` sessions; ``[]`` on any error. NOT a /goal
    input: background processes never hold, park or wake the goal loop (``evaluate_after_turn``
    ignores them); only an explicit ``/goal wait <pid|session>`` does.

    ``owner_task_id`` restricts the snapshot to processes the goal's OWN session spawned. The registry's
    ``task_id`` is the container key, which collapses to one value for every agent in the process, so
    without this filter a fan-out parent's judge saw every subagent's pollers and parked the goal on a
    grandchild's ``proc_*`` session (one run: 7 of 7 root verdicts were WAIT on child-owned processes;
    parked 3 h 22 min at the end while nothing of its own was running)."""
    try:
        from terminal_backends.process_registry import process_registry

        sessions = process_registry.list_sessions(task_id=task_id) or []
    except Exception as exc:
        logger.debug("gather_background_processes failed: %s", exc)
        return []
    running = [s for s in sessions if isinstance(s, dict) and s.get("status") != "exited"]
    if owner_task_id:
        running = [s for s in running if str(s.get("owner_task_id") or s.get("task_id") or "") == str(owner_task_id)]
    return running


def draft_contract(objective: str, *, timeout: Optional[float] = None) -> Optional[GoalContract]:
    """Expand a plain-language objective into a completion contract via the ``goal_judge`` auxiliary
    task (a side LLM call, not a conversation turn). None when unavailable or unparseable."""
    objective = (objective or "").strip()
    if not objective:
        return None
    if timeout is None:
        # The declared default for this path is the config key, not the module constant — see
        # _goal_judge_timeout (#91022).
        # Same config-backed default as judge_goal (#91022).
        timeout = _goal_judge_timeout()

    try:
        from agent.auxiliary_client import call_llm
    except Exception as exc:
        logger.debug("goal draft: auxiliary client import failed: %s", exc)
        return None

    try:
        raw = _call_goal_judge_llm(call_llm, DRAFT_CONTRACT_SYSTEM_PROMPT, f"Objective:\n{_truncate(objective, 4000)}", timeout)
    except Exception as exc:
        logger.info("goal draft: API call failed (%s)", exc)
        return None

    data = _extract_json_object(raw)
    if not isinstance(data, dict):
        logger.debug("goal draft: reply was not JSON: %r", _truncate(raw, 200))
        return None
    contract = GoalContract.from_dict(data)
    return None if contract.is_empty() else contract


# ── GoalManager — the orchestration surface CLI + gateway talk to ──────

def _decision(status, should_continue: bool, prompt: Optional[str], verdict: str, reason: str, message: str) -> dict[str, Any]:
    return {"status": status, "should_continue": should_continue, "continuation_prompt": prompt,
            "verdict": verdict, "reason": reason, "message": message}


# Paused goals stay paused until the user resumes them; every surface's paused row names this.
GOAL_RESUME_HINT = "/goal resume to continue"
# A budget pause's paused_reason starts with this; Desktop's Continue button keys on it (goal-display-state.ts).
BUDGET_PAUSE_PREFIX = "turn budget exhausted"
# A judge pause records why in paused_reason; Desktop's goal badge keys on both (goal-display-state.ts).
UNACHIEVABLE_PAUSE_PREFIX = "judged unachievable: "
NEEDS_USER_PAUSE_PREFIX = "waiting on you: "
NEEDS_USER_HINT = "waiting on you — resumes when you reply that it is done, or /goal resume"
BLOCKED_VERDICTS = frozenset({"blocked", "needs_user", "needs_external"})
# Idle verify-turn delays after a needs_external pause and after each failed automatic check; past the
# last, it holds. Surfaces without an idle tick count reply checks instead.
BLOCKER_RECHECK_DELAYS = (120, 300, 600)
MAX_BLOCKER_CHECKS = len(BLOCKER_RECHECK_DELAYS)


_JUDGE_CONFIG_HINT = (
    "~/.hermes/config.yaml:\n  auxiliary:\n    goal_judge:\n      provider: {provider}\n      model: {model}\n"
    "Then /goal resume to continue."
)


_identity = asdict  # Snapshot every field, including concurrent gate and progress edits.
_UNPINNED = object()  # evaluate_after_turn(baseline=...) not given
_STALE_RETRIES = 2  # re-evaluations after a nonterminal edit to the same goal lost the CAS mid-judge


def _row_state(raw: Optional[str]) -> Optional[GoalState]:
    try:
        return GoalState.from_json(raw) if raw else None
    except Exception:
        return None


def same_active_goal(a: Optional[GoalState], b: Optional[GoalState]) -> bool:
    """Both rows are the SAME activation of the same goal and both active: set() stamps created_at (a
    replacement restarts it), resume() stamps resumed_at, every evaluation save bumps evaluation_writes.
    A nonterminal edit (/subgoal, gate, contract, check-in interval, a reworded objective: ``edit`` keeps the
    round key) keeps this true; pause, clear, done, resume, a replacement or another evaluation's write makes
    it false."""
    return (
        a is not None and b is not None and a.status == "active" and b.status == "active"
        and (a.goal == b.goal or goal_round_key(a) == goal_round_key(b)) and a.created_at == b.created_at and a.resumed_at == b.resumed_at
        and a.evaluation_writes == b.evaluation_writes
    )


class _StaleGoalWrite(Exception):
    """A save inside evaluate_after_turn lost the compare-and-set (internal control flow)."""


class GoalManager:
    """Per-session goal state, judging and continuation decisions."""

    def __init__(self, session_id: str, *, default_max_turns: int = DEFAULT_MAX_TURNS):
        self.session_id = session_id
        self.default_max_turns = int(default_max_turns or DEFAULT_MAX_TURNS)
        self._state: Optional[GoalState]
        self._state, self._stored = _load_goal_raw(session_id)
        self._evaluating = False
        self._judged: Optional[dict[str, Any]] = None
        self.superseded = False
        # Set by a call that needs the pre-turn probe's answer: (place, the probe with this goal's settings).
        self.probe_wanted: Optional[tuple[pre_turn_probe.Place, PreTurnProbe]] = None

    def reload(self, *, strict: bool = False) -> Optional[GoalState]:
        """Re-read the persisted goal, dropping this manager's snapshot (another writer may have saved).
        State and stored row are refreshed together: ``_stored`` is the CAS token ``_save`` and
        ``idle_wake_snapshot`` compare against, so it must be the row this state was read from.
        ``strict``: a failed read raises (snapshot kept) instead of reading as "no goal"."""
        self._state, self._stored = _load_goal_raw(self.session_id, strict=strict)
        return self._state

    @contextlib.contextmanager
    def unless_replaced(self):
        """Saves inside are skipped (``superseded`` set) once another writer replaced this goal, e.g. a
        local mid-turn ``/goal <text>`` while a slow judge ran: the stale verdict never overwrites it."""
        self._judged = _identity(self._state) if self._state is not None else None
        try:
            yield
        finally:
            self._judged = None

    def refresh(self) -> None:
        """Re-read state from the DB (another writer, e.g. a tool, moved it; a compression moved it on)."""
        self.session_id = rotation.live_session(_get_session_db(), self.session_id, _meta_key)
        self._state, self._stored = _load_goal_raw(self.session_id)

    # --- introspection ------------------------------------------------

    @property
    def state(self) -> Optional[GoalState]:
        return self._state

    def is_active(self) -> bool:
        return self._state is not None and self._state.status == "active"

    def has_goal(self) -> bool:
        return self._state is not None and self._state.status in {"active", "paused"}

    def awaiting_user(self) -> bool:
        """Paused by a needs-user verdict whose blocker checks are not used up (those resume by themselves)."""
        s = self._state
        return s is not None and s.status == "paused" and (s.paused_reason or "").startswith(NEEDS_USER_PAUSE_PREFIX)

    def judges_after_turn(self) -> bool:
        """Every surface's post-turn hook runs ``evaluate_after_turn`` when this holds."""
        return self.is_active() or self.awaiting_user()

    def blocker_check_due(self) -> bool:
        # Legacy needs_user rows also have timers. Only an explicit external check may run unattended.
        s = self._state
        return (s is not None and s.last_verdict == "needs_external" and self.awaiting_user()
                and 0 < s.next_blocker_check_at <= time.time())

    def has_contract(self) -> bool:
        return self._state is not None and self._state.has_contract()

    def status_line(self) -> str:
        s = self._state
        if s is None or s.status == "cleared":
            return "No active goal. Set one with /goal <text>."
        turns = f"{s.turns_used}/{s.max_turns} turns"
        sub = f", {len(s.subgoals)} subgoal{'s' if len(s.subgoals) != 1 else ''}" if s.subgoals else ""
        con = ", contract" if self.has_contract() else ""
        gat = f", {len(s.gates)} gate{'s' if len(s.gates) != 1 else ''}" if s.gates else ""
        meta = f"{turns}{sub}{con}{gat}"
        if s.status == "active":
            if s.waiting_on_session and _session_waiting(s.waiting_on_session):
                return f"⏳ Goal (parked on {s.waiting_reason or f'session {s.waiting_on_session}'}, {meta}): {s.goal}"
            if s.waiting_on_pid and _pid_alive(s.waiting_on_pid):
                return f"⏳ Goal (parked on {s.waiting_reason or f'pid {s.waiting_on_pid}'}, {meta}): {s.goal}"
            if s.waiting_until and time.time() < s.waiting_until:
                remaining = int(s.waiting_until - time.time())
                wr = s.waiting_reason or f"{remaining}s"
                return f"⏳ Goal (parked {remaining}s — {wr}, {meta}): {s.goal}"
            return f"⊙ Goal (active, {meta}): {s.goal}"
        if s.status == "paused":
            if self.awaiting_user():
                return f"⏸ Goal ({NEEDS_USER_HINT}, {meta} — {(s.paused_reason or '')[len(NEEDS_USER_PAUSE_PREFIX):]}): {s.goal}"
            # Nothing else restarts this pause: name the way out ahead of the (often long,
            # width-truncated) reason, or a judge pause reads as permanent.
            extra = f" — {s.paused_reason}" if s.paused_reason else ""
            hint = (f"/goal continue for {s.max_turns} more turns"
                    if (s.paused_reason or "").startswith(BUDGET_PAUSE_PREFIX) else GOAL_RESUME_HINT)
            return f"⏸ Goal (paused — {hint}, {meta}{extra}): {s.goal}"
        if s.status == "done":
            return f"✓ Goal done ({meta}): {s.goal}"
        return f"Goal ({s.status}, {meta}): {s.goal}"

    # --- mutation -----------------------------------------------------

    def _save(self, *, new_blocker: bool = False) -> GoalState:
        """User verbs and fresh read-modify-writes write. Two callers hold a possibly stale copy, so their
        write is compare-and-set (following a compression that moved the row) and drops when it lost:
        inside ``unless_replaced`` the loss sets ``superseded``; in a bare ``evaluate_after_turn`` it reloads
        and raises ``_StaleGoalWrite`` (the user ran /goal pause or clear while the judge ran)."""
        state = self._state
        assert state is not None
        db = _get_session_db() if self.session_id else None
        if db is None:  # not persisted (warned); _stored still mirrors the row as last seen
            save_goal(self.session_id, state, new_blocker=new_blocker)
            return state
        state.revision += 1
        if self._evaluating:
            state.evaluation_writes += 1
        if self._judged is None and not self._evaluating:
            try:
                _write_goal(db, _meta_key(self.session_id), state, new_blocker)
                self._stored = state.to_json()
            except Exception as exc:
                logger.debug("GoalManager: goal write failed: %s", exc)
            return state
        expected = self._stored
        try:
            if self._judged is None and expected is None:
                landed = self.session_id if _replace_row(db, _meta_key(self.session_id), None, state.to_json()) else None
            else:
                matches = (rotation.matches_snapshot(GoalState.from_json, self._judged) if self._judged is not None
                           else lambda raw: raw == expected)
                landed = rotation.claimed_write(db, self.session_id, _meta_key, matches,
                    lambda sid, raw: _write_goal(db, _meta_key(sid), state, new_blocker, expected=raw))
        except Exception as exc:
            if not self._evaluating:
                raise
            logger.debug("GoalManager: goal write failed: %s", exc)
            return state
        if landed is not None:
            self.session_id, self._stored = landed, state.to_json()
            if self._judged is not None:
                self._judged, self.superseded = _identity(state), False  # a barrier may clear before the verdict is saved
            return state
        if self._judged is not None:
            self.superseded = True
            return state
        logger.info("GoalManager: goal for %s changed since load; dropped the stale write", self.session_id)
        self.refresh()
        raise _StaleGoalWrite(expected)  # abort: nothing more of this evaluation may touch the new row

    def _require_goal(self, expected_title: str | None = None, expected_created_at: float | None = None) -> GoalState:
        if self._state is None or not self.has_goal():
            raise RuntimeError("no active goal")
        if expected_title not in (None, self._state.goal) or expected_created_at not in (None, self._state.created_at):
            raise ValueError("Goal changed. Reopen the editor to see the current goal.")  # same text set again: created_at differs
        return self._state

    def _require_active(self) -> GoalState:
        if self._state is None or self._state.status != "active":
            raise RuntimeError("no active goal to park")
        return self._state

    def _pause_state(self, reason: str) -> None:
        if self._state is None:
            return
        self._state.status = "paused"
        self._state.paused_reason = reason
        self._save(new_blocker=reason.startswith(NEEDS_USER_PAUSE_PREFIX))

    def _pause_decision(self, paused_reason: str, verdict: str, reason: str, message: str) -> dict[str, Any]:
        self._pause_state(paused_reason)
        return _decision("paused", False, None, verdict, reason, message)

    def set(self, goal: str, *, max_turns: Optional[int] = None, contract: Optional[GoalContract] = None) -> GoalState:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal text is empty")
        self._state = GoalState(
            goal=goal, status="active", turns_used=0, created_at=time.time(), last_turn_at=0.0,
            max_turns=int(max_turns) if max_turns else self.default_max_turns,
            contract=contract if contract is not None else GoalContract(),
        )
        return self._save()

    def edit(self, text: str, *, expected_title: str, expected_created_at: float | None = None) -> GoalState:
        """Edit the current objective without restarting the round or replacing a concurrent update."""
        state = self._require_goal(expected_title, expected_created_at)
        if not text.strip():
            raise ValueError("goal text is empty")
        def apply(goal: GoalState) -> None:
            goal.edited_round_key, goal.goal = goal_round_key(goal), text.strip()
        return self._mutate(state, apply)

    def _mutate(self, state: GoalState, apply: Callable[[GoalState], None], *, guarded: bool = True) -> GoalState:
        """Apply and save; guarded, a goal another writer replaced meanwhile is refused, never overwritten."""
        self.superseded = False  # this write's own verdict, not an earlier refusal's
        with self.unless_replaced() if guarded else contextlib.nullcontext():
            apply(state)
            self._save()
        if self.superseded:
            self.refresh()
            raise RuntimeError("Goal changed while saving. Try again.")
        return state

    def continue_after_edit(self, decision: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Discard a late verdict about the old objective, but still account for the turn."""
        self.session_id = rotation.live_session(_get_session_db(), self.session_id, _meta_key)  # edited after a compression
        previous, (current, stored) = self._judged, _load_goal_raw(self.session_id)
        if not self._state or not previous or not current or not objective_changed_only(previous, _identity(current)):
            return None  # another change (including pause/resume or a replacement) wins
        # A passing gate may already have persisted this turn before the judge started.
        self._judged, self._stored, self.superseded = _identity(current), stored, False
        current.turns_used, current.last_turn_at = self._state.turns_used, self._state.last_turn_at
        current.gates = self._state.gates
        if decision.get("verdict") == "gate_failed":
            current.status, current.paused_reason = self._state.status, self._state.paused_reason
            self._state = current
            self._save()
            return dict(decision, continuation_prompt=self.next_continuation_prompt(queued=decision.get("continuation_prompt") or ""))
        self._state = current
        if current.turns_used >= current.max_turns:
            return self._budget_pause(current, "continue", "goal edited")
        self._save()
        return _decision("active", True, self.next_continuation_prompt(), "continue", "goal edited", "")

    def set_contract(self, contract: GoalContract) -> Optional[GoalState]:
        """Attach or replace the completion contract on the active goal."""
        if self._state is None:
            return None
        self._state.contract = contract or GoalContract()
        self._state.evidence.clear()
        return self._save()

    def pause(self, reason: str = "user-paused") -> Optional[GoalState]:
        if not self._state:
            return None
        self._state.status = "paused"
        self._state.paused_reason = reason
        self._state.clear_wait()   # a wait barrier is meaningless once paused
        return self._save()

    def pause_if_unchanged(self, reason: str, *, baseline: Any = _UNPINNED) -> bool:
        """Pause the goal a failed turn ran under, compare-and-set against a fresh read: a pause, clear,
        done or replacement written since the turn ended (or while this write lands) wins; a nonterminal
        edit of the same activation (/subgoal) is kept and still paused. True if this call paused it.
        ``baseline`` omitted: pinned once to the row this manager already holds, so a replacement
        landing before the first read or during a CAS retry is never paused."""
        if baseline is _UNPINNED:
            baseline = self._stored
        db = _get_session_db() if self.session_id else None
        for _attempt in range(_STALE_RETRIES + 1):
            self._state, self._stored = _load_goal_raw(self.session_id, strict=True)
            state, raw = self._state, self._stored
            if state is None or state.status != "active":
                return False
            if baseline != raw and not same_active_goal(_row_state(baseline), state):
                return False
            if db is None:
                self.pause(reason)
                return True
            state.status, state.paused_reason = "paused", reason
            state.clear_wait()
            state.revision += 1
            new = state.to_json()
            if _replace_row(db, _meta_key(self.session_id), raw, new):
                self._stored = new
                return True
        self._state, self._stored = _load_goal_raw(self.session_id)
        return False

    def resume(self, *, reset_budget: Optional[bool] = None, max_turns: Optional[int] = None) -> Optional[GoalState]:
        """Reactivate with the remaining turns unless exhausted or given a new budget."""
        if not self._state:
            return None
        if max_turns:
            self._state.max_turns = int(max_turns)
        self._state.status = "active"
        self._state.paused_reason = None
        self._state.resumed_at = time.time()
        self._state.clear_wait()   # resuming starts fresh
        self._state.announced_park = None
        self._state.blocker_checks, self._state.next_blocker_check_at = 0, 0.0
        self._state.blocker_verify_pending = False
        # User resumes invalidate stale judges and queued continuations even when
        # the budget carries over. Automatic blocker checks stay in the same round.
        if reset_budget is not False:
            self._state.round += 1
            self._state.edited_round_key = ""
            if reset_budget or max_turns or self._state.turns_used >= self._state.max_turns:
                self._state.turns_used = 0
        return self._save()

    def clear(self) -> None:
        if self._state is None:
            return
        self._state.status = "cleared"
        self._save()
        self._state = None

    def mark_done(self, reason: str) -> None:
        if not self._state:
            return
        self._state.status = "done"
        self._state.last_verdict = "done"
        self._state.last_reason = reason
        self._save()

    # --- /goal add|remove|subgoals user controls ---------------------------------------

    def add_subgoal(self, text: str, *, expected_title: str | None = None, expected_created_at: float | None = None) -> str:
        """Append a user-added criterion; ``expected_*`` refuse it for a goal replaced meanwhile."""
        state = self._require_goal(expected_title, expected_created_at)
        text = (text or "").strip()
        if not text:
            raise ValueError("subgoal text is empty")
        guarded = expected_title is not None or expected_created_at is not None
        self._mutate(state, lambda goal: goal.subgoals.append(text), guarded=guarded)
        return text

    def _pop_item(self, attr: str, index_1based: int):
        items = getattr(self._require_goal(), attr)
        idx = int(index_1based) - 1
        if idx < 0 or idx >= len(items):
            raise IndexError(f"index out of range (1..{len(items)})")
        removed = items.pop(idx)
        if attr == "subgoals":
            self._require_goal().evidence.pop(removed, None)
            self._require_goal().criteria_initialized = True
        self._save()
        return removed

    def _clear_items(self, attr: str) -> int:
        state = self._require_goal()
        prev = len(getattr(state, attr))
        setattr(state, attr, [])
        if attr == "subgoals":
            state.evidence.clear()
            state.criteria_initialized = True
        self._save()
        return prev

    def remove_subgoal(self, index_1based: int) -> str:
        """Remove a subgoal by 1-based index. Returns the removed text."""
        return self._pop_item("subgoals", index_1based)

    def clear_subgoals(self) -> int:
        """Wipe all subgoals. Returns the previous count."""
        return self._clear_items("subgoals")

    def render_subgoals(self) -> str:
        """Public helper for the /goal add|remove|subgoals forms."""
        if self._state is None:
            return "(no active goal)"
        return self._state.render_subgoals_block() or "(no subgoals — use /goal add <criterion> to add criteria)"

    # --- /goal gate quality gates ---------------------------------------

    def add_gate(self, command: str, *, timeout_seconds: Optional[int] = None, max_retries: Optional[int] = None,
                 freeze: Optional[list[str]] = None) -> GoalGate:
        """Append a quality-gate command; raises ``RuntimeError`` without ``has_goal()``. ``freeze``
        paths are hashed now, in the workspace the gate runs in; a later change fails the gate."""
        state = self._require_goal()
        command = (command or "").strip()
        if not command:
            raise ValueError("gate command is empty")
        frozen: dict[str, str] = {}
        if freeze:
            cwd, refusal = _gate_workspace()
            if refusal:
                raise ValueError(f"cannot freeze: {refusal}")
            for path in freeze:
                try:
                    frozen[path] = freeze_digest(path, cwd, adding=True)
                except OSError as exc:
                    raise ValueError(f"cannot freeze {path}: {exc}") from exc
        gate = GoalGate(
            command=command,
            timeout_seconds=int(timeout_seconds) if timeout_seconds else DEFAULT_GATE_TIMEOUT_SECONDS,
            max_retries=int(max_retries) if max_retries else DEFAULT_GATE_MAX_RETRIES,
            frozen=frozen,
        )
        state.gates.append(gate)
        self._save()
        return gate

    def remove_gate(self, index_1based: int) -> str:
        """Remove a gate by 1-based index. Returns the removed command."""
        return self._pop_item("gates", index_1based).command

    def clear_gates(self) -> int:
        """Remove all gates. Returns the previous count."""
        return self._clear_items("gates")

    def render_gates(self) -> str:
        """Public helper for the /goal gate slash command."""
        if self._state is None:
            return "(no active goal)"
        if not self._state.gates:
            return "(no quality gates — use /goal gate add <command> to require one)"
        lines = []
        for i, g in enumerate(self._state.gates, start=1):
            status = ""
            if g.last_exit_code == 0:
                status = " ✓ passing"
            elif g.last_exit_code is not None:
                status = f" ✗ failing (exit {g.last_exit_code}, attempt {g.attempts}/{g.max_retries})"
            lock = f" (frozen: {', '.join(g.frozen)})" if g.frozen else ""
            lines.append(f"- {i}. $ {g.command}{lock}{status}")
        return "\n".join(lines)

    def _check_gates(self) -> Optional[dict[str, Any]]:
        """Run quality gates in order; return a decision dict on failure.

        Every eligible boundary re-executes a failed gate. A git HEAD+porcelain fingerprint used to
        replay the recorded failure when "nothing changed", but porcelain sees neither the contents
        of an untracked or already-modified file nor inputs outside the repo, so a repaired input
        was replayed as still-failing until retry exhaustion paused the goal (#110649). The
        retry cap below still bounds a genuinely stuck red suite.
        """
        state = self._state
        if state is None or not state.gates:
            return None

        gate_cwd, refusal = _gate_workspace()
        if refusal:
            return self._pause_decision(
                f"quality gates not run: {refusal}", "gate_failed", f"gates not run: {refusal}",
                f"⏸ Goal paused — quality gates not run: {refusal}. Fix the workspace or "
                f"/goal gate remove the gates, then /goal resume.",
            )
        for gate in state.gates:
            changed = gate.changed_frozen_paths(gate_cwd)
            if changed:
                # Not run: whatever it printed would be judging a test the agent rewrote.
                passed, exit_code, tail = False, -1, (
                    f"[gate not run: frozen path(s) changed since the gate was added: {', '.join(changed)}. "
                    "Restore them exactly (for example `git checkout -- <path>`); this gate cannot pass "
                    "while a file it freezes differs. Fix the code under test, not the check.]")
            else:
                passed, exit_code, tail = run_gate(gate, cwd=gate_cwd)
                # Re-check after the run: catches a frozen file left changed by the time the
                # command exits. A swap restored before exit is not caught (that needs a snapshot).
                changed = gate.changed_frozen_paths(gate_cwd) if passed else []
                if changed:
                    passed, exit_code, tail = False, -1, (
                        f"[gate result discarded: frozen path(s) changed while it ran: {', '.join(changed)}. "
                        "Restore them exactly and stop anything that rewrites them.]")
            gate.last_exit_code = exit_code
            gate.last_output_tail = tail
            if passed:
                gate.attempts = 0
                continue

            gate.attempts += 1
            failure = f"frozen path(s) changed: {', '.join(changed)}" if changed else f"exit {exit_code}"
            if gate.attempts > gate.max_retries:
                return self._pause_decision(
                    f"quality gate exhausted {gate.attempts - 1} retries: $ {gate.command}",
                    "gate_failed", f"gate exhausted retries: $ {gate.command}",
                    f"⏸ Goal paused — quality gate still failing after "
                    f"{gate.max_retries} retries: $ {gate.command} "
                    f"({failure}). Fix it manually or /goal gate remove it, "
                    f"then /goal resume.",
                )

            self._save()
            prompt = gate.failure_prompt(state.goal)
            return _decision(
                "active", True, prompt, "gate_failed",
                f"gate failed ({failure}): $ {gate.command}",
                f"✗ Quality gate failed ({failure}; {state.turns_used}/{state.max_turns} turns, "
                f"attempt {gate.attempts}/{gate.max_retries}): $ {gate.command}",
            )

        self._save()
        return None

    # --- /goal wait barrier -------------------------------------------

    def _park(self, reason: str, *, announced: bool = False, **barrier) -> GoalState:
        state = self._require_active()
        state.clear_wait()
        for k, v in barrier.items():
            setattr(state, k, v)
        state.waiting_reason = (reason or "").strip() or None
        state.waiting_since = time.time()
        if announced:  # the caller tells the chat itself: record it in the same write as the barrier
            state.announced_park = self._park_key(state)
        return self._save()

    def wait_on(self, pid: int, reason: str = "", *, announced: bool = False) -> GoalState:
        """Park the goal loop until a background PID exits (no turn burned, no judge call). For a
        process with a watch/notify trigger prefer ``wait_on_session``. Requires an active goal.
        ``announced``: the caller's own reply is this park's one chat line."""
        self._require_active()
        pid = int(pid)
        if pid <= 0:
            raise ValueError("pid must be a positive integer")
        if not _pid_alive(pid):
            raise ValueError("pid is not alive on this host")
        state = self._park(reason, announced=announced, waiting_on_pid=pid)
        _require_completion_turn(pid=pid)
        return state

    def wait_on_session(self, session_id: str, reason: str = "") -> GoalState:
        """Park on a process_registry session's OWN trigger: exit OR ``watch_patterns`` match. The
        right barrier for a long-lived watcher/poller that signals mid-run and may never exit."""
        self._require_active()
        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must be a non-empty string")
        state = self._park(reason, waiting_on_session=session_id)
        _require_completion_turn(session_id=session_id)
        return state

    def wait_for_seconds(self, seconds: int, reason: str = "", *, on_delegations: int = 0) -> GoalState:
        """Park until ``seconds`` from now (backoff/cooldown waits with no process to track). With
        ``on_delegations`` the wait is FOR those live delegation batches: it also lifts as soon as
        fewer are live (a batch result came back), so the loop re-judges with the result in hand
        instead of sleeping out a 20-minute timer (independent review: results arrived with 1,199 s
        left on the timer and nothing re-judged)."""
        self._require_active()
        seconds = int(seconds)
        if seconds <= 0:
            raise ValueError("seconds must be a positive integer")
        return self._park(reason, waiting_until=time.time() + seconds, waiting_on_delegations=max(0, int(on_delegations)))

    def stop_waiting(self) -> bool:
        """Clear any active wait barrier (pid / session / time). Returns True if one was cleared."""
        s = self._state
        if s is None:
            return False
        had_wait = bool(s.waiting_on_pid is not None or s.waiting_on_session is not None or s.waiting_until)
        if not had_wait and s.idle_wake_attempt is None:
            return False
        s.clear_wait()
        self._save()
        return had_wait

    def is_waiting(self, *, resuming: bool = False) -> bool:
        """True iff a barrier is set AND not yet satisfied. A satisfied barrier is cleared here
        (lazy auto-clear) so the next evaluation resumes normal judging. A pid/session barrier
        also expires after ``_MAX_BARRIER_WAIT_S``: a watcher or poller that never exits would
        otherwise park the goal indefinitely (one run sat 3 h 22 min on a poller that outlived
        the work it was polling)."""
        s = self._state
        if s is None:
            return False
        if resuming and count_active_delegations(self.session_id):
            return True  # a CLI reminder must not run ahead of the results
        if s.waiting_on_session is not None:
            still = _session_waiting(s.waiting_on_session)
        elif s.waiting_on_pid is not None:
            still = _pid_alive(s.waiting_on_pid)
        elif s.waiting_until:
            still = time.time() < s.waiting_until
            if still and s.waiting_on_delegations > 0:
                # Set because of live delegations: lift the moment one of them returned.
                live = count_active_delegations(self.session_id)
                if live < s.waiting_on_delegations:
                    still = False
        else:
            return False
        if still and s.waiting_since and s.waiting_until == 0.0 and time.time() - s.waiting_since > _MAX_BARRIER_WAIT_S:
            logger.info("goal %s: wait barrier on %s exceeded %ds; resuming judging",
                        self.session_id, s.waiting_on_session or s.waiting_on_pid, _MAX_BARRIER_WAIT_S)
            still = False
        # Observation (e.g. /loop arbitration) must not consume a pending retry wake.
        # idle_wake_prompt clears it only when claiming the continuation.
        if not still and not s.incomplete_retry_wait:
            self.stop_waiting()
        return still

    # --- the main entry point called after every turn -----------------

    def _waiting_decision(self, state: GoalState) -> dict[str, Any]:
        if state.waiting_on_session is not None:
            tgt = f"session {state.waiting_on_session}"
        elif state.waiting_on_pid is not None:
            tgt = f"pid {state.waiting_on_pid}"
        else:
            tgt = f"{max(0, int(state.waiting_until - time.time()))}s remaining"
        reason = state.waiting_reason or tgt
        return _decision("active", False, None, "waiting", reason,
                         self._announce_park(state, f"⏳ Goal parked — waiting on {tgt}: {reason}"))

    @staticmethod
    def _park_key(state: GoalState) -> str:
        """The park's identity: the reason with digits folded (a re-park that only moved a duration or
        a count is the same park; a different reason is a new park), plus the exact pid/session it
        waits on, so a new process to wait on is a new park."""
        what = state.waiting_reason or "timer"
        target = state.waiting_on_session or (str(state.waiting_on_pid) if state.waiting_on_pid else "")
        return " ".join(re.sub(r"\d+", "N", what).lower().split()) + (f" @{target}" if target else "")

    def _announce_park(self, state: GoalState, message: str, *, key: str = "") -> str:
        """``message`` the first time this park is seen, else "": one chat line per park."""
        key = key or self._park_key(state)
        if key == state.announced_park:
            return ""
        state.announced_park = key
        self._save()
        return message

    def _apply_wait_directive(self, wait_directive: dict[str, Any], reason: str) -> Optional[dict[str, Any]]:
        """Judge said WAIT (a timed back-off): set the barrier and park. The counted turn stands (the
        judge ran) but no continuation fires; the loop resumes once the deadline passes. ``None`` =
        no usable target, so the caller continues instead."""
        seconds = int(wait_directive.get("seconds") or 0)
        if seconds <= 0:
            return None
        self.wait_for_seconds(seconds, reason=reason)
        return _decision("active", False, None, "wait", reason,
                         self._announce_park(self._state, f"⏳ Goal parked (judge) — waiting on {seconds}s: {reason}"))

    def _subagents_decision(self, state: GoalState, live: int) -> dict[str, Any]:
        reason = f"{live} subagent batch(es) still running"
        return _decision("active", False, None, "subagents", reason,
                         self._announce_park(state, f"⏳ Goal holding — {reason}; it resumes when their results arrive.",
                                             key="subagents"))

    def _budget_pause(self, state: GoalState, verdict: str, reason: str, note: str = "") -> dict[str, Any]:
        return self._pause_decision(
            f"{BUDGET_PAUSE_PREFIX} ({state.turns_used}/{state.max_turns})", verdict, reason,
            f"⏸ Goal paused — {state.turns_used}/{state.max_turns} turns used{note}. "
            f"Use /goal continue for {state.max_turns} more turns (or /goal continue <N>), or /goal clear to stop.",
        )

    def start_blocker_verify(self) -> dict[str, Any]:
        """A due idle re-check: one short goal turn (on the goal's budget) in which the agent verifies the
        blocker with its tools and does nothing else; ``check_blocker`` judges that turn's report. The
        turn's deadline is the next check time: a verify turn still pending then never reported (failed,
        interrupted, or a restart lost it) and counts as a failed check."""
        state = self._state
        if state is None or not self.blocker_check_due():
            return _decision(state.status if state else None, False, None, "inactive", "no blocker check due", "")
        if count_active_delegations(self.session_id):
            return _decision("paused", False, None, "subagents", "waiting for results", "")
        blocker = (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):]
        if state.blocker_verify_pending:
            return self._blocker_miss(state, blocker, "the verify turn never reported")
        if state.turns_used >= state.max_turns:
            return self._budget_pause(state, "needs_user", "no turn left to check the blocker")
        state.blocker_verify_pending = True
        state.next_blocker_check_at = time.time() + BLOCKER_RECHECK_DELAYS[state.blocker_checks]
        self._save()
        return _decision("paused", True, BLOCKER_VERIFY_PROMPT_TEMPLATE.format(goal=state.goal, blocker=blocker),
                         "verify", blocker,
                         f"⟳ Checking whether the blocker is cleared ({state.blocker_checks + 1}/{MAX_BLOCKER_CHECKS})…")

    def abandon_blocker_verify(self, *, verify_at: float = 0.0) -> dict[str, Any]:
        """The queued verify turn failed, was interrupted or answered nothing: a failed check, and the
        next one is scheduled (or the goal holds) without waiting for the turn's deadline."""
        state = self._state
        if (verify_at <= 0 or state is None or not self.awaiting_user() or not state.blocker_verify_pending
                or state.last_verdict != "needs_external" or state.next_blocker_check_at != verify_at):
            return _decision(state.status if state else None, False, None, "inactive", "no verify turn pending", "")
        state.blocker_verify_pending = False
        return self._blocker_miss(state, (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):],
                                  "the verify turn did not finish")

    def _blocker_miss(self, state: GoalState, blocker: str, reason: str) -> dict[str, Any]:
        """One counted failed check: the next is scheduled, or the last turns the pause into a plain hold."""
        state.blocker_verify_pending = False
        state.blocker_checks += 1
        if state.blocker_checks >= MAX_BLOCKER_CHECKS:
            state.next_blocker_check_at = 0.0
            return self._pause_decision(
                f"still blocked after {state.blocker_checks} checks: {blocker}", "needs_user", reason,
                f"⏸ Still waiting on you after {state.blocker_checks} checks — the goal holds until /goal resume.")
        if state.last_verdict == "needs_external":
            state.next_blocker_check_at = time.time() + BLOCKER_RECHECK_DELAYS[state.blocker_checks]
        self._save()
        return _decision("paused", False, None, "needs_user", reason, "")

    def check_blocker(self, last_response: str = "", *, user_message: str = "", verify_at: float = 0.0,
                      count_miss: bool = True) -> dict[str, Any]:
        """Only this turn's admitted human text or the exact outstanding external probe is evidence.

        A pending probe is not proof this turn was the probe: notifications and other viewers can
        interleave. The scheduled deadline identifies the attempt, including across viewer RPCs.
        Never read a prior user-role row: notifications and goal reminders also use that role.
        """
        state = self._state
        if state is None or not self.awaiting_user():
            return _decision(state.status if state else None, False, None, "inactive", "not waiting on the user", "")
        blocker = (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):]
        verify = (state.last_verdict == "needs_external" and state.blocker_verify_pending
                  and state.next_blocker_check_at > 0 and verify_at == state.next_blocker_check_at)
        if verify_at and not verify:
            return _decision(state.status, False, None, "superseded", "external check no longer current", "")
        if verify:
            criterion = "A read-only tool check proves this external condition. No user replied; never infer approval"
            evidence = f"External check report:\n{last_response}"
        elif isinstance(user_message, str) and user_message.strip():
            criterion = "This user's reply explicitly resolves the blocker. Never infer an answer or permission"
            evidence = f"User's reply:\n{user_message}"
            # A missing middle or trailing correction could reverse an apparent yes.
            if len(evidence) > _JUDGE_RESPONSE_SNIPPET_CHARS:
                return _decision("paused", False, None, "needs_user", blocker,
                                 "Goal still paused. Send a short answer or use /goal resume.")
        else:
            return _decision("paused", False, None, "needs_user", blocker, "")
        snapshot = _identity(state)
        verdict, reason, *_ = judge_goal(
            f"Evaluate ONLY this prerequisite: {criterion}: {blocker}\n"
            "Return done if the prerequisite alone is satisfied, even if the underlying work is unfinished. "
            "Otherwise return needs_user. Do not assess the whole project.", evidence)
        found = rotation.locate(_get_session_db(), self.session_id, _meta_key,
                                rotation.matches_snapshot(GoalState.from_json, snapshot))
        if found is None:
            self.refresh()
            self.superseded = True
            return _decision(self._state.status if self._state else None, False, None, "superseded",
                             "the goal changed while its blocker was checked", "")
        self.session_id = found[0]
        with self.unless_replaced():
            return self._apply_blocker_verdict(state, blocker, verdict, reason, verify=verify, count_miss=count_miss)

    def _apply_blocker_verdict(self, state: GoalState, blocker: str, verdict: str, reason: str, *,
                               verify: bool, count_miss: bool) -> dict[str, Any]:
        state.last_reason = reason
        if verify:
            state.blocker_verify_pending = False
            state.turns_used, state.last_turn_at = state.turns_used + 1, time.time()
        if verdict == "done":
            self.resume(reset_budget=False)
            if self.superseded:
                return _decision(None, False, None, "superseded", "the goal changed while its blocker was checked", "")
            if state.turns_used >= state.max_turns:
                # The verify turn spent the last turn: cleared, but no budget left to carry on.
                return self._budget_pause(state, "cleared", reason, " (blocker cleared)")
            if live := count_active_delegations(self.session_id):
                return self._subagents_decision(state, live)
            return _decision("active", True, self.next_continuation_prompt(), "cleared", reason,
                             "▶ Blocker cleared, resuming the goal.")
        if verify or count_miss:
            return self._blocker_miss(state, blocker, reason)
        self._save()
        return _decision("paused", False, None, "needs_user", reason, "")

    def evaluate_after_turn(self, last_response: str, *, baseline: Any = _UNPINNED, **kwargs: Any) -> dict[str, Any]:
        """See ``_evaluate_after_turn``. A save that lost to a newer stored state (the user paused,
        cleared or replaced the goal while the judge ran) never continues on the stale copy; a nonterminal
        edit of the same goal (/goal add during the judge) is judged again on the edited row.
        ``baseline``: the stored row when the turn ended; a different row now is a goal the turn never saw.
        Inside ``unless_replaced`` a lost goal also sets ``superseded``, and a reworded objective is left to
        ``continue_after_edit``."""
        self.superseded = False
        db = _get_session_db()
        if db is not None:  # CAS baseline = the row as of evaluation start, not construction
            sid = self.session_id
            try:
                sid = rotation.live_session(db, sid, _meta_key)  # a compression may have moved the row
                now = _load_goal_raw(sid, strict=True)
            except Exception as exc:  # keep the loaded state; the CAS still guards the write
                logger.warning("GoalManager: goal refresh for %s failed, keeping loaded state: %s", self.session_id, exc)
                now = (self._state, self._stored)
            if now[1] != self._stored:  # another manager wrote the row since our last load/save
                if self._judged is not None and not same_active_goal(self._state, now[0]):
                    self.superseded = True
                    return self._stale_decision(now[0], "goal changed since the turn ended")
                self._state, self._stored = now
                if self._judged is not None:
                    self._judged = _identity(self._state)
            self.session_id = sid
        # A nonterminal edit to the same active goal (/subgoal during the send) is judged on the edited
        # row; only a pause, clear, done or replacement skips (nothing else re-arms the loop then).
        if baseline is not _UNPINNED and baseline != self._stored and not same_active_goal(_row_state(baseline), self._state):
            logger.info("GoalManager: goal for %s changed since the turn ended; skipped the evaluation", self.session_id)
            return self._stale_decision(self._state, "goal changed since the turn ended")
        for attempt in range(_STALE_RETRIES + 1):
            decision = None
            self._evaluating = True
            try:
                decision = self._evaluate_after_turn(last_response, **kwargs)
                evaluated = _row_state(self._stored)
            except _StaleGoalWrite as lost:
                evaluated = _row_state(lost.args[0])  # the row the failed CAS expected; _save reloaded the newer one
            finally:
                self._evaluating = False
            if decision is not None:
                # A blocker check that lost already reloaded the live row and judged only the user's reply:
                # retrying would judge the goal that replaced this one on a turn it never saw.
                if self._judged is None or not self.superseded or decision["verdict"] == "superseded":
                    return decision
                current, raw = _load_goal_raw(rotation.live_session(db, self.session_id, _meta_key))
                if (attempt == _STALE_RETRIES or not same_active_goal(evaluated, current)
                        or evaluated.goal != current.goal):  # a reworded objective: continue_after_edit
                    return decision
                self._state, self._stored, self._judged, self.superseded = current, raw, _identity(current), False
            # Retry only a nonterminal edit; a row another evaluation advanced keeps the old abort.
            elif not same_active_goal(evaluated, self._state):
                break
            logger.info("GoalManager: goal for %s was edited while the judge ran; re-evaluating", self.session_id)
        return self._stale_decision(self._state, "goal changed while the judge ran")

    @staticmethod
    def _stale_decision(state: Optional[GoalState], reason: str) -> dict[str, Any]:
        return {**_decision(state.status if state else None, False, None, "stale", reason, ""), "held": "stale"}

    def _evaluate_after_turn(
        self, last_response: str, *, user_initiated: bool = True,
        background_processes: Optional[list[dict[str, Any]]] = None,
        active_delegations: int = 0, count_reply_misses: bool = True,
        user_message: str = "", verify_at: float = 0.0,
        real_event: bool = False, made_tool_calls: Optional[bool] = None,
        no_progress_turns: int = DEFAULT_NO_PROGRESS_TURNS, turn_effect: Optional[str] = None,
        user_spoke: bool = False, nudge_on_read_only_turns: bool = False,
        checkin_minutes: float = DEFAULT_CHECKIN_MINUTES, max_checkins: int = DEFAULT_MAX_IDLE_CHECKINS,
        turn_completed: bool = True, max_incomplete_turns: int = DEFAULT_MAX_INCOMPLETE_TURNS,
        human_message: bool = False, goal_self_turn: bool = False, turn_started_at: float = 0.0,
        probe: Optional[PreTurnProbe] = None,
    ) -> dict[str, Any]:
        """Run gates + judge and update state. Return a decision dict (``status``, ``should_continue``,
        ``continuation_prompt``, ``verdict``, ``reason``, ``message``). Both real user prompts and our
        own continuations increment ``turns_used`` — both consume model budget.

        ``real_event``: the turn was NOT started by the goal loop (user message, worker/process result);
        it re-arms the idle check-ins, and the reports unless ``quiet_reports()`` ran after the turn's newest
        real event (``turn_started_at``: the turn's start, or a later message that joined it; 0 = unknown, re-arm).
        ``made_tool_calls``: whether the turn called any tool (None = unknown, not counted); ``no_progress_turns`` judged-continue turns in a row without one pause
        the goal (0 disables).

        ``turn_effect`` (``hermes_cli.goal_turn_effects``: write | read | none; None = unknown): a
        read/none turn the user did not author (``user_spoke``) still gets the judge's done/blocked/
        wait/budget verdicts but queues no continuation, and leaves ``turns_used``/``last_turn_at``/
        ``toolless_turns`` unchanged, so the idle check-in is the next nudge.
        ``nudge_on_read_only_turns`` (config ``goals.nudge_on_read_only_turns``) disables the gate.
        A held turn is never the last word: when no idle check-in can follow it (``checkin_minutes``
        is the gateway's config value; 0 means the idle poller is off; see ``_idle_checkin_can_follow``)
        the continuation is queued anyway and the decision carries ``hold_overridden``.
        ``goal_self_turn`` (a continuation the gateway loop queued itself) is always held, check-in or
        not (``checkin_left`` says which): the next goal turn is a person, a real event or a check-in.

        Work policy (every surface): while this session's subagents owe a result the goal HOLDS: no
        judge call, no turn counted, no continuation; the turn delivering the last result re-runs
        this and resumes. ``active_delegations`` is the caller's count (max'd with the manager's own).
        ``background_processes`` is accepted for old callers and ignored: background terminal
        processes never hold or wake the goal; an explicit ``/goal wait`` is the only process wait."""
        state = self._state
        if verify_at and not self.awaiting_user():
            return _decision(state.status if state else None, False, None, "superseded",
                             "external check no longer current", "")
        if self.awaiting_user():
            # A reply (or a queued verify turn) is a blocker check; ``count_reply_misses`` is False on a
            # surface whose idle verify turns are the automatic checks.
            return self.check_blocker(last_response, count_miss=count_reply_misses,
                                      user_message=user_message if user_initiated else "", verify_at=verify_at)
        if state is None or state.status != "active":
            return _decision(state.status if state else None, False, None, "inactive", "no active goal", "")
        self._note_turn(state, last_response, turn_completed=turn_completed, real_event=real_event, turn_started_at=turn_started_at)
        # Failed agent turns are not evidence for gates or the judge. Persist the streak so
        # reloading the manager (or restarting the gateway) cannot restart a rapid retry loop.
        blank_success = turn_completed and not last_response.strip()
        retry_recovery = state.incomplete_retry_wait or (
            bool(state.idle_wake_attempt) and state.idle_wake_attempt.startswith("retry:"))
        if blank_success and retry_recovery and not human_message:
            # A blank/muted/[SILENT] success queues no successor and proves no progress: keep a
            # pending recovery timer, and charge a claimed retry like a failure (streak backoff +
            # turn budget) so silent retries can never loop at a fixed cadence.
            if not state.incomplete_retry_wait:
                state.consecutive_incomplete_turns += 1
                state.turns_used += 1
                state.last_turn_at = time.time()
                if state.turns_used >= state.max_turns:
                    state.clear_wait()
                    return self._budget_pause(state, "skipped", "empty completed retry")
                excess = state.consecutive_incomplete_turns - max(1, int(max_incomplete_turns))
                self._park("empty completed retry", incomplete_retry_wait=True,
                           waiting_until=time.time() + min(1800, 60 * 2 ** min(max(excess, 0), 5)))
            return _decision("active", False, None, "skipped", "empty completed response", "")
        if (state.consecutive_incomplete_turns or retry_recovery) and (turn_completed or human_message):
            state.consecutive_incomplete_turns = 0
            if blank_success and retry_recovery:
                # A human's blank turn resets the streak but must not strand a claimed retry.
                if not state.incomplete_retry_wait:
                    self._park("empty completed retry", waiting_until=time.time() + 60,
                               incomplete_retry_wait=True)
            elif state.incomplete_retry_wait:
                state.clear_wait()
            self._save()
        if not blank_success:
            state.idle_wake_attempt = state.woken_from = None
        # A completed/human turn may reset retry state, never a deployment/process barrier.
        if not turn_completed and not state.incomplete_retry_wait and self.is_waiting():
            return self._waiting_decision(state)
        if turn_completed and not last_response.strip():
            return self._silent_decision(state, real_event, probe)
        if not turn_completed:
            # An executed failure spent model budget; unexecuted wakes never reach here (refunded).
            state.consecutive_incomplete_turns += 1
            state.turns_used += 1
            state.last_turn_at = time.time()
            if state.turns_used >= state.max_turns:
                state.clear_wait()
                return self._budget_pause(state, "incomplete", "agent turn did not complete")
            limit = max(1, int(max_incomplete_turns))
            failures = state.consecutive_incomplete_turns
            if failures >= limit:
                delay = min(1800, 60 * 2 ** min(failures - limit, 5))
                self._park("consecutive incomplete agent turns",
                           waiting_until=time.time() + delay, incomplete_retry_wait=True)
                message = (
                    f"⏳ Goal parked after {failures} incomplete turns. Retrying in {delay}s "
                    "with exponential backoff (up to 30 min). Send a message to reset retries."
                ) if failures == limit else ""
                return _decision("active", False, None, "incomplete", "agent turn did not complete", message)
            self._save()
            return _decision("active", True, self.next_continuation_prompt(), "incomplete",
                             "agent turn did not complete", "")

        # Parked on a live process or an unexpired deadline: quiesce without burning a turn.
        if self.is_waiting():
            return self._waiting_decision(state)
        del background_processes  # never a /goal input (see docstring)
        live = max(int(active_delegations or 0), count_active_delegations(self.session_id))
        if live > 0:
            return self._subagents_decision(state, live)

        prior_turns_used, prior_last_turn_at = state.turns_used, state.last_turn_at
        state.turns_used += 1
        state.last_turn_at = time.time()

        # Gates run BEFORE the judge: a failing gate is deterministic evidence the goal is not done,
        # so the judge is skipped and the gate's output drives the next turn (same turn budget).
        gate_decision = self._check_gates()
        if gate_decision is not None:
            if gate_decision.get("should_continue") and state.turns_used >= state.max_turns:
                return self._budget_pause(state, "gate_failed", gate_decision.get("reason", ""), note=" (a quality gate is still failing)")
            return gate_decision

        activation = replace(state)

        def judge_cancelled():
            # User verbs can mutate state in place, including pause followed by resume.
            if not same_active_goal(activation, self._state):
                return True
            # A failed read is not a user stop. The save CAS still fences stale verdicts.
            db = _get_session_db()
            if db is None:
                return False
            current, raw = _load_goal_raw(rotation.live_session(db, self.session_id, _meta_key), strict=True)
            if raw and current is None:
                raise ValueError('unreadable goal state')
            return not same_active_goal(activation, current)

        verdict, reason, parse_failed, wait_directive, transport_failed = judge_goal(
            state.goal, last_response, subgoals=state.subgoals or None, progress_state=state,
            contract=state.contract if state.has_contract() else None, cancel_check=judge_cancelled,
        )
        state.last_verdict = verdict
        state.last_reason = reason
        # Parse failures reset on any usable reply INCLUDING transport errors, so a flaky network
        # doesn't trip the auto-pause meant for bad judge models; transport failures are counted
        # separately because persistent API errors (401, DNS) mean a broken config.
        state.consecutive_parse_failures = state.consecutive_parse_failures + 1 if parse_failed else 0
        state.consecutive_transport_failures = state.consecutive_transport_failures + 1 if transport_failed else 0

        if verdict == "wait" and wait_directive:
            parked = self._apply_wait_directive(wait_directive, reason)
            if parked is not None:
                return parked

        # BLOCKED / NEEDS_USER are NOT done: pause with the judge's reason instead of burning turns or
        # waving the goal through (#100954). Only an externally verifiable blocker gets idle probes.
        if verdict in {"needs_user", "needs_external"}:
            state.blocker_checks, state.blocker_verify_pending = 0, False
            state.next_blocker_check_at = time.time() + BLOCKER_RECHECK_DELAYS[0] if verdict == "needs_external" else 0.0
            return self._pause_decision(
                f"{NEEDS_USER_PAUSE_PREFIX}{reason}", verdict, reason,
                f"⏸ Goal waiting on you — paused: {reason} Reply once it's done and I'll check and resume, "
                "or /goal resume.",
            )
        if verdict == "blocked":
            return self._pause_decision(
                f"{UNACHIEVABLE_PAUSE_PREFIX}{reason}", "blocked", reason,
                f"🚫 Goal judged unachievable — paused: {reason} It stays paused until you /goal resume "
                "(e.g. once you've unblocked it), or /goal <new objective> to replace it.",
            )

        if verdict == "done":
            state.status = "done"
            self._save()
            return _decision("done", False, None, "done", reason, f"✓ Goal achieved: {reason}")

        # Persistent judge failures (API unreachable / unparseable output) auto-pause and point at the
        # goal_judge config so a broken judge can't burn the whole turn budget.
        n_tx, n_parse = state.consecutive_transport_failures, state.consecutive_parse_failures
        if n_tx >= DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES:
            return self._pause_decision(
                f"judge API unreachable {n_tx} turns in a row (check auxiliary.goal_judge provider/key in config.yaml)",
                "continue", reason,
                f"⏸ Goal paused — judge API returned errors ({n_tx} turns). Check the goal_judge provider/key in "
                + _JUDGE_CONFIG_HINT.format(provider="deepseek", model="deepseek-flash"),
            )
        if n_parse >= DEFAULT_MAX_CONSECUTIVE_PARSE_FAILURES:
            return self._pause_decision(
                f"judge model returned unparseable output {n_parse} turns in a row", "continue", reason,
                f"⏸ Goal paused — the judge model ({n_parse} turns) isn't returning the required JSON verdict. "
                "Route the judge to a stricter model in "
                + _JUDGE_CONFIG_HINT.format(provider="openrouter", model="google/gemini-3-flash-preview"),
            )

        if state.turns_used >= state.max_turns:
            return self._budget_pause(state, "continue", reason)

        hold_overridden = None
        if not nudge_on_read_only_turns and not user_spoke and turn_effect in _NO_NUDGE_TURN_EFFECTS:
            if self._idle_checkin_can_follow(prior_last_turn_at, checkin_minutes, max_checkins):
                state.turns_used, state.last_turn_at = prior_turns_used, prior_last_turn_at
                self._save()
                return {**_decision("active", False, None, "continue", reason, ""), "held": turn_effect}
            hold_overridden = f"held: {turn_effect}-only turn, no check-in configured"
        # t_1e82dd00: a continuation the loop queued itself queues no successor; the next goal turn is a
        # person, a completion event or the idle check-in. Held also when no check-in can follow (off, or
        # the budget spent): queuing it then made every such turn queue the next one, a chain that only
        # max_turns ended (22 in a row after a 3/3 check-in, 12-12). The goal stays active and waits.
        if goal_self_turn:
            if not hold_overridden:
                self._save()
            else:  # a read-only self turn: the read-only hold's accounting (no turn charged)
                state.turns_used, state.last_turn_at = prior_turns_used, prior_last_turn_at
                self._save()
            checkin_left = self._idle_checkin_can_follow(state.last_turn_at, checkin_minutes, max_checkins)
            return {**_decision("active", False, None, "continue", reason, ""), "held": "self_chain",
                    "checkin_left": checkin_left}

        if made_tool_calls is not None:
            state.toolless_turns = 0 if made_tool_calls else state.toolless_turns + 1
            if no_progress_turns and state.toolless_turns >= no_progress_turns:
                n = state.toolless_turns
                state.toolless_turns = 0
                return self._pause_decision(
                    f"no progress: {n} turns in a row without a tool call", "continue", reason,
                    f"⏸ Goal paused — {n} turns in a row only answered the judge without doing anything "
                    f"(no tool calls). Last judge reason: {reason} Resume with /goal resume.",
                )

        found, parked = self._probe_after_turn(state, probe, turn_effect)
        if parked:
            return parked
        prompt = self._continue_prompt(state, found)
        decision = _decision(
            "active", True, prompt, "continue", reason,
            f"↻ Continuing toward goal ({state.turns_used}/{state.max_turns}): {reason}",
        )
        if hold_overridden:
            decision["hold_overridden"] = hold_overridden
        return decision

    def _note_turn(self, state: GoalState, last_response: str, *, turn_completed: bool, real_event: bool, turn_started_at: float) -> None:
        """What any finished turn tells the timers. A goal status in its reply moves the floor; a real event re-arms
        check-ins and quiet statuses, even when the agent turn fails before judging."""
        rearm_reports = real_event and state.report_quiet and not 0 < turn_started_at <= state.report_quiet_at
        rearm = rearm_reports or bool(real_event and state.idle_wakes)
        answered = real_event and turn_completed and bool(last_response.strip())
        resumed = pre_turn_probe.note_real_event(state, answered, time.time())
        status_sent = note_status(state, last_response, turn_completed, time.time())
        if rearm:
            state.idle_wakes = 0
        if rearm_reports:  # work is out again: the first status is asked for one interval from now
            state.report_quiet, state.last_report_at = False, time.time()
        if rearm or status_sent or resumed:
            self._save()

    def _continue_prompt(self, state: GoalState, found: str) -> str:
        """The prompt of the continuation about to be queued, with what the probe ``found`` and a due goal status."""
        state.announced_park = None  # the goal moved on: its next park is a new one
        prompt = (self.next_continuation_prompt() or "") + found
        if self._report_due(time.time()):
            state.last_report_at = time.time()
            prompt = f"{prompt}\n\n{GOAL_REPORT_LINE}"
        self._save()
        return prompt

    def _probe_for(self, probe: Optional[PreTurnProbe]) -> Optional[PreTurnProbe]:
        """``probe`` with this goal's own settings (``set_pre_turn_probe``); None when either turns it off."""
        return probe.for_goal(self._state.probe.settings) if probe is not None and self._state is not None else None

    def _probe_after_turn(self, state: GoalState, probe: Optional[PreTurnProbe],
                          turn_effect: Optional[str]) -> tuple[str, Optional[dict[str, Any]]]:
        """Place 1, a continuation is about to be queued: (text for it, None), or ("", the parked decision)."""
        if (probe := self._probe_for(probe)) is None or probe.mode == "shadow":
            self.probe_wanted = ("1", probe) if probe else None  # shadow: the caller asks once this decision stands
            return "", None
        answer = pre_turn_probe.ask_after_turn(state, self.session_id, probe, changed=turn_effect == "write")
        if answer.verdict != "nothing":
            return answer.prompt_lines(), None
        self._save()
        reason, wait_s = state.waiting_reason or "", state.waiting_until - state.waiting_since
        # One chat line for the whole quiet stretch: what is out changes from event to event.
        return "", _decision("active", False, None, "waiting", reason, self._announce_park(
            state, f"⏳ Goal parked — {reason}. Next look in {round(wait_s / 60)} min at the latest.", key="probe"))

    def _probe_gate(self, place: pre_turn_probe.Place, since: float, now: float, probe: Optional[PreTurnProbe],
                    answer: Optional[ProbeAnswer]) -> Optional[WakeStart]:
        """Places 2 and 3, a wake is due for a goal quiet since ``since``: the turn to start, or None (the goal was
        parked, or ``probe_wanted`` says the probe has to be asked first)."""
        gate = pre_turn_probe.gate_wake(self._state, place, since, now, probe, answer)
        if gate.ask and probe is not None:
            self.probe_wanted = (place, probe)
        elif gate.start is None:
            self._claim_wake()
        return gate.start

    def _probe_recheck(self, now: float, probe: Optional[PreTurnProbe], answer: Optional[ProbeAnswer]) -> str:
        """The prompt that wakes a goal from a wait that still holds, when the probe found something new to do."""
        s = self._state
        if probe is None or not pre_turn_probe.recheck_due(s, now, probe) or count_active_delegations(self.session_id):
            return ""
        if answer is None or answer.place != RECHECK:
            self.probe_wanted = (RECHECK, probe)
            return ""
        if answer.verdict == "work" and pre_turn_probe.found_work(s, answer):
            return (self.next_continuation_prompt() or "") + answer.prompt_lines()
        if answer.verdict == "nothing" and pre_turn_probe.forget_work(s):
            self._claim_wake()
        return ""

    def _silent_decision(self, state: GoalState, real_event: bool, probe: Optional[PreTurnProbe] = None) -> dict[str, Any]:
        """A completed turn that said nothing. Its judge has no text to read, so the wait this turn's own wake took off
        goes back here, unless the turn set or cleared one itself (``clear_wait`` drops ``woken_from``). A real event's
        turn restores nothing: it is news. ``max_turns`` bounds a timed wait's cycle, the check-in cap a process's.
        A silent turn of the quiet schedule found nothing: the goal waits for the next entry."""
        wait, state.woken_from = state.woken_from, None
        if wait and not real_event:
            scheduled, now = wait.get("scheduled"), time.time()
            timed = bool(wait["waiting_until"] or scheduled)
            state.turns_used += timed
            if timed and state.turns_used >= state.max_turns:
                return self._budget_pause(state, "skipped", "still waiting")
            if not scheduled:
                wait_again(state, wait, now)
            elif (probe := self._probe_for(probe)) is not None and probe.mode == "on":
                pre_turn_probe.quiet_park(state, now, now + probe.wait_s(state.probe.step),
                                          wait["waiting_reason"] or "nothing new at the last check")
        if wait:
            self._save()
        return _decision("active", False, None, "skipped", "empty completed response", "")

    def _idle_checkin_can_follow(self, last_turn_at: float, checkin_minutes: float, max_checkins: int) -> bool:
        """Whether ``idle_wake_prompt`` will ever wake this goal after a held turn. Mirrors its gates:
        the gateway poller runs only with a positive config interval, the goal's own interval wins,
        the check-in budget, and the stale horizon: the check-in plus one poll slack must come due
        while ``_within_idle_horizon`` still holds, or no poll ever fires it."""
        s = self._state
        if s is None or not checkin_minutes or checkin_minutes <= 0:
            return False
        minutes = s.checkin_minutes if s.checkin_minutes >= 0 else checkin_minutes
        if not minutes or minutes <= 0 or s.idle_wakes >= max(0, int(max_checkins)):
            return False
        interval = minutes * 60 * min(2 ** s.idle_wakes, _CHECKIN_BACKOFF_CAP)
        base = max(last_turn_at, s.last_idle_wake_at, s.created_at)
        return _within_idle_horizon(max(time.time(), base + interval) + _IDLE_WAKE_POLL_SLACK_S, base)

    def _report_due(self, now: float) -> bool:
        s = self._state
        return bool(
            s is not None and s.status == "active" and s.report_minutes > 0 and not s.report_quiet
            and now - max(s.last_report_at, s.last_status_at, s.created_at) >= s.report_minutes * 60)

    def idle_wake_prompt(
        self, now: Optional[float] = None, *, checkin_minutes: float = DEFAULT_CHECKIN_MINUTES,
        max_checkins: int = DEFAULT_MAX_IDLE_CHECKINS,
        probe: Optional[PreTurnProbe] = None, answer: Optional[ProbeAnswer] = None,
    ) -> Optional[str]:
        """A due goal status first, in its own turn, else the wake ``_checkin_wake_prompt`` picks. The
        status leaves everything else as it was: a park stays in place, no check-in is spent, and a check-in
        or an expired park that is also due fires on a later poll. Failed-turn retries go before it.

        ``probe`` (``goals.pre_turn_probe``) may hold a check-in or an expired park back. It is never run here: when
        its answer is needed, ``probe_wanted`` names the place and the caller calls again with ``answer``."""
        now = time.time() if now is None else now
        self.probe_wanted = None
        s = self._state
        idle_since = max(s.last_turn_at, s.last_idle_wake_at, s.waiting_since, s.last_report_at, s.last_status_at, s.created_at) if s else 0.0
        if (not self._report_due(now) or s.incomplete_retry_wait or not _within_idle_horizon(now, idle_since)
                or (s.idle_wake_attempt or "").startswith("retry:")):
            return self._checkin_wake_prompt(now, checkin_minutes=checkin_minutes, max_checkins=max_checkins,
                                             probe=self._probe_for(probe), answer=answer)
        s.idle_wake_attempt, s.woken_from, s.last_report_at = "idle:" + uuid4().hex, None, now  # ty: ignore[invalid-assignment]
        return GOAL_REPORT_PROMPT_TEMPLATE.format(goal=s.goal) if self._claim_wake() else None

    def _claim_wake(self) -> bool:
        """Record a wake, compare-and-set against the row it was decided on. Lost (another process replaced,
        paused or edited the goal since the read) or failed: reload and start nothing; the next poll decides again."""
        db = _get_session_db() if self.session_id else None
        if db is None:
            self._save()
            return True
        self._state.revision += 1
        raw = self._state.to_json()
        try:
            won = _replace_row(db, _meta_key(self.session_id), self._stored, raw)
        except Exception as exc:
            logger.debug("GoalManager: wake claim write failed: %s", exc)
            won = False
        if won:
            self._stored = raw
        else:
            token = getattr(self._state, "idle_wake_attempt", None)
            self._state, self._stored = _load_goal_raw(self.session_id)
            # The write may have committed before it raised: our own token in the row means this wake owns it.
            won = bool(token) and getattr(self._state, "idle_wake_attempt", None) == token
        return won

    def _checkin_wake_prompt(self, now: float, *, checkin_minutes: float, max_checkins: int,
                             probe: Optional[PreTurnProbe] = None, answer: Optional[ProbeAnswer] = None) -> Optional[str]:
        """Prompt for a turn the gateway should start in an IDLE session for this goal, or None.

        - Timed park (``wait_for_seconds``) whose deadline passed: the normal continuation prompt. Not
          capped: the judge chose the timer, and ``max_turns`` bounds the cycle.
        - pid/session park still holding after the check-in interval (background work running long,
          hung or stuck; Claude Code's background check-in): a check-in naming what it waits on.
        - Active, unparked and quiet (no continuation queued, e.g. a lost FIFO entry or a judge
          failure): a plain check-in.
        Check-ins back off (interval, 2x, 4x cap) and at most ``max_checkins`` fire between real events
        (``evaluate_after_turn(real_event=True)`` resets). The interval is the goal's own
        ``checkin_minutes`` when set (>= 0), else the caller's. Process exits and delegation results
        deliver their own turns, so they are never raced. The caller guarantees the session is idle;
        the wake is recorded before returning, so overlapping polls cannot double-fire."""
        s = self._state
        if s is None or s.status != "active":
            return None
        minutes = s.checkin_minutes if s.checkin_minutes >= 0 else checkin_minutes
        orphan = _orphaned_retry_claim(s.idle_wake_attempt)
        if (checkin_minutes <= 0 or minutes <= 0) and not s.incomplete_retry_wait and not orphan and not s.probe.parked:
            return None
        wait = None if (retry_wake := s.incomplete_retry_wait or orphan) else wait_of(s)
        if not _within_idle_horizon(now, max(s.last_turn_at, s.last_idle_wake_at, s.waiting_since, s.waiting_until, s.created_at)):
            return None  # stale/abandoned goal: never wake it out of the blue (a timed park counts from its deadline)
        interval = minutes * 60 * min(2 ** s.idle_wakes, _CHECKIN_BACKOFF_CAP)
        capped = s.idle_wakes >= max(0, int(max_checkins))
        if wait and (prompt := self._probe_recheck(now, probe, answer)):
            s.clear_wait()
            counted = False
        elif s.waiting_until:
            if now < s.waiting_until:
                return None
            start = self._probe_gate("2", s.waiting_since or now, now, probe, answer) if wait else WakeStart()
            if start is None:
                return None
            s.clear_wait()  # persist timer consumption only with the claim CAS below
            prompt = (self.next_continuation_prompt() or "") + (f"\n\n{GOAL_PARK_EXPIRED_LINE}" if wait else "") + start.text
            wait = {**wait, "scheduled": start.scheduled} if wait else None
            counted = False
        elif orphan:  # the claimant died before settling: re-offer the same retry
            prompt = self.next_continuation_prompt()
            counted = False
        elif s.waiting_on_pid is not None or s.waiting_on_session is not None:
            age = now - (s.waiting_since or now)
            if capped or age < interval:
                return None
            target = f"session {s.waiting_on_session}" if s.waiting_on_session else f"pid {s.waiting_on_pid}"
            prompt = GOAL_STUCK_CHECKIN_PROMPT_TEMPLATE.format(
                n=s.idle_wakes + 1, max=max_checkins, age_min=int(age // 60), target=target,
                reason=s.waiting_reason or "(no reason recorded)", goal=s.goal,
            )
            s.clear_wait()
            counted = True
        else:
            quiet_since = max(s.last_turn_at, s.last_idle_wake_at, s.created_at)
            quiet = now - quiet_since
            if capped or quiet < interval or (start := self._probe_gate("3", quiet_since, now, probe, answer)) is None:
                return None
            wait = {**wait_of(s), "scheduled": True} if start.scheduled else None
            prompt = GOAL_CHECKIN_PROMPT_TEMPLATE.format(
                n=s.idle_wakes + 1, max=max_checkins, goal=s.goal, idle_min=int(quiet // 60),
            ) + start.text
            counted = not start.free
        if not prompt:
            return None
        if not orphan:
            if counted:
                s.idle_wakes += 1
            s.last_idle_wake_at = now
            s.idle_wake_attempt, s.woken_from = _new_retry_claim() if retry_wake else "idle:" + uuid4().hex, wait
        if orphan:
            # The dead claimant may have executed before dying. Charge once and
            # back off, never immediately replay a potentially crashing turn.
            s.turns_used += 1
            s.consecutive_incomplete_turns += 1
            s.idle_wake_attempt = None
            s.last_turn_at = now
            s.waiting_since = now
            s.waiting_reason = "retry claimant exited before settlement"
            s.incomplete_retry_wait = s.turns_used < s.max_turns
            s.waiting_until = (now + min(1800, 60 * 2 ** min(max(
                s.consecutive_incomplete_turns - 1, 0), 5))) if s.incomplete_retry_wait else 0.0
            if not s.incomplete_retry_wait:
                s.status = "paused"
            prompt = None
        return prompt if self._claim_wake() else None

    def idle_wake_snapshot(self) -> dict[str, Any]:
        """The fields ``idle_wake_prompt`` may change, plus the exact stored row (``_row``), for
        ``undo_idle_wake``. Take the post-wake snapshot right after the wake's save."""
        s = self._state
        if s is None:
            return {}
        return {**{f: getattr(s, f) for f in _IDLE_WAKE_FIELDS}, "_row": self._stored}

    def set_checkin_minutes(self, minutes: int) -> GoalState:
        """Per-goal check-in interval (minutes; 0 = off for this goal; -1 = config default)."""
        state = self._require_active()
        state.checkin_minutes = max(-1, int(minutes))
        return self._save()

    def set_pre_turn_probe(self, **settings: Any) -> GoalState:
        """This goal's own ``pre_turn_probe.GOAL_SETTINGS`` over the config's; none = the config's."""
        state = self._require_active()
        state.probe = replace(state.probe, settings=pre_turn_probe.checked_settings(settings))
        return self._save()

    def set_report_minutes(self, minutes: int) -> GoalState:
        """Ask for a goal status once none was sent for ``minutes`` (0 = off), first one interval from now."""
        state = self._require_active()
        state.report_minutes, state.last_report_at, state.report_quiet = max(0, int(minutes)), time.time(), False
        return self._save()

    def note_status_turn(self, reply: str, turn_completed: bool) -> None:
        """The end of a status-due turn, which the judge does not read (``evaluate_after_turn`` notes any other)."""
        with contextlib.suppress(RuntimeError):  # replaced meanwhile: the new goal owes its own
            self._mutate(self._require_active(), lambda s: note_status(s, reply, turn_completed, time.time()))

    def quiet_reports(self) -> GoalState:
        """Nothing is out: ask for no goal status until a real event (message, worker result)."""
        state = self._require_active()
        state.report_quiet, state.report_quiet_at = True, time.time()
        return self._save()

    def next_continuation_prompt(self, *, queued: str = "") -> Optional[str]:
        s = self._state
        if not s or s.status != "active":
            return None
        if queued.startswith(CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE.partition("{goal}")[0]):
            if failed := next((gate for gate in s.gates if gate.attempts), None):
                return failed.failure_prompt(s.goal)
        if s.has_contract():
            contract_block = s.contract.render_block()
            if s.subgoals:
                contract_block = f"{contract_block}\n{_render_extra_criteria(s.display_subgoals())}"
            return CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(goal=s.goal, contract_block=contract_block)
        if s.subgoals:
            return CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE.format(goal=s.goal, subgoals_block=s.render_subgoals_block())
        return CONTINUATION_PROMPT_TEMPLATE.format(goal=s.goal)

    def render_contract(self) -> str:
        """Public helper for the /goal show + /goal draft slash commands."""
        if self._state is None:
            return "(no active goal)"
        return self._state.contract.render_block() if self._state.has_contract() else (
            "(no completion contract — set one with /goal draft <objective> or inline field: value lines)")

__all__ = [
    "BLOCKED_VERDICTS",
    "CONTINUATION_PROMPT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_MAX_TURNS",
    "DRAFT_CONTRACT_SYSTEM_PROMPT",
    "DEFAULT_CHECKIN_MINUTES",
    "DEFAULT_MAX_IDLE_CHECKINS",
    "DEFAULT_MAX_INCOMPLETE_TURNS",
    "DEFAULT_NO_PROGRESS_TURNS",
    "DEFAULT_ORPHAN_GC_DAYS",
    "GOAL_ALREADY_SEEN_KICK",
    "JUDGE_USER_PROMPT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "GoalContract",
    "GoalGate",
    "GoalManager",
    "GoalState",
    "clear_goal",
    "count_active_delegations",
    "draft_contract",
    "gather_background_processes",
    "goal_judge_available",
    "goal_kick_prompt",
    "is_goal_synthetic_event",
    "is_goal_synthetic_text",
    "judge_goal",
    "kanban_handoff_rejection",
    "last_user_message_content",
    "last_user_message_from_db",
    "list_active_goal_session_ids",
    "load_goal",
    "migrate_goal_to_session",
    "parse_contract",
    "reap_orphaned_goals_and_loops",
    "retire_goal",
    "run_gate",
    "same_active_goal",
    "save_goal",
    "undo_idle_wake",
]
