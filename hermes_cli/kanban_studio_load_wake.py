"""Wake a card's home session when the agent start line has held the card for 30 minutes (t_33fac8f7).

While the start line holds (``studio_load``, :func:`hermes_cli.studio_agent_pause.load_hold`) a ready card waits in its
queue, and the board only records ``allocation_wait`` rows. ``priority_starved`` is not this notice: it is one #logs
line after 2 h, only for a card that lower-priority work overtook, and the owner-wake does not read that event. On
2026-12-24 t_12d5e882 waited 02:21 to 05:15 and its home session got no turn.

Rule: a READY card held by the start line without a break for the configured minutes gets one ``mechanical_wake``
event (source :data:`WAKE_SOURCE`), and another at most every :data:`REPEAT_S` while it is still held. The gateway
owner-wake makes that a turn in the home session (all cards due for one session in a tick share a turn), never a
boomerang child per card: a child is one more agent on the host that is refusing starts.

Config: ``kanban.studio_load_wake_minutes`` in the ROOT config.yaml, read every tick. Default 30; 0 or false = off.
"""
from __future__ import annotations

import json
import math
import time
from typing import Mapping, Optional

WAKE_SOURCE = "studio-load-hold"
WAKE_EVENT = "mechanical_wake"
CONFIG_KEY = "studio_load_wake_minutes"
DEFAULT_MINUTES = 30
REPEAT_S = 2 * 3600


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


def _payload(raw) -> dict:
    try:
        p = json.loads(raw or "{}")
    except (TypeError, ValueError):
        p = {}
    return p if isinstance(p, dict) else {}


def _held_since(conn, task_id: str) -> tuple[Optional[int], Optional[str]]:
    """``(start, host)`` of the unbroken run of start-line waits that is the card's newest wait, else ``(None, None)``.
    A lifecycle event, a cleared wait or a wait for another reason ends the run."""
    from hermes_cli import kanban_placement_reasons as _pr
    from hermes_cli.fleet_placement.admission import START_CODE
    waits = _pr.kind_names(_pr.PLACEMENT_WAIT_EVENT)
    kinds = (*waits, *sorted(_pr.PLACEMENT_WAIT_EPISODE_END_KINDS))
    since = host = None
    for kind, created, raw in conn.execute(
            f"SELECT kind, created_at, payload FROM task_events WHERE task_id = ? "
            f"AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id DESC", (task_id, *kinds)):
        p = _payload(raw) if kind in waits else {}
        if (p.get("code") or _pr.split_reason(p.get("reason"))[0]) != START_CODE:
            break
        if since is None:
            host = p.get("host")
        since = int(created)
    return since, host


def _last_wake(conn, task_id: str) -> int:
    for created, raw in conn.execute("SELECT created_at, payload FROM task_events WHERE task_id = ? AND kind = ? "
                                     "ORDER BY id DESC", (task_id, WAKE_EVENT)):
        if _payload(raw).get("source") == WAKE_SOURCE:
            return int(created)
    return 0


def wake_text(task_id: str, reason: str, minutes: int, host: Optional[str], board: Optional[str]) -> str:
    from hermes_cli import kanban_db as _kb
    admit = _kb.render_operator_command(board or _kb.get_current_board(), "admit", task_id,
                                        "--host", host or "<host>", "--reason", "<why>")
    return (f"{task_id} is ready and has waited {minutes} min; only the Studio start line holds it: {reason}. It starts "
            f"by itself when the line releases. If it cannot wait, start it now: `{admit}`.")


def notify(conn, waits: Mapping[str, str], *, kcfg: Optional[Mapping] = None, board: Optional[str] = None,
           now: Optional[int] = None) -> list:
    """Write the wakes due this tick for ``waits`` (``{task id: wait reason}``). Returns the ids woken."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.studio_agent_pause import is_load_wait
    after = after_seconds(kcfg)
    if after is None:
        return []
    now = int(time.time()) if now is None else int(now)
    woke = []
    for tid, reason in (waits or {}).items():
        if not is_load_wait(reason):
            continue
        try:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
            if row is None or row[0] != "ready":
                continue
            since, host = _held_since(conn, tid)
            if since is None or now - since < after or now - _last_wake(conn, tid) < REPEAT_S:
                continue
            with _kb.write_txn(conn):
                _kb._append_event(conn, tid, WAKE_EVENT, {
                    "source": WAKE_SOURCE, "held_since": since,
                    "text": wake_text(tid, reason, (now - since) // 60, host, board)})
            woke.append(tid)
        except Exception:  # health: allow BLE001 -- one bad card never stops a dispatch tick; the traceback is logged
            _kb._log.exception("kanban studio-load wake on %s failed", tid)
    return woke


def notify_waits(conn, waits: Mapping[str, str], *, kcfg: Optional[Mapping], board: Optional[str]) -> None:
    """The dispatcher's one call per tick: this wake, then the Studio default-deny wake and page."""
    from hermes_cli.kanban_studio_allowlist import notify_holds
    notify(conn, waits, kcfg=kcfg, board=board)
    notify_holds(conn, waits)
