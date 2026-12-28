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
from typing import Optional

logger = logging.getLogger("gateway.run")

_PRODUCER = "kanban-dispatcher"         # the sender name notify.py books, as for the dispatcher's other pages
_lock = threading.Lock()
RETRY_S = 300.0                         # an undelivered page is sent again this long after it failed
_paged: Optional[str] = None            # the fault that was paged, or is being paged now
_logged: Optional[str] = None
_retry_at = float("inf")                # monotonic time of the next try of an undelivered page


def board_is_here() -> bool:
    """Whether this computer's dispatcher may place cards: the board is here. False while it is away or moving, and
    while the pointer cannot be read (then :func:`_note` logs and pages)."""
    global _paged, _logged, _retry_at
    from hermes_cli.kanban_coordinator import away
    try:
        pointer = away()
    except (OSError, ValueError) as exc:    # unreadable, not JSON, not UTF-8, or a state that is none of the three
        _note(f"{type(exc).__name__}: {exc}")
        return False
    with _lock:
        _paged, _logged, _retry_at = None, None, float("inf")
    return pointer is None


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


def _page(fault: str) -> None:
    """One page through the fleet notify boundary. Without notify.py there is no boundary to try again."""
    global _retry_at
    from hermes_cli.kanban import _notify_script_path
    from hermes_cli.kanban_coordinator import _home, pointer_path
    script = _notify_script_path()
    if script is None:
        logger.error("kanban dispatcher: notify.py unavailable; the board pointer fault was not paged")
        return
    delivered = False
    try:
        message = (
            "🛑 **Kanban dispatcher** · the board pointer cannot be read\n"
            f"`{pointer_path(_home())}`\n{fault}\n"
            "This computer cannot tell whether the board is here, so its dispatcher starts no card until the file "
            "reads as a pointer again (state: here, moving or away). `hermes kanban coordinator status` on the other "
            "computer says where the board is. Do not delete the file unless the board is on this computer: an "
            "absent file means `here`."
        )
        proc = subprocess.run(
            [sys.executable, str(script), "--send", message, "--channel", "discord", "--profile", "default",
             "--sev", "error"],
            check=False, env=dict(os.environ, NOTIFY_PRODUCER=_PRODUCER), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        delivered = proc.returncode == 0
        if not delivered:
            logger.error("kanban dispatcher: the board pointer fault page was not delivered (rc=%d)", proc.returncode)
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban dispatcher: the board pointer fault page failed")
    finally:
        if not delivered:
            with _lock:
                if _paged == fault:
                    _retry_at = time.monotonic() + RETRY_S
