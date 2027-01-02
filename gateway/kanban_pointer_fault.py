"""The dispatcher's answer when it cannot read where the board lives (FAST-4c, t_15b94012).

``<kanban home>/kanban/coordinator.json`` says whether the board is this computer's
(``hermes_cli.kanban_coordinator``). A file that cannot be read as a pointer is never taken for ``here``: that would
make this computer a second writer. So the dispatcher starts nothing while the fault lasts, and that stop must not
be silent: one error line and one page per fault, again when the fault's text changes or after the file has been
readable in between. A page that was not delivered is tried again after :data:`RETRY_S`.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

_PRODUCER = "kanban-dispatcher"         # the sender name notify.py books, as for the dispatcher's other pages
_lock = threading.Lock()
RETRY_S = 300.0                         # an undelivered page is sent again this long after it failed
_paged: Optional[str] = None            # the fault that was paged, or is being paged now
_logged: Optional[str] = None
_retry_at = float("inf")                # monotonic time of the next try of an undelivered page
_said_waiting = float("-inf")           # monotonic time of the last touch of kanban_coordinator.WAITS
_here: Optional[bool] = None            # what the last tick read: the board is here
_stuck_at = float("-inf")               # monotonic time of the last page tried for a move nobody ended
_unfed = ""                             # why this home places nothing, as last logged (kanban_home_files.fault)


def board_is_here() -> bool:
    """Whether this computer's dispatcher may place cards: the board is here. False while it is away or moving, and
    while the pointer cannot be read (then :func:`_note` logs and pages)."""
    global _paged, _logged, _retry_at, _here, _unfed
    from hermes_cli import kanban_home_files
    from hermes_cli.kanban_coordinator import _home, away
    try:
        pointer = away()
    except (OSError, ValueError) as exc:    # unreadable, not JSON, not UTF-8, or a state that is none of the three
        _note(f"{type(exc).__name__}: {exc}")
        _here = False
        return False
    with _lock:
        _paged, _logged, _retry_at = None, None, float("inf")
    _here = pointer is None
    if pointer is not None:
        kanban_home_files.feed_soon(pointer, _home())   # the board's first home keeps sending what its dispatcher reads
        _note_stuck(pointer)
        return False
    why = kanban_home_files.fault(_home())  # the tick still runs (reclaims, renewals); the pool reads as refused
    if why != _unfed:
        _unfed = why
        (logger.error if why else logger.info)(
            "kanban dispatcher: %s", f"no card is placed: {why}" if why else "this home may place cards again")
    return True


def arrived() -> bool:
    """Whether the board came to this computer since the dispatcher's last tick found it away: that tick's sleep
    ends now, once, instead of after its interval, so a home whose gateway ran before the move places within a
    second."""
    global _said_waiting, _here
    if _here is not False:
        return False
    from hermes_cli.kanban_coordinator import WAITS, _home, away
    try:
        if away() is None:
            _here = None        # said once: a tick that `hermes pause` stops never reads the pointer again
            return True
        if time.monotonic() - _said_waiting >= 3:       # `move --start-first` waits for this before the board closes
            _said_waiting = time.monotonic()
            (_home() / "kanban" / WAITS).touch()
    except (OSError, ValueError):
        pass
    return False


def _note(fault: str) -> None:
    global _paged, _logged, _retry_at
    with _lock:
        log, page = fault != _logged, fault != _paged or time.monotonic() >= _retry_at
        _logged = fault
        if page:
            _paged, _retry_at = fault, float("inf")
    if log:
        logger.error("kanban dispatcher: the board pointer cannot be read, so no card is started here until it "
                     "can: %s", fault)
    if page:
        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(_page, args=(fault,), name="kanban-pointer-fault-page").start()


def _note_stuck(pointer: Any) -> None:
    """One page, latched on disk, when this home waits for the end of a move that nobody ends
    (``kanban_move_guard.stuck``). An undelivered one is tried again after :data:`RETRY_S`."""
    global _stuck_at
    from hermes_cli import kanban_move_guard
    from hermes_cli.kanban_coordinator import _home, _record
    root = _home()
    token = str(_record(root).get("token") or "")       # the page is for this move, also when another begins while it is sent
    why = kanban_move_guard.stuck(root, pointer)
    with _lock:
        if not why or time.monotonic() - _stuck_at < RETRY_S:
            return
        _stuck_at = time.monotonic()
    logger.error("kanban dispatcher: %s", why)

    def page() -> None:
        if _send("🛑 **Kanban board** · a move stopped half way\n" + why, "the stopped board move"):
            kanban_move_guard.said_stuck(root, token)
    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(page, name="kanban-stuck-move-page").start()


def _page(fault: str) -> None:
    """One page through the fleet notify boundary. Without notify.py there is no boundary to try again."""
    global _retry_at
    from hermes_cli.kanban_coordinator import _home, pointer_path
    delivered: Optional[bool] = False
    try:
        delivered = _send(
            "🛑 **Kanban dispatcher** · the board pointer cannot be read\n"
            f"`{pointer_path(_home())}`\n{fault}\n"
            "This computer cannot tell whether the board is here, so its dispatcher starts no card until the file "
            "reads as a pointer again (state: here, moving or away). `hermes kanban coordinator status` on the other "
            "computer says where the board is. Do not delete the file unless the board is on this computer: an "
            "absent file means `here`.", "the board pointer fault")
    finally:
        if delivered is False:
            with _lock:
                if _paged == fault:
                    _retry_at = time.monotonic() + RETRY_S


def _send(message: str, what: str) -> Optional[bool]:
    """Whether the page was delivered; None without notify.py."""
    from hermes_cli.kanban import _notify_script_path
    script = _notify_script_path()
    if script is None:
        logger.error("kanban dispatcher: notify.py unavailable; %s was not paged", what)
        return None
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--send", message, "--channel", "discord", "--profile", "default",
             "--sev", "error"],
            check=False, env=dict(os.environ, NOTIFY_PRODUCER=_PRODUCER), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban dispatcher: the page for %s failed", what)
        return False
    if proc.returncode:
        logger.error("kanban dispatcher: the page for %s was not delivered (rc=%d)", what, proc.returncode)
    return not proc.returncode
