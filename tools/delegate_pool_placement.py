"""Pool placement for delegate_task / fork children (t_30537365).

Assessment: plans/2026-11-13_delegate-children-on-pool-hosts-ASSESSMENT.md section 7, option (a). The child's
model loop stays in the gateway; only its terminal, file and execute_code commands run over the ``ssh``
terminal backend on a fleet pool host, the same way a spilled kanban worker's do (KWLB v0.1).

- ``delegation.pool_placement: off | opt_in | default``. ``off`` (the shipped value) is the kill switch.
- ``opt_in``: the parent asks per task with ``placement: "pool"``.
- ``default`` (t_4b6e6c7a): every child whose commands would run on this host goes to the pool, fork children included.
  Running here takes ``placement: "studio"`` plus a non-blank ``studio_reason``; without the reason the call is refused
  before any child is built (:func:`settle_tasks`). A child whose parent already runs on a pool host stays with it.
  No fail-open here (owner ruling, Discord 1585232323077607447): a child without a lease waits for one for
  ``delegation.pool_wait_seconds`` (600) and then fails with one line; it never runs on this host instead.
- An eligible child leases a host from the Fleet Work Allocation System through ``alloc_client`` (consumer
  ``kanban``: the pool hosts enroll that consumer, and a child's commands cost what a worker's do), builds the
  ``TERMINAL_*`` values with ``kanban_worker_hosts.placement_env`` and binds them as a terminal scope inside the
  child's own turn only. Its environment is keyed by its own task id (:func:`bound_env_key`), never the
  parent's ``session:<key>``, so parent and child never share an environment object.
- A brief with a ``requires: <capability>`` line, or that names a path the fleet's capability map knows (``/mnt/...``),
  is leased only on hosts that have it (:func:`_capable`, t_c524f8b0). A placed child whose final answer starts with
  ``Blocked on <its host>``, under any of its names, failed (:func:`mark_blocked`).
- The lease is released when the child's handles are released (every exit path, the late-completion path too).
- The workspace outlives the child by ``delegation.workspace_retention_days`` (t_0aab7067). :func:`hand_back` writes the
  delete date to ``<workspace>.keep.json`` and returns the line the parent reads; nothing here deletes files. The pool
  hosts' nightly sweep does (hermes-home ``scripts/worker-host-scratch-retention.py``).
- Children of one process ask the allocator through one lane (``ASK_SLOTS`` at a time, starts spaced), and a slow or
  refused ask is retried with jittered backoff until the child's ``ASK_BUDGET_S`` is spent (t_8c9f70c0).
- ``opt_in``: every failure then fails OPEN to local with a loud line in the child's goal, a counter and one
  #alerts episode per outage (``episode_pager``). The dispatch reply opens with :func:`dispatch_warning`, the batch
  result with :func:`batch_summary`.
- Studio agent pause (t_e48a3549, ``hermes_cli/studio_agent_pause.py``): while it is on, a child whose commands would
  run on this host never falls back. It asks for a pool lease with no time budget, whatever ``placement`` it asked
  for; ``placement: "studio"`` (it needs this host) waits for the resume instead.
- Nothing from the operator's home is copied (``TERMINAL_SSH_SYNC_FILES=false``): commands run as the pool
  worker account with that host's own credentials.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

from bots.desktop import host_watch
from hermes_cli.managed_scope import pinned_terminal_backend
from hermes_constants import get_real_home
from tools.delegation_host_check import needs_this_host
from tools.delegation_output_check import missing_output_location

logger = logging.getLogger(__name__)

PLACEMENT_POOL = "pool"
#: The child needs this host: it never goes to the pool, and waits while the Studio agent pause is on.
PLACEMENT_STUDIO = "studio"
MODE_OFF, MODE_OPT_IN, MODE_DEFAULT = "off", "opt_in", "default"
ENV_KEY_PREFIX = "delegate-pool:"
NOTE_PREFIX = "[pool placement]"
#: ``Outcome.host`` of a child that got no pool host in ``default`` mode: it never started.
NOT_STARTED = "none"
#: Refusal code: the administrator pins another terminal backend. Waiting for a host does not change it.
MANAGED_BACKEND = "managed_backend"
#: Refusal code: no active pool host has what the brief needs. Nor does waiting change this one.
MISSING_CAPABILITY = "missing_capability"
_FINAL_REFUSALS = frozenset({MANAGED_BACKEND, MISSING_CAPABILITY})
#: The marker beside a finished child's workspace. Beside, not inside: ``git clone <url> .`` needs an empty directory.
KEEP_SUFFIX = ".keep.json"
_HAND_BACK_TIMEOUT_S = 15  # limit-reason: ssh connect 4 s + the 6 s count below, with room for a loaded host
#: Runs on the pool host: argv = workspace, delete date (epoch). The marker is written before the count, so a host too
#: slow to count still keeps the date. An empty workspace leaves nothing behind.
_HAND_BACK_SCRIPT = '''
import json, os, sys, time
ws, until = sys.argv[1], float(sys.argv[2])
keep = ws + "%s"
tmp = keep + "." + os.urandom(6).hex()
with open(tmp, "x", encoding="utf-8") as fh:  # exclusive: never writes through a link somebody left there
    json.dump({"delete_after": until}, fh)
os.replace(tmp, keep)
files = size = 0
whole, end = True, time.monotonic() + 6
for d, _dirs, names in os.walk(ws):
    for n in names:
        try:
            size += os.lstat(os.path.join(d, n)).st_size
        except OSError:
            continue
        files += 1
    if time.monotonic() > end:
        whole = False
        break
try:
    os.rmdir(ws)
    os.unlink(keep)
except OSError:
    pass
print(json.dumps({"files": files, "bytes": size, "whole": whole}))
''' % KEEP_SUFFIX

# Sized from the live allocator, 2026-12-22 (t_8c9f70c0): 715 real admits in 1 h p50 0.65 s, p95 2.2 s, max 4.5 s;
# 12 shadow asks at once p95 3.5-4.0 s (4 to 6 of 12 over the old 2 s deadline), the same 12 three at a time p95
# 0.6-0.8 s, all answered in 2.1 s: allocd scores one ask at a time, so more in flight only queue.
#: One child's whole wait for a lease, from joining the lane to the fall-back.
ASK_BUDGET_S = 45.0  # limit-reason: card t_8c9f70c0's ceiling; 4 asks at the 10 s deadline
#: One request. The client's 2.0 s default abandons a queued ask whose work allocd then does for nobody.
ASK_TIMEOUT_S = 10.0
#: Asks of this process in flight at once, and the least time between two starts.
ASK_SLOTS = 3  # limit-reason: measured above, 3 at a time kept p95 under 1 s where 12 took 4 s
ASK_SPACING_S = 0.25
#: The dispatch-time question "can the pool take a child now"; above the slowest admit measured (4.5 s).
DISPATCH_ASK_TIMEOUT_S = 5.0
# limit-reason: 8 s leaves room for at least 4 refused asks inside the 45 s budget
_BACKOFF_FIRST_S, _BACKOFF_MAX_S = 1.0, 8.0

PAGER_PRODUCER, PAGER_KEY = "delegate-pool-placement", "studio-fallback"
_PAGER_TIMEOUT_S = 120
#: RESOLVED waits until placements have worked for this long, so a flapping allocator is one episode.
_PAGER_CLEAR_HOLD_S = 3600
#: Studio agent pause: the least time between two asks of one waiting child, and between two lines to its parent.
PAUSE_POLL_S = 5.0
PAUSE_REPORT_S = 180.0
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})

_env_key_var: ContextVar[Optional[str]] = ContextVar("hermes_delegate_pool_env_key", default=None)

COUNTERS: Counter = Counter()
_counters_lock = threading.Lock()


def _count(key: str) -> None:
    with _counters_lock:
        COUNTERS[key] += 1


def counters() -> Dict[str, int]:
    """Snapshot of the placement counters (``placed``, ``fallback:<reason>``)."""
    with _counters_lock:
        return dict(COUNTERS)


def bound_env_key() -> Optional[str]:
    """The env-cache key of the pool-placed child whose turn is running in this context, else None."""
    return _env_key_var.get()


_HOOK_ENV_NAMES = ("TERMINAL_ENV", "TERMINAL_SSH_HOST", "TERMINAL_SSH_USER", "TERMINAL_SSH_PORT", "TERMINAL_SSH_KEY")


def hook_env() -> dict[str, str]:
    """Where the pool-placed child of this context runs its commands, for a shell hook's process env; else ``{}``.

    A hook runs on this host. A kanban worker's hooks find its pool host in ``TERMINAL_*`` of the process env; a
    delegated child's placement is only a scope in this context, so the push guard looked for the child's
    repository on this host and refused the push (t_a69dbad4)."""
    if bound_env_key() is None:
        return {}
    from terminal_backends.terminal_scope import terminal_env
    return {name: str(terminal_env(name) or "") for name in _HOOK_ENV_NAMES}


def mode() -> str:
    """``delegation.pool_placement``; anything but ``opt_in`` or ``default`` is ``off``."""
    try:
        from agent.subagents.config import _load_config
        value = str((_load_config() or {}).get("pool_placement") or MODE_OFF).strip().lower()
    except Exception:
        return MODE_OFF
    return value if value in (MODE_OPT_IN, MODE_DEFAULT) else MODE_OFF


def _pool_wait_s() -> float:
    """``delegation.pool_wait_seconds``: how long a ``default`` mode child waits for a lease before it fails."""
    from agent.subagents.config import _knob
    return _knob("pool_wait_seconds", lambda v: max(1.0, float(v)), 600.0,
                 "delegation.pool_wait_seconds=%r is not a valid number; using default 600")


def retention_days() -> float:
    """``delegation.workspace_retention_days``: how long a finished pool child's workspace is kept. At least 1."""
    from agent.subagents.config import _knob  # health: allow PLC0415 -- agent.subagents imports this module

    def _days(value) -> float:
        days = float(value)
        if not math.isfinite(days):
            raise ValueError(value)
        return max(1.0, days)

    return _knob("workspace_retention_days", _days, 3.0,
                 "delegation.workspace_retention_days=%r is not a valid number; using default 3")


