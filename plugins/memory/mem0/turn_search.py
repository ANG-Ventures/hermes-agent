"""The handle of one turn's automatic recall: the memory search and, with note text on, the document search."""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable, Optional

from agent.memory_provider import spawn_context_thread

from .gbrain_recall import TurnDocs


logger = logging.getLogger("plugins.memory.mem0")   # the recall log takes this logger's mem0.prefetch lines

_GRACE_MAX_S = 1.0   # a mistyped prefetch_grace_ms holds no turn longer

# prefetch_late_join: the waits before each new search. The first is at once (the turn had an answer from keywords, or
# a slow search failed); the others outlast an app restart, about 30 s.
_LATE_JOIN_WAITS_S = (0.0, 5.0, 15.0, 30.0)
_LATE_SEARCH_S = 30.0
_LATE_JOINS = threading.BoundedSemaphore(4)   # at once in this process, so a hung store holds no more threads than that
LATE_JOIN_LABEL = "(Recalled for the user's current message; it arrived after this turn had begun.)"


class _TurnSearch:
    """The handle on_turn_start() returns for one turn. The provider keeps no table of these:
    the turn holds the handle and hands the SAME object to prefetch(turn_handle=...), which
    consumes it once. A search is never found again by query, session id or turn number.

    ``status`` is fixed at start: ``started`` (a worker is filling result/error/answered),
    ``gated`` (``reason`` trivial|specificity), ``busy`` (the in-flight cap was full) or
    ``breaker_open``. The worker never touches the breaker; only the consuming turn does."""

    __slots__ = ("provider", "session_id", "query", "status", "reason", "started", "deadline",
                 "done", "result", "error", "answered", "consumed", "late", "docs", "in_grace", "missed")

    def __init__(self, provider: Any, session_id: str, query: str, wait_s: float,
                 status: str = "started", reason: str = ""):
        self.provider = provider
        self.session_id = session_id   # read once, at turn start; never re-read at consume
        self.query = query
        self.status = status
        self.reason = reason
        self.started = time.monotonic()
        self.deadline = self.started + wait_s
        self.done = threading.Event()
        self.result = ""
        self.error: Optional[BaseException] = None
        self.answered = False   # the store answered the /search
        self.late = ""   # what the store answered from when its full answer would have missed the wait
        self.consumed = False
        self.in_grace = False   # the result came after the deadline, inside the grace
        self.missed = False   # the turn stopped waiting before this search ended
        self.docs: Optional[TurnDocs] = None   # text_chars > 0: this message's own documents

    def wait(self, grace_ms: Any = None) -> bool:
        """Wait until the deadline, then ``grace_ms`` more (mem0.json ``prefetch_grace_ms``; absent or not a number above
        0 = none); whether the search is done. The grace runs from when this thread is awake again, not from the
        deadline: in a busy process both threads are held up together, and the answer is read just after (t_1816c4cb)."""
        if self.done.wait(timeout=max(0.0, self.deadline - time.monotonic())):
            return True
        try:
            grace_s = float(grace_ms or 0) / 1000
        except (TypeError, ValueError):
            grace_s = 0.0
        self.in_grace = math.isfinite(grace_s) and grace_s > 0 and self.done.wait(timeout=min(grace_s, _GRACE_MAX_S))
        self.missed = not self.in_grace
        return self.in_grace

    def on_late(self, deliver: Callable[[str], None]) -> None:
        """The host's offer after prefetch(): the full answer may still join this turn at its next tool result
        (mem0.json ``prefetch_late_join``, off by default). Never blocks the turn and never moves the breaker."""
        p = self.provider
        if ((self.missed or self.error is not None or self.late) and p._truthy((p._config or {}).get("prefetch_late_join", False))
                and _LATE_JOINS.acquire(blocking=False)):
            try:
                spawn_context_thread(self._join_late, name="mem0-late-join", args=(deliver,)).start()
            except RuntimeError as e:   # no thread: the turn stays as it is
                _LATE_JOINS.release()
                logger.debug("mem0 late join not started: %s", e)

    def _full_answer(self) -> str:
        """This search's own answer when only the wait was too short; else a new search, until one is answered."""
        if self.missed and self.done.wait(_LATE_SEARCH_S) and self.error is None and not self.late:
            return self.result
        p = self.provider
        for wait_s in _LATE_JOIN_WAITS_S:
            time.sleep(wait_s)
            if p._recall_side()._is_breaker_open():
                continue
            try:
                return p._mem0_prefetch_leg(self.query, on_answer=lambda late: None, log_qtext=False,
                                            deadline=time.monotonic() + _LATE_SEARCH_S)
            except Exception as e:  # health: allow BLE001 -- any store fault means "ask again"; the turn has gone on
                logger.debug("mem0 late search failed: %s", type(e).__name__)
        return ""

    def _join_late(self, deliver: Callable[[str], None]) -> None:
        new = ""
        try:
            had = set() if self.missed else set(self.result.splitlines())
            new = "\n".join(line for line in self._full_answer().splitlines() if line not in had)
            if new:
                deliver(f"## Fleet Memory\n{LATE_JOIN_LABEL}\n{new}")
        finally:
            _LATE_JOINS.release()
            logger.info("mem0.prefetch_late outcome=%s elapsed_ms=%d q=%s", "handed_over" if new else "none",
                        int((time.monotonic() - self.started) * 1000), self.provider._prefetch_query_hash(self.query))

    def marks(self) -> str:
        """What the log line of an answered turn adds."""
        return (f" late={self.late}" if self.late else "") + (" grace=1" if self.in_grace else "")
