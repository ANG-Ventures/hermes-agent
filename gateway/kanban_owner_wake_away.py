"""The owner-wake scan when the board is on another computer: how its home reads a board row by row
(:class:`_RowByRow`), and how a gateway asks that home instead of reading the copy left here (:func:`_scan_boards`).
Also how a gateway takes over its own state file (:func:`restore_file`) and the board's copy of the scan state
(:func:`restore_checkpoint`).
Split from ``gateway.kanban_owner_wake`` (its size); what it needs from there is imported where it is used, because
that module imports this one."""
from __future__ import annotations

import copy
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

from gateway.kanban_home_link import home_link
from gateway.kanban_owner_wake_rows import log_declined

if TYPE_CHECKING:
    from gateway.kanban_owner_wake import PrHealthFn, WakeState, _Board

logger = logging.getLogger("gateway.kanban_owner_wake")


class _RowByRow:
    """How :func:`home_scan` reads a board: each event row by itself, within a time limit. A row that cannot be read,
    sent or classified costs that row: it is named in ``left`` (``kanban_watchers_notifier.BoardsLeftOut``), the
    cursor goes past it, and it is read again on every scan until it can be (:func:`owed_ids`), so the other cards of
    its board are not held up and its own wake is late, not lost. The scan on this computer reads the rows a home
    left owed the same way. At ``until`` the scan stops where it is: the cursors it reached are its answer and the
    next scan goes on from them, and from the owed row it read last (``state.resume``)."""

    def __init__(self, left: Any, until: Optional[float], gives_up: bool = False) -> None:
        self.left, self.until, self.boards_left = left, until, 1
        self.assess = False     # a helper of the asking gateway may assess a block (:func:`home_scan`)
        # The scan on this computer has nobody to name a row to: after ``ROW_RETRY_LIMIT`` failed reads it skips an
        # owed row, loudly, as it skips a new one. The scan a gateway asks its board's home for keeps and names it.
        self.gives_up = gives_up

    def share(self) -> Optional[float]:
        """When the board that starts now stops: its equal part of the time that is left, so one slow board does
        not take the others' part."""
        if self.until is None:
            return None
        part = (self.until - time.monotonic()) / max(1, self.boards_left)
        self.boards_left -= 1
        return time.monotonic() + max(0.0, part)

    @staticmethod
    def owed_next(state: Any, slug: str) -> list:
        """The board's owed rows in the order this scan reads them: after the one the last scan stopped at."""
        from gateway.kanban_owner_wake import owed_ids
        ids, after = owed_ids(state, slug), state.resume.get(slug)
        if not ids:
            state.resume.pop(slug, None)
            state.resume.pop(f"{slug}|owed first", None)
        return ids if after is None else [i for i in ids if i > after] + [i for i in ids if i <= after]

    @staticmethod
    def in_turn(state: Any, slug: str, fresh: Iterable, again: Iterable):
        """One new row, one owed row, and so on until both are read or the time is up. The scan that ends on a new
        row leaves word (``state.resume``) for the next one to start with an owed row: when one row takes the
        board's whole part at every scan, the two kinds still take turns."""
        key = f"{slug}|owed first"
        new, old = iter(fresh), iter(again)
        turn, last = [old, new] if state.resume.pop(key, None) else [new, old], None
        while turn:
            for rows in list(turn):
                row = next(rows, None)
                if row is None:
                    turn.remove(rows)
                    continue
                last = rows
                yield row
        if last is new:
            state.resume[key] = True

    def rows(self, state: Any, slug: str, stop: Optional[float], source: Iterable, owed: bool = False):
        """The rows of ``source`` (``kanban_db_notify.rows_one_by_one``) that can be read and sent, until ``stop``.
        One that cannot is noted and passed over; one that is gone (its card was deleted) ends its retries.
        ``owed``: these are the rows of :meth:`owed_next`, and where they stop is where the next scan starts."""
        last = None
        for event_id, r in source:
            if stop is not None and time.monotonic() >= stop:
                if owed and last is not None:
                    state.resume[slug] = last
                return
            last = event_id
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
        if owed:
            state.resume.pop(slug, None)    # all read: the next scan starts at the first again

    def failed(self, state: Any, slug: str, event_id: int, exc: Exception) -> None:
        from gateway.kanban_owner_wake import ROW_RETRY_LIMIT, PrHealthUnknown
        fkey = f"{slug}|{event_id}"
        state.row_failures[fkey] = state.row_failures.get(fkey, 0) + 1
        state.cursors[slug] = max(state.cursors[slug], event_id)
        if self.gives_up and state.row_failures[fkey] >= ROW_RETRY_LIMIT:
            logger.warning("kanban owner-wake: event %s on %s failed %d times (%s); skipping it",
                           event_id, slug, state.row_failures.pop(fkey), exc)
            return
        # A PR GitHub does not answer for is not a bad row yet: it is read again, and named when it stays unknown.
        if not isinstance(exc, PrHealthUnknown) or state.row_failures[fkey] >= ROW_RETRY_LIMIT:
            self.left.note(slug, exc, f"event {event_id}")