def _wants_pool(placement) -> bool:
    """The task goes to the pool: it asked, or ``default`` mode sends it there because it would run on this host."""
    if mode() == MODE_DEFAULT:
        if placement == PLACEMENT_POOL:
            return not _on_pool_host()
        if placement != PLACEMENT_STUDIO:
            return _unplaced_host() == socket.gethostname()
    return isinstance(placement, str) and bool(placement) and placement != PLACEMENT_STUDIO


def _on_pool_host() -> bool:
    """An unplaced child's commands already run on a pool host: its parent's."""
    host = _unplaced_host()
    if host == socket.gethostname():
        return False
    try:
        return any(host in (h.ssh_host, h.name) for h in _pool_hosts())
    except Exception:  # pool unreadable: ask for a lease, which reports the fault
        return False


def _clean_reason(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def attach_placement(child: Any, task: object) -> None:
    """Carry the task's brief, ``placement``, ``studio_reason`` and ``results_folder`` onto the built child for ``_run_single_child``."""
    if isinstance(task, dict):
        child._delegate_brief = "\n".join(t for t in (task.get("context"), task.get("goal")) if isinstance(t, str))
    if isinstance(task, dict) and task.get("results_folder"):
        child._delegate_results_name = task["results_folder"]
    if isinstance(task, dict) and task.get("placement") is not None:
        child._delegate_placement = task.get("placement")
        child._delegate_studio_reason = task.get("studio_reason")


def settle_tasks(task_list: List[dict], host_reason: Optional[str] = None, inherited: bool = False,
                 ) -> Tuple[List[dict], Optional[str]]:
    """The check before any child is built: ``(tasks, None)``, or ``(tasks, one-line refusal)``.

    Any mode: a pool-bound task says where its files are kept (:func:`_refuse_unplaced_output`; ``inherited`` is the
    call's own inheritance, for tasks that do not set theirs). ``default`` mode: a ``studio`` task has its reason, and a
    task without a ``placement`` does not need this host (:func:`_refuse_misplaced`).
    ``host_reason`` comes from a caller inside Hermes whose children cannot work anywhere else (a boomerang wake,
    /review): its tasks without a ``placement`` become ``studio`` with that reason.
    """
    if mode() != MODE_DEFAULT:
        return task_list, _refuse_unplaced_output(task_list, inherited)
    if host_reason:
        task_list = [t if t.get("placement") else {**t, "placement": PLACEMENT_STUDIO, "studio_reason": host_reason}
                     for t in task_list]
    bad = [str(i) for i, t in enumerate(task_list)
           if t.get("placement") == PLACEMENT_STUDIO and not _clean_reason(t.get("studio_reason"))]
    if not bad:
        return task_list, _refuse_misplaced(task_list) or _refuse_unplaced_output(task_list, inherited)
    return task_list, (f"No child started: task {', '.join(bad)} has placement \"studio\" without a studio_reason. Drop "
                       "placement to run on a pool host (the default), or add studio_reason naming what the child needs "
                       "that exists only on this host.")


def _refuse_misplaced(task_list: List[dict]) -> Optional[str]:
    """``default`` mode: one-line refusal when a task without a ``placement`` would go to the pool with a brief that needs
    this host, else None. An explicit ``pool`` passes: the caller said it is meant.

    Refused rather than warned (t_b6b1d3c8): the reply already said "pool (default ...)" and three briefs in one
    morning ran on the wrong host. A fork child is checked too: its goal is this call's text."""
    on_studio = _shown(socket.gethostname()) == "studio"
    found = []
    for i, task in enumerate(task_list):
        placement = task.get("placement")
        if placement not in (PLACEMENT_POOL, PLACEMENT_STUDIO) and _wants_pool(placement):
            why = needs_this_host(task.get("goal"), task.get("context"), get_real_home(), on_studio)
            if why:
                found.append(f"task {i} {why}")
    if not found:
        return None
    return (f"No child started: {'; '.join(found)}. That is on this host, but a task without a placement runs on a pool "
            "host. In each such task set placement \"studio\" and a studio_reason to run it here, or placement \"pool\" to "
            "confirm that a pool host is meant.")


def _refuse_unplaced_output(task_list: List[dict], inherited: bool) -> Optional[str]:
    """One-line refusal when a pool-bound task asks for a file deliverable and names no place to keep it, else None.

    Refused rather than warned: nothing has started, and one sentence in the brief settles it. A fork child is skipped,
    its brief is the conversation this check does not read. Replay of 2026-12-10..24: 2 of 6165 distinct briefs."""
    if mode() == MODE_OFF:
        return None
    for i, task in enumerate(task_list):
        placement = task.get("placement")
        own = task.get("inherit_context")
        if (inherited if own is None else own) or task.get("inherit_mode") or placement == PLACEMENT_STUDIO or not (_wants_pool(placement) or _on_pool_host()):
            continue
        if task.get("results_folder"):  # its files are copied to this host (agent/subagents/results_folder.py)
            continue
        ask = missing_output_location(task.get("goal"), task.get("context"))
        if ask:
            return (f"No child started: task {i} asks for files (\"{ask}\") but does not say where to keep them. A child on a "
                    f"pool host starts in a temporary folder that is deleted {retention_days():g} days after it ends. Add to "
                    "the task a results_folder name (up to 20 MB), or to the brief one of: \"save everything to ~/JOB_NAME/ on the "
                    "host you run on and report that path\", \"push it to branch NAME\", or, when the files do not matter, "
                    "\"nothing to keep\".")
    return None


@dataclass
class PoolLease:
    host: str                 # pool host id (fleet-roles name)
    reservation_id: str
    env_key: str
    workspace: str
    values: Dict[str, str]    # the TERMINAL_* overlay
    pool_host: object = None  # kanban_worker_pool.PoolHost (for the workspace cleanup)
    _stop: threading.Event = field(default_factory=threading.Event)
    _released: bool = False
    _handed_back: bool = False


def _safe_id(child_task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(child_task_id or "")) or "child"


def _lease_slug(child_task_id: str) -> str:
    """One id per lease for the env key, remote workspace and ssh control scope. The child id alone is not
    unique enough: _safe_id is lossy, child ids carry only 8 hex chars, and the workspace sits on a scratch
    root other gateways' children share, which release() deletes."""
    return f"{_safe_id(child_task_id)}-{uuid.uuid4().hex[:12]}"


def _pool_hosts() -> List[object]:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_worker_pool as kwp
    cfg = kwp.read_pool(kb.kanban_home() / "fleet", kanban_cfg=kbd._root_kanban_cfg())
    return [h for h in cfg.pool_hosts if h.enabled and h.state == "active"]


def _capable(hosts: List[Any], brief: str):
    """The ``hosts`` that have what ``brief`` needs, or a :class:`Refusal` when none does.

    Read from the map cards are placed by (``fleet/host-capabilities.json``) and off with it. Needed: every word of a
    ``requires:`` line, and each capability whose term in the brief is a path (a mount). Its other terms are prose, and
    a child without a host fails where a card waits, so prose does not narrow a child. ``requires: none`` drops the paths."""
    from hermes_cli import kanban_db as kb  # health: allow PLC0415 -- as in _pool_hosts: loaded at the first lease
    from hermes_cli import kanban_db_dispatch as kbd  # health: allow PLC0415 -- same
    from hermes_cli import kanban_host_capabilities as khc  # health: allow PLC0415 -- same
    tick = khc.tick(kb.kanban_home() / "fleet", kbd._root_kanban_cfg(), [h.name for h in hosts]) if brief else None
    if tick is None:
        return hosts
    reqs, none = khc.derive(brief, (), tick.cmap)
    need = {r.cap for r in reqs if tick.mode_of(r.cap) == khc.ENFORCE and (
        r.matched_by == khc.DECLARED or (r.matched_by == khc.BODY and r.term.startswith("/") and not none))}
    fit = [h for h in hosts if need <= khc.mapped_caps(tick.cmap, h.name.lower())]
    return fit or Refusal(MISSING_CAPABILITY, f"no active pool host has {', '.join(sorted(need))}, which the brief needs")


def mark_blocked(lease: object, result: Dict[str, Any]) -> Dict[str, Any]:
    """``result`` as a failure when a pool-placed child's final answer starts with ``Blocked on <its host>``, the words
    its placement note asks for; else ``result`` itself.

    The host's other names (``aliases`` and ``ssh_alias`` in ``config/fleet-hosts.json``, which hold its OS hostname)
    count only as registered and with the note's colon: ``ci`` and ``gpu`` are also words, as in "Blocked on CI"."""
    text = result.get("final_response")
    if not isinstance(lease, PoolLease) or not isinstance(text, str) or result.get("failed") or result.get("interrupted"):
        return result
    from hermes_cli.kanban_pause_hold import _host_names  # health: allow PLC0415 -- as in _pool_hosts
    others = "|".join(map(re.escape, sorted(_host_names(lease.host, {}))))
    if not re.match(rf"(?i:[\W_]*blocked on[\W_]+)(?:(?i:{re.escape(lease.host)})(?![\w-])|(?:{others})[*_`\"']*:)", text):
        return result
    return {**result, "failed": True, "failure_reason": "host_blocked", "error": " ".join(text.split())[:400]}


def _workspace_for(slug: str) -> str:
    """Same absolute path on every pool host: the default board's scratch root, which pool workers write."""
    from hermes_cli import kanban_db as kb
    return str(kb.workspaces_root() / f"delegate-{slug}")


class Outcome(NamedTuple):
    """Where one child's terminal, file and execute_code commands run."""
    host: str
    requested: bool                # the task was to run on the pool (it asked, or ``default`` mode)
    reason: Optional[str] = None   # fixed code of the fall-back; None when placed or not requested
    studio_reason: Optional[str] = None  # why a placement "studio" task had to run here

    @property
    def label(self) -> str:
        if self.host == NOT_STARTED:
            return f"none (not started, no pool host: {self.reason})"
        if self.studio_reason:
            return f"{_shown(self.host)} (studio_reason: {self.studio_reason})"
        if not self.requested:
            return f"{_shown(self.host)} (not requested)"
        return f"{_shown(self.host)} (pool requested, fell back: {self.reason})" if self.reason else f"{self.host} (pool)"

    @property
    def local_fallback(self) -> bool:
        """The child was to run on the pool and ran on this host instead."""
        return bool(self.requested and self.reason and self.reason != "cancelled" and self.host == socket.gethostname())


#: Set by the delegation-unit runner: called with every child's Outcome.
child_host_recorder: Optional[Callable[[Outcome], None]] = None


def _shown(host: str) -> str:
    return "studio" if host.lower().startswith("mac-studio") else host


def _unplaced_host() -> str:
    """The host an unplaced child's commands run on: the active ssh terminal target, else this machine."""
    from terminal_backends.terminal_scope import terminal_env
    try:
        if terminal_env("TERMINAL_ENV") == "ssh":
            target = str(terminal_env("TERMINAL_SSH_HOST") or "")
            if target and target.lower() not in _LOOPBACK:
                return target
    except Exception:  # a refusal scope: no command runs anywhere else
        pass
    return socket.gethostname()  # the name the kanban placement event uses


def dispatch_label(placement, studio_reason=None) -> str:
    """What delegate_task's dispatch result says about one task, before its child has started."""
    if _pause_applies():
        from hermes_cli import studio_agent_pause as sap
        if sap.recording() is not None:
            return "waiting (the Studio is recording; starts when that ends)"
        if placement == PLACEMENT_STUDIO:
            return "studio (waiting: Studio paused; starts on resume)"
        return "pool (Studio paused: the child waits for a pool host)"
    if not _wants_pool(placement):
        return _unplaced_outcome(placement, studio_reason).label
    if placement != PLACEMENT_POOL and mode() != MODE_DEFAULT:
        return Outcome(_unplaced_host(), True, "invalid_value").label
    if mode() == MODE_OFF:
        return Outcome(_unplaced_host(), True, "knob_off").label
    asked = "requested" if placement == PLACEMENT_POOL else "default"
    return f"pool ({asked}; the host is leased when the child starts)"


def _unplaced_outcome(placement, studio_reason) -> Outcome:
    why = _clean_reason(studio_reason) if placement == PLACEMENT_STUDIO else ""
    # "pool" gets here only when the parent already runs on a pool host (_wants_pool).
    return Outcome(_unplaced_host(), placement == PLACEMENT_POOL, None, why or None)


def dispatch_warning(placements: List[object]) -> Optional[str]:
    """First line of a dispatch reply when the pool cannot take its children now, else None. The children start after
    the reply, so this asks the scorer once (nothing is booked); each child still does its own asking."""
    n = sum(1 for p in placements if _wants_pool(p))
    if not n or _pause_applies():
        return None
    fault = _dispatch_fault()
    if fault is None:
        return None
    if mode() == MODE_DEFAULT:
        return (f"NO POOL HOST NOW: {n} of {len(placements)} children wait for one for up to {_pool_wait_s():.0f} s and "
                f"then fail (none runs here): {fault.detail}.")
    where = _shown(_unplaced_host())
    head = f"POOL FALLBACK: {n} of {len(placements)} children"
    if fault.code == "knob_off":
        return f"{head} run on {where}: {fault.detail}."
    return f"{head} will run on {where} unless a pool host takes them within {ASK_BUDGET_S:.0f} s: {fault.detail}."


def _dispatch_fault() -> Optional[Refusal]:
    hosts = _usable_hosts()
    if isinstance(hosts, Refusal):
        return hosts
    try:
        from hermes_cli import kanban_headroom as kh
        from hermes_cli.fleet_placement import alloc_client
        got = alloc_client.shadow_admit(kh.CONSUMER, candidates=_candidates(hosts)[1], timeout=DISPATCH_ASK_TIMEOUT_S)
    except Exception as exc:
        return Refusal("allocator_error", f"the allocator did not answer ({type(exc).__name__}: {exc})")
    return None if got.get("host") else Refusal("no_capacity", f"no pool host is free ({got.get('reason') or 'refused'})")


def batch_summary(outcomes: List[object]) -> Tuple[Optional[int], Optional[str]]:
    """``(local fall-backs, first line)`` of a finished batch; the count is None when no child was to run on the pool,
    the line None when every such child got a pool host."""
    asked = [o for o in outcomes if isinstance(o, Outcome) and o.requested]
    if not asked:
        return None, None
    fell = [o.reason for o in asked if o.local_fallback]
    lost = [o.reason for o in asked if o.host == NOT_STARTED]
    if not fell and not lost:
        return 0, None
    why = ", ".join(f"{code} {k}" for code, k in Counter(fell or lost).most_common())
    if fell:
        return len(fell), f"POOL FALLBACK: {len(fell)} of {len(outcomes)} children ran on {_shown(socket.gethostname())}: {why}."
    return 0, f"NO POOL HOST: {len(lost)} of {len(outcomes)} children did not start: {why}."


# ── admission lane ──────────────────────────────────────────────────────────

_slots = threading.BoundedSemaphore(ASK_SLOTS)
_lane_lock = threading.Lock()
_next_start = 0.0


@contextmanager
def _ask_turn(deadline: float) -> Iterator[bool]:
    """One turn in the process-wide lane; yields False when *deadline* passes first."""
    global _next_start
    if not _slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
        yield False
        return
    try:
        with _lane_lock:
            start = max(time.monotonic(), _next_start)
            _next_start = start + ASK_SPACING_S
        time.sleep(max(0.0, start - time.monotonic()))
        yield time.monotonic() < deadline
    finally:
        _slots.release()


class Refusal(NamedTuple):
    code: str     # fixed code: the only part that reaches the pager
    detail: str
    hosts: str = ""  # each candidate's state in the allocator's last refusal


#: Deferred answers of alloc_client; any other refusal is the scorer's.
_DEFERRED = frozenset({"allocd_slow", "allocd_wedged_lock", "allocd_unreachable_remote"})


def _candidates(hosts: List[object]) -> Tuple[object, List[str]]:
    """``(hosts table, the pool hosts by the allocator's names)``."""
    from hermes_cli import kanban_headroom as kh
    from hermes_cli.fleet_placement import alloc_client
    names = [h.name for h in hosts]
    table = kh.load_table(alloc_client._fleet_root())
    return table, [(table.resolve(n) or n) for n in names] if table is not None else names


def _host_states(detail) -> str:
    """One line of per-host states from a refusal: allocd's ``reasons``, or the in-process scorer's ``hosts`` rows."""
    if not isinstance(detail, dict):
        return ""
    lines = detail.get("reasons")
    if not lines and isinstance(detail.get("hosts"), dict):
        lines = [f"{h} {row.get('reason') or 'refused'}" for h, row in detail["hosts"].items() if isinstance(row, dict)]
    return "; ".join(" ".join(str(x).split()) for x in lines) if isinstance(lines, list) else ""


def _admit(child_task_id: str, hosts: List[object], cancelled: Callable[[], bool] = lambda: False, skip=()):
    """``(PoolHost, reservation id)`` or ``(None, Refusal)`` once the budget is spent. Never raises.
    ``skip`` names hosts the first ask leaves out; every later ask names all of ``hosts``."""
    from hermes_cli import kanban_headroom as kh
    from hermes_cli.fleet_placement import alloc_client
    names = [h.name for h in hosts]
    table, cands = _candidates(hosts)
    first = [c for h, c in zip(hosts, cands) if h.name not in skip] or cands
    # One id for every retry: allocd hands back the row it may have booked for an ask we gave up on.
    job_id = f"delegate:{_safe_id(child_task_id)}#{uuid.uuid4().hex[:12]}"
    began = time.monotonic()
    deadline, asks, last, states = began + ASK_BUDGET_S, 0, "lane_busy", ""
    while True:
        with _ask_turn(deadline) as mine:
            if cancelled():
                return None, Refusal("cancelled", "the child was interrupted while waiting for a lease")
            if not mine:
                break
            asked = time.monotonic()
            try:
                r = alloc_client.admit(kh.CONSUMER, job_id=job_id, ttl_s=kh.RESERVE_TTL_S,
                                       candidates=cands if asks else first,
                                       timeout=min(ASK_TIMEOUT_S, max(0.1, deadline - asked)))
            except Exception as exc:  # alloc_client.Refused (terminal answer) or anything unexpected
                return None, Refusal("allocator_error", f"allocator refused ({type(exc).__name__}: {exc})")
            finally:
                _note_ask(time.monotonic() - asked)
        asks += 1
        if r.host and r.reservation_id:
            key = kh.pool_key(table, names, r.host) if table is not None else (r.host if r.host in names else None)
            host = next((h for h in hosts if h.name == key), None)
            if host is None:
                kh.release_alloc(r.reservation_id)
                return None, Refusal("not_a_pool_host", f"allocator picked {r.host}, not a pool host")
            return host, r.reservation_id
        last = r.reason or "refused"
        states = _host_states(getattr(r, "detail", None)) or states
        pause = min(_BACKOFF_MAX_S, _BACKOFF_FIRST_S * 2 ** (asks - 1)) * random.uniform(0.5, 1.0)
        if time.monotonic() + pause >= deadline:
            break
        time.sleep(pause)
    code = last if last in _DEFERRED or last == "lane_busy" else "no_capacity"
    return None, Refusal(code, f"no lease ({last}) after {asks} asks in {time.monotonic() - began:.0f} s", states)


# ── fall-back episode ───────────────────────────────────────────────────────

class _Tally:
    """Children in :func:`acquire` now, and what happened since the lane was last empty."""

    def __init__(self) -> None:
        self.active = self.asked = self.placed = self.asks = 0
        self.slowest = 0.0
        self.fell: Counter = Counter()


_tally = _Tally()


def _note_ask(seconds: float) -> None:
    with _lane_lock:
        _tally.asks += 1
        _tally.slowest = max(_tally.slowest, seconds)


@contextmanager
def _tallied() -> Iterator[None]:
    """Report once when the last concurrent child leaves, so a batch is one line with its count."""
    global _tally
    with _lane_lock:
        _tally.active += 1
        _tally.asked += 1
    try:
        yield
    finally:
        with _lane_lock:
            _tally.active -= 1
            done = _tally if _tally.active == 0 else None
            if done is not None:
                _tally = _Tally()
        if done is not None:
            try:
                _report(done)
            except Exception as exc:
                logger.warning("delegate pool placement: episode not reported: %s", exc)


def _report(t: _Tally) -> None:
    if t.fell:
        n = sum(t.fell.values())
        why = ", ".join(f"{code} {k}" if len(t.fell) > 1 else code for code, k in t.fell.most_common())
        batch = (f"Batch: {t.asked} bound for the pool, {t.placed} placed. Allocator: {t.asks} asks, slowest "
                 f"{t.slowest:.1f} s. Per child: grep 'delegate pool placement' in agent.log.")
        if mode() == MODE_DEFAULT:
            _pager("page", "--text", f"{n} delegated {'child' if n == 1 else 'children'} failed: no pool host within "
                                     f"{_pool_wait_s():.0f} s: {why}. {batch}")
            return
        where = "the Studio" if _shown(_unplaced_host()) == "studio" else f"gateway host {_unplaced_host()}"
        _pager("page", "--text",
               f"{n} delegated {'child' if n == 1 else 'children'} fell back to {where}: {why}. {batch}")
    elif t.placed:
        _pager("clear", "--clear-hold-s", str(_PAGER_CLEAR_HOLD_S), "--resolve-text",
               "RESOLVED: delegated children bound for the pool are placed there again.")


def _pager(verb: str, *args: str) -> None:
    """Run the fleet's episode_pager off-thread; a no-op on an install without it."""
    from hermes_constants import get_default_hermes_root
    script = get_default_hermes_root() / "scripts" / "lib" / "episode_pager.py"
    if not script.is_file():
        return
    argv = [sys.executable, str(script), verb, "--producer", PAGER_PRODUCER, "--key", PAGER_KEY, *args]
    threading.Thread(target=_run_pager, args=(argv,), daemon=True, name="delegate-pool-pager").start()


def _run_pager(argv: List[str]) -> None:
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=_PAGER_TIMEOUT_S,
                           # detached-spawn: ok — a unit that exits right after its children still gets its page out
                           start_new_session=True)
        logger.log(logging.WARNING if r.returncode else logging.INFO, "delegate pool placement: pager %s rc=%s %s",
                   argv[2], r.returncode, (r.stderr if r.returncode else r.stdout).strip()[:300])
    except Exception as exc:
        logger.warning("delegate pool placement: pager %s failed: %s", argv[2], exc)


