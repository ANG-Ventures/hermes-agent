"""Card-event helpers that run as their own program on a pool host: the gateway's side.

``delegation.boomerang.wake_child.placement`` names, per event type, where its helper runs: ``studio`` (every type, unless
said otherwise) is a thread of this process, as ever, and nothing here runs for it but one look at the setting. ``pool``
starts one process per event (``hermes_cli.kanban_helper_stub``) that outlives this one. Only :data:`TYPES` can say
``pool``: the other types' helpers write comments on the card themselves, and a pool helper only reads the board.

No second claim: the event's claim is the one every wake has, marked ``runs_on: pool`` when it is made. What says how a
helper ended is its record on the board (``hermes_cli.kanban_helper_record``), so :func:`run` can begin again in the next
gateway at any point: it finds the record, or the process still at work, or neither, and then the helper is lost. It
never starts a second one. A claim nobody watches is handed back to :func:`run` by the reconciler.

A pool helper never waits in the wake queue and never turns into a thread here. Without an answer the event goes to the
chat as it is, under ``no helper answer: <reason>``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from gateway.kanban_wake_freshness import on_board
from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger("gateway.kanban_boomerang_wake")

POOL = "pool"
TYPES = frozenset({"main_train"})       # main-branch train results
#: Types whose text only the fleet's own CI writes. Their helper runs with the host's worker login, ssh keys included, as
#: a worker does. Every other type's helper runs in a box without them and without a network: no ``gh``, no web tool, one
#: socket to its model lane (``hermes_cli.kanban_helper_box``). Of GitHub it has the reads of its own card's pull request, made
#: on the board's home (``hermes_cli.kanban_helper_github``). A type whose helper needs more than that stays ``studio``.
OWN_TEXT = frozenset({"main_train"})
#: Handback action of a reading whose card moved on. Not ``surface``: no stale rule may drop it.
MOVED = "card_moved_since"
LOOK_SECONDS = 1.0


class NoAnswer(Exception):
    """No helper answer, and the reason the chat is given. ``record``: what is known of a helper that ran."""

    def __init__(self, why: str, record: Optional[dict] = None):
        super().__init__(why)
        self.record = record or {}


class _Unread(Exception):
    """The board could not be asked. The claim stays open and the next tick asks again."""


def event_type(kind: Any, payload: Any) -> Optional[str]:
    source = payload.get("source") if isinstance(payload, dict) else None
    return "main_train" if kind == "mechanical_wake" and source == "main-train" else None


def _settings() -> tuple[frozenset[str], str]:
    """The types the gateway's own setting sends to the pool, and the worker profile they run as. An unreadable or
    unknown placement is ``studio``, with one warning."""
    from gateway.kanban_wake_child_route import wake_child_cfg
    from gateway.kanban_watchers_common import _run_in_fresh_context
    try:
        cfg = _run_in_fresh_context(wake_child_cfg)
        places = cfg.get("placement") or {}
        asked = {str(name) for name, place in places.items() if place == POOL}
        wrong = sorted(f"{name}: {place}" for name, place in places.items()
                       if place not in (POOL, "studio") or (place == POOL and name not in TYPES))
    except Exception as exc:  # health: allow BLE001 -- an unreadable setting is today's path
        logger.warning("kanban boomerang-wake: wake_child.placement not read (%s); helpers run here", exc)
        return frozenset(), ""
    if wrong:
        logger.warning("kanban boomerang-wake: wake_child.placement cannot be used, those run here: %s", "; ".join(wrong))
    return frozenset(asked & TYPES), str(cfg.get("pool_profile") or "").strip()


def claim_fields(board: Optional[str], task_id: str, event_id: int, kind: str) -> dict:
    """``{"runs_on": "pool", "pool_profile": ..., "boxed": ...}`` for an event whose helper runs on the pool, else ``{}`` (blocking).
    The profile goes on the claim: the helper starts under the chat's profile, which may have a config of its own."""
    from hermes_cli.kanban_coordinator import away
    # With the board elsewhere the dispatcher here keeps no list of ready pool hosts: the helper runs on this gateway.
    if kind != "mechanical_wake" or away() is not None:
        return {}
    types, profile = _settings()
    if not types:
        return {}
    from hermes_cli.kanban_helper_record import ask
    try:
        found = ask("event", board, task_id=task_id, event_id=event_id)
    except Exception as exc:  # health: allow BLE001 -- the type is unknown: today's path
        logger.warning("kanban boomerang-wake: type of event %s not read (%s); its helper runs here", event_id, exc)
        return {}
    name = event_type(*found) if found else None
    return {"runs_on": POOL, "pool_profile": profile, "boxed": name not in OWN_TEXT} if name in types else {}


