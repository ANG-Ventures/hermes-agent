"""Wake a card's home session when the agent start line has held the card for 30 minutes (t_33fac8f7).

While the start line holds (``studio_load``, :func:`hermes_cli.studio_agent_pause.load_hold`) a ready card waits in its
queue, and the board only records ``allocation_wait`` rows. ``priority_starved`` is not this notice: it is one #logs
line after 2 h, only for a card that lower-priority work overtook, and the owner-wake does not read that event. On
2026-12-24 t_12d5e882 waited 02:21 to 05:15 and its home session got no turn.

Rule: a READY, assigned card held by the start line (``studio_load``, or ``no_loop_host``: the line holds and no host
that runs its loop is open) without a break for the configured minutes gets one
``mechanical_wake`` event (source :data:`WAKE_SOURCE`), and another at most every :data:`REPEAT_S` while it is still held. The gateway
owner-wake makes that a turn in the home session (all cards due for one session in a tick share a turn), never a
boomerang child per card: a child is one more agent on the host that is refusing starts.

One tick wakes at most :data:`HOMES_PER_TICK` home sessions, the longest-held card's first; the others stay due for the
next tick. Cards one line holds come due together: on 2026-12-26 76 reminders in 5 minutes woke about 20 chats within
3 seconds, on the host that was already too loaded to start a card (t_d0295a8e).

Config: ``kanban.studio_load_wake_minutes`` in the ROOT config.yaml, read every tick. Default 30; 0 or false = off.
"""
from __future__ import annotations

import math
import time
from functools import partial
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional

WAKE_SOURCE = "studio-load-hold"
WAKE_EVENT = "mechanical_wake"
CONFIG_KEY = "studio_load_wake_minutes"
DEFAULT_MINUTES = 30
REPEAT_S = 2 * 3600
HOMES_PER_TICK = 3


def after_seconds(kcfg: Optional[Mapping]) -> Optional[float]:
    """Seconds held before the first wake, or None when switched off. An unreadable value is the default."""
    val = (kcfg or {}).get(CONFIG_KEY)
    if val is False or (isinstance(val, str) and val.strip().lower() in ("off", "false", "no")):
        return None
    try:
        minutes = DEFAULT_MINUTES if val is None or val is True else float(val)
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES
    if not math.isfinite(minutes):
        minutes = DEFAULT_MINUTES
    return minutes * 60 if minutes > 0 else None


def _hold_start(events) -> Optional[int]:
    """The index of the first event of the unbroken run of start-line waits that is the card's newest wait, else None. A lifecycle event, a cleared wait or a wait for another reason ends the run. A ``flapping``
    row that names the start line belongs to it: the recorder writes that one row for A, B, A and no plain row until
    its window passes."""
    from hermes_cli import kanban_placement_reasons as _pr
    from hermes_cli.studio_agent_pause import load_wait_codes
    waits = _pr.kind_names(_pr.PLACEMENT_WAIT_EVENT)
    first = None
    for i in range(len(events) - 1, -1, -1):
        e = events[i]
        if e.kind in _pr.PLACEMENT_WAIT_EPISODE_END_KINDS:
            break
        if e.kind not in waits:
            continue
        p = e.payload or {}
        code, detail = _pr.split_reason(p.get("reason"))
        if not set(load_wait_codes()).intersection(detail.split("|") if code == _pr.FLAPPING and detail else (code,)):
            break
        first = i
    return first


def _last_wake(events) -> int:
    return max((e.created_at for e in events
                if e.kind == WAKE_EVENT and (e.payload or {}).get("source") == WAKE_SOURCE), default=0)