def _pause_applies() -> bool:
    """The Studio agent pause is on and an unplaced child would run its commands on this host. A recording holds a child
    whose commands run elsewhere too (a parent on a pool host): its agent loop would run here."""
    from hermes_cli import studio_agent_pause as sap
    return sap.recording() is not None or (sap.state() is not None and _unplaced_host() == socket.gethostname())


def _tell_wait(child_task_id: str, why: str, on_wait: Callable[[str, bool], None], next_report: float) -> float:
    """One pass of a wait: ``on_wait(why, report)``, ``report`` True once per ``PAUSE_REPORT_S``. Returns the next one."""
    report = time.monotonic() >= next_report
    if report:
        next_report = time.monotonic() + PAUSE_REPORT_S
    try:
        on_wait(why, report)
    except Exception as exc:
        logger.debug("delegate pool placement: wait of child %s not reported: %s", child_task_id, exc)
    return next_report


def _wait_while_paused(child_task_id: str, placement, cancelled: Callable[[], bool],
                       on_wait: Callable[[str, bool], None], brief: str = "",
                       ) -> Optional[Tuple[Optional[PoolLease], Optional[str], Outcome]]:
    """Hold one child while the Studio agent pause is on: its lease once a pool host takes it, or None when the pause
    is off (the child then starts the ordinary way). ``on_wait(text, report)`` runs on every pass, with ``report``
    True once per ``PAUSE_REPORT_S``."""
    if not _pause_applies():
        return None
    from hermes_cli import studio_agent_pause as sap
    requested, next_report = placement == PLACEMENT_POOL, 0.0
    with sap.waiting("delegate", child_task_id):
        while _pause_applies():
            if cancelled():
                return None, f"{NOTE_PREFIX} cancelled while the Studio was paused.", Outcome(
                    _unplaced_host(), requested, "cancelled")
            if sap.recording() is not None:     # its loop would run here wherever its commands run
                why = "waiting: the Studio is recording"
            elif placement == PLACEMENT_STUDIO:
                why = "waiting: Studio paused, this child runs only there"
            else:
                got = _try_place(child_task_id, cancelled, None, brief)
                if not isinstance(got, Refusal):
                    return got
                full = got.code in _DEFERRED or got.code in ("lane_busy", "no_capacity")
                why = "waiting: Studio paused, pool full" if full else f"waiting: Studio paused, no pool host ({got.code})"
                logger.info("delegate pool placement: child %s %s: %s", child_task_id, why, got.detail)
            next_report = _tell_wait(child_task_id, why, on_wait, next_report)
            time.sleep(PAUSE_POLL_S)
    return None