def _routes(entry: dict, routing: Any) -> list[dict]:
    """The helper's model and its chain, as the settings have them, without a parent: a pool helper is always a fresh
    child, and a flagship never runs one. With nothing usable set, the slot a cold wake runs on."""
    from gateway import kanban_wake_child_route as wcr
    from hermes_cli.model_policy import flagship_model_match
    found: list[dict] = []

    def add(value: Any, source: str) -> None:
        try:
            route = wcr.resolve_route(value, None, source=source, live_routing=routing)
        except wcr.Unusable as exc:
            logger.warning("kanban boomerang-wake: %s helper model %s not usable (%s)", entry["task_id"],
                           wcr.shown(value), exc)
            return
        if route and not flagship_model_match(route["model"], {}):
            found.append({"provider": route["provider"], "model": route["model"]})
    value, source = wcr.requested(entry.get("wake_model"), [entry.get("home_sid")])
    if value is not None:
        add(value, source or "")
    found += [{"provider": r["provider"], "model": r["model"]}
              for r in wcr.fallback_chain(None, live_routing=routing) or []]
    if not found:
        add(wcr.COLD_WAKE_SLOT, "cold wake")
    routes = [r for n, r in enumerate(found) if r not in found[:n]]
    if not routes:
        raise NoAnswer("no usable model for the helper")
    return routes


def _effort(entry: dict) -> Optional[str]:
    from gateway import kanban_wake_child_route as wcr
    try:
        value, source = wcr.requested_effort(entry.get("wake_effort"), [entry.get("home_sid")])
        return wcr.resolve_effort(value, source=source or "")
    except wcr.Unusable as exc:
        logger.warning("kanban boomerang-wake: %s helper effort not usable (%s)", entry["task_id"], exc)
        return None


def _files(entry: dict) -> Path:
    """The request file of this claim's helper; its lock, side file and log lie beside it. In the gateway's own home,
    whatever profile the chat has: that is where :func:`sweep` looks."""
    return _folder() / f"{entry['delegation_id']}.json"


def _folder() -> Path:
    from gateway import kanban_boomerang_wake as ah
    from gateway.kanban_watchers_common import _run_in_fresh_context
    return _run_in_fresh_context(ah.state_path).parent / "kanban-helpers"


#: Every module of the helper's process comes from one commit, whatever a deploy makes of the files while it runs.
_BOOT = ("import sys; from pathlib import Path; from hermes_cli.pinned_imports import pin_imports; "
         "pin_imports(Path(sys.argv[1]), sys.argv[2]); from hermes_cli.kanban_helper_stub import main; sys.exit(main())")


def _commit() -> str:
    """The commit a helper's process starts at: this checkout's, or right after a deploy the one before it, while no
    host has the new one. It starts itself again at the other one when its host has that."""
    from hermes_cli.kanban_helper_stub import builds
    from hermes_cli.kanban_loop_host import green_hosts
    from hermes_cli.kanban_loop_stub import runtime_commit
    here = runtime_commit() or ""
    there = list(builds().values())
    if not there and (ready := len(green_hosts())):
        raise NoAnswer(f"the {ready} ready pool hosts have a build from before the helper's grant; a deploy has to reach one first")
    if not there:
        raise NoAnswer("no pool host is ready with this gateway's code or the deploy before it")
    return here if here in there else max(sorted(set(there)), key=there.count)


def argv(request: Path) -> list[str]:
    python = Path(sys.executable)
    return [str(python.parent.resolve() / python.name), "-P", "-c", _BOOT, project_root_str(), _commit(), str(request)]


