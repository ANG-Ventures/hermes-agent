#!/usr/bin/env python3
"""Detached background delegation: run a durable background unit in its own process.

Spec: ``docs/dev/delegate-detached-background.md``. A background ``delegate_task`` unit that has a
restart-durable record runs its children in ONE child process (``python -m tools.delegate_detached
--job <dir>``, own session) instead of on a gateway thread, so a gateway restart does not kill it. The
gateway thread supervises the pid; a restarted gateway adopts the child (``tools.async_delegation_store.
claim_detached_adoptions``) and delivers its ``result.json`` through the normal ``_finalize`` path.

Job dir (keyed by attempt): ``spawn.json`` (gateway, before Popen), ``pid.json`` (gateway, after Popen),
``spec.json`` (input), ``child.json`` (child's first act), ``heartbeat.json`` (child, every
``HEARTBEAT_SECONDS``), ``result.json`` (child, atomic), ``child.log``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from hermes_cli._startup_fast import project_root_str
from hermes_cli.own_python import own_python
from process_identity import name_delegation_unit
from tools import macos_spawn

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1  # spec.json / heartbeat.json / result.json protocol between gateway and child
HEARTBEAT_SECONDS = 10.0
SIGKILL_GRACE_SECONDS = 30.0
POLL_SECONDS = 1.0
_RUNTIME_ROOT = Path(project_root_str())
WORKER_BOOT_MARKER = "_HERMES_DETACHED_WORKER_BOOT"  # set by spawn_child, consumed by _boot_dependencies


# ── job dir ─────────────────────────────────────────────────────────────────
def jobs_root(profile_home: Path) -> Path:
    return Path(profile_home) / "state" / "detached-delegations"


def job_dir_for(profile_home: Path, attempt_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(attempt_id))
    return jobs_root(profile_home) / safe


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _publish_result(job_dir: Path, result: Dict[str, Any]) -> None:
    from agent.subagents.redaction import with_stored_errors  # health: allow PLC0415 -- third-party deps boot first

    _write_json(job_dir / "result.json", {**with_stored_errors(result), "schema_version": SCHEMA_VERSION})


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def remove_job_dir(job_dir: Path) -> None:
    shutil.rmtree(job_dir, ignore_errors=True)


STAND_DOWN_UNKNOWN = "stand-down-unknown.json"


def mark_stand_down_unknown(job_dir: Path) -> None:
    """Its dispatcher could not fence this child (registry unreadable): the next boot decides its fate."""
    try:
        _write_json(Path(job_dir) / STAND_DOWN_UNKNOWN, {"marked_at": time.time(), "pid": os.getpid()})
    except OSError:
        logger.warning("could not mark %s stand-down-unknown", job_dir, exc_info=True)


def stand_down_unknown_dirs(profile_home: Path) -> list:
    root = jobs_root(profile_home)
    try:
        return sorted(p.parent for p in root.glob(f"*/{STAND_DOWN_UNKNOWN}"))
    except OSError:
        return []


# ── process identity ────────────────────────────────────────────────────────
def process_create_time(pid: int) -> Optional[float]:
    try:
        import psutil

        return float(psutil.Process(int(pid)).create_time())
    except Exception:
        return None


def pid_state(pid: Any, create_time: Any) -> Optional[bool]:
    """True: same pid AND same kernel start time (pid reuse safe). False: confirmed gone (no such
    process, a zombie, or a different process on the pid). None: UNKNOWN, either no start time to
    verify against or process inspection failed. Unknown is never dead and never signallable."""
    if create_time is None:
        return None
    try:
        import psutil
    except Exception:
        return None
    try:
        proc = psutil.Process(int(pid))
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return abs(proc.create_time() - float(create_time)) < 0.01
    except (psutil.NoSuchProcess, ValueError, TypeError):  # ZombieProcess subclasses NoSuchProcess
        return False
    except Exception:
        return None


def pid_alive(pid: Any, create_time: Any) -> bool:
    """May this identity be signalled? Only when verified alive (``pid_state`` True): a recycled or
    unverifiable pid must not be signalled. Not a death test: use ``pid_state(...) is False``."""
    return pid_state(pid, create_time) is True


def _argv_has_job(cmdline: list, job_dir: str) -> bool:
    return any(a == "--job" and i + 1 < len(cmdline) and cmdline[i + 1] == job_dir
               for i, a in enumerate(cmdline))


class IdentityUnavailable(Exception):
    """Process inspection itself failed: the child's identity is UNKNOWN, which never means dead."""


