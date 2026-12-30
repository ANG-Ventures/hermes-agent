"""The handle of one turn's automatic recall: the memory search and, with note text on, the document search."""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Optional

from .gbrain_recall import TurnDocs


_GRACE_MAX_S = 1.0   # a mistyped prefetch_grace_ms holds no turn longer


class _TurnSearch:
    """The handle on_turn_start() returns for one turn. The provider keeps no table of these:
    the turn holds the handle and hands the SAME object to prefetch(turn_handle=...), which
    consumes it once. A search is never found again by query, session id or turn number.

    ``status`` is fixed at start: ``started`` (a worker is filling result/error/answered),
    ``gated`` (``reason`` trivial|specificity), ``busy`` (the in-flight cap was full) or
    ``breaker_open``. The worker never touches the breaker; only the consuming turn does."""

    __slots__ = ("provider", "session_id", "query", "status", "reason", "started", "deadline",
                 "done", "result", "error", "answered", "consumed", "late", "docs", "in_grace")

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
            return False
        self.in_grace = math.isfinite(grace_s) and grace_s > 0 and self.done.wait(timeout=min(grace_s, _GRACE_MAX_S))
        return self.in_grace

    def marks(self) -> str:
        """What the log line of an answered turn adds."""
        return (f" late={self.late}" if self.late else "") + (" grace=1" if self.in_grace else "")