def _loops_on_host(conn, task, host: Optional[str], now: int, fallback: Any = None) -> bool:
    """Whether the card's loop would run on ``host`` (None: on some pool host), on the route it would start on: its
    lane's, or the tick's ``fallback`` from a capped pool (``((model, provider), capped)``), which ``kanban admit``
    judges it on too (Prism 2e4c7551f083). ``task`` keeps that route."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_loop_host import loops_on_host
    _kb.apply_lane_model_override(task, _kb.get_lane_model_override(conn, assignee=task.assignee, now=now), now=now)
    if fallback is not None:
        task.model_override, task.provider_override = fallback[0]
    return loops_on_host(conn, task, SimpleNamespace(name=host) if host else "portable")


def wake_text(task_id: str, reason: str, minutes: int, host: Optional[str], board: Optional[str],
              loop_on_host: bool, late: Optional[str] = None, doorless: Optional[str] = None) -> str:
    from hermes_cli import kanban_db as _kb
    from hermes_cli.fleet_placement.admission import START_OFF_REL
    from hermes_cli.kanban_placement_reasons import PIN_STUDIO
    from hermes_cli.kanban_studio_browser_pin import POOL_FORM, STUDIO_HOST_WORD

    def command(verb: str, *args: str) -> str:
        return _kb.render_operator_command(board or _kb.get_current_board(), verb, task_id, *args)

    if not loop_on_host:
        first = ""
        if host == PIN_STUDIO:      # Prism 2cdb7360bbb1: a door or another model on the pool moves nothing here
            late, doorless = "the card is bound to the Studio", None
            first = (f"first, if a body line binds it (`requires: {STUDIO_HOST_WORD}`, `host: studio`), replace that line: "
                     f"{POOL_FORM}. Save it with `{command('edit', '--body-file', '<file>')}`, then run "
                     f"`{command('admit', '--host', 'any', '--reason', '<why>')}`. Otherwise: ")
        why = late or doorless
        return (f"{task_id} is ready and the Studio start line has refused it for {minutes} min: {reason}. Its agent loop "
                f"would run on the Studio{f' ({why})' if why else ''}, so `kanban admit` does not help{' as the card stands' if first else ''}. "
                f"What moves it: {first}" + (
                "the line clearing" if late else "that provider on a pool host, or another model for the card" if doorless else
                f"{'another host than ' + host if host else 'a pool host'} that can run its loop (green in "
                "state/loop-host-readiness.txt for the running commit, has not refused this card, serves its assignee and its provider "
                "login; no `loop: studio` line)") +
                f", or the line's kill switch, the file {START_OFF_REL}: only the operator session that owns the trial "
                "(card t_33d52b15) creates it, because it lets every held loop start on the Studio.")
    admit = command("admit", "--host", host or "any", "--reason", "<why>")
    return (f"{task_id} is ready and the Studio start line has refused it for {minutes} min: {reason}. "
            f"If it cannot wait: `{admit}`. During the hold that starts a card whose agent loop runs on a pool host and "
            "refuses one whose loop would run on the Studio, because one more there makes the load worse.")


def notify(conn, waits: Mapping[str, str], *, kcfg: Optional[Mapping] = None, board: Optional[str] = None,
           now: Optional[int] = None, routed: Callable[[Any], tuple[bool, Optional[str]]] = lambda task: (True, None),
           fallback: Callable[[str, str], Any] = lambda task_id, assignee: None) -> list:
    """Write the wakes due this tick for ``waits`` (``{task id: wait reason}``). Returns the ids woken. The dispatcher's
    ``routed`` says whether a host the card is routed to can still run its loop, and its pin (``kanban_loop_host``);
    its ``fallback`` gives the route the tick would start the card on when its own provider is capped, else None."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_loop_host import no_door, overdue
    from hermes_cli.studio_agent_pause import is_load_wait
    after = after_seconds(kcfg)
    if after is None:
        return []
    now = int(time.time()) if now is None else int(now)
    due, woke = [], []
    for tid, reason in (waits or {}).items():
        if not is_load_wait(reason):
            continue
        try:
            task = _kb.get_task(conn, tid)
            if task is None or task.status != "ready" or not task.assignee:
                continue
            events = _kb.list_events(conn, tid)
            first = _hold_start(events)
            if first is None:
                continue
            since = events[first].created_at
            # Only wakes after the hold's first event count, by order: an earlier hold's wake can share its second.
            if now - since < after or now - _last_wake(events[first:]) < REPEAT_S:
                continue
            due.append((since, task, reason))
        except Exception:  # health: allow BLE001 -- one bad card never stops a dispatch tick; the traceback is logged
            _kb._log.exception("kanban studio-load wake on %s failed", tid)
    homes: set = set()
    for since, task, reason in sorted(due, key=lambda d: d[0]):
        # A card with no home session wakes no chat, so it takes no place.
        if task.session_id and task.session_id not in homes and len(homes) >= HOMES_PER_TICK:
            continue
        try:
            left, host = routed(task)
            on_host = _loops_on_host(conn, task, host, now, fallback(task.id, task.assignee)) and left
            text = wake_text(task.id, reason, (now - since) // 60, host, board, on_host, overdue(conn, task.id),
                             None if on_host else no_door(task, _kb.get_lane_model_override(conn, assignee=task.assignee)))
            with _kb.write_txn(conn):
                _kb._append_event(conn, task.id, WAKE_EVENT, {"source": WAKE_SOURCE, "held_since": since, "text": text})
            if task.session_id:
                homes.add(task.session_id)
            woke.append(task.id)
        except Exception:  # health: allow BLE001 -- one bad card never stops a dispatch tick; the traceback is logged
            _kb._log.exception("kanban studio-load wake on %s failed", task.id)
    return woke


def notify_waits(conn, waits: Mapping[str, str], board: Optional[str], *routing: Any,
                 ask: Optional[Callable[..., tuple]] = None) -> None:
    """The dispatcher's one call per tick: this wake, then the Studio default-deny wake and page. ``routing`` is what
    the tick routed its cards by (``kanban_loop_host.host_left``); ``ask`` is the tick's ``provider_admission``, asked
    without booking for :func:`notify`'s ``fallback``."""
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    from hermes_cli.kanban_loop_host import host_left
    from hermes_cli.kanban_studio_allowlist import notify_holds
    notify(conn, waits, kcfg=_root_kanban_cfg(), board=board, routed=partial(host_left, conn, board, *routing),
           fallback=lambda task_id, assignee: None if ask is None else ask(task_id, assignee, book=False)[1])
    notify_holds(conn, waits)
