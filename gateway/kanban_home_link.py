"""What a gateway remembers about a board that lives on another computer (FAST-4c, t_15b94012).

Every call to the board's home can go unanswered after the home ran it. Two things must then not be forgotten, also
over a gateway restart, so they are kept in ``<HERMES_HOME>/gateway/kanban_home_link.json``:

* a claim: the home may move those cursors and its answer never arrive, so each put-back is written down before
  the claim is asked and crossed out when it is answered;
* a cursor write the delivery loop made after a send (advance, rewind, unsubscribe, ping mark).

Both are ``owed``: subscription operations the home has not confirmed, in the order they were made. The collector
sends them before it claims anything (``gateway.kanban_watchers_notifier``). A home that stays silent for
:data:`SILENT_PAGE_S` is paged once.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

STATE_FILENAME = "kanban_home_link.json"
# After this many ticks in a row without an answer from the board's home, the gap is logged as an error once
# (and once more when the home answers again). One miss is a blip and stays at debug.
MISSES_FAULT = 3
SILENT_PAGE_S = 300.0       # a home silent this long is paged, once per silence
OWED_MAX_AGE_S = 3600.0     # an operation its board refuses for this long is given up, with an error line
_PRODUCER = "kanban-notifier"


def _same_sub(a: dict, b: dict) -> bool:
    return a["board"] == b["board"] and a["sub"] == b["sub"]


class HomeLink:
    """One per gateway process; the collector thread and the delivery loop's worker threads share it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.misses = 0
        self.silent_since: Optional[float] = None
        self.paged = False
        self._lock = threading.Lock()
        self.owed: list[dict] = []
        try:
            self.owed = list(json.loads(path.read_text(encoding="utf-8-sig"))["owed"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.error("kanban notifier: %s cannot be read (%s); cursor writes owed to the board's home before "
                         "this start are forgotten", path, exc)

    def _keep(self, owed: list[dict]) -> None:
        """``owed`` is what is owed from now on. On disk first: a list that could not be written is not forgotten
        here either, so the next tick still sends it. Lock held."""
        self._write(owed)
        self.owed = owed

    def _write(self, owed: list[dict]) -> None:
        from utils.files import atomic_json_write
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(self.path, {"owed": owed})

    def owe(self, items: list[dict]) -> None:
        """Remember operations the home has not confirmed. In memory first: one that could not be written is
        still sent on the next tick, and the caller still gets the error."""
        if not items:
            return
        with self._lock:
            self.owed = self.owed + [dict(item) for item in items]
            self._write(self.owed)

    def claim_answered(self, put_backs: list[dict]) -> None:
        """The home answered a claim: the put-backs written down before it was asked are not owed."""
        if not put_backs:
            return
        with self._lock:
            self._keep([o for o in self.owed if not (
                o["op"] == "unclaim_notify_cursor" and any(_same_sub(o, item) for item in put_backs))])

    def settled(self, sent: list[dict], failed: list) -> None:
        """The home answered for ``sent``: all but those at the ``failed`` places are done. The first of a
        subscription's failed ones is the one its board refused; the ones behind it were not tried and wait. One
        refused for :data:`OWED_MAX_AGE_S`, counted from its first refusal, is given up."""
        now = time.time()
        keep, refused = [], []
        for item in (sent[int(i)] for i in sorted(failed, key=int)):
            if any(_same_sub(item, first) for first in refused):
                keep.append(item)
                continue
            refused.append(item)
            if now - float(item.setdefault("refused", now)) > OWED_MAX_AGE_S:
                logger.error("kanban notifier: %s for %s on board %s was refused by the board's home for over %d "
                             "min and is given up", item["op"], item["sub"].get("task_id"), item["board"],
                             OWED_MAX_AGE_S // 60)
            else:
                keep.append(item)
        with self._lock:
            self._keep(keep + self.owed[len(sent):])

    def owes(self, board: Any, sub: dict) -> bool:
        probe = {"board": board, "sub": sub}
        with self._lock:
            return any(_same_sub(o, probe) for o in self.owed)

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
        from hermes_constants import get_hermes_home
        link = runner._kanban_home_link = HomeLink(get_hermes_home() / "gateway" / STATE_FILENAME)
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