def _wait_for_pool(child_task_id: str, cancelled: Callable[[], bool], on_wait: Callable[[str, bool], None],
                   brief: str = "") -> Tuple[Optional[PoolLease], str, Outcome]:
    """``default`` mode: a lease within ``delegation.pool_wait_seconds``, else a child that never starts
    (``Outcome.host`` is ``NOT_STARTED`` and the note is its error line). Never this host."""
    budget = _pool_wait_s()
    deadline, next_report = time.monotonic() + budget, 0.0
    last = Refusal("lane_busy", "the allocator gave no answer in time")
    bad: set = set()  # hosts whose probe failed: the allocator would pick the same one again
    while True:
        got = _try_place(child_task_id, lambda: cancelled() or time.monotonic() >= deadline, bad, brief)
        if not isinstance(got, Refusal):
            with _lane_lock:
                _tally.placed += 1
            return got
        if cancelled():
            return None, f"{NOTE_PREFIX} cancelled while waiting for a pool host.", Outcome(
                _unplaced_host(), True, "cancelled")
        if got.code != "cancelled":  # else the deadline cut this ask short: the refusal before it is the reason
            last = got
        if last.code in _FINAL_REFUSALS or time.monotonic() + PAUSE_POLL_S >= deadline:
            break
        logger.info("delegate pool placement: child %s waits for a pool host: %s", child_task_id, last.detail)
        next_report = _tell_wait(child_task_id, f"waiting: no pool host yet ({last.code})", on_wait, next_report)
        time.sleep(PAUSE_POLL_S)
    _count(f"not_started:{last.code}")
    with _lane_lock:
        _tally.fell[last.code] += 1
    why = "" if last.code in _FINAL_REFUSALS else f"no pool host took this child within {budget:.0f} s: "
    line = (f"Not started: {why}{last.detail}."
            + (f" Hosts: {last.hosts}." if last.hosts else "")
            + " It never runs on this host instead; dispatch it again later, or, only if it needs this host, with "
              "placement \"studio\" and a studio_reason.")
    line = " ".join(line.split())  # an exception's text may span lines
    logger.warning("delegate pool placement: child %s: %s", child_task_id, line)
    return None, line, Outcome(NOT_STARTED, True, last.code)