def find_job_process(job_dir: Path) -> Optional[Dict[str, Any]]:
    """Process whose argv carries the exact element pair ``--job <job_dir>`` (crash window between
    ``spawn.json`` and ``pid.json``). Exact element equality on a unique path, never a substring.
    None only after a completed scan found no such process; a scan that could not run raises
    ``IdentityUnavailable`` (a live child must not read as gone because inspection failed)."""
    try:
        import psutil
    except Exception as exc:
        raise IdentityUnavailable("psutil is unavailable") from exc
    target = str(job_dir)
    euid = os.geteuid() if hasattr(os, "geteuid") else None
    unreadable: list = []
    try:
        for proc in psutil.process_iter(["pid", "cmdline", "create_time", "status", "uids"], ad_value=None):
            try:
                cmdline = proc.info.get("cmdline")
                if cmdline is None:
                    # An argv we could not read is not "a process that is not this job": a process of
                    # ours (same effective uid, or uid unreadable) may be the child. Zombies hold no argv.
                    uids = proc.info.get("uids")
                    if proc.info.get("status") != psutil.STATUS_ZOMBIE and (
                            euid is None or uids is None or uids.effective == euid):
                        unreadable.append(proc)
                    continue
                if _argv_has_job(cmdline, target):
                    return {"pid": proc.info["pid"], "create_time": proc.info["create_time"]}
            except Exception:
                unreadable.append(proc)
    except Exception as exc:
        raise IdentityUnavailable(f"process scan failed: {exc}") from exc
    still_unknown = 0
    for proc in unreadable:  # one direct re-read: a process that exited mid-scan is gone, not unknown
        try:
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
            if _argv_has_job(proc.cmdline(), target):
                return {"pid": proc.pid, "create_time": proc.create_time()}
        except psutil.NoSuchProcess:  # ZombieProcess subclasses it
            continue
        except Exception:
            still_unknown += 1
    if still_unknown:
        raise IdentityUnavailable(f"{still_unknown} process(es) of this user had an unreadable argv")
    return None


