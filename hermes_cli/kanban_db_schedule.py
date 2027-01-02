"""The ``scheduled`` park and its deadline timer: ``schedule_task`` resolves the
wake deadline at park time and stores it in ``tasks.next_eligible_at``; the
dispatcher tick (``wake_due_scheduled``) wakes due parks.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking).
"""

from __future__ import annotations

import datetime
import functools
import re
import sqlite3
import time
from typing import Any, Optional

from hermes_time import get_timezone

# The marker grammar ``kanban_schedule`` documents. Explicit rather than
# permissive: a near-miss spelling must never turn a timed park into one nobody
# wakes, and a stated time must never be cut down to its date (that would wake
# the card hours early).
_MARKER_TOKEN_RE = re.compile(r"SCHEDULED_UNTIL")
_MARKER_SEP_RE = re.compile(r"\s*[=:]\s*")
_MARKER_INSTANT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"                                # date
    r"(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:[.,]\d{1,6})?"     # optional time
    r"(?:Z|z|[+-]\d{2}:?\d{2})?)?"                      # optional offset
)
# What may follow the instant without changing it (``... - <why>``, quotes).
_MARKER_UNREAD_RE = re.compile(r"[.,:]?\d|:|[Tt]\d")
_MARKER_TAIL_PUNCT = ",;)]}>.\"'`"
_MARKER_LEAD_PUNCT = "`'\"([<{"