def acquire(child_task_id: str, placement, cancelled: Callable[[], bool] = lambda: False,
            on_wait: Callable[[str, bool], None] = lambda _text, _report: None,
            studio_reason: Optional[str] = None, brief: str = "",
            ) -> Tuple[Optional[PoolLease], Optional[str], Outcome]:
    """Lease a pool host for one child: ``(lease, note, outcome)``.

    ``lease`` is None when the child runs unplaced; ``note`` is the transcript line, None when the task neither asked
    nor gave a ``studio_reason``.
    ``outcome.host`` is ``NOT_STARTED`` when the child must not run at all; ``note`` is then its error line.
    ``brief`` is the task's text: it narrows the hosts (:func:`_capable`).
    Waits at most ``ASK_BUDGET_S`` for the lease (``default`` mode: ``delegation.pool_wait_seconds``) plus the bounded
    probe, less once ``cancelled()``; with no time budget while the Studio agent pause is on. Never raises.
    """
    paused = _wait_while_paused(child_task_id, placement, cancelled, on_wait, brief)
    if paused is not None:
        lease, note, outcome = paused
    elif not _wants_pool(placement):
        lease, note, outcome = None, None, _unplaced_outcome(placement, studio_reason)
        if outcome.studio_reason:
            note = (f"{NOTE_PREFIX} Your terminal, file and execute_code tools run on {_shown(outcome.host)}, not on a "
                    f"pool host. studio_reason: {outcome.studio_reason}")
    else:
        with _tallied():
            if mode() == MODE_DEFAULT:
                lease, note, outcome = _wait_for_pool(child_task_id, cancelled, on_wait, brief)
            else:
                lease, note, outcome = _place(child_task_id, placement, cancelled, brief)
    if child_host_recorder is not None:
        try:
            child_host_recorder(outcome)
        except Exception as exc:
            logger.warning("delegate pool placement: host of child %s not recorded: %s", child_task_id, exc)
    return lease, note, outcome


