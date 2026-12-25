"""How ``session_search`` and ``lcm_grep`` ask the central copy of every conversation (``fabric.search``).

Off unless the profile's ``placement.sessions`` reads ``fabric``: ``central_search`` then returns None and the tool reads
this computer's own store alone. When it is on, the profile's config also names the doors:

    fabric:
      central_copy: {receiver: "http://nas:18830", copies: ["http://studio:18831"], keys: /etc/fabric/keys.json}

``copies`` are the fallback copies in the order they are asked. ``keys`` is the receiver's key file (key id -> hex); its
first key signs, as in ``python -m fabric.sync``.

One tool call waits ``WAIT_S`` for the central copy in all, however many doors and searches that is. After that, or on
any failure, the tool answers from its own store and ``line`` says so.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from functools import cache
from http.client import HTTPException
from pathlib import Path
from typing import Any, Optional

from agent.redact import redact_derived_text
from fabric.contracts import wire
from fabric.receiver import service
from fabric.search import Answer, CentralReads, Found, central_reads

logger = logging.getLogger(__name__)

#: Room for the receiver and two fallback copies that are all off (3 s each) before the turn goes on without them.
WAIT_S = 10.0
_MARK = re.compile(r">>>(.*?)<<<", re.DOTALL)
_CUT_HEAD, _CUT_TAIL = re.compile(r"^[!-~]{8,}"), re.compile(r"[!-~]{8,}$")


def shown_snippet(snippet: Any) -> str:
    """A central row's snippet as the model may see it. The row itself is not here to be masked before it is cut, so a
    long word at a cut edge goes: it can be a piece of a key too short for the redactor to know."""
    stored = str(snippet or "")
    plain, marked = _MARK.sub(r"\1", stored), _MARK.search(stored) is not None
    head, tail = plain.startswith("..."), plain.endswith("...")
    plain = plain.removeprefix("...").removesuffix("...")
    if head or not marked:      # a substring hit's snippet is cut without a sign
        plain = _CUT_HEAD.sub("...", plain)
    if tail or not marked:
        plain = _CUT_TAIL.sub("...", plain)
    return redact_derived_text(("..." if head else "") + plain + ("..." if tail else ""))


def _age_line(answer: Answer) -> str:
    if not answer.copy:
        return ""
    age = "of unknown age" if answer.age_ms is None else f"{answer.age_ms / 1000:.0f} s old"
    return f"The central store did not answer; what other computers hold comes from a fallback copy that is {age}."


class CentralSearch:
    """The central copy for one tool call. *own_last*: when a session of this computer's own store was last active,
    None for one it does not have. ``line`` is what the answer has to say about the last ``ask``, or empty."""

    def __init__(self, profile_config: Mapping[str, Any], own_last: Callable[[str], Optional[float]]) -> None:
        self._config, self._own_last = profile_config, cache(own_last)
        self._newest: dict[str, float] = {}
        self._end: Optional[float] = None
        self.line = ""
        self._closed = False

    def close(self, why: str) -> None:
        """Ask nothing (more) in this call."""
        self._closed = True
        self.line = f"No central copy answered ({why}): these results are from this computer's own store only."

    def ask(self, *searches: Callable[[CentralReads], Found]) -> Optional[list[Found]]:
        """What each of *searches* found, or None when one of them got no answer: the own store's rows then stand."""
        if self._closed:
            return None
        if self._end is None:
            self._end = time.monotonic() + WAIT_S
        try:
            reads = self._reads()
            found = [search(reads) for search in searches]
        except (AttributeError, OSError, HTTPException, KeyError, TypeError, ValueError) as error:
            logger.warning("central copy not used: %s: %s", type(error).__name__, error)
            self.close(f"{type(error).__name__}: {error}")
            return None
        answers = [one.central for one in found if one.central is not None]
        if len(answers) < len(found):
            self.close(f"none reachable within {WAIT_S:g} s")
            return None
        self.line = next(filter(None, map(_age_line, answers)), "")
        return found

    def _reads(self) -> CentralReads:
        doors = (self._config.get("fabric") or {}).get("central_copy")
        if not isinstance(doors, Mapping):
            raise ValueError("fabric.central_copy is not set")
        key_id, key = next(iter(json.loads(Path(doors["keys"]).expanduser().read_text(encoding="utf-8-sig")).items()),
                           ("", ""))
        reads = central_reads(self._config, doors["receiver"], doors.get("copies") or (), key_id, bytes.fromhex(key),
                              self._held, call=self._call)
        assert reads is not None    # central_search() read the same switch
        return reads

    def in_own_store(self, session_id: str) -> bool:
        return self._own_last(session_id) is not None

    def _held(self, session_id: str) -> bool:
        """Whether the own store has the latest of this session. The lease client does not run in this process yet, so
        the rows say it: a copy never has a row newer than the store that pushes it, unless the session went on
        elsewhere."""
        own = self._own_last(session_id)
        return own is not None and self._newest.get(session_id, 0.0) <= own

    def _call(self, door: str, name: str, args: Mapping[str, Any], key_id: str, key: bytes, *,
              timeout_s: float = 60.0) -> Any:
        """``service.call`` that ends with this tool call's time. On a thread of its own: a socket timeout bounds one
        read, not a name lookup and not a door that sends its answer slowly."""
        left = min(timeout_s, (self._end or 0.0) - time.monotonic())
        if left <= 0:
            raise TimeoutError(f"{WAIT_S:g} s are over")
        answer: Future[Any] = Future()

        def run() -> None:
            try:
                answer.set_result(service.call(door, name, args, key_id, key, timeout_s=left))
            except BaseException as error:  # health: allow BLE001 -- handed to the caller's thread
                answer.set_exception(error)

        # health: allow HX012 -- it makes one HTTP call with what it was handed and reads no profile state
        threading.Thread(target=run, name="central-copy", daemon=True).start()
        value = answer.result(timeout=left)
        if name == "search":
            for hit in value["hits"]:
                session = hit["session_id"]
                self._newest[session] = max(self._newest.get(session, 0.0), hit["timestamp"] or 0.0)
        return value


def central_search(profile_config: Any, own_last: Callable[[str], Optional[float]]) -> Optional[CentralSearch]:
    """The central copy for a profile whose ``placement.sessions`` reads ``fabric``; None for any other value."""
    if wire.read_switch("placement.sessions", profile_config) != "fabric":
        return None
    return CentralSearch(profile_config, own_last)
