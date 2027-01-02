"""The handle of one turn's automatic recall: the memory search and, with note text on, the document search."""

from __future__ import annotations

import contextvars
import logging
import math
import os
import socket
import threading
import time
from typing import Any, Callable, Iterator, Optional

from agent.memory_provider import spawn_context_thread

from .gbrain_recall import TurnDocs


logger = logging.getLogger("plugins.memory.mem0")   # the recall log takes this logger's mem0.prefetch lines

_GRACE_MAX_S = 1.0   # a mistyped prefetch_grace_ms holds no turn longer

# prefetch_late_join: the waits before each new search. The first is at once (the turn had an answer from keywords, or
# a slow search failed); the others outlast an app restart, about 30 s.
_LATE_JOIN_WAITS_S = (0.0, 5.0, 15.0, 30.0)
_LATE_SEARCH_S = 30.0
_LATE_POLL_S = 0.25   # how soon a join that waits for its own search sees that the turn has ended
_LATE_JOINS = threading.BoundedSemaphore(4)   # at once in this process, so a hung store holds no more threads than that
_LATE_CONNECT_S = 1.0   # no one can shut a socket that is still connecting (add() gets it after), so a late one is given no longer
LATE_JOIN_LABEL = "(Recalled for the user's last message above; it arrived after that turn had begun.)"

# The turn search whose worker thread this is, so the HTTP layer can stamp its exchange. Unset everywhere else.
EXCHANGE: contextvars.ContextVar[Optional[_TurnSearch]] = contextvars.ContextVar("mem0_turn_exchange", default=None)

# The end of the turn a late search runs for, in that search's own thread. Unset everywhere else.
_TURN_ENDED: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar("mem0_turn_ended", default=None)


class TurnEnded(TimeoutError):
    """A late search was stopped because its turn is over: no fault of the store."""


class _TurnSearch:
    """The handle on_turn_start() returns for one turn. The provider keeps no table of these:
    the turn holds the handle and hands the SAME object to prefetch(turn_handle=...), which
    consumes it once. A search is never found again by query, session id or turn number.

    ``status`` is fixed at start: ``started`` (a worker is filling result/error/answered),
    ``gated`` (``reason`` trivial|specificity), ``busy`` (the in-flight cap was full) or
    ``breaker_open``. The worker never touches the breaker; only the consuming turn does."""

    __slots__ = ("provider", "session_id", "query", "status", "reason", "started", "deadline",
                 "done", "rows", "error", "answered", "consumed", "late", "docs", "in_grace", "missed", "asked",
                 "sent", "received", "woke_late_s")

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
        self.rows: list[str] = []   # the recalled entries, each whole
        self.error: Optional[BaseException] = None
        self.answered = False   # the store answered the /search
        self.late = ""   # what the store answered from when its full answer would have missed the wait
        self.consumed = False
        self.in_grace = False   # the result came after the deadline, inside the grace
        self.asked = False   # its turn came for it with the same text
        self.missed = False   # the turn stopped waiting before this search ended
        self.sent: Optional[float] = None   # time.monotonic() when the first request was written to the store
        self.received: Optional[float] = None   # and when the store's answer had been read whole; an HTTP error is none
        self.woke_late_s = 0.0   # how long after the time it asked for the waiting thread was running again
        self.docs: Optional[TurnDocs] = None   # text_chars > 0: this message's own documents

    def wait(self, grace_ms: Any = None) -> bool:
        """Wait until the deadline, then ``grace_ms`` more (mem0.json ``prefetch_grace_ms``; absent or not a number above
        0 = none); whether the search is done. The grace runs from when this thread is awake again, not from the
        deadline: in a busy process both threads are held up together, and the answer is read just after (t_1816c4cb)."""
        if self._timed_wait(max(0.0, self.deadline - time.monotonic())):
            return True
        try:
            grace_s = float(grace_ms or 0) / 1000
        except (TypeError, ValueError):
            grace_s = 0.0
        self.in_grace = math.isfinite(grace_s) and grace_s > 0 and self._timed_wait(min(grace_s, _GRACE_MAX_S))
        self.missed = not self.in_grace
        return self.in_grace

    def on_answer(self, late: str = "") -> None:
        self.answered, self.late = True, late

    def _timed_wait(self, timeout: float) -> bool:
        t0 = time.monotonic()
        finished = self.done.wait(timeout=timeout)
        self.woke_late_s += max(0.0, time.monotonic() - t0 - timeout)
        return finished

    @property
    def result(self) -> str:
        return "\n".join(self.rows)

    def on_late(self, deliver: Callable[[str], bool], ended: threading.Event) -> None:
        """The host's offer after prefetch(): the full answer may still join this turn at its next tool result
        (mem0.json ``prefetch_late_join``, off by default), also when its search was never sent. Never blocks the turn
        and never moves the breaker. A search the turn did not take (its text differed) is not followed."""
        p = self.provider
        refused = self.status in ("busy", "breaker_open")
        if not (self.asked and (refused or self.missed or self.error is not None or self.late)
                and p._truthy((p._config or {}).get("prefetch_late_join", False))):
            return
        if not _LATE_JOINS.acquire(blocking=False):
            self._log_late("busy")
            return
        try:
            spawn_context_thread(self._join_late, name="mem0-late-join", args=(deliver, ended)).start()
        except RuntimeError as e:   # no thread: the turn stays as it is
            _LATE_JOINS.release()
            logger.debug("mem0 late join not started: %s", e)

    def _late_answers(self, ended: threading.Event) -> Iterator[list[str]]:
        """This search's own answer when only the wait was too short, then a new search, until the full answer is in or
        the turn has ended. An answer from keywords is given on the way and does not end the search.
        An open breaker does not stop it: its pause (120 s) outlasts all the waits here, so the turn would get nothing
        even after a restart of 30 s. No turn waits on this, and _LATE_JOINS bounds what a dead store is asked."""
        give_up = time.monotonic() + _LATE_SEARCH_S
        while self.missed and not ended.is_set() and time.monotonic() < give_up:
            if self.done.wait(_LATE_POLL_S):
                if self.error is None:
                    yield self.rows
                    if not self.late:
                        return
                break
        p = self.provider
        for wait_s in _LATE_JOIN_WAITS_S:
            if ended.wait(wait_s):
                return
            marks: list[str] = []
            try:
                rows = p._mem0_prefetch_leg(self.query, on_answer=marks.append, log_qtext=False,
                                            deadline=time.monotonic() + _LATE_SEARCH_S)
            except Exception as e:  # health: allow BLE001 -- any store fault means "ask again"; the turn has gone on
                logger.debug("mem0 late search failed: %s", type(e).__name__)
                continue
            yield rows
            if not any(marks):
                return

    def _join_late(self, deliver: Callable[[str], bool], ended: threading.Event) -> None:
        handed = False
        _TURN_ENDED.set(ended)   # this thread's own context: it ends with the thread
        try:
            # Whole entries, never lines: an entry's later lines say nothing without its first.
            had = set() if self.missed else set(self.rows)
            for rows in self._late_answers(ended):
                new = [row for row in rows if row not in had]
                had.update(new)
                if new and deliver(f"## Fleet Memory\n{LATE_JOIN_LABEL}\n" + "\n".join(new)):
                    handed = True
        finally:
            _LATE_JOINS.release()
            self._log_late("handed_over" if handed else "none")

    def _log_late(self, outcome: str) -> None:
        logger.info("mem0.prefetch_late outcome=%s elapsed_ms=%d q=%s", outcome,
                    int((time.monotonic() - self.started) * 1000), self.provider._prefetch_query_hash(self.query))

    def marks(self) -> str:
        """What the log line of an answered turn adds."""
        return (f" late={self.late}" if self.late else "") + (" grace=1" if self.in_grace else "")

    def stages(self) -> str:
        """Where the time of a turn that waited went, last on its log line: ms from the search start to the request
        sent and to the answer read (``-`` = not by now), and how late the waiter woke."""
        def ms(at: Optional[float]) -> str:
            return "-" if at is None else str(int((at - self.started) * 1000))
        return f" sent_ms={ms(self.sent)} recv_ms={ms(self.received)} woke_late_ms={int(self.woke_late_s * 1000)}"