def _place(child_task_id: str, placement: str, cancelled: Callable[[], bool], brief: str = "",
           ) -> Tuple[Optional[PoolLease], str, Outcome]:
    def _fallback(reason: str, detail: str) -> Tuple[None, str, Outcome]:
        _count(f"fallback:{reason}")
        host = _unplaced_host()
        local = host == socket.gethostname()
        # Not the pool's fault, or not on the gateway host (a parent that is itself on a pool host): log only.
        if local and reason not in ("cancelled", "invalid_value"):
            with _lane_lock:
                _tally.fell[reason] += 1
        where = "LOCALLY on the gateway host" if local else f"where its parent's run, on {host}"
        note = f"{NOTE_PREFIX} placement \"pool\" was requested but this child runs its commands {where}: {detail}."
        logger.warning("delegate pool placement: child %s falls back to %s: %s: %s", child_task_id,
                       "local" if local else host, reason, detail)
        return None, note, Outcome(host, True, reason)

    if placement != PLACEMENT_POOL:
        return _fallback("invalid_value", f"unknown placement value {placement!r} (\"pool\" or \"studio\")")
    got = _try_place(child_task_id, cancelled, None, brief)
    if isinstance(got, Refusal):
        return _fallback(got.code, got.detail)
    with _lane_lock:
        _tally.placed += 1
    return got