def job_identity(job_dir: Path, detached_block: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """``{pid, create_time}`` for the job's child: registry block, then pid.json, then child.json (the
    child's own record), then the argv scan. The first source with a start time wins, so a start time
    unknown at spawn is recovered from what the child publishes. A recorded pid with no start time
    anywhere is verified by the exact ``--job <dir>`` argv. Raises ``IdentityUnavailable`` when that
    scan cannot run."""
    recorded_pid = None
    for source in (detached_block, _read_json(job_dir / "pid.json"), _read_json(job_dir / "child.json")):
        if isinstance(source, dict) and source.get("pid"):
            if source.get("create_time") is not None:
                return {"pid": int(source["pid"]), "create_time": source.get("create_time")}
            if recorded_pid is None:
                recorded_pid = int(source["pid"])
    if recorded_pid is not None:
        found = find_job_process(job_dir)
        return found if found and int(found["pid"]) == recorded_pid else None
    if (job_dir / "spawn.json").exists():
        return find_job_process(job_dir)
    return None


def current_identity(job_dir: Path, pid: Any, create_time: Any) -> tuple:
    """``(pid, create_time)`` to act on NOW: the captured identity when it is verified, else re-read
    from the job dir. A start time that was unknown at spawn therefore never makes the child
    uncancellable. Stays unverified (``create_time`` None: never signalled) while it cannot be read."""
    if create_time is not None:
        return pid, create_time
    try:
        ident = job_identity(Path(job_dir), {"pid": pid, "create_time": None} if pid else None)
    except IdentityUnavailable:
        ident = None
    return (ident["pid"], ident["create_time"]) if ident else (pid, None)


def probe_job(job_dir: Path, detached_block: Optional[Dict[str, Any]] = None) -> str:
    """``result`` (result.json present) | ``alive`` | ``dead`` | ``unknown`` (process inspection
    failed: never treated as dead). A child that publishes its result and exits between the two
    checks reads as ``result``, never ``dead`` (that would re-run finished work)."""
    if (job_dir / "result.json").exists():
        return "result"
    try:
        ident = job_identity(job_dir, detached_block)
    except IdentityUnavailable:
        return "result" if (job_dir / "result.json").exists() else "unknown"
    state = pid_state(ident["pid"], ident["create_time"]) if ident else False
    if state is True:
        return "alive"
    if (job_dir / "result.json").exists():
        return "result"
    return "dead" if state is False else "unknown"


def _group_members(pid: int) -> list:
    """``(pid, create_time)`` of every process in the child's group/session plus its descendants."""
    try:
        import psutil
    except Exception:
        return []
    members = {}
    try:
        leader = psutil.Process(int(pid))
        for proc in [leader, *leader.children(recursive=True)]:
            members[proc.pid] = proc.create_time()
    except Exception:
        pass
    for proc in psutil.process_iter(["pid", "create_time"]):
        try:
            if proc.info["pid"] not in members and os.getpgid(proc.info["pid"]) == int(pid):
                members[proc.info["pid"]] = proc.info["create_time"]
        except Exception:
            continue
    return list(members.items())


def signal_group(pid: Any, create_time: Any, sig: int) -> bool:
    """Signal the child's process group (it is its own session leader) iff it is still the same process.
    A group whose leader is gone is never signalled by its number (the id may belong to another session
    by now); its surviving tools are reached one by one through their captured identities."""
    if not pid_alive(pid, create_time):
        return False
    try:
        os.killpg(int(pid), sig)  # AttributeError on Windows (no process groups): plain kill below  # windows-footgun: ok — AttributeError on Windows is caught and falls back to os.kill
        return True
    except (ProcessLookupError, PermissionError, OSError, AttributeError):
        try:
            os.kill(int(pid), sig)
            return True
        except OSError:
            return False


def _kill_members(pid: Any, create_time: Any, members: list) -> None:
    """SIGKILL escalation: the group while its leader is still the same process, then every member
    captured at SIGTERM time that is still that same process (tools outliving their leader)."""
    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    signal_group(pid, create_time, kill_sig)
    for member_pid, member_ct in members:
        if pid_alive(member_pid, member_ct):
            try:
                os.kill(int(member_pid), kill_sig)
            except OSError:
                pass


# Members captured by terminate_group (each a verified ``(pid, create_time)``), keyed by the leader's pid,
# and persisted to ``<job_dir>/members.json`` so a boot that dies before the escalation leaves them to the
# next one: an exit is confirmed only once every one of them is gone too.
MEMBERS_FILE = "members.json"
_terminated_members: Dict[int, list] = {}
_terminated_members_lock = threading.Lock()


def _recorded_members(pid: Any, job_dir: Optional[Path]) -> list:
    with _terminated_members_lock:
        members = {tuple(m) for m in _terminated_members.get(int(pid), [])}
    if job_dir is not None:
        data = _read_json(Path(job_dir) / MEMBERS_FILE) or {}
        if data.get("leader") == int(pid):
            members |= {(int(m[0]), m[1]) for m in data.get("members") or [] if isinstance(m, list) and len(m) == 2}
    return sorted(members, key=lambda m: m[0])


def group_survivors(job_dir: Path, pid: Any, create_time: Any) -> Optional[list]:
    """Leader confirmed gone: ``(pid, create_time)`` of every non-zombie process still in its process
    group (tools it started). Only processes started inside the job's lifetime (after the leader, and no
    later than shortly after its last heartbeat) count, so a group id reused by an unrelated session after
    the job's group emptied is never claimed. None: inspection failed (unknown, never "none left")."""
    if pid is None or create_time is None or not hasattr(os, "getpgid"):
        return []
    try:
        import psutil
    except Exception:
        return None
    beat = _read_json(Path(job_dir) / "heartbeat.json") or {}
    try:
        upper = float(beat["ts"]) + 3 * HEARTBEAT_SECONDS
    except (KeyError, TypeError, ValueError):
        upper = None
    out = []
    try:
        for proc in psutil.process_iter(["pid", "create_time", "status"]):
            info = proc.info
            if info.get("status") == psutil.STATUS_ZOMBIE or info.get("create_time") is None:
                continue
            try:
                if os.getpgid(info["pid"]) != int(pid):
                    continue
            except ProcessLookupError:
                continue
            ct = float(info["create_time"])
            if ct + 0.01 < float(create_time) or (upper is not None and ct > upper):
                continue
            out.append((int(info["pid"]), ct))
    except Exception:
        return None
    return out


def group_state(pid: Any, create_time: Any, job_dir: Optional[Path] = None) -> Optional[bool]:
    """Is anything of this child still running? True: its leader, or a captured tool (pid + start time).
    False: all of it confirmed gone. None: unknown (never dead)."""
    leader = pid_state(pid, create_time)
    if leader is not False:
        return leader
    states = [pid_state(m_pid, m_ct) for m_pid, m_ct in _recorded_members(pid, job_dir)]
    if any(s is True for s in states):
        return True
    return None if any(s is None for s in states) else False


def terminate_group(pid: Any, create_time: Any, *, grace: float = SIGKILL_GRACE_SECONDS,
                    timer_factory: Callable[..., Any] = threading.Timer,
                    job_dir: Optional[Path] = None) -> bool:
    """SIGTERM now, SIGKILL after ``grace`` on a timer thread; never blocks the caller. Tools that
    outlived an earlier SIGTERM'd leader (recorded members) are signalled one by one."""
    members = _recorded_members(pid, job_dir)
    if pid_alive(pid, create_time):
        members = sorted({*members, *((int(m), c) for m, c in _group_members(int(pid)))}, key=lambda m: m[0])
    elif job_dir is not None and pid_state(pid, create_time) is False:
        # Leader already gone: tools still in its group that nothing captured are signalled one by one.
        members = sorted({*members, *(group_survivors(job_dir, pid, create_time) or [])}, key=lambda m: m[0])
    with _terminated_members_lock:
        _terminated_members[int(pid)] = members
    if job_dir is not None and members:
        try:
            _write_json(Path(job_dir) / MEMBERS_FILE, {"leader": int(pid), "members": [list(m) for m in members]})
        except OSError:
            logger.warning("could not record the tool processes of %s", job_dir, exc_info=True)
    sent = signal_group(pid, create_time, signal.SIGTERM)
    for member_pid, member_ct in members:
        if member_pid != int(pid) and pid_alive(member_pid, member_ct):
            try:
                os.kill(int(member_pid), signal.SIGTERM)
                sent = True
            except OSError:
                pass
    if sent:
        timer = timer_factory(grace, _kill_members, args=(pid, create_time, members))
        timer.daemon = True
        timer.start()
    return sent


def wait_for_exit(pid: Any, create_time: Any, *, popen: Optional[subprocess.Popen] = None,
                  timeout: Optional[float] = None, poll: float = 0.2, job_dir: Optional[Path] = None) -> bool:
    """True once the process AND every tool captured from it are confirmed gone within ``timeout``
    (default: past the SIGKILL escalation of ``terminate_group``). Unknown is never a confirmed exit."""
    deadline = time.monotonic() + (SIGKILL_GRACE_SECONDS + 5 if timeout is None else timeout)
    while True:
        if popen is not None and popen.poll() is None:
            gone = False
        elif popen is not None:  # leader reaped: only its captured tools are left to confirm
            gone = all(pid_state(m_pid, m_ct) is False for m_pid, m_ct in _recorded_members(pid, job_dir))
        else:
            gone = group_state(pid, create_time, job_dir) is False
        if gone and job_dir is not None:
            gone = group_survivors(job_dir, pid, create_time) == []  # uncaptured tools; unknown is not gone
        if gone:
            with _terminated_members_lock:
                _terminated_members.pop(int(pid), None)
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def terminate_job(job_dir: Path, pid: Any, create_time: Any, **kwargs) -> bool:
    """``terminate_group`` on the job's identity as known NOW (``current_identity``), so a start time
    unknown when the caller captured it (spawn-time lookup failed) does not make the child unkillable."""
    pid, create_time = current_identity(job_dir, pid, create_time)
    return terminate_group(pid, create_time, job_dir=job_dir, **kwargs)


# ── liveness ────────────────────────────────────────────────────────────────
def heartbeat_progress_fn(job_dir_ref: Callable[[], Optional[Path]]) -> Callable[[], tuple]:
    """``progress_fn`` for the async stale monitor: the child's own activity token from heartbeat.json."""
    def _progress() -> tuple:
        job_dir = job_dir_ref()
        data = _read_json(job_dir / "heartbeat.json") if job_dir else None
        if not data or data.get("schema_version") != SCHEMA_VERSION:
            return None, False  # unknown protocol reads as no progress: the stall monitor ends it
        token = data.get("token")
        return (json.dumps(token, sort_keys=True, default=str) if token is not None else None,
                bool(data.get("in_tool")))
    return _progress


def _children_token() -> tuple:
    """Activity of every live subagent in THIS process (only this unit's tree lives here)."""
    from agent.subagents.registry import _active_subagents, _active_subagents_lock

    with _active_subagents_lock:
        agents = [(sid, rec.get("agent")) for sid, rec in _active_subagents.items()]
    parts, in_tool = [], False
    for sid, agent in sorted(agents, key=lambda item: item[0]):
        try:
            summary = agent.get_activity_summary()
            tool = summary.get("current_tool")
            parts.append([sid, summary.get("api_call_count", 0), tool, summary.get("last_activity_ts")])
            in_tool = in_tool or bool(tool)
        except Exception:
            parts.append([sid, None, None, None])
    return parts, in_tool


class _Heartbeat:
    def __init__(self, job_dir: Path):
        self.job_dir = job_dir
        self.phase: Optional[list] = ["bootstrap", "start"]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="detached-heartbeat", daemon=True)

    def set_phase(self, step: Optional[str]) -> None:
        self.phase = ["bootstrap", step] if step else None
        self.beat()

    def beat(self) -> None:
        if self.phase is not None:
            token, in_tool = self.phase, False
        else:
            token, in_tool = _children_token()
        try:
            _write_json(self.job_dir / "heartbeat.json", {"schema_version": SCHEMA_VERSION, "token": token,
                                                         "in_tool": in_tool, "ts": time.time()})
        except OSError:
            logger.debug("detached heartbeat write failed", exc_info=True)

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            self.beat()

    def start(self) -> None:
        self.beat()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# ── reconstruction (shared with gateway restart recovery) ───────────────────