def _lost_its_file(kb: Any, state: Any, slug: str, path: Path, each: Optional[_RowByRow]) -> bool:
    """Whether the board has no database file and so nothing to read. On the board's home (``each``) a listed board
    without its file is one that cannot be opened, the default board too, and that raises: it is named and the
    time it was first seen is kept."""
    if path.exists():
        return False
    if each is None:
        return True
    raise FileNotFoundError(f"no database at {path}")


def _mark_held_away(state: WakeState) -> None:
    """Every wake held now was held while the board was on another computer: it never ages out (``_Board.keeps``)."""
    for card in state.pending.values():
        for item in card.get("items") or []:
            item["held_away"] = True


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
        log_declined(runner, state)
        return ow._Board()
    home_link(runner).held = _held(state)
    _mark_held_away(state)
    if pointer.state == MOVING:     # nobody is asked during a move, and that is no silence
        return None
    from gateway.kanban_boomerang_wake import enabled
    from hermes_cli.kanban_board_home import rows_on
    helpers = rows_on() and enabled()
    try:    # not sent to a home that let this tick's notifier run into its time limit: one wait a tick, not one each
        got = _ask_home("notify-owner-scan", pointer, now=now, state={
            **{name: getattr(state, name) for name in _SCAN_STATE}, "record": RECORD, "within": NOTIFY_S * _SCAN_PART,
            "assess": helpers})
    except KanbanBoardAway as exc:
        logger.debug("kanban owner-wake: the board's home did not answer the scan: %s", exc)
        home_link(runner).scanned(pointer, {"": str(exc)})
        return None
    if got.get("record") != RECORD:     # its cursors may be past rows it kept no record of: nothing of it is taken
        home_link(runner).scanned(pointer, {"": "board left out: home older than gateway"})
        return None
    home_link(runner).scanned(pointer, got.get("left_out") or {})
    if got.get("owed_wakes"):       # a home on older code says it to the notifier only
        home_link(runner).said_mode(pointer, got["owed_wakes"])
    state.declined = list(got.get("declined") or ())    # a home on older code does not say
    log_declined(runner, state)
    state.cursors = {str(k): int(v) for k, v in got["cursors"].items()}
    state.comment_floor = {str(k): int(v) for k, v in got["comment_floor"].items()}
    state.row_failures = {str(k): int(v) for k, v in got["row_failures"].items()}
    state.pending = dict(got["pending"])
    state.unread = {str(k): float(v) for k, v in got["unread"].items()}
    state.resume = dict(got["resume"])
    _mark_held_away(state)      # what this scan queued is held away too
    return ow._Board(got["cards"], helpers and got.get("owed_wakes") == "on")


# The part of the asker's time limit the scan on the home may use: the rest is for ssh, the start of the process
# that answers, and the read of each held card after the scan.
_SCAN_PART = 0.5
_READ_UNTIL = 1.5   # the held cards are read until this many times the scan's part: three quarters of the limit
_SCAN_STATE = ("cursors", "comment_floor", "row_failures", "moves_woken", "pending", "unread", "resume")
# What a gateway and a board's home must both know to exchange that state: a cursor may be past a row that is owed
# (``row_failures``), a board may be seen and not read (``unread``), a scan starts after ``resume``. A side that
# does not say this number cannot keep those, and gets no cursor from one that does.
RECORD = 2