def _env(profile: str, home: str) -> dict[str, str]:
    """The environment of ``profile``'s worker, not of the chat's profile: a gateway of many profiles has that one
    bound here, and the factory takes its home."""
    from terminal_backends.local import build_subprocess_env, strip_launch_profile_env
    from hermes_cli import kanban_db as kb
    from hermes_constants import apply_subprocess_home_env
    env = build_subprocess_env() | {"HERMES_HOME": home}
    strip_launch_profile_env(env, home)
    apply_subprocess_home_env(env)
    env.update(HERMES_PROFILE=profile, HERMES_KANBAN_HOME=str(kb.kanban_home()))
    for name in ("KANBAN_OPERATOR_TOKEN", "HERMES_SESSION_ID", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        env.pop(name, None)     # no operator right, and no other run's name
    env["PYTHONPATH"] = project_root_str()      # set last: the factory takes the checkout out
    return env


def _refused_by_hook(goal: str) -> None:
    from agent.agent_runtime_helpers import _pre_tool_block_message
    from gateway import kanban_boomerang_wake as ah
    if ah._hook_pass_off() is None:
        block, _ = _pre_tool_block_message(None, "delegate_task", {"goal": goal, "context": ah.FRESH_BRIEF}, "",
                                           f"boomerang-wake-{os.urandom(6).hex()}", [])
        if block is not None:
            raise NoAnswer(f"a hook refused it: {ah._first_line(block, 160)}")


def _start(entry: dict, state: Any, routing: Any) -> None:
    """Start this claim's helper (blocking), unless it has one: then that one is waited for. The child inherits the lock,
    so it is held for exactly as long as the child lives, whatever becomes of this process. The grant is minted under
    the lock, because a newer one ends the one before it, a working helper's too."""
    import fcntl    # here, not at the top: the gateway also runs on Windows, which has none
    from gateway import kanban_boomerang_wake as ah
    from gateway.systemd_scope import restart_safe_gateway_child_argv
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_helper_record import ask
    from hermes_cli.profiles import resolve_profile_env
    profile = entry.get("pool_profile")
    if not profile:
        raise NoAnswer("wake_child.pool_profile names no worker profile")
    goal = f"{ah.FRESH_BRIEF}\n\n{ah.build_goal(entry)}"
    _refused_by_hook(goal)
    request = _files(entry)
    request.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    routes, effort = _routes(entry, routing), _effort(entry)
    content = {"home": str(kb.kanban_home()), "board": entry.get("board"), "task_id": entry["task_id"],
               "event_id": int(entry["event_id"]), "event_at": float(entry.get("event_ts") or entry["claimed_at"]),
               "delegation_id": entry["delegation_id"], "goal": goal, "profile": profile,
               "routes": routes, "effort": effort,
               "boxed": entry.get("boxed") is not False}
    env = _env(profile, resolve_profile_env(profile))
    # A systemd gateway takes its cgroup down with it: the helper gets a scope of its own, where there is one.
    command = restart_safe_gateway_child_argv(
        argv(request), unit_suffix=f"kanban-helper-{entry['delegation_id']}", require_restart_safe_scope=False,
        outlives_parent=True, degraded_consequence="a gateway restart ends the card-event helpers that run").argv
    ah.wake_queue.refuse_if_stopped(state)
    lock = os.open(request.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    log = os.open(request.with_suffix(".log"), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if request.exists():
            return
        content["grant"] = ask("mint", entry.get("board"), task_id=entry["task_id"], event_id=int(entry["event_id"]),
                               seconds=_limit())
        with open(os.open(request, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as out:
            json.dump(content, out)
        child = subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(lock,),
            # detached-spawn: ok — a helper outlives a gateway restart on purpose; it ends itself at its time limit
            start_new_session=True)
        os.pwrite(lock, str(child.pid).encode(), 0)
        _CHILDREN[entry["delegation_id"]] = child
    finally:
        os.close(lock)
        os.close(log)


_CHILDREN: dict[str, subprocess.Popen] = {}     # to take their exit; nothing is decided by it


def _at_work(entry: dict) -> Optional[int]:
    """The pid of this claim's helper process while it lives, else None. The lock says so, never the pid alone."""
    import fcntl
    child = _CHILDREN.get(entry["delegation_id"])
    if child is not None and child.poll() is not None:
        del _CHILDREN[entry["delegation_id"]]
    try:
        lock = os.open(_files(entry).with_suffix(".lock"), os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return None
    except BlockingIOError:
        return int(os.pread(lock, 32, 0) or 0)
    finally:
        os.close(lock)


def _record(entry: dict) -> Optional[dict]:
    from hermes_cli.kanban_helper_record import ask
    try:
        return on_board(entry, ask, "read", entry.get("board"), task_id=entry["task_id"], event_id=int(entry["event_id"]))
    except Exception as exc:  # health: allow BLE001 -- busy, moving or away: asked again on the next tick
        raise _Unread(f"{type(exc).__name__}: {exc}") from exc


def _lost(entry: dict) -> NoAnswer:
    """This claim's helper process is gone and left no record: end what it left on its host, and say so in the log."""
    from hermes_cli import kanban_helper_stub as home_side
    side, left = _files(entry).with_suffix(".at"), {}
    why = "its process ended without a word"
    try:
        left = json.loads(side.read_text(encoding="utf-8-sig"))
        home_side.clean(left, entry["task_id"])
    except FileNotFoundError:
        pass
    except Exception as exc:  # health: allow BLE001 -- the host ends it at its limit, and the lease lapses
        logger.warning("kanban boomerang-wake: helper %s not cleaned up: %s", entry["delegation_id"], exc)
    from hermes_cli import kanban_db as kb
    try:        # its log goes with its files, and this is the only trace of what ended it
        logger.warning("kanban boomerang-wake: helper %s ended without a word; its last output: %s", entry["delegation_id"],
                       _files(entry).with_suffix(".log").read_text(encoding="utf-8-sig", errors="replace")[-1500:])
    except OSError:
        pass
    home_side.end_line(kb.kanban_home(), entry, {"ok": False, "why": why, "host": left.get("host"),
                                                   "started_at": left.get("started_at")})
    return NoAnswer(why, left)


def _ran(record: dict) -> dict:
    """What the wake ledger's row says of the helper that ran; empty when none did."""
    if not record.get("started_at") or record.get("model_calls") == 0 and not record.get("waited_on"):
        return {}
    routes = record.get("routes") or []
    return {"child_mode": "fresh", "child_started_at": record["started_at"], "child_route": routes[-1] if routes else None,
            **({"fallback": routes} if len(routes) > 1 else {})}


def _limit() -> float:
    from hermes_cli import kanban_helper_stub as home_side
    return home_side.HOST_SECONDS + home_side.LIMIT_SECONDS + 2 * home_side.LEASE_SPARE


async def _answer(runner: Any, entry: dict, state: Any) -> Optional[dict]:
    """The helper's record, waited for; None when this gateway stops first. Raises :class:`NoAnswer`."""
    from gateway import kanban_boomerang_wake as ah
    record, request = await asyncio.to_thread(_record, entry), _files(entry)
    # The request file is written right before the start: without it no helper was started, whatever the claim says.
    if record is None and entry.get("state") in (ah.STATE_CLAIMED, ah.STATE_RUNNING) and not request.exists():
        live = await asyncio.to_thread(state.update_claim, entry["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL),
                                       state=ah.STATE_RUNNING, inherit_mode=POOL)
        if live and live.get("state") in (ah.STATE_CANCELLED, ah.STATE_TERMINAL):
            return None
        try:
            await asyncio.to_thread(_start, entry, state, getattr(runner, "_provider_routing", None))
        except (NoAnswer, ah.wake_queue.WakeStopped):
            raise
        except Exception as exc:
            raise NoAnswer(f"it could not be started ({type(exc).__name__}: {str(exc)[:200]})") from exc
    while record is None:
        pid = _at_work(entry)
        if pid is None:                         # read once more: it writes its record, then it ends
            record = await asyncio.to_thread(_record, entry)
            if record is None:
                raise await asyncio.to_thread(_lost, entry)
            break
        if ah._gateway_stopping(runner):
            return None                         # it works on; the next gateway reads what it leaves
        if pid and time.time() > request.stat().st_mtime + _limit():    # its own limit did not end it: wedged
            os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — a board host with pool hosts is POSIX
        await asyncio.sleep(LOOK_SECONDS)
    if not record.get("ok"):
        raise NoAnswer(str(record.get("why") or "no reason was recorded"), record)
    return record


async def _to_chat(runner: Any, live: dict, state: Any, *, turn: str, line: str, action: str, reason: str,
                   outcome: str) -> None:
    """Close the claim and owe the chat one turn; its line is posted only when the turn cannot be delivered."""
    from gateway import kanban_boomerang_wake as ah
    did, row = ah.handback_row(live, {"summary": reason, "action": action}, turn_text=turn)
    row.update(parts=[ah.PART_TURN], warn_on_failure=True, fork_died=True, line=line)
    await asyncio.to_thread(state.update_claim, live["key"], unless_state=(ah.STATE_CANCELLED, ah.STATE_TERMINAL),
                            state=ah.STATE_TERMINAL, outcome=outcome, reason=reason, resurfaced=True,
                            resurface_delivered=False, finished_at=time.time(), handback=(did, row))
    await ah.deliver_handbacks(runner, state, delegation_id=did)


async def _no_answer(runner: Any, live: dict, state: Any, reason: str) -> None:
    said = f"no helper answer: {reason}"
    logger.warning("kanban boomerang-wake: %s %s delegation=%s", live["task_id"], said, live["delegation_id"])
    # ``resurface``, not ``surface``: this is the wake itself, not a reading of it, and no stale rule may drop it.
    await _to_chat(runner, live, state, turn=f"{said}\n---\n{live.get('wake_text') or ''}", line=f"{live['task_id']}: {said}",
                   action="resurface", reason=said, outcome="failed")


async def _apply(runner: Any, live: dict, state: Any, final: str) -> None:
    """Hand the answer to the executor every helper's answer goes to, and deliver what it says."""
    from gateway import kanban_boomerang_wake as ah
    did = live["delegation_id"]
    result = await asyncio.to_thread(ah.execute_verdict, live, final, state=state, handback=True,
                                     wake_home=await ah._complete_wakes_home(runner, live))
    if result.get("noop"):              # applied before: only its handback can still be owed
        if result.get("action"):
            await asyncio.to_thread(ah.enqueue_handback, live, result, state=state)
        await ah.deliver_handbacks(runner, state, delegation_id=did)
        return
    if result.get("stale"):
        await asyncio.to_thread(ah.record_stale_read, live, result)
        await asyncio.to_thread(state.update_claim, live["key"], state=ah.STATE_TERMINAL, outcome="stale",
                                reason=result["reason"])
        return
    if result["ok"]:
        await asyncio.to_thread(ah._breadcrumb, live, result)
        await ah.deliver_handbacks(runner, state, delegation_id=did)
        return
    if result.get("surface"):
        try:
            await asyncio.to_thread(ah.record_surface, live, result.get("summary") or "", whole=result.get("whole") is True)
        except Exception as exc:  # health: allow BLE001 -- the chat still gets the reading
            logger.warning("kanban boomerang-wake: surfaced comment on %s not written: %s", live["task_id"], exc)
        await asyncio.to_thread(state.update_claim, live["key"], state=ah.STATE_TERMINAL, outcome="surfaced",
                                reason=ah._first_line(f"{result['reason']}: {result.get('summary') or ''}"),
                                resurfaced=True, resurface_delivered=False, **ah._land_note.text_field(live, result, final),
                                handback=ah.handback_row(live, result, turn_text=ah.finding_text(live, result, "child surfaced")))
        await asyncio.to_thread(ah._breadcrumb, live, result)
        await ah.deliver_handbacks(runner, state, delegation_id=did)
        return
    if result.get("reason") in ah._SUPERSEDE_REASONS:
        await _moved_since(runner, live, state, result)
        return
    if not result.get("detail"):        # no verdict to show: the message could not be read
        await _no_answer(runner, live, state, ah.failure_reason(result))
        return
    reason = ah.failure_reason(result)
    await _to_chat(runner, live, state, turn=ah.finding_text(live, result, f"answer not applied ({reason})"),
                   line=f"{live['task_id']}: helper answer not applied: {reason}", action=ah.CITATION_REFUSED,
                   reason=reason, outcome="failed")


async def _moved_since(runner: Any, live: dict, state: Any, result: dict, why: str = "card moved since") -> None:
    from gateway import kanban_boomerang_wake as ah
    said = f"{result.get('action')} not applied, {why}"
    await _to_chat(runner, live, state, turn=ah.finding_text(live, result, said), line=f"{live['task_id']}: {said}",
                   action=MOVED, reason=why, outcome=MOVED)


async def run(runner: Any, entry: dict, state: Any) -> None:
    """One pool helper's event, from wherever its claim stands to its one outcome."""
    from gateway import kanban_boomerang_wake as ah
    from hermes_cli.kanban_helper_record import moved
    closed = (ah.STATE_CANCELLED, ah.STATE_TERMINAL)
    try:
        record = await _answer(runner, entry, state)
        if record is None:
            return
        # The card as the helper read it: from here on every check of the executor is against that state.
        seen = {k: record.get(k) for k in ("as_of", "status", "pr", "head")}
        live = await asyncio.to_thread(state.update_claim, entry["key"], unless_state=closed, **seen, **_ran(record),
                                       inherit_mode=f"{POOL} {record.get('host')}")
        if not live or live.get("state") in closed:
            return
        final = str(record["final"])
        try:
            verdict: Optional[dict] = ah.parse_verdict(live, final)
        except ah.VerdictError:
            verdict = None              # the executor names what is wrong with it
        applied = live.get("state") == ah.STATE_EXECUTING and await asyncio.to_thread(
            on_board, live, ah.board_has_receipt, live.get("board"), live["task_id"], live["delegation_id"])
        why = None if verdict is None or applied else await asyncio.to_thread(
            on_board, live, moved, seen, live.get("board"), live["task_id"])
        if verdict is not None and why:
            await _moved_since(runner, live, state, {**verdict, **ah._finding(verdict)}, why)
        else:
            await _apply(runner, live, state, final)
    except _Unread as exc:
        logger.warning("kanban boomerang-wake: %s helper record not read, asked again: %s", entry["task_id"], exc)
        return
    except ah.wake_queue.WakeStopped:
        await ah.wake_queue.stopped(runner, entry, state, retry=False)
    except NoAnswer as exc:
        live = await asyncio.to_thread(state.update_claim, entry["key"], unless_state=closed, **_ran(exc.record)) or entry
        if live.get("state") not in closed:
            await _no_answer(runner, live, state, str(exc))
    await asyncio.to_thread(_settled, entry)


def _settled(entry: dict) -> None:
    """The event has its outcome: close its ledger row and remove the helper's files."""
    from gateway import kanban_boomerang_wake as ah
    try:
        ah.ledger_append({"event": "close", "delegation_id": entry["delegation_id"], "closed_at": ah._now_iso(),
                          "reason": "completed"})
    except Exception as exc:  # health: allow BLE001 -- the ledger is a log; the claim holds the state
        logger.debug("kanban boomerang-wake: ledger close failed: %s", exc)
    for suffix in _SUFFIXES:
        _files(entry).with_suffix(suffix).unlink(missing_ok=True)


_SUFFIXES = (".json", ".lock", ".at", ".log")


def sweep(state: Any) -> None:
    """Settle the helpers whose event has its outcome but whose gateway was killed before :func:`_settled` (blocking).
    The files are listed before the claims are read: a claim is on disk before its helper's first file, so a helper
    that starts meanwhile is never taken for one of these. One still at work is left to the next tick."""
    from gateway import kanban_boomerang_wake as ah
    try:
        left = {path.stem for path in _folder().iterdir() if path.suffix in _SUFFIXES}
        if left:
            left -= {c.get("delegation_id") for c in state.claims().values() if c.get("state") != ah.STATE_TERMINAL}
        for delegation_id in left:
            entry = {"delegation_id": delegation_id}
            if _at_work(entry) is None:
                _settled(entry)
    except FileNotFoundError:       # no pool helper ever ran here
        return
    except Exception as exc:  # health: allow BLE001 -- files left behind are tried again on the next tick
        logger.warning("kanban boomerang-wake: pool helper files not swept: %s", exc)