def build_parent_and_runner(
    record: Dict[str, Any], continuation: Optional[str], delegation_cfg: Dict[str, Any], *,
    resolve_default: Callable[[], dict], resolve_for_provider: Callable[..., dict],
    source: str = "gateway_recovery",
):
    """Rebuild the parent AIAgent from a durable record and return ``(runner, interrupt_fn, parent)``.

    The one reconstruction used by gateway restart recovery and by the detached child process.
    Credentials are re-resolved from the profile's own config/secrets, never read from the record."""
    from run_agent import AIAgent
    from agent.subagents.spawn import _resolve_delegation_credentials, build_recovered_delegation_runner

    execution = record.get("execution") or {}
    route = record.get("route") or {}
    credential_ref = execution.get("credential_ref") or {}
    if credential_ref.get("source") == "delegation_config":
        from types import SimpleNamespace

        parent_provider = credential_ref.get("parent_provider")
        current_direct_key = str(delegation_cfg.get("api_key") or "").strip() or None
        if current_direct_key:
            parent_runtime = {}
        elif parent_provider:
            parent_runtime = resolve_for_provider(str(parent_provider))
        else:
            parent_runtime = resolve_default()
        parent_runtime = {k: v for k, v in parent_runtime.items() if k != "_fallback_notice"}
        direct = _resolve_delegation_credentials(
            {
                "model": execution.get("model"),
                "base_url": execution.get("base_url"),
                "api_mode": execution.get("api_mode"),
                # Read the current secret from config; never a credential from the record.
                "api_key": current_direct_key,
            },
            SimpleNamespace(**parent_runtime),
        )
        runtime = {
            "api_key": direct.get("api_key") or parent_runtime.get("api_key"),
            "base_url": direct.get("base_url"),
            "provider": direct.get("provider"),
            "api_mode": direct.get("api_mode"),
            "command": direct.get("command"),
            "args": list(direct.get("args") or []),
            "credential_pool": None,
        }
    else:
        requested_provider = credential_ref.get("provider") or execution.get("provider")
        # The persisted model picks the transport on model-keyed providers (OpenCode Zen/Go: api_mode +
        # URL shape); without it the resolver answers for the profile's default model instead.
        runtime = (resolve_for_provider(str(requested_provider), target_model=execution.get("model") or None)
                   if requested_provider else resolve_default())
    runtime = {k: v for k, v in runtime.items() if k != "_fallback_notice"}
    agent_kwargs = {
        **runtime,
        "model": execution.get("model") or "",
        "max_iterations": int(execution.get("max_iterations") or 45),
        "provider_require_parameters": bool(execution.get("provider_require_parameters", False)),
        "skip_memory": True,
        "skip_context_files": True,
    }
    if execution.get("acp_command"):
        agent_kwargs["command"] = execution["acp_command"]
        agent_kwargs["args"] = list(execution.get("acp_args") or [])
    # Parent-level toolsets (the dispatching parent's) when recorded; older records carry child 0's.
    enabled_toolsets = (execution["parent_toolsets"] if execution.get("parent_toolsets") is not None
                        else execution.get("toolsets"))
    for key, value in {
        "enabled_toolsets": enabled_toolsets,
        "disabled_toolsets": execution.get("parent_disabled_toolsets"),
        "platform": route.get("platform"),
        "session_id": route.get("parent_session_id"),
        "reasoning_config": execution.get("reasoning_config"),
        "service_tier": execution.get("service_tier"),
        "fallback_model": execution.get("fallback_chain"),
        "providers_allowed": execution.get("providers_allowed"),
        "providers_ignored": execution.get("providers_ignored"),
        "providers_order": execution.get("providers_order"),
        "provider_sort": execution.get("provider_sort"),
        "provider_data_collection": execution.get("provider_data_collection"),
        "openrouter_min_coding_score": execution.get("openrouter_min_coding_score"),
    }.items():
        if value is not None:
            agent_kwargs[key] = value
    parent = AIAgent(**agent_kwargs)
    setattr(parent, "_delegate_depth", int(execution.get("parent_depth") or 0))
    setattr(parent, "terminal_cwd", execution.get("workspace_hint") or None)
    recovered = build_recovered_delegation_runner(record, continuation, parent, source=source)

    def runner() -> Dict[str, Any]:
        # The owning profile's store for the run only: children open their dedicated handle on the
        # parent's store (spawn._open_child_session_db); a parent without one runs every child
        # unpersisted. Acquired here, not at build time, so a runner that never starts holds nothing.
        session_db = _acquire_session_db()
        bind_parent_store(parent, session_db)
        setattr(parent, "_end_session_on_close", False)  # the parent never runs a turn; its row is the gateway's
        try:
            return recovered()
        finally:
            bind_parent_store(parent, None)
            _release_session_db(session_db)

    def _interrupt_parent() -> None:
        parent.interrupt("Recovered async delegation cancelled")

    return runner, _interrupt_parent, parent