def parse_until_iso(text: str) -> Optional[int]:
    """ISO8601 instant -> epoch seconds. A naive stamp is read in the configured
    Hermes timezone (the zone workers see times in and cron schedules by), or
    server-local when none is set. ``None`` on any parse failure (callers
    decide whether that is an error)."""
    try:
        stamp = datetime.datetime.fromisoformat(text)
        if stamp.tzinfo is None and (zone := get_timezone()) is not None:
            stamp = stamp.replace(tzinfo=zone)
        return int(stamp.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def parse_at(value: str) -> int:
    """``--at`` value -> epoch seconds. Accepts epoch digits or ISO-8601
    (a naive timestamp is local time, like every other human-typed time)."""
    from hermes_cli import kanban_db as _kb

    value = (value or "").strip()
    if value.isdigit():
        return _kb.validate_wake_at(int(value))
    return _kb.validate_wake_at(int(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()))


def _marker_token(value: str) -> str:
    return re.split(r"[\s,;]", value.strip(), maxsplit=1)[0].strip("`'\"()[]<>")


def parse_scheduled_marker(text: Optional[str]) -> tuple[Optional[str], Optional[int]]:
    """``(raw, epoch)`` from a ``SCHEDULED_UNTIL=<ISO8601>`` marker in ``text``.

    ``(None, None)``: no marker. ``(raw, None)``: a marker that cannot be read
    with confidence (bad separator, unparseable instant, or a time that was
    stated but not read, e.g. ``2026-10-20 9:20``). Trailing prose is ignored;
    a date-only value means local midnight.
    """
    text = text or ""
    token = _MARKER_TOKEN_RE.search(text)
    if token is None:
        return None, None
    rest = text[token.end():]
    sep = _MARKER_SEP_RE.match(rest)
    if sep is None:
        return _marker_token(rest), None
    value = rest[sep.end():].lstrip(_MARKER_LEAD_PUNCT)
    instant = _MARKER_INSTANT_RE.match(value)
    if instant is None:
        return _marker_token(value), None
    tail = value[instant.end():]
    if tail and not tail[0].isspace() and tail[0] not in _MARKER_TAIL_PUNCT:
        return _marker_token(value), None
    after = tail.lstrip()
    # More instant after the match (``9:20`` after a date, ``T14:20``, a 7th
    # fraction digit) means it was not read in full; prose after it is fine.
    if _MARKER_UNREAD_RE.match(after):
        return _marker_token(value), None
    raw = instant.group(0)
    stamp = raw.replace(",", ".")
    return raw, parse_until_iso(stamp[:-1] + "+00:00" if stamp[-1] in "Zz" else stamp)


def resolve_deadline(reason: Optional[str], until: Optional[str]) -> Optional[int]:
    """Park deadline: explicit ``until`` beats a ``SCHEDULED_UNTIL=<ISO8601>``
    marker in ``reason``. A non-blank ``until`` or a marker that does not parse
    raises ``ValueError`` before any write, so a park the caller meant to be
    timed never silently becomes one only ``unblock`` can end."""
    until = (until or "").strip()
    if until:
        deadline = parse_until_iso(until)
        if deadline is None:
            raise ValueError(
                f"unparseable until {until!r}: expected ISO8601, e.g. 2026-10-14T09:30:00+03:00")
        return deadline
    raw, deadline = parse_scheduled_marker(reason)
    if raw is not None and deadline is None:
        raise ValueError(
            f"unreadable SCHEDULED_UNTIL marker {raw!r}: expected "
            "SCHEDULED_UNTIL=<ISO8601>, e.g. SCHEDULED_UNTIL=2026-10-14T09:30:00+03:00")
    return deadline


def _home_session_guarded(action: str):
    """``kanban_db._home_session_guarded``, bound at call time: ``kanban_db`` imports
    this module from its tail, so its decorator does not exist yet up here."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(conn, *args, **kwargs):
            from hermes_cli import kanban_db as _kb

            return _kb._home_session_guarded(action)(fn)(conn, *args, **kwargs)

        wrapper.__home_session_action__ = action
        wrapper.__home_session_task_param__ = "task_id"
        return wrapper

    return deco


class NothingWakes(ValueError):
    """A park without a wake time and without an event gate."""


def wait_input(wait, reason=None, *, block=False):
    """Build W1 opener data before changing status or ending a run."""
    from hermes_cli import kanban_db_waits as waits

    if wait is None:
        return reason, {}
    if not isinstance(wait, (str, list)) or not wait:
        raise ValueError("expected --wait kind:target")
    mode = waits.mode()
    if mode != 'on' and not (block and mode == 'shadow'):
        raise ValueError('--wait requires records.waits: on')
    specs = []
    for raw in [wait] if isinstance(wait, str) else wait:
        if not isinstance(raw, str) or len(raw.splitlines()) != 1:
            raise ValueError('expected --wait kind:target')
        kind, target = waits.parse_spec(raw)
        if kind in waits._ONLY_SCOPE:
            raise ValueError('use waits open for a non-park wait')
        specs.append((kind, target))
    if mode == 'shadow':
        legacy = {'host_up', 'pr_merged', 'card_done', 'episode_closed', 'router_health',
                  'ruling', 'event', 'obligation_resolved', 'placement_rule_cleared'}
        kind, target = specs[0]
        if (len(specs) != 1 or kind not in legacy or len(target.split()) != 1
                or re.search(r'(?i)unblock_when[ \t]*:', reason or '')):
            raise ValueError('records.waits: shadow supports one representable unblock_when line only')
        reason = ((reason + '\n') if reason else '') + f'unblock_when: {kind}:{target}'
    return reason, {'waits': specs}


def wake_due_scheduled(conn: sqlite3.Connection, *, now: Optional[int] = None) -> list[str]:
    """Wake every ``scheduled`` card whose timed wake has passed.

    The only waker of a timed park, called once per dispatcher tick
    (``recompute_ready`` does not wake parks: one card event, one turn). Each card
    goes through ``unblock_task`` (same parent re-gate, same ``unblocked`` event,
    same stale-run recovery as the operator verb), then gets a ``schedule_elapsed``
    event naming the wake time so the audit trail says WHY it moved. Scheduled cards with
    ``next_eligible_at IS NULL`` are never touched: they wait on an event, and
    ``find_unwoken_scheduled`` reports them instead. Also remind Apollo about undated todo cards
    after a quiet day without changing status. Returns only ids that left scheduled.
    """
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_records import one_card

    now = int(time.time()) if now is None else int(now)
    due = conn.execute(
        "SELECT id, next_eligible_at FROM tasks "
        "WHERE status = 'scheduled' AND next_eligible_at IS NOT NULL "
        "AND next_eligible_at <= ? ORDER BY next_eligible_at, id",
        (now,),
    ).fetchall()
    woken: list[str] = []
    for row in due:
        unblocked = False
        with one_card(conn, row["id"], "timed wake"):
            unblocked = _kb.unblock_task(conn, row["id"], scheduled_due=now)
        if not unblocked:
            continue
        with _kb.write_txn(conn):
            _kb._append_event(
                conn, row["id"], "schedule_elapsed",
                {"wake_at": int(row["next_eligible_at"]), "woken_at": now},
            )
        woken.append(row["id"])
    cfg = _kb._board_home_kanban_cfg()
    if cfg.get("apollo_idle_wake", True):
        _remind_idle_apollo(conn, now, cfg)
    return woken


# Scheduled cards with no timed wake (``next_eligible_at IS NULL``) wait on a
# named event only a human/automation will act on. Past this age they are
# reported every dispatch tick instead of rotting silently (t_6915068e).
SCHEDULED_UNWOKEN_THRESHOLD_SECONDS = 24 * 3600


def find_unwoken_scheduled(
    conn: sqlite3.Connection, *, now: Optional[int] = None,
    threshold_seconds: int = SCHEDULED_UNWOKEN_THRESHOLD_SECONDS,
) -> list[tuple]:
    """The ``scheduled`` cards that nothing will move, each kind oldest first. Pure read.

    ``(task_id, parked_seconds)``: NO timed wake, parked at least ``threshold_seconds``. Such a card waits on a named
    event; without this read it rots silently (t_dab7ed4e sat 32h past its gate on 2026-09-26). Parked-since is the
    latest ``scheduled`` event, falling back to ``created_at``.

    ``(task_id, overdue_seconds, waits)``: its wake time passed that long ago and an open declared wait holds it."""
    from hermes_cli import kanban_db_waits as waits

    now = int(time.time()) if now is None else int(now)
    out: list[tuple] = []
    for tid, parked_at in conn.execute(
            "SELECT t.id, COALESCE((SELECT MAX(e.created_at) FROM task_events e "
            "WHERE e.task_id = t.id AND e.kind = 'scheduled'), t.created_at) "
            "FROM tasks t WHERE t.status = 'scheduled' AND t.next_eligible_at IS NULL").fetchall():
        age = now - int(parked_at or now)
        if age >= int(threshold_seconds):
            out.append((tid, age))
    out.sort(key=lambda item: (-item[1], item[0]))
    if waits.mode() != "on":
        return out
    for tid, wake in conn.execute(
            "SELECT id, next_eligible_at FROM tasks WHERE status = 'scheduled' AND next_eligible_at <= ? "
            "ORDER BY next_eligible_at, id", (now - int(threshold_seconds),)).fetchall():
        try:
            held = [f"{w.kind}:{w.target}" for w in waits.open_waits(conn, tid, scope="park")
                    if w.source == "declared" and w.kind != "time"]
        except waits.records.RecordsUnreadable as exc:
            held = [f"unreadable waits ({exc})"]
        if held:
            out.append((tid, now - int(wake), ", ".join(held)))
    return out


def unwoken_scheduled_json(entries) -> dict:
    """The same entries for ``kanban dispatch --json``: the stranded cards keep their shape, the overdue have a key."""
    return {
        "unwoken_scheduled": [{"task_id": e[0], "parked_seconds": e[1]} for e in entries or () if len(e) == 2],
        "overdue_scheduled": [
            {"task_id": e[0], "overdue_seconds": e[1], "waits": e[2]} for e in entries or () if len(e) == 3],
    }


def format_unwoken_scheduled(entries) -> str:
    """Operator-facing lines for :func:`find_unwoken_scheduled` output; ``""`` when there is nothing.
    Shared by the CLI dispatch report and the gateway dispatcher warning."""
    parked = [entry for entry in entries or () if len(entry) == 2]
    lines = []
    if parked:
        lines = [f"STRANDED: {len(parked)} scheduled task(s) have no timed wake (next_eligible_at NULL) and have been "
                 f"parked >= {SCHEDULED_UNWOKEN_THRESHOLD_SECONDS // 3600}h — nothing will wake them:"]
        lines += [f"  - {tid} parked {int(age) // 3600}h" for tid, age in parked]
        lines.append("  wake with: hermes kanban unblock <id>  |  hermes kanban schedule <id> --now|--at TS")
    lines += [f"OVERDUE: {tid} passed its wake time {int(age) // 3600}h ago, still held by {held}: hermes kanban waits {tid}"
              for tid, age, held in (entry for entry in entries or () if len(entry) == 3)]
    return "\n".join(lines)


def _remind_idle_apollo(conn: sqlite3.Connection, now: int, cfg: dict) -> None:
    """No writer on an empty tick; recheck both budget and cards after locking."""
    from hermes_cli import kanban_db as _kb

    cutoff = now - 86400
    midnight = datetime.datetime.fromtimestamp(now, get_timezone()).replace(
        hour=0, minute=0, second=0, microsecond=0)
    per_tick = int(cfg.get("apollo_idle_wake_per_tick", 3))
    per_day = int(cfg.get("apollo_idle_wake_per_day", 12))

    def remaining() -> int:
        return min(per_tick, per_day - _kb.count_idle_wakes(conn, int(midnight.timestamp())))

    candidates = _kb.idle_apollo_todos(conn, cutoff, remaining())
    if candidates:
        with _kb.write_txn(conn):
            for tid in _kb.idle_apollo_todos(conn, cutoff, remaining(), candidates):
                _kb._append_event(conn, tid, "schedule_elapsed", {"woken_at": now, "idle_todo": True})


def park_reminder(wake_at: Optional[int]) -> str:
    """What the reply to a park on a future date says, for the command and the tool alike; "" for
    a wake that is due now or an event wait. Text only: it never refuses or changes the park."""
    if wake_at is None or wake_at <= time.time():
        return ""
    return ("Owner's rule (2026-12-07): a card parked on a date is brought forward whenever possible. "
            "What makes this one wait, and can it start now?")


@_home_session_guarded("schedule")
def schedule_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    expected_run_id: Optional[int] = None, until: Optional[str] = None,
    wake_at: Optional[int] = None, event: Optional[str] = None, wait=None,
) -> bool:
    """Park in ``scheduled`` until a validated wake time, atomically with ending the run.

    The wake comes from ``wake_at`` (epoch seconds), else ``until`` (ISO8601), else a
    ``SCHEDULED_UNTIL=<ISO8601>`` marker in ``reason``; ``wake_due_scheduled`` returns
    the card to its phase once it passes. A card with none of them is refused unless its
    body names an event gate (``unblock_when: event:<name>``), because nothing would ever
    wake it. Raises ``ValueError`` before any write, also for an ``until`` or a marker
    that does not parse."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_lifecycle_guards import body_event, has_event_gate
    from hermes_cli import kanban_db_waits as waits

    reason, declared = wait_input(wait, reason)
    if wake_at is None:
        wake_at = resolve_deadline(reason, until)
    if wake_at is not None:
        wake_at = _kb.validate_wake_at(wake_at)
    with _kb.write_txn(conn):
        row = conn.execute("SELECT status, body, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if event is not None and (waits.mode() != 'on' or wake_at is not None):
            raise ValueError('an event requires records.waits on and no deadline')
        if wake_at is None and event is None and row and row['status'] == 'blocked' and waits.mode() == 'on':
            waits.reconcile(conn, [task_id])
        if wake_at is None and event is None and not (row and has_event_gate(row["body"], conn, task_id)):
            raise NothingWakes("scheduled needs a wake time (--at or --now) or unblock_when: event:<name>")
        parked_from = _kb._resume_phase_for_park(conn, task_id, row["status"]) if row else "ready"
        params: list[Any] = [wake_at, task_id]
        sql = """
            UPDATE tasks
               SET status       = 'scheduled',
                   next_eligible_at = ?
             WHERE id = ?
               AND status IN ('todo', 'ready', 'running', 'blocked', 'review')
        """
        if expected_run_id is not None:
            sql += " AND current_run_id = ?"
            params.append(int(expected_run_id))
        payload = {"reason": reason, "source_status": parked_from, "until": wake_at}
        if wake_at is None and waits.mode() == 'on':
            if not row or row['status'] not in ('todo', 'ready', 'running', 'blocked', 'review') or (
                    expected_run_id is not None and row['current_run_id'] != int(expected_run_id)):
                return False
            if event is None:
                parked = waits.event_gate(conn, task_id)
                event = parked.target if parked else body_event(row['body'])
                if event is not None and (parked is None or parked.source != 'declared') and (
                        ('event', event) not in declared.get('waits', ())):
                    payload['text_waits'] = [['event', event]]
            if event is not None:
                wid = waits.open_wait(conn, task_id, scope='park', kind='event', target=event,
                                      reason=reason, resume_status=parked_from)
                # A wait taken over from another park is this park's from here on; the scheduled event binds it.
                conn.execute("UPDATE task_waits SET opened_event_id=NULL, opened_by='schedule_task' WHERE id=?", (wid,))
                payload['waits'] = [['event', event.strip()]]
        if conn.execute(sql, params).rowcount != 1:
            return False
        run_id = _kb._end_or_synthesize_run(
            conn, task_id, outcome="scheduled", status="scheduled", summary=reason, synthesize=bool(reason),
        )
        if declared:
            payload.setdefault('waits', []).extend(declared['waits'])
        _kb._append_event(conn, task_id, "scheduled", payload, run_id=run_id)
        return True