def _usable_hosts(brief: str = ""):
    """The active pool hosts that have what ``brief`` needs, or the :class:`Refusal` that says why there are none."""
    if mode() == MODE_OFF:
        return Refusal("knob_off", "delegation.pool_placement is off")
    pinned = pinned_terminal_backend()
    if pinned not in (None, "ssh"):  # a lease is always ssh (placement_env): its overlay would replace the pin
        return Refusal(MANAGED_BACKEND, f"placement refused, the managed config pins terminal.backend to {pinned}")
    try:
        hosts = _pool_hosts()
    except Exception as exc:
        return Refusal("no_pool", f"pool unreadable ({type(exc).__name__}: {exc})")
    return _capable(hosts, brief) if hosts else Refusal("no_pool", "no active pool host")


def _try_place(child_task_id: str, cancelled: Callable[[], bool], bad: Optional[set] = None, brief: str = ""):
    """One lease attempt of at most ``ASK_BUDGET_S``: ``(lease, note, outcome)`` or a :class:`Refusal`. Never raises.
    ``bad`` names hosts whose probe failed: the first ask leaves them out. Once the others refuse that ask they are
    asked again, so a host that recovers is taken."""
    hosts = _usable_hosts(brief)
    if isinstance(hosts, Refusal):
        return hosts
    try:
        host, got = _admit(child_task_id, hosts, cancelled, skip=bad or ())
    except Exception as exc:
        return Refusal("allocator_error", f"allocator error ({type(exc).__name__}: {exc})")
    if bad and (host is None or host.name in bad):
        bad.clear()  # the others refused, or every host is bad: start over
    if host is None:
        return got
    rid = got
    from hermes_cli import kanban_headroom as kh
    slug = _lease_slug(child_task_id)
    try:
        workspace = _workspace_for(slug)
        from hermes_cli.kanban_worker_hosts import placement_env, prepare_remote_workspace
        prepare_remote_workspace(host, workspace)  # the probe: proves ssh + a writable root (bounded, 8 s)
        values = placement_env(host, workspace)
        values["TERMINAL_SSH_CONTROL_SCOPE"] = f"dlg-{slug}"
    except Exception as exc:
        kh.release_alloc(rid)
        if bad is not None:
            bad.add(host.name)
        return Refusal("probe_failed", f"probe of {host.name} failed ({type(exc).__name__}: {exc})")
    lease = PoolLease(host=host.name, reservation_id=rid, env_key=f"{ENV_KEY_PREFIX}{slug}",
                      workspace=workspace, values=values, pool_host=host)
    threading.Thread(target=_renew_loop, args=(lease,), daemon=True, name=f"delegate-pool-renew-{slug}").start()
    _count("placed")
    logger.info("delegate pool placement: child %s placed on %s (%s), reservation %s",
                child_task_id, host.name, host.target, rid)
    note = (f"{NOTE_PREFIX} Your terminal, file and execute_code tools run on fleet pool host {host.name} as "
            f"{host.target}, in {workspace}. None of the gateway host's files or live state are there: fetch "
            f"what you need there (git, gh). That starting directory is TEMPORARY: it is deleted {retention_days():g} days "
            f"after you finish. Put every file somebody needs later where the task says; if it names no place, push it to "
            # no-tmp: ok — names it as a place that does not last
            f"a branch or save it under ~/<job name>/ on this host. /tmp, /srv/ci/scratch and {os.path.dirname(workspace)}/ "
            f"are swept too. Data a test keeps rewriting (databases, crash tests, a tree copy per case) goes in $TMPDIR, "
            # One such test in its starting directory wrote 149 GB to a host's drive in 48 minutes (t_adae3036).
            f"which is RAM on a pool host and shared: under 4 GB at once, delete each case as it ends. "
            f"Give the absolute path or the branch in your final answer. If this host lacks something the task cannot do "
            f"without (a mount, a program, a sign-in), stop and start your final answer with \"Blocked on {host.name}:\" "
            f"and what is missing: your caller is then told at once that the task failed.")
    return lease, note, Outcome(host.name, True)


def _renew_loop(lease: PoolLease) -> None:
    from hermes_cli import kanban_headroom as kh
    from hermes_cli.fleet_placement import alloc_client
    while not lease._stop.wait(kh.RENEW_EVERY_S):
        try:
            alloc_client.renew(lease.reservation_id, ttl_s=kh.RESERVE_TTL_S, consumer=kh.CONSUMER)
        except Exception as exc:
            logger.warning("delegate pool placement: renew of %s failed (TTL bounds it): %s",
                           lease.reservation_id, exc)


def _scope_with(values: Dict[str, str]) -> Optional[Dict[str, str]]:
    """The active terminal policy overlaid with ``values``; None under a refusal scope (it stays refused)."""
    from terminal_backends.terminal_scope import TerminalPolicyRefusal, get_terminal_scope
    current = get_terminal_scope()
    if isinstance(current, TerminalPolicyRefusal):
        return None
    if isinstance(current, dict):
        base = dict(current)
    else:  # no scope bound: the process env is today's policy, copied so the overlay is total
        base = {k: v for k, v in os.environ.items() if k.startswith("TERMINAL_")}
    base.update(values)
    return base