def bind_parent_store(parent: Any, store: Any) -> None:
    """Give the reconstructed parent the store its children read their profile from (None unbinds it): the storage
    handle under both names an agent carries it by."""
    setattr(parent, "_session_db", store)
    setattr(parent, "persistence", store)


def _acquire_session_db(attempt_id: Optional[str] = None, route: Optional[dict[str, Any]] = None):
    """The store a unit's children write: the profile's, or the attempt's own under ``delegation.unit_store: own``.
    Only the kanban runner names its attempt: a detached or recovered unit has no card whose end imports the file."""
    from agent.subagents.config import _get_unit_store  # health: allow PLC0415 -- a detached child imports this module before its dependencies are activated

    try:
        from persistence_assembly import open_persistence, profile_scope

        if attempt_id and _get_unit_store() == "own":
            from tools.delegation_unit_store import open_unit_store  # health: allow PLC0415 -- as above

            try:
                return open_unit_store(attempt_id, (route or {}).get("parent_session_id"))
            except Exception:
                logger.warning("delegation unit %s: own store unavailable; using the profile's", attempt_id, exc_info=True)
        return open_persistence(profile_scope(), eager=True)
    except Exception:
        logger.warning("detached delegation: session store unavailable; child transcripts will not persist",
                       exc_info=True)
        return None


