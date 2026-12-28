"""The handle of one turn's automatic recall: the memory search and, with note text on, the document search."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from .gbrain_recall import TurnDocs


class _TurnSearch:
    """The handle on_turn_start() returns for one turn. The provider keeps no table of these:
    the turn holds the handle and hands the SAME object to prefetch(turn_handle=...), which
    consumes it once. A search is never found again by query, session id or turn number.

    ``status`` is fixed at start: ``started`` (a worker is filling result/error/answered),
    ``gated`` (``reason`` trivial|specificity), ``busy`` (the in-flight cap was full) or
    ``breaker_open``. The worker never touches the breaker; only the consuming turn does."""

    __slots__ = ("provider", "session_id", "query", "status", "reason", "started", "deadline",
                 "done", "result", "error", "answered", "consumed", "late", "docs")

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
        self.docs: Optional[TurnDocs] = None   # text_chars > 0: this message's own documents
