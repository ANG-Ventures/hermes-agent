"""How long the home of a board on another computer has not answered this gateway's notifier (t_15b94012).

With the board away (``hermes_cli.kanban_coordinator``) every notifier tick asks its home over ssh. A tick the home
does not answer delivers nothing and loses nothing: what the home claimed for this gateway is an ``open_claim`` the
next answered tick takes over (``gateway.kanban_watchers_notifier``). The silence itself must not go unseen: after
:data:`MISSES_FAULT` ticks in a row it is one error line, after :data:`SILENT_PAGE_S` one page, and one line names
the home when it answers again.

A home that answers may still leave one board out of its answer (it will not open, a row does not decode): the answer
names it, and that board's silence is reported the same way, per board. So is the owner-wake scan the home runs for
this gateway (``gateway.kanban_owner_wake.home_scan``): it is another call, and the notifier's answers say nothing
about it. A board that is moving is not silent: only a move that lasts longer than :data:`MOVING_PAGE_S` is paged,
and every silence counted before it ends with it.

A gateway's own stores can be silent too: a wake whose chat cannot be looked up while state.db's routing index or the
conversation store cannot be read is held, for as long as that lasts. :class:`HeldWakes` says so, one for each of the two,
on the same clock and with the same page.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

# One miss is a blip and stays at debug.
MISSES_FAULT = 3
SILENT_PAGE_S = 300.0       # a home, or one board on it, silent this long is paged, once per silence
MOVING_PAGE_S = 3600.0      # one step of a move may take this long (``kanban_coordinator.STEP_S``)
_PRODUCER = "kanban-notifier"
_UNIT = ": "                # in a ``left_out`` key, between a board and the one unit of it that is left out


def unit_key(board: str, unit: str) -> str:
    """The ``left_out`` key of one unit of a board (a card's subscription, an event row): the board is still
    answered, and the silence that is counted and paged is that unit's."""
    return f"{board}{_UNIT}{unit}"


class _Silence:
    """One run of ticks without an answer: from the home, or about one board."""

    def __init__(self) -> None:
        self.ticks, self.since, self.paged = 0, time.monotonic(), False

    def page_due(self, after_s: float) -> bool:
        """True once, when the silence has lasted ``after_s``."""
        if self.paged or time.monotonic() - self.since < after_s:
            return False
        self.paged = True
        return True


def _start_page(*page: Any) -> None:
    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(_page, args=page, name="kanban-home-silent-page").start()


class HomeLink:
    """One per gateway process; the notifier's collector and the owner-wake scan after it call it, never at once."""

    def __init__(self) -> None:
        self.misses = 0
        self.silent_since: Optional[float] = None
        self.paged = False
        self.boards: dict[str, _Silence] = {}       # the boards the home leaves out of its answers
        self.scans: dict[str, _Silence] = {}        # the boards its owner-wake scan leaves out; "": all of them
        self.move: Optional[_Silence] = None
        self.wake_mode: Optional[str] = None        # ``records.owed_wakes``, as a home last answered
        self._mode_from: Optional[tuple] = None     # the home and epoch that answered it
        self.held = ""      # the owner wakes this gateway holds for the board, as its last owner-wake tick counted

    def said_mode(self, pointer: Any, mode: str) -> None:
        self.wake_mode, self._mode_from = mode, (pointer.home, pointer.epoch)

    def mode_at(self, pointer: Any) -> Optional[str]:
        """``records.owed_wakes`` of the home *pointer* names. None: that home has not answered since the board
        came to it, and what another home said does not count."""
        return self.wake_mode if self._mode_from == (pointer.home, pointer.epoch) else None

    def missed(self, pointer: Any, exc: Exception) -> None:
        """A tick the home did not answer."""
        self.misses += 1
        self.move = None
        if self.silent_since is None:
            self.silent_since = time.monotonic()
        home = pointer.home or "(unnamed)"
        if self.misses == MISSES_FAULT:
            logger.error("kanban notifier: the board's home %s has not answered %d ticks in a row; notifications "
                         "and wakes for cards on it are not delivered until it does: %s", home, self.misses, exc)
        else:
            logger.debug("kanban notifier: the board's home did not answer: %s", exc)
        if not self.paged and time.monotonic() - self.silent_since >= SILENT_PAGE_S:
            self.paged = True
            _start_page(home, int(time.monotonic() - self.silent_since), str(exc), "", False, False, self.held)

    def answered(self, pointer: Any, left_out: Optional[dict] = None) -> None:
        """A tick the home answered. ``left_out``: ``{board: why}`` for the boards its answer does not cover."""
        home = pointer.home or "(unnamed)"
        if self.misses >= MISSES_FAULT:
            logger.warning("kanban notifier: the board's home %s answers again after %d missed ticks", home, self.misses)
        self.misses, self.silent_since, self.paged, self.move = 0, None, False, None
        self._left_out(self.boards, left_out or {}, home, "answer")

    def scanned(self, pointer: Any, left_out: dict) -> None:
        """A tick of the owner-wake scan on the home. ``left_out`` as in :meth:`answered`; ``{"": why}``: the home
        did not answer the scan. A home the notifier counts as silent is not counted a second time."""
        if not self.misses:
            self._left_out(self.scans, left_out, pointer.home or "(unnamed)", "owner-wake scan")

    def _left_out(self, silences: dict, left_out: dict, home: str, what: str) -> None:
        for board in [b for b in silences if b not in left_out]:
            if silences.pop(board).ticks >= MISSES_FAULT:
                logger.warning("kanban notifier: %s on %s is in the home's %s again", _named(board), home, what)
        for board, why in left_out.items():
            silence = silences.setdefault(board, _Silence())
            silence.ticks += 1
            if silence.ticks == MISSES_FAULT:
                logger.error("kanban notifier: the board's home %s has left %s out of %d %ss in a row; %s until it is "
                             "repaired: %s", home, _named(board), silence.ticks, what,
                             "it alone is skipped, the other cards of its board are delivered," if _UNIT in board
                             else "notifications and wakes for cards on that board are not delivered", why)
            else:
                logger.debug("kanban notifier: the board's home left %s out of its %s: %s", _named(board), what, why)
            if silence.page_due(SILENT_PAGE_S):
                # One page for the rows of one board: the error line above names each of them.
                rows = [key for key in left_out if _UNIT in board and key.startswith(board.split(_UNIT)[0] + _UNIT)]
                if any(key != board and silences[key].paged for key in rows if key in silences):
                    continue
                more = f" ({len(rows) - 1} more row(s) of this board are left out too)" if len(rows) > 1 else ""
                _start_page(home, int(time.monotonic() - silence.since), str(why) + more, board, False,
                            silences is self.scans, self.held)

    def moving(self, pointer: Any) -> None:
        """A tick during a move: nobody is asked, and that is no silence until the move takes too long."""
        self.misses, self.silent_since, self.paged = 0, None, False
        self.boards.clear()
        self.scans.clear()
        if self.move is None:
            self.move = _Silence()
            logger.info("kanban notifier: the board is moving to %s; notifications wait until it has arrived",
                        pointer.home or "another computer")
        if self.move.page_due(MOVING_PAGE_S):
            _start_page(pointer.home or "(unnamed)", int(time.monotonic() - self.move.since), pointer.line(), "", True,
                        False, self.held)


def wake_mode(runner: Any) -> tuple[str, bool]:
    """``(mode, known)`` of ``records.owed_wakes`` where the board is. Not known: the board is away and its home has
    not answered since the board came to it or this gateway started, or the pointer to it cannot be read."""
    from hermes_cli import kanban_coordinator, record_switch

    here = record_switch.mode("owed_wakes")
    link = home_link(runner)
    try:
        pointer = kanban_coordinator.away()
    except (OSError, ValueError):
        return link.wake_mode or here, False
    if pointer is None:
        return here, True
    mode = link.mode_at(pointer)
    return mode or here, mode is not None


ROUTES, CHATS = "routing index", "conversation store"


class HeldWakes:
    """The wakes held because *store* cannot be read: one episode, however many wakes and ticks."""

    def __init__(self, store: str) -> None:
        self.store = store
        self.silence: Optional[_Silence] = None
        self.held = 0           # in this tick
        self.said_at = float("-inf")

    def hold(self) -> None:
        self.held += 1
        if self.silence is None:
            self.silence = _Silence()

    def ticked(self, path: Any, unread: bool) -> None:
        """The end of a tick of an open episode. *path*: the file of the store."""
        held, self.held = self.held, 0
        silence, now = self.silence, time.monotonic()
        if silence is None:
            return
        if not unread:
            self.silence = None
            if silence.ticks:
                logger.warning("kanban wake: the %s in %s is read again after %ds; the held wakes are sent",
                               self.store, path, now - silence.since)
            return
        if not held:            # each of them waits for another reason now, or has ended
            return
        if not silence.ticks or now - self.said_at >= SILENT_PAGE_S:
            self.said_at = now
            logger.warning("kanban wake: %d wake(s) held, the %s in %s cannot be read; they are sent when it can",
                           held, self.store, path)
        silence.ticks += 1
        if silence.page_due(SILENT_PAGE_S):
            from agent.memory_provider import spawn_context_thread
            spawn_context_thread(_send_page, args=(_held_message(held, self.store, path, int(now - silence.since)),
                                                   f"unread {self.store}"), name="kanban-held-wakes-page").start()


def held_wakes(runner: Any, store: str) -> HeldWakes:
    """*store*: :data:`ROUTES` or :data:`CHATS`."""
    held = getattr(runner, "_kanban_held_wakes", None)
    if held is None:
        held = runner._kanban_held_wakes = {name: HeldWakes(name) for name in (ROUTES, CHATS)}
    return held[store]


def held_unread(runner: Any, exc: Exception) -> bool:
    """Whether *exc* is the fault of one of the two stores. If so the wake it stopped is counted as held, which
    :meth:`HeldWakes.ticked` reports once for all of them; the caller logs nothing and tries again."""
    from gateway.wake import StoredRouteUnread
    from hermes_cli.conversations import ConversationStoreUnavailable

    for fault, store in ((StoredRouteUnread, ROUTES), (ConversationStoreUnavailable, CHATS)):
        if isinstance(exc, fault) or isinstance(exc.__cause__, fault):
            held_wakes(runner, store).hold()
            return True
    return False


def _held_message(held: int, store: str, path: Any, seconds: int) -> str:
    return (f"🛑 **Kanban notifier** · {held} wake(s) held for {seconds // 60} min: the {store} in `{path}` "
            "cannot be read\n"
            "Without it this gateway cannot tell which chat a wake belongs to, so it sends none of them to an older "
            "address. They are kept, also over a restart, and sent when it can be read. Check that the file "
            "opens and is not damaged; the gateway's log names the fault.")


def _named(key: str) -> str:
    """A ``left_out`` key in a log line: ``board sick``, or ``board sick: card t_1``."""
    return f"board {key or '(all)'}"


def home_link(runner: Any) -> HomeLink:
    link = getattr(runner, "_kanban_home_link", None)
    if link is None:
        link = runner._kanban_home_link = HomeLink()
    return link


def _message(home: str, seconds: int, fault: str, board: str = "", moving: bool = False, scan: bool = False,
             held: str = "") -> str:
    held = f"\nHeld here until then: {held}." if held else ""
    if _UNIT in board:      # one unit of a board: the board itself is answered
        name, unit = board.split(_UNIT, 1)
        what = "owner-wake scan" if scan else "answers"
        return (f"🛑 **Kanban notifier** · the board's home `{home}` has left {unit} on board `{name}` out of its {what} "
                f"for {seconds // 60} min\n{fault[-300:]}\n"
                "That row cannot be read or sent. It alone is skipped: the other cards of the board are delivered. "
                "It is asked for again on every tick and delivered when the row is repaired on the home." + held)
    if scan:
        return (f"🛑 **Kanban notifier** · the owner-wake scan on the board's home `{home}` has not read "
                f"{f'board `{board}`' if board else 'any board'} for {seconds // 60} min\n{fault[-300:]}\n"
                "Notifications to subscribed chats are still delivered. A card nobody subscribed to (one blocked for "
                "input, a stuck worker) does not wake its owner's session until the scan reads the board again; "
                "the wakes this gateway holds are kept until then, however long it takes." + held)
    if moving:
        return (f"🛑 **Kanban notifier** · the board has been moving to `{home}` for {seconds // 60} min\n{fault[-300:]}\n"
                "While it moves this gateway delivers no card notification and no wake; they are kept and "
                "delivered when the move ends. A move that stopped half way is ended by hand "
                "(`hermes kanban coordinator status` on both computers)." + held)
    if board:
        return (f"🛑 **Kanban notifier** · the board's home `{home}` has left board `{board}` out of its answers for "
                f"{seconds // 60} min\n{fault[-300:]}\n"
                "The home answers, but not for that board. Until the board is repaired on the home, this gateway "
                "delivers no card notification and no wake for cards on it; the other boards are delivered, and "
                "nothing is lost. The home's log names the fault (`kanban notifier: board ... left out`)." + held)
    return (f"🛑 **Kanban notifier** · the board's home `{home}` has not answered for {seconds // 60} min\n{fault[-300:]}\n"
            "The board is on that computer. Until it answers, this gateway delivers no card notification and no wake "
            "for cards on it; they are kept and delivered when it answers. Check that the computer is up and "
            "that `ssh` from here to it works (`hermes kanban coordinator status`)." + held)


def _page(home: str, seconds: int, fault: str, board: str = "", moving: bool = False, scan: bool = False,
          held: str = "") -> None:
    _send_page(_message(home, seconds, fault, board, moving, scan, held), "silent board home")


def _send_page(message: str, what: str) -> None:
    """One page through the fleet notify boundary. Without notify.py the log line is all there is."""
    from hermes_cli.kanban import _notify_script_path
    script = _notify_script_path()
    if script is None:
        logger.error("kanban notifier: notify.py unavailable; the %s was not paged", what)
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--send", message, "--channel", "discord", "--profile", "default",
             "--sev", "error"],
            check=False, env=dict(os.environ, NOTIFY_PRODUCER=_PRODUCER), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if proc.returncode:
            logger.error("kanban notifier: the %s page was not delivered (rc=%d)", what, proc.returncode)
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban notifier: the %s page failed", what)
