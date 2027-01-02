"""Worker-failure notices for the kanban notifier: one message per failure event.

A spawn failure used to cost a chat two lines per card — ``crashed`` ("will
retry") and, in the same dispatcher tick, ``gave_up`` — and a lane-wide cause
(every card on one profile dying the same way) multiplied that by N. On
2026-09-25 four cards on one Codex lane produced 40+ messages in 20 minutes.

This module decides, per notifier tick, which failure events speak:

* a ``crashed`` event is dropped when the same claim also carries a later
  ``gave_up`` for that card — the retry decision is already known, so the
  "will retry" line is false;
* failures that share (chat, lane, classification) collapse into ONE notice
  naming the lane and the cards, and the same key stays quiet for
  ``LANE_WINDOW_SECONDS`` afterwards.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable, Optional

LANE_WINDOW_SECONDS = 300
FAILURE_KINDS = frozenset({"crashed", "gave_up"})
_RUN_BOUNDARY_PREFIX = "[hermes-kanban-run-boundary "


def failure_classification(payload: Optional[dict]) -> str:
    """The failing run's last words: the final non-noise line of its log tail.

    The worker log is append-mode across runs, so only the text after the
    last run boundary belongs to THIS failure. Falls back to the dispatcher's
    own error text when no tail was captured.
    """
    payload = payload or {}
    tail = str(payload.get("stderr_tail") or "")
    idx = tail.rfind(_RUN_BOUNDARY_PREFIX)
    if idx >= 0:
        newline = tail.find("\n", idx)
        tail = tail[newline + 1:] if newline >= 0 else ""
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if line and not line.startswith("Warning:"):
            return line[:160]
    return str(payload.get("error") or "").strip()[:160]


def collapse_retry_pairs(events: list) -> list:
    """Drop each ``crashed`` event that a later ``gave_up`` in the batch decides."""
    last_gave_up = max(
        (i for i, ev in enumerate(events) if ev.kind == "gave_up"), default=-1,
    )
    return [
        ev for i, ev in enumerate(events)
        if not (ev.kind == "crashed" and i < last_gave_up)
    ]


def _lane_key(delivery: dict, kind: str, classification: str) -> tuple:
    # ``kind`` is part of the key so a ``gave_up`` (a real state change) is
    # never hidden behind an earlier "will retry" notice for the same cause.
    sub = delivery["sub"]
    task = delivery.get("task")
    return (
        (sub.get("platform") or "").lower(),
        str(sub.get("chat_id") or ""),
        str(sub.get("thread_id") or ""),
        getattr(task, "assignee", None) or "",
        kind,
        classification,
    )


class LaneFailureDedupe:
    """Plans failure notices for one notifier tick; remembers sent lane keys."""

    def __init__(self, window_seconds: float = LANE_WINDOW_SECONDS):
        self.window_seconds = window_seconds
        self._sent: dict[tuple, float] = {}
        # ``solo(kind, home_res, sub)`` true = that event is never folded into a
        # lane notice: it speaks for its own card only (t_16b4b185, a fault on a
        # card the chat does not own goes to that card's agent-inbox item).
        self.solo = None
        # ``passed_over(delivery)``: the events whose line that delivery skips, as (said by an
        # earlier try or notice, given up). Neither can carry a lane's notice. A said one has named
        # its card already; the card of a given-up one is named by the event that carries.
        self.passed_over: Callable[[dict], tuple[set, set]] = lambda _d: (set(), set())
        # ``named(delivery, event id)``: a notice that speaks for that event was sent.
        self.named: Callable[[dict, int], None] = lambda _d, _event_id: None
        self._covers: dict[tuple, list[tuple[dict, int]]] = {}

    def plan(self, deliveries: Iterable[dict], now: Optional[float] = None) -> None:
        """Collapse retry pairs and attach ``failure_directives`` to each delivery.

        ``failure_directives`` maps a failure event id to ``None`` (stay
        silent) or ``{"cards": [...], "classification": str, "lane_key": key}``
        (speak; ``cards`` lists every card the notice covers).
        """
        now = time.time() if now is None else now
        solo = self.solo
        self._sent = {
            k: t for k, t in self._sent.items() if now - t < self.window_seconds
        }
        groups: dict[tuple, list[tuple[dict, Any, bool]]] = {}
        for d in deliveries:
            d["events"] = collapse_retry_pairs(list(d["events"]))
            d["failure_directives"] = {}
            said, given_up = self.passed_over(d)
            for ev in d["events"]:
                if ev.kind not in FAILURE_KINDS:
                    continue
                if (ev.payload or {}).get("stopped_early"):
                    continue  # reproduced no-op: its own needs-input notice
                if ev.id in said:
                    continue
                classification = failure_classification(ev.payload)
                key = _lane_key(d, ev.kind, classification) if classification else None
                if key is not None and solo is not None and solo(ev.kind, d.get("home_res"), d["sub"]):
                    key = None
                if key is None:
                    d["failure_directives"][ev.id] = {
                        "cards": [d["sub"]["task_id"]],
                        "classification": "",
                        "lane_key": None,
                    }
                    continue
                groups.setdefault(key, []).append((d, ev, ev.id not in given_up))
        self._covers = {key: [(d, ev.id) for d, ev, _speaks in members] for key, members in groups.items()}
        for key, members in groups.items():
            for d, ev, _speaks in members:
                d["failure_directives"][ev.id] = None
            carrier = next(((d, ev) for d, ev, speaks in members if speaks), None)
            if key in self._sent or carrier is None:
                continue
            carrier_d, carrier_ev = carrier
            carrier_d["failure_directives"][carrier_ev.id] = {
                "cards": list(dict.fromkeys(d["sub"]["task_id"] for d, _ev, _speaks in members)),
                "classification": key[-1],
                "lane_key": key,
            }

    def pass_on(self, d: dict, event_id: int) -> None:
        """``d`` posts no line for the event (its wake is the delivery): the next card the notice covers carries it."""
        directive = d["failure_directives"].get(event_id)
        members = self._covers.get((directive or {}).get("lane_key"), [])
        at = next((i for i, (owner, covered) in enumerate(members) if owner is d and covered == event_id), None)
        if at is None:
            return
        for heir, covered in members[at + 1:]:
            if covered not in self.passed_over(heir)[1]:
                d["failure_directives"][event_id], heir["failure_directives"][covered] = None, directive
                return

    def mark_sent(self, key: Optional[tuple], now: Optional[float] = None) -> None:
        """A lane notice was actually delivered: open the quiet window, and none of the events it covers speaks
        again, however late its batch is retried."""
        if key is not None:
            self._sent[key] = time.time() if now is None else now
            for d, event_id in self._covers.pop(key, ()):
                self.named(d, event_id)


# A ``timed_out`` run whose error starts ``capped:`` ended on its iteration cap (agent/turn_finalizer.py),
# not on the wall clock. The stored outcome stays ``timed_out``; readable surfaces name the cap by
# reading this text. Rows written before the rewording start "Iteration budget exhausted (".
_CAP_PREFIXES = ("capped:", "Iteration budget exhausted (")
_CAP_TURNS_RE = re.compile(r"\((\d+)/(\d+)\)")


def is_capped_error(text) -> bool:
    """True when a run error says the run stopped at its iteration cap."""
    return str(text or "").lstrip().startswith(_CAP_PREFIXES)


def capped_turns(text) -> Optional[str]:
    """The cap (``max`` of ``(used/max)``) named in a capped error, else None."""
    if not is_capped_error(text):
        return None
    m = _CAP_TURNS_RE.search(str(text))
    return m.group(2) if m else None


def format_timed_out_notice(
    payload,
    *,
    task_id: str,
    board_tag: str,
    tag: str,
) -> str:
    """Render a ``timed_out`` run event truthfully.

    Two different things end a run with ``timed_out``: the wall-clock
    ``max_runtime_seconds`` guard (payload carries ``limit_seconds``) and the
    per-run iteration cap (``agent.max_turns``; ``is_capped_error`` on the payload
    ``error``). The old line printed ``max_runtime=0s`` for
    the second case, which reads as a broken timer and paged the operator for a
    non-event. Name the cap, say the work is kept (the worker pushes before the
    cap; the retry resumes from its branch), and say what happens next.
    """
    payload = payload or {}
    error = str(payload.get("error") or "")
    retry = str(payload.get("retry_status") or "")
    nxt = f"; back to {retry}, dispatcher retries" if retry else "; will retry"
    if is_capped_error(error):
        turns = capped_turns(error)
        cap = f" ({turns} turns)" if turns else ""
        # A capped run counts toward the consecutive-failure limit; past it the card blocks.
        back = f"back to {retry}, " if retry else ""
        return (
            f"⏱ {board_tag}{tag}Kanban {task_id} hit its iteration cap"
            f"{cap}; work on its branch is kept; {back}"
            "the dispatcher retries it until the consecutive-failure limit is reached"
        )
    limit = 0
    try:
        limit = int(payload.get("limit_seconds") or 0)
    except (TypeError, ValueError):
        pass
    if limit > 0:
        return f"⏱ {board_tag}{tag}Kanban {task_id} exceeded max_runtime ({limit}s){nxt}"
    tail = f": {error[:120]}" if error else ""
    return f"⏱ {board_tag}{tag}Kanban {task_id} timed out{tail}{nxt}"


def format_liveness_line(liveness: Optional[dict]) -> str:
    """One line of the evidence the crash sweep acted on (``liveness`` payload block).

    ``""`` when the event carries none (older dispatcher, non-crash path).
    """
    if not isinstance(liveness, dict) or not liveness:
        return ""

    def _yn(value) -> str:
        return "?" if value is None else ("yes" if value else "no")

    def _pair(rec, live) -> str:
        return f"{'-' if rec is None else rec} vs {'-' if live is None else live}"

    return (
        f"liveness: {liveness.get('decision') or '?'}"
        f" · pid_exists={_yn(liveness.get('pid_exists'))}"
        f" · fingerprint {_pair(liveness.get('fingerprint_recorded'), liveness.get('fingerprint_live'))}"
        f" · start_token {_pair(liveness.get('start_token_recorded'), liveness.get('start_token_live'))}"
        f" · argv_names_task={_yn(liveness.get('argv_names_task'))}"
    )


def format_failure_notice(
    kind: str,
    payload: Optional[dict],
    *,
    task_id: str,
    board_tag: str,
    tag: str,
    assignee: str,
    directive: dict,
) -> str:
    """Render the one message a planned failure directive speaks."""
    payload = payload or {}
    classification = directive.get("classification") or ""
    cards = directive.get("cards") or [task_id]
    evidence = format_liveness_line(payload.get("liveness"))
    if len(cards) > 1:
        lane = assignee or "unassigned"
        shown = ", ".join(cards[:8]) + (f" (+{len(cards) - 8} more)" if len(cards) > 8 else "")
        msg = (
            f"✖ {board_tag}{lane}: {classification} — "
            f"{len(cards)} cards failing: {shown}"
        )
        # The carrier's evidence, named: the others share the cause, not the readings.
        return f"{msg}\n{task_id} {evidence}" if evidence else msg
    suffix = f": {classification}" if classification else ""
    if kind == "gave_up":
        failures = payload.get("failures")
        count = f"{int(failures)} " if isinstance(failures, int) and failures > 0 else "repeated "
        error = payload.get("error")
        if is_capped_error(error):
            # A run that ended on its cap and tripped the failure limit is not a spawn failure.
            turns = capped_turns(error)
            cap = f" ({turns} turns)" if turns else ""
            msg = (
                f"✖ {board_tag}{tag}Kanban {task_id} gave up after {count}failed runs; "
                f"the last one stopped at its iteration cap{cap}; no further automatic retry"
            )
        else:
            msg = f"✖ {board_tag}{tag}Kanban {task_id} gave up after {count}spawn failures{suffix}"
    else:
        msg = (
            f"✖ {board_tag}{tag}Kanban {task_id} worker crashed (pid gone); "
            f"dispatcher will retry{suffix}"
        )
    return f"{msg}\n{evidence}" if evidence else msg
