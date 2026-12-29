"""The owner-wake scan when the board is on another computer: how its home reads a board row by row
(:class:`_RowByRow`), and how a gateway asks that home instead of reading the copy left here (:func:`_scan_boards`).
Split from ``gateway.kanban_owner_wake`` (its size); what it needs from there is imported where it is used, because
that module imports this one."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

from gateway.kanban_home_link import home_link

if TYPE_CHECKING:
    from gateway.kanban_owner_wake import PrHealthFn, WakeState, _Board

logger = logging.getLogger("gateway.kanban_owner_wake")


class _RowByRow:
    """How :func:`home_scan` reads a board: each event row by itself, within a time limit. A row that cannot be read,
    sent or classified costs that row: it is named in ``left`` (``kanban_watchers_notifier.BoardsLeftOut``), the
    cursor goes past it, and it is read again on every scan until it can be (:func:`owed_ids`), so the other cards of
    its board are not held up and its own wake is late, not lost. The scan on this computer reads the rows a home
    left owed the same way. At ``until`` the scan stops where it is: the cursors it reached are its answer and the
    next scan goes on from them."""

    def __init__(self, left: Any, until: Optional[float]) -> None:
        self.left, self.until, self.boards_left = left, until, 1

    def share(self) -> Optional[float]:
        """When the board that starts now stops: its equal part of the time that is left, so one slow board does
        not take the others' part."""
        if self.until is None:
            return None
        part = (self.until - time.monotonic()) / max(1, self.boards_left)
        self.boards_left -= 1
        return time.monotonic() + max(0.0, part)

    def rows(self, state: Any, slug: str, stop: Optional[float], source: Iterable):
        """The rows of ``source`` (``kanban_db_notify.rows_one_by_one``) that can be read and sent, until ``stop``.
        One that cannot is noted and passed over; one that is gone (its card was deleted) ends its retries."""
        for event_id, r in source:
            if stop is not None and time.monotonic() >= stop:
                return
            if r is None:
                state.row_failures.pop(f"{slug}|{event_id}", None)
                state.cursors[slug] = max(state.cursors[slug], event_id)
                continue
            try:
                if isinstance(r, Exception):
                    raise r
                json.dumps(dict(r))     # a value that cannot be sent (a BLOB where text belongs)
            except Exception as exc:  # health: allow BLE001 -- a row that cannot be read or sent costs that row only
                self.failed(state, slug, event_id, exc)
                continue
            yield r

    def failed(self, state: Any, slug: str, event_id: int, exc: Exception) -> None:
        from gateway.kanban_owner_wake import ROW_RETRY_LIMIT, PrHealthUnknown
        fkey = f"{slug}|{event_id}"
        state.row_failures[fkey] = state.row_failures.get(fkey, 0) + 1
        state.cursors[slug] = max(state.cursors[slug], event_id)
        # A PR GitHub does not answer for is not a bad row yet: it is read again, and named when it stays unknown.
        if not isinstance(exc, PrHealthUnknown) or state.row_failures[fkey] >= ROW_RETRY_LIMIT:
            self.left.note(slug, exc, f"event {event_id}")


def _lost_its_file(kb: Any, state: Any, slug: str, path: Path, each: Optional[_RowByRow]) -> bool:
    """Whether the board has no database file and so nothing to read. On the board's home (``each``) a listed board
    without its file is one that cannot be opened (the default board is always listed: only when it was read
    before), and that raises."""
    if path.exists():
        return False
    if each is None or (slug == kb.DEFAULT_BOARD and slug not in state.cursors):
        return True
    raise FileNotFoundError(f"no database at {path}")


def _held(state: WakeState) -> str:
    """What this gateway holds for its owners, for the page about a home that does not deliver it."""
    cards = sorted({str(card.get("task_id")) for card in state.pending.values()})
    events = sum(len(card.get("items") or []) for card in state.pending.values())
    if not cards:
        return ""
    return (f"{events} owner wake event(s) of {len(cards)} card(s) ({', '.join(cards[:8])}"
            f"{', ...' if len(cards) > 8 else ''})")


def _scan_boards(state: WakeState, now: float, pr_health: Optional[PrHealthFn], default_health: bool,
                 runner: Any) -> Optional[_Board]:
    """:func:`scan` where the board is: here, or on its home (:func:`home_scan`). None when the board cannot be
    read this tick (its home did not answer, the board is moving, or the pointer file is not one): then nothing is
    queued or delivered, and nothing held is dropped. The gateway's ``kanban_home_link.HomeLink`` is told what the
    home did not scan: it logs and pages a scan that stays out, as it does for a silent home."""
    from gateway import kanban_owner_wake as ow
    from gateway.kanban_watchers_notifier import _ask_home
    from hermes_cli.kanban_coordinator import MOVING, NOTIFY_S, KanbanBoardAway, away

    try:
        pointer = away()
    except (OSError, ValueError):   # the dispatcher says so and pages (kanban_pointer_fault)
        return None
    if pointer is None:
        ow.scan(state, now, ow.default_pr_health() if pr_health is None and default_health else pr_health)
        return ow._Board()
    home_link(runner).held = _held(state)
    for card in state.pending.values():
        for item in card.get("items") or []:
            item["held_away"] = True    # _Board.keeps
    if pointer.state == MOVING:     # nobody is asked during a move, and that is no silence
        return None
    try:    # not sent to a home that let this tick's notifier run into its time limit: one wait a tick, not one each
        got = _ask_home("notify-owner-scan", pointer, state={name: getattr(state, name) for name in ow._SCAN_STATE},
                        now=now, within=NOTIFY_S * ow._SCAN_PART)
    except KanbanBoardAway as exc:
        logger.debug("kanban owner-wake: the board's home did not answer the scan: %s", exc)
        home_link(runner).scanned(pointer, {"": str(exc)})
        return None
    home_link(runner).scanned(pointer, got.get("left_out") or {})
    state.cursors = {str(k): int(v) for k, v in got["cursors"].items()}
    state.comment_floor = {str(k): int(v) for k, v in got["comment_floor"].items()}
    state.row_failures = {str(k): int(v) for k, v in got["row_failures"].items()}
    state.pending = dict(got["pending"])
    state.unread = {str(k): float(v) for k, v in got["unread"].items()}
    return ow._Board(got["cards"])
