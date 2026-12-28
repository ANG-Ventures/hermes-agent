"""How long the home of a board on another computer has not answered this gateway's notifier (t_15b94012).

With the board away (``hermes_cli.kanban_coordinator``) every notifier tick asks its home over ssh. A tick the home
does not answer delivers nothing and loses nothing: what the home claimed for this gateway is an ``open_claim`` the
next answered tick takes over (``gateway.kanban_watchers_notifier``). The silence itself must not go unseen: after
:data:`MISSES_FAULT` ticks in a row it is one error line, after :data:`SILENT_PAGE_S` one page, and one line names
the home when it answers again.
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
SILENT_PAGE_S = 300.0       # a home silent this long is paged, once per silence
_PRODUCER = "kanban-notifier"


class HomeLink:
    """One per gateway process; only the notifier's collector thread calls it."""

    def __init__(self) -> None:
        self.misses = 0
        self.silent_since: Optional[float] = None
        self.paged = False

    def missed(self, pointer: Any, exc: Exception) -> None:
        """A tick the home did not answer."""
        self.misses += 1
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
            from agent.memory_provider import spawn_context_thread
            spawn_context_thread(_page, args=(home, int(time.monotonic() - self.silent_since), str(exc)),
                                 name="kanban-home-silent-page").start()

    def answered(self, pointer: Any) -> None:
        if self.misses >= MISSES_FAULT:
            logger.warning("kanban notifier: the board's home %s answers again after %d missed ticks",
                           pointer.home or "(unnamed)", self.misses)
        self.misses, self.silent_since, self.paged = 0, None, False


def home_link(runner: Any) -> HomeLink:
    link = getattr(runner, "_kanban_home_link", None)
    if link is None:
        link = runner._kanban_home_link = HomeLink()
    return link


def _page(home: str, seconds: int, fault: str) -> None:
    """One page through the fleet notify boundary. Without notify.py the error line is all there is."""
    from hermes_cli.kanban import _notify_script_path
    script = _notify_script_path()
    if script is None:
        logger.error("kanban notifier: notify.py unavailable; the silent board home was not paged")
        return
    message = (
        f"🛑 **Kanban notifier** · the board's home `{home}` has not answered for {seconds // 60} min\n{fault[-300:]}\n"
        "The board is on that computer. Until it answers, this gateway delivers no card notification and no wake "
        "for cards on it; nothing is lost, they are delivered when it answers. Check that the computer is up and "
        "that `ssh` from here to it works (`hermes kanban coordinator status`)."
    )
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--send", message, "--channel", "discord", "--profile", "default",
             "--sev", "error"],
            check=False, env=dict(os.environ, NOTIFY_PRODUCER=_PRODUCER), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if proc.returncode:
            logger.error("kanban notifier: the silent board home page was not delivered (rc=%d)", proc.returncode)
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban notifier: the silent board home page failed")