@contextmanager
def bound(lease: Optional[PoolLease]) -> Iterator[None]:
    """Bind the child's pool scope + env key for one child turn (no-op without a lease). Always resets."""
    if not isinstance(lease, PoolLease) or lease._released:
        yield
        return
    from terminal_backends.terminal_scope import reset_terminal_scope, set_terminal_scope
    from hermes_scope import current_scope
    scope = _scope_with(lease.values)
    if scope is None:
        yield
        return
    # The overlay is built on the bound profile's own policy, so that profile owns it.
    owner = current_scope()
    scope_token = set_terminal_scope(scope, profile_home=owner.home() if owner is not None else None)
    key_token = _env_key_var.set(lease.env_key)
    try:
        yield
    finally:
        _env_key_var.reset(key_token)
        reset_terminal_scope(scope_token)


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} GB"


def hand_back(lease: Optional[PoolLease]) -> Optional[str]:
    """Date the finished child's workspace for deletion and return the line its parent reads: what is left, where, until
    when and how to copy it out. None without a lease or when no file is left. Bounded, never raises."""
    if not isinstance(lease, PoolLease) or lease.pool_host is None or not lease.workspace:
        return None
    lease._handed_back = True
    until = time.time() + retention_days() * 86400
    copy = _copy_command(lease.pool_host, lease.workspace)
    try:
        left = _mark_workspace(lease, until)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, LookupError, TypeError) as exc:
        logger.warning("delegate pool placement: workspace %s on %s not dated or counted: %s",
                       lease.workspace, lease.host, exc)
        return (f"FILES MAY BE LEFT on {lease.host} in {lease.workspace}: the host did not answer when asked "
                f"({type(exc).__name__}). That folder is temporary; copy out what you need now, {copy}")
    if left["whole"] and not left["files"]:
        return None
    count = f"{'' if left['whole'] else 'at least '}{left['files']} files, {_size(left['bytes'])}"
    day = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(until))
    return (f"FILES LEFT on {lease.host} in {lease.workspace}: {count}. That folder is temporary and will be deleted after "
            f"{day}, sooner if the disk fills. Copy out what you need, {copy}")


def _copy_command(host: Any, workspace: str) -> str:
    """``on <this machine>: rsync ...`` with the login _mark_workspace uses; the worker key it names is on this machine."""
    from hermes_cli.kanban_worker_pool import _ssh_argv  # health: allow PLC0415 -- loads only when a child was placed
    ssh = shlex.join(_ssh_argv(host, "")[:-2])  # the ssh options, without target and command
    return f"on {socket.gethostname()}: rsync -a -e {shlex.quote(ssh)} {host.target}:{shlex.quote(workspace + '/')} DEST/"


def _on_host(lease: PoolLease, cmd: str, script: str = "") -> str:
    """Run ``cmd`` (``script`` on its stdin) on the leased host, under the child's reservation; its stdout."""
    # health: allow PLC0415 -- the kanban modules load only when a child was placed
    from hermes_cli.kanban_worker_pool import _ssh_argv
    # health: allow PLC0415 -- the terminal backends import the tools package
    from terminal_backends.local import build_subprocess_env
    env = build_subprocess_env(scrub_secrets=False, inherit_profile_home=False)
    env["ALLOC_RESERVATION"] = lease.reservation_id
    r = subprocess.run(_ssh_argv(lease.pool_host, cmd),  # ty: ignore[invalid-argument-type] -- a PoolHost, typed loosely
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_HAND_BACK_TIMEOUT_S,
                       env=env, input=script)
    if r.returncode:
        raise RuntimeError(f"rc {r.returncode}: {r.stderr.strip()[:200]}")
    return r.stdout


def _mark_workspace(lease: PoolLease, until: float) -> dict:
    out = _on_host(lease, f"python3 -c {shlex.quote(_HAND_BACK_SCRIPT)} {shlex.quote(lease.workspace)} {until:.0f}")
    left = json.loads(out.strip().splitlines()[-1])
    _end_browser_leftovers(lease)
    return {"files": int(left["files"]), "bytes": int(left["bytes"]), "whole": bool(left["whole"])}


def _end_browser_leftovers(lease: PoolLease) -> None:
    """The child is marked finished: start the host's watcher, which ends its browser helper and any desktop there that
    nobody uses, also one left by a gateway that died. Best effort: the next finished child on that host tries again."""
    login, at, _host = lease.pool_host.target.rpartition("@")  # ty: ignore[unresolved-attribute] -- a PoolHost
    # no-tmp: ok -- sandbox_host.remote_root on the pool host, whose ssh environment's temp dir is /tmp
    root = "/tmp/hermes-bot-desktop" + (f"-{login}" if at else "")
    cmd = host_watch.command(root, os.path.dirname(lease.workspace), lease.values["TERMINAL_SSH_CONTROL_SCOPE"])
    try:
        _on_host(lease, cmd, host_watch.source())
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        logger.warning("delegate pool placement: no desktop watcher on %s: %s", lease.host, exc)


def release(lease: Optional[PoolLease]) -> None:
    """End the lease: tear down the child's env and release the reservation. The workspace stays (:func:`hand_back`).
    Idempotent, never raises."""
    if not isinstance(lease, PoolLease) or lease._released:
        return
    lease._released = True
    lease._stop.set()
    try:
        from terminal_backends.lifecycle import cleanup_vm
        cleanup_vm(lease.env_key)
    except Exception as exc:
        logger.debug("delegate pool placement: env cleanup of %s failed: %s", lease.env_key, exc)
    if lease._handed_back:
        _release_reservation(lease)
    else:
        # The run ended without a result entry. Marking runs on the leased host, so under the reservation.
        _start_marking(lease)


def _release_reservation(lease: PoolLease) -> None:
    try:
        from hermes_cli import kanban_headroom as kh
        kh.release_alloc(lease.reservation_id)
    except Exception as exc:
        logger.warning("delegate pool placement: release of %s failed (TTL bounds it): %s",
                       lease.reservation_id, exc)


def _mark_then_release(lease: PoolLease) -> None:
    try:
        hand_back(lease)
    finally:
        _release_reservation(lease)


def _start_marking(lease: PoolLease) -> None:
    from agent.memory_provider import spawn_context_thread  # health: allow PLC0415 -- agent imports this module
    # The retention period is read in the thread, from the caller's profile.
    spawn_context_thread(_mark_then_release, name=f"delegate-mark-{lease.env_key}", args=(lease,)).start()