def home_scan(state: dict, now: float) -> dict:
    """On the board's home: :func:`scan` for a gateway on another computer. ``state`` is that gateway's
    ``WakeState`` as far as the scan reads and writes it; the answer is the same after the scan, and ``cards``: what
    :func:`read_card` says now for each card held in it (a card that is gone: None; one that cannot be read: no
    entry), and ``owed_wakes``: this home's switch. The copy of the board on the gateway's computer knows nothing made since the move, so nothing of a card
    is read there. A block that only a boomerang-wake child would assess is queued when the asking gateway starts such
    children (``state["assess"]``) and their claims are rows here.

    ``left_out``: ``{board or unit: why}`` (``kanban_watchers_notifier.BoardsLeftOut``). The scan reads row by row
    (:class:`_RowByRow`): an event row that cannot be read costs that row, a held card that cannot be read now costs
    that card, a board that will not open (or has lost its file) costs that board and none of its cards is read,
    and each is named. A board not read yet is in ``unread``
    with the time it was first seen: its first cursor looks back from there, whenever it is first read.
    ``state["within"]`` (seconds) is what the asker gives the scan: it stops there and answers with the cursors it
    reached. The held cards are read after the one the last scan stopped at (``resume``), for the same reason as
    the owed rows. A gateway that does not send ``record`` (:data:`RECORD`) is older than this home: it gets its
    state back as it came and ``left_out`` says so."""
    from types import SimpleNamespace
    from typing import cast

    from gateway.kanban_owner_wake import WakeState, default_pr_health, read_card, scan
    from gateway.kanban_watchers_notifier import BoardsLeftOut
    from hermes_cli import kanban_db as kb, record_switch

    if state.get("record") != RECORD:
        return {**state, "cards": {}, "left_out": {"": "board left out: gateway older than home"}}
    within = state.get("within")
    held = SimpleNamespace(**{name: dict(state.get(name) or {}) for name in _SCAN_STATE}, declined=[])   # and this list
    boards = BoardsLeftOut()
    began = time.monotonic()
    each = _RowByRow(boards, None if within is None else began + within)
    each.assess = state.get("assess") is True and record_switch.mode("owed_wakes") == "on"
    scan(cast(WakeState, held), now, default_pr_health(), each=each)      # scan touches _SCAN_STATE only
    cards: dict = {}
    after, last = held.resume.pop("|card", None), None
    keys = sorted(held.pending)
    for key in keys if after is None else [k for k in keys if k > after] + [k for k in keys if k <= after]:
        card = held.pending[key]
        if card["board"] in boards.left_out:    # the board cannot be read: each read would wait for it again
            continue
        with boards.only(card["board"], f"card {card['task_id']}"):  # the gateway holds its events and asks again
            if within is not None and time.monotonic() >= began + within * _READ_UNTIL:
                if last is not None:
                    held.resume.setdefault("|card", last)
                raise TimeoutError("not read in the time the asking gateway gives")
            last = key
            now_card = read_card(kb, card["board"], card["task_id"])
            json.dumps(now_card)
            cards[key] = now_card
    return {**{name: getattr(held, name) for name in _SCAN_STATE}, "cards": cards, "left_out": boards.left_out,
            "record": RECORD, "owed_wakes": record_switch.mode("owed_wakes"), "declined": held.declined}


# What loses a wake when it is gone: the held wakes, and the positions that say what was read. Not ``comment_floor``:
# it is made again from the position (:func:`_floor_from_position`).
_HELD = frozenset({"cursors", "pending"})


def _whole_cards(pending: dict) -> dict:
    """*pending* without the cards and events that lack what a tick reads of each: one such card would end the tick
    for every other card."""
    whole = {}
    for key, card in pending.items():
        if (isinstance(card, dict) and isinstance(card.get("items"), list)
                and all(isinstance(card.get(name), str) for name in ("board", "task_id"))):
            # ``type``: JSON ``true`` is an ``int`` too, and the same dictionary key as event 1 (:func:`_both_held`).
            items = [i for i in card["items"] if isinstance(i, dict) and type(i.get("event_id")) is int
                     and all(isinstance(i.get(name), str) for name in ("kind", "trigger"))]
            if items or not card["items"]:
                whole[key] = {**card, "items": items}
    return whole


def _both_held(under: dict, over: dict) -> dict:
    """The held cards of two copies. Of a card in both, the events of both; *over* counts for an event in both."""
    held = {**under, **over}
    for key in under.keys() & over.keys():
        items = {i["event_id"]: i for card in (under[key], over[key]) for i in card["items"]}
        held[key] = {**over[key], "items": [items[event_id] for event_id in sorted(items)]}
    return held