def _release_session_db(session_db) -> None:
    if session_db is None:
        return
    try:
        session_db.close()
    except Exception:
        logger.debug("detached delegation: session store release failed", exc_info=True)


# ── gateway side: spawn + supervise ─────────────────────────────────────────
def spawn_mode() -> str:
    """``in_process`` / ``scoped`` (restart-safe) or ``degraded`` (stay a thread): systemd without a user
    bus, or native Windows, where the child cannot be cancelled as a process group (no ``killpg``)."""
    from gateway.systemd_scope import restart_safe_gateway_child_argv
    from terminal_backends.process_registry import _IS_WINDOWS

    if _IS_WINDOWS:
        return "degraded"
    try:
        return restart_safe_gateway_child_argv(
            [sys.executable, "-c", "pass"], unit_suffix="delegation-probe",
            require_restart_safe_scope=False, outlives_parent=True,
        ).mode
    except Exception:
        return "degraded"


class DetachedSpawn:
    """A spawned detached child (gateway side)."""

    def __init__(self, job_dir: Path, pid: int, create_time: Optional[float],
                 popen: Optional[Any]):  # subprocess.Popen or macos_spawn.SpawnedProcess
        self.job_dir, self.pid, self.create_time, self.popen = job_dir, pid, create_time, popen

    def block(self, attempt_id: str) -> Dict[str, Any]:
        return {"pid": self.pid, "create_time": self.create_time, "job_dir": str(self.job_dir),
                "attempt_id": attempt_id, "spawned_at": time.time()}