class MarksSent:
    """In front of an HTTP connection class: its request is on the wire. The first one of a search counts: a 401 retry
    or the other store comes after it."""

    def request(self, *args: Any, **kwargs: Any) -> None:
        super().request(*args, **kwargs)   # ty: ignore[unresolved-attribute]
        if (handle := EXCHANGE.get()) is not None and handle.sent is None:
            handle.sent = time.monotonic()


def mark_received() -> None:
    if (handle := EXCHANGE.get()) is not None:
        handle.received = time.monotonic()


def connect(address: Any, timeout: float, *args: Any) -> socket.socket:
    """socket.create_connection for a request with a deadline."""
    if _TURN_ENDED.get() is None:
        return socket.create_connection(address, timeout, *args)
    sock = socket.create_connection(address, min(timeout, _LATE_CONNECT_S), *args)
    sock.settimeout(timeout)
    return sock


def stop_with_turn(watch: Any) -> Any:
    """``watch`` (a _RequestDeadline), which for a late search also fires when the turn ends."""
    ended = _TURN_ENDED.get()
    if ended is not None:
        def follow() -> None:
            while not watch._finished:
                if ended.wait(_LATE_POLL_S):
                    watch._fire()
                    return
        spawn_context_thread(follow, name="mem0-late-stop").start()
    return watch


def deadline_passed() -> TimeoutError:
    """What a request whose sockets were shut raises."""
    ended = _TURN_ENDED.get()
    return TurnEnded("the turn has ended") if ended is not None and ended.is_set() else TimeoutError("request deadline passed")


def host_load() -> str:
    """What a timeout line adds about the machine and this process."""
    try:
        load = f"{os.getloadavg()[0]:.1f}"  # admission-lint: not-a-decider diagnostic text for the log line
    except (AttributeError, OSError):   # Windows has none
        load = "-"
    return f" loadavg_1m={load} threads={threading.active_count()}"