def _readable(state: WakeState, saved: dict) -> tuple[dict, set[str]]:
    """The parts of *saved* that can be read, and the names of the others. ``pending`` and ``comment_floor`` can be in
    both: the cards, or the boards' floors, that can be read are kept, and the part is named for the others."""
    # An empty list would read as "nothing held" and replace the held wakes without an error.
    bad = {part for part in ("cursors", "reached", "owed", "pending") if not isinstance(saved.get(part, {}), dict)}
    for part in saved.keys() - bad:
        try:
            copy.copy(state)._restore({part: saved[part]})
            if part == "owed":      # ``owed_ids`` reads the keys, and only of a board that has a cursor
                [int(key.partition("|")[2]) for key in saved[part]]
        except (ValueError, TypeError, AttributeError, OverflowError):
            bad.add(part)
    good = {part: value for part, value in saved.items() if part not in bad}
    if isinstance(good.get("pending"), dict):
        whole = _whole_cards(good["pending"])
        if whole != good["pending"]:
            good["pending"] = whole
            bad.add("pending")
    floors = saved.get("comment_floor", {})
    # ``type``: ``int()`` would make event 42 of 42.5, and the scan would skip the comment that has that number.
    whole_floors = {slug: v for slug, v in floors.items() if type(v) is int} if isinstance(floors, dict) else {}
    if whole_floors != floors:
        good["comment_floor"] = whole_floors
        bad.add("comment_floor")
    if bad and (bad & {"owed", "pending"} or not {"owed", "pending"} <= good.keys()):
        good.pop("reached", None)   # it is past the rows in ``owed`` and ``pending``, which would be lost without them
    return good, bad


def _floor_from_position(state: WakeState) -> None:
    """For each board whose ``comment_floor`` cannot be read: no comment after the board's position, or after a row
    still owed, is history. Without a floor the scan would take the newest event for it and skip the comments not read
    yet. A floor that can be read stays: it can be ahead of the position, and the comments up to it are history."""
    for slug, position in json.loads(state._serialize())["cursors"].items():
        state.comment_floor.setdefault(slug, position)


def restore_file(state: WakeState, saved: Any) -> None:
    """Take over the state file. A part that cannot be read costs that part, not every owner wake until someone repairs
    the file. When it is one that holds wakes or positions (``_HELD``), the file does not count as read, so the
    board's copy is taken before it (:func:`restore_checkpoint`)."""
    if not isinstance(saved, dict):
        return
    good, bad = _readable(state, saved)
    state._restore(good)
    if "comment_floor" in bad:
        _floor_from_position(state)
    if bad:
        logger.warning("owner-wake state %s: cannot read %s; kept the rest, %d held cards",
                       state.path, sorted(bad), len(state.pending))
        if bad & _HELD:
            state._persisted = None


def restore_checkpoint(state: WakeState, saved: dict) -> None:
    """Take over *saved*, the board's copy of the scan state. Raises, with *state* as it was, when a part cannot be read
    and there is a state file: the file's older position reads those events again. A ``comment_floor`` alone is no
    reason to: it is made again from the position, and the wakes *saved* holds may be nowhere else. Without a file
    nothing else has the other parts, so those are taken, and *state* keeps what it has of the unreadable ones. The
    held wakes and the position belong together: when *saved* lacks one of them, the older position of the two counts
    and what either holds is kept. A wake can then come twice, and none is lost."""
    good, bad = _readable(state, saved)
    if bad - {"comment_floor"} and state._persisted is not None:
        raise ValueError(f"owner checkpoint: cannot read {sorted(bad)}")
    mine = json.loads(state._serialize())
    if bad & {"cursors", "pending"}:
        good.pop("reached", None)
        places = (mine["cursors"], good.get("cursors", {}))
        good["cursors"] = {slug: min(int(p[slug]) for p in places if slug in p) for slug in {**places[0], **places[1]}}
        held = (good.get("pending", {}), mine["pending"])
        good["pending"] = _both_held(*(held if mine["cursors"] else held[::-1]))
    # Not its ``owed`` and ``reached``: they belong to its own position.
    state._restore({**{part: mine[part] for part in bad - {"owed", "reached"} if part in mine}, **good})
    if "comment_floor" in bad:
        _floor_from_position(state)
    if bad:
        logger.warning("owner checkpoint partly unreadable (%s): kept %d held cards",
                       sorted(bad), len(state.pending))
