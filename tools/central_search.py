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
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future
from functools import cache
from http.client import HTTPException
from pathlib import Path
from typing import Any, Optional

from agent.message_metadata import DATA_USE
from fabric.contracts import wire
from fabric.receiver import service
from fabric.search import Answer, CentralReads, Found, central_reads
from persistence.conversation.search import MAX_SEARCH_QUERY_CHARS

logger = logging.getLogger(__name__)

#: Room for the receiver and two fallback copies that are all off (3 s each) before the turn goes on without them.
WAIT_S = 10.0
_FAILED = (AttributeError, OSError, HTTPException, KeyError, TypeError, ValueError)
#: No word of any language. A row that does hold it (a transcript of this file) is missed by ``exact_query``.
_NO_WORD = "zq7notaword4xk"
_CUT = ("This computer's own sessions filled the central copy's answer: matches in sessions of other computers may be "
        "missing. A narrower query can show them.")


def exact_query(units: Iterable[str]) -> Optional[str]:
    """A search for rows with all of *units* (words, quoted phrases) that finds nothing when no row has them all. The
    store widens a plain query to any of its words then; it leaves one that holds ``NOT`` as it is. None when the
    query is too long to say so: the store cuts it."""
    query = f"{' '.join(units)} NOT {_NO_WORD}"
    return query if len(query) <= MAX_SEARCH_QUERY_CHARS else None


def _requires(row: Mapping[str, Any]) -> Iterable[str]:
    stored = row.get("display_metadata")
    return ((json.loads(stored) if isinstance(stored, str) and stored else stored) or {}).get(DATA_USE) or ()


def data_use(rows: Iterable[Mapping[str, Any]]) -> set[str]:
    """What the turn that reads *rows* (``stored_rows``) must guarantee: the ``data_use`` stored with them."""
    return {need for row in rows for need in _requires(row)}


def _unmarked(text: Any) -> str:
    """*text* without the characters of the store's highlight marks, which a row's own text can hold too."""
    return str(text or "").replace(">", "").replace("<", "")


def _holds(row: Mapping[str, Any], snippet: Any) -> bool:
    cut = _unmarked(snippet).removeprefix("...").removesuffix("...")
    return any(cut in _unmarked(row.get(name)) for name in ("content", "tool_calls", "tool_name"))


def _age_line(answer: Answer) -> str:
    if not answer.copy:
        return ""
    age = "of unknown age" if answer.age_ms is None else f"{answer.age_ms / 1000:.0f} s old"
    return f"The central store did not answer; what other computers hold comes from a fallback copy that is {age}."


class CentralSearch:
    """The central copy for one tool call. *own_last*: when a session of this computer's own store was last active,
    None for one it does not have."""

    def __init__(self, profile_config: Mapping[str, Any], own_last: Callable[[str], Optional[float]]) -> None:
        self._config, self._own_last = profile_config, cache(own_last)
        self._newest: dict[str, float] = {}
        self._end: Optional[float] = None
        self._said, self._closed, self._cut = "", False, False
        self._doors: set[str] = set()
        self._pulled: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        self._left_out: set[tuple[str, Optional[float]]] = set()

    @property
    def line(self) -> str:
        """What the answer has to say about the central copy, or empty."""
        left_out = (f"{len(self._left_out)} matching message(s) of other computers are left out: what their text may be "
                    "used for could not be read.") if self._left_out else ""
        return " ".join(filter(None, (self._said, left_out)))

    def close(self, why: str) -> None:
        """Ask nothing (more) in this call."""
        self._closed = True
        self._said = f"No central copy answered ({why}): these results are from this computer's own store only."

    def ask(self, search: Callable[[CentralReads], list[Found]]) -> Optional[list[Found]]:
        """What *search* found, or None when a part of it got no answer: the own store's rows then stand."""
        if self._closed:
            return None
        try:
            found = search(self._reads())
        except _FAILED as error:
            logger.warning("central copy not used: %s: %s", type(error).__name__, error)
            self.close(f"{type(error).__name__}: {error}")
            return None
        answers = [one.central for one in found if one.central is not None]
        if len(answers) < len(found):
            self.close(f"none reachable within {WAIT_S:g} s")
            return None
        self._cut = self._cut or any(one.cut for one in found)      # a later, wider search does not make up for it
        said = [next(filter(None, map(_age_line, answers)), ""), _CUT if self._cut else ""]
        self._said = " ".join(filter(None, said))
        self._doors = {answer.door for answer in answers}
        return found

    def stored_rows(self, session_id: str, timestamp: Optional[float], snippet: Any) -> list[dict[str, Any]]:
        """The stored rows behind a hit of *session_id* at *timestamp*, first the one *snippet* was cut from. A hit says
        neither its row's ``data_use`` nor its tool calls, so the session is pulled, once per tool call and within its
        ``WAIT_S``. A hit carries the time of its message's first copy: the message's other copies are given too. Empty
        when they could not be read from the door that gave the hit, or none has its text: another door's row may be an
        older one. Such a hit must not be shown, and ``line`` counts it."""
        if session_id not in self._pulled:
            try:
                pulled = self._reads().pull(session_id)
                door, rows = pulled.door, pulled.value["messages"]
                data_use(rows)      # one that cannot be read fails here
            except _FAILED as error:
                logger.warning("session %s not pulled: %s: %s", session_id, type(error).__name__, error)
                door, rows = "", []
            self._pulled[session_id] = door, rows
        door, rows = self._pulled[session_id]
        messages = {row.get("message_uid") for row in rows if row.get("timestamp") == timestamp} - {None}
        found = [row for row in rows if row.get("timestamp") == timestamp or row.get("message_uid") in messages]
        shown = next((row for row in found if _holds(row, snippet)), None)
        if shown is None or self._doors != {door}:
            self._left_out.add((session_id, timestamp))
            return []
        return [shown, *(row for row in found if row is not shown)]

    def _reads(self) -> CentralReads:
        if self._end is None:
            self._end = time.monotonic() + WAIT_S
        doors = (self._config.get("fabric") or {}).get("central_copy")
        if not isinstance(doors, Mapping):
            raise ValueError("fabric.central_copy is not set")
        key_id, key = next(iter(json.loads(Path(doors["keys"]).expanduser().read_text(encoding="utf-8-sig")).items()),
                           ("", ""))
        reads = central_reads(self._config, doors["receiver"], doors.get("copies") or (), key_id, bytes.fromhex(key),
                              self._held, call=self._call, left=self._left)
        assert reads is not None    # central_search() read the same switch
        return reads

    def _left(self) -> float:
        return (self._end or 0.0) - time.monotonic()

    def in_own_store(self, session_id: str) -> bool:
        return self._own_last(session_id) is not None

    def _held(self, session_id: str) -> bool:
        """Whether the own store has the latest of this session, judged by comparing timestamps: a copy never has a
        row newer than the store that pushes it, unless the session went on elsewhere. A stand-in: the session's lease
        replaces it when the lease client runs in this process."""
        own = self._own_last(session_id)
        return own is not None and self._newest.get(session_id, 0.0) <= own

    def _call(self, door: str, name: str, args: Mapping[str, Any], key_id: str, key: bytes, *,
              timeout_s: float = 60.0) -> Any:
        """``service.call`` that ends with this tool call's time. On a thread of its own: a socket timeout bounds one
        read, not a name lookup and not a door that sends its answer slowly."""
        left = min(timeout_s, self._left())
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