def spawn_child(*, record: Dict[str, Any], attempt_id: str, profile_home: Path,
                continuation: Optional[str], live_delegation_id: Optional[str]) -> Optional[DetachedSpawn]:
    """Spawn the detached child for one attempt; None when the host cannot make it restart-safe."""
    from terminal_backends.local import served_profile_child_env
    from gateway.systemd_scope import restart_safe_gateway_child_argv
    from terminal_backends.process_registry import _IS_WINDOWS

    if _IS_WINDOWS:
        return None  # no process-group cancel (spawn_mode); the unit runs in-process
    job_dir = job_dir_for(profile_home, attempt_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(job_dir, 0o700)
    except OSError:
        pass
    # -P: the workspace cwd is never on sys.path, so a workspace ``tools`` package cannot shadow the worker.
    command = [own_python(), "-P", "-m", "tools.delegate_detached", "--job", str(job_dir)]
    env = served_profile_child_env(target_home=str(profile_home), inherit_credentials=True)
    from hermes_cli.commit_folders import enter  # health: allow PLC0415 -- a child imports this module before its dependencies
    own_folder = enter(command, env)
    dispatch = restart_safe_gateway_child_argv(
        command, unit_suffix=f"delegation-{job_dir.name}",
        require_restart_safe_scope=False, outlives_parent=True,
    )
    if dispatch.mode == "degraded":
        remove_job_dir(job_dir)
        return None
    spec = {
        "schema_version": SCHEMA_VERSION, "record": record, "attempt_id": attempt_id, "continuation": continuation,
        "live_delegation_id": live_delegation_id, "profile_home": str(profile_home),
    }
    _write_json(job_dir / "spec.json", spec)
    _write_json(job_dir / "spawn.json", {"attempt_id": attempt_id, "intent_at": time.time()})
    # Same boot as the cron external worker (cron/worker_bootstrap.py): pin this checkout and PM's
    # committed dependency generation, and mark the child so main() leases + activates it first.
    from cron.scheduler_worker_env import pin_hermes_tree_on_pythonpath

    if not own_folder:
        env = pin_hermes_tree_on_pythonpath(env, _RUNTIME_ROOT)
    env[WORKER_BOOT_MARKER] = "1"
    workspace = (record.get("execution") or {}).get("workspace_hint")
    cwd = workspace if workspace and os.path.isdir(workspace) else None
    log_f = open(job_dir / "child.log", "ab")
    try:
        popen = None
        if macos_spawn.available():
            # macOS charges a Popen child to the gateway (its responsible process); once the gateway
            # restarts, Local Network Privacy refuses the orphan's LAN connections (errno 65,
            # t_f8b497c9). Disclaimed, the child answers for itself, as the launchd-run gateway does.
            try:
                popen = macos_spawn.spawn_disclaimed(dispatch.argv, env=env, cwd=cwd, stdout_fd=log_f.fileno())
            except OSError:
                logger.warning("async_delegation_detached_disclaim_spawn_failed attempt_id=%s; "
                               "falling back to Popen (LAN reach ends with this gateway)",
                               attempt_id, exc_info=True)
        if popen is None:
            popen = subprocess.Popen(  # noqa: S603 -- fixed argv
                dispatch.argv, cwd=cwd,
                stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT, env=env,
                # detached-spawn: ok — detached delegation child, must survive a gateway restart
                start_new_session=True,
            )
    finally:
        log_f.close()
    spawned = DetachedSpawn(job_dir, popen.pid, process_create_time(popen.pid), popen)
    try:
        # Redundant with the registry block the caller writes next; a failure here must not lose the
        # handle to a child that is already running (the caller supervises or terminates it).
        _write_json(job_dir / "pid.json", {"pid": spawned.pid, "create_time": spawned.create_time})
    except OSError:
        logger.warning("async_delegation_detached_pid_file_failed attempt_id=%s pid=%s",
                       attempt_id, spawned.pid, exc_info=True)
    logger.info("async_delegation_detached_spawned attempt_id=%s pid=%s job_dir=%s",
                attempt_id, spawned.pid, job_dir)
    return spawned


class HandedOff(Exception):
    """The unit was handed to the next gateway boot; this supervisor must not finalize it."""


def wait_for_result(job_dir: Path, pid: int, create_time: Optional[float],
                    popen: Optional[subprocess.Popen] = None, *, poll: float = POLL_SECONDS,
                    abort: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Block until the child exits, then return its result (or an error result with the log tail)."""
    while True:
        if abort is not None and abort():
            raise HandedOff(str(job_dir))
        if popen is not None:
            if popen.poll() is not None:
                break
        else:
            if (job_dir / "result.json").exists():
                break  # published: the result needs no process inspection (an unverifiable child is done)
            if create_time is None:  # unverified at adoption: re-read what the child published
                try:
                    ident = job_identity(job_dir, {"pid": pid, "create_time": None} if pid else None)
                except IdentityUnavailable:
                    time.sleep(poll)
                    continue  # inspection failed: unknown is not an exit, keep waiting
                if not ident:
                    break  # a completed lookup found no such child
                pid, create_time = ident["pid"], ident["create_time"]
            if pid_state(pid, create_time) is False:
                break  # confirmed gone; an inspection error (None) keeps waiting
        time.sleep(poll)
    result = _read_json(job_dir / "result.json")
    if result is None:
        # The leader died without a result: tools it started must not run on unowned.
        for m_pid, m_ct in group_survivors(job_dir, pid, create_time) or []:
            terminate_group(m_pid, m_ct, job_dir=job_dir)
    if result is not None:
        if result.pop("schema_version", None) != SCHEMA_VERSION:
            return {"status": "error", "summary": None,
                    "error": "Detached delegation child wrote an unknown result protocol version "
                             "(gateway upgraded mid-run?); its output is in " + str(job_dir / "child.log")}
        return result
    from agent.subagents.redaction import read_log_tail  # health: allow PLC0415 -- third-party deps boot first

    try:
        tail = read_log_tail(job_dir / "child.log")
    except OSError:
        tail = ""
    code = popen.returncode if popen is not None else None
    return {"status": "error", "summary": None,
            "error": f"Detached delegation child exited (code={code}) without a result. Log tail:\n{tail}"}


# ── child process entry ─────────────────────────────────────────────────────
def _isolate_process_checkpoint(job_dir: Path) -> None:
    """This process has its own ProcessRegistry; its checkpoint must not replace the gateway's
    ``<home>/processes.json`` (``_write_checkpoint`` writes only the caller's own entries)."""
    import terminal_backends.process_registry as process_registry_module

    from tools.builtin.files import state as file_state

    # This entry runs in the unit's own process, regardless of the owning profile's runtime knobs
    # or the runtime it fell back from. It must coordinate even when the gateway has restarted.
    file_state.FORCE_CROSS_PROCESS = True
    process_registry_module.CHECKPOINT_PATH = job_dir / "processes.json"
    # The gateway cannot adopt a process from this registry, and this worker (with its checkpoint)
    # is gone once the unit returns: refuse the handoff rather than report a transfer that never lands.
    process_registry_module.HANDOFF_UNAVAILABLE = (
        "handoff is unavailable in a detached background subagent: your parent runs in another process "
        "and cannot take over this one. Wait for the process to finish (process_manage wait/poll) and "
        "report its result, or kill it.")


def _child_main(job_dir: Path, *, code_moved: Optional[str] = None) -> int:
    _write_json(job_dir / "child.json", {"pid": os.getpid(), "create_time": process_create_time(os.getpid())})
    if code_moved:  # delegation_code_pin: fail the unit once, before any child exists
        _publish_result(job_dir, {"status": "error", "summary": None, "error": code_moved})
        return 0
    boot_responsible = macos_spawn.responsible_pid(os.getpid())  # unreadable once that process exits
    _isolate_process_checkpoint(job_dir)
    heartbeat = _Heartbeat(job_dir)
    heartbeat.start()
    spec = _read_json(job_dir / "spec.json") or {}
    if spec.get("schema_version") != SCHEMA_VERSION:
        _publish_result(job_dir, {
            "status": "error", "summary": None, "error": f"unknown detached spec version {spec.get('schema_version')!r}"})
        return 1
    record = spec.get("record") or {}
    name_delegation_unit(spec.get("live_delegation_id") or "")
    result: Dict[str, Any]
    parent_box: Dict[str, Any] = {}
    cancelled = threading.Event()

    def _on_term(_signum, _frame) -> None:
        cancelled.set()
        parent = parent_box.get("parent")
        if parent is not None:
            try:
                parent.interrupt("Detached delegation cancelled")
            except Exception:
                pass

    signal.signal(signal.SIGTERM, _on_term)
    try:
        from hermes_logging import setup_logging

        heartbeat.set_phase("logging")
        try:
            setup_logging()
        except Exception:
            pass
        heartbeat.set_phase("mcp")
        try:
            from hermes_cli.mcp_startup import _discover_mcp_tools_without_interactive_oauth

            _discover_mcp_tools_without_interactive_oauth()
        except Exception:
            logger.debug("detached child MCP discovery failed", exc_info=True)
        heartbeat.set_phase("hooks")
        # A fresh process: the gateway's per-home plugin manager (and its config.yaml shell hooks)
        # is not shared, so the reconstructed parent's children would run every tool call ungated.
        from gateway.run_startup import GatewayStartupMixin

        GatewayStartupMixin._register_config_hooks(
            "shell-hook/webhook registration failed in detached delegation child", level=logging.WARNING)
        heartbeat.set_phase("agent")
        from agent.subagents.auth_lock_retry import with_auth_lock_retry  # health: allow PLC0415 -- third-party deps boot first
        from hermes_cli.config import load_config
        from gateway.run import _resolve_runtime_agent_kwargs, _resolve_runtime_agent_kwargs_for_provider

        record = {**record, "live_delegation_id": spec.get("live_delegation_id")}
        continuation = spec.get("continuation")
        runner, _interrupt, parent = build_parent_and_runner(
            record, continuation, (load_config() or {}).get("delegation") or {},
            resolve_default=lambda: with_auth_lock_retry(_resolve_runtime_agent_kwargs),
            resolve_for_provider=lambda provider, **kw: with_auth_lock_retry(
                lambda: _resolve_runtime_agent_kwargs_for_provider(provider, **kw)),
            source="gateway_recovery" if continuation else "gateway_detached",
        )
        parent_box["parent"] = parent
        if cancelled.is_set():
            parent.interrupt("Detached delegation cancelled")
        heartbeat.set_phase(None)
        result = runner()
    except BaseException as exc:  # noqa: BLE001 -- the result file is the only channel back
        logger.exception("detached delegation child crashed")
        result = {"status": "error", "summary": None, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        heartbeat.stop()
    if not isinstance(result, dict):
        result = {"status": "error", "summary": None, "error": "runner returned a non-object result"}
    _annotate_lan_privacy(result, boot_responsible)
    _publish_result(job_dir, result)
    return 0


def _annotate_lan_privacy(result: Dict[str, Any], boot_responsible: Optional[int]) -> None:
    """Append the Local Network Privacy note to a summary/error that reports errno 65 after the
    gateway this child is charged to exited (only a Popen fallback child can be in that state)."""
    for key in ("error", "summary"):
        text = result.get(key)
        note = macos_spawn.lan_privacy_note(text, boot_responsible) if isinstance(text, str) else None
        if note:
            logger.warning("detached_child_lan_privacy_orphan responsible_pid=%s", boot_responsible)
            result[key] = f"{text}\n\n{note}"
            return


def _boot_dependencies() -> None:
    """PM's dependency boot (``hermes_bootstrap`` never ran here), before the first third-party
    import: it leases the committed generation for this process's lifetime. Only in a child
    ``spawn_child`` marked; the marker is consumed so this worker's own children never re-boot.
    A failed activation propagates: the child exits without a result and the gateway reports it."""
    if not os.environ.pop(WORKER_BOOT_MARKER, None):
        return
    from pm.environments import activate_dependencies

    activate_dependencies(_RUNTIME_ROOT)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.delegate_detached")
    parser.add_argument("--job", required=True)
    args = parser.parse_args(argv)
    job_dir = Path(args.job)
    boot_env = dict(os.environ)  # a restarted unit boots its dependencies again: the marker is still in here
    _boot_dependencies()
    # health: allow PLC0415 -- the agent package loads jiter: not before the dependency boot
    from agent.execution import enter_process_from_env
    from tools.delegation_code_pin import pin_code

    code_moved = pin_code(
        restart_env=boot_env,
        # A new phase is progress to the gateway's stall monitor, which sees nothing else while a unit loads.
        on_restart=lambda number: _Heartbeat(job_dir).set_phase(f"code restart {number}"))
    enter_process_from_env("delegation_unit")  # after the pin: it loads the CLI, which enters
    return _child_main(job_dir, code_moved=code_moved)


if __name__ == "__main__":
    sys.exit(main())
