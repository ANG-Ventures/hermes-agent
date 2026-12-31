"""The computer's side of the session lease: renew, stop, release.

The rules (spec 4.3, and the model check of it on card t_32033cf3):

* **One renew call per computer every 15 s**, sent from the gateway's own process. It shows only the sessions the
  gateway confirmed in the last 15 s (``confirm``, called from the loop that runs them), so a renewal says "the
  process that runs this session is alive", not "some process on this computer is". A session that is left out is
  not renewed and stops like any other. Each session's last progress time is sent after it, to be shown; it never
  ends a lease.
* **A session may work for 45 s after the last renewal that was acknowledged, counted from when that renewal was
  SENT** (the coordinator counts its 75 s from when it arrived, which is later), on a clock that counts sleep.
  ``may_work`` reads the clock on every call, so the first step after a wake is refused. Once stopped, a session
  works again only after a renewal is acknowledged.
* **Frozen**: while the chat's holder says the coordinator is unreachable for it too, a session that has not
  stopped keeps working past 45 s. It stays frozen until its own renewal is answered or the holder is lost.
* **Moved**: the coordinator answered that the session is held under a later epoch. It stops and is dropped.
* **Arriving**: a pull can outlast the 45 s, so the grant of a session whose conversation is still being pulled is
  renewed too (``arriving``). The session is not held here meanwhile: ``grant``, ``sessions`` and the grants file do
  not name the new grant until the pull is done. A pull that is not done after ``ARRIVE_WITHIN_S`` is renewed no
  more: the lease runs out, and another computer can take the session.
* **Release** is sent only for a session whose loop has ended (``ended``).
* **The grants are readable**: ``grant`` gives a held session's grant as last renewed, and with ``grants_file`` every
  change of them is written to that file, for the sync loop, which is another process (``fabric.sync.granted``). The
  file keeps the last grant of a session that moved away or was released, until the session is held here again: the
  rows this computer wrote and has not pushed yet go under it, and the receiver applies them or files them as a tail.

``on_stop(session_id, reason)`` is where the gateway ends the session's work: no new model call, no new tool call,
running commands killed within ``ORPHAN_GRACE_S``.
"""
from __future__ import annotations

import contextlib
import enum
import json
import logging
import os
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from fabric.contracts import wire

from .clock import sleep_counting_clock

logger = logging.getLogger(__name__)

RENEW_EVERY_S = 15.0
STOP_AFTER_S = 45.0
ORPHAN_GRACE_S = 10.0
CONFIRM_WITHIN_S = 15.0
ARRIVE_WITHIN_S = 600.0     # a pull still running then is stuck; one takes about a minute per 4,000 messages
LEFT_KEPT = 256             # sessions that left whose last grant the grants file still names
RENEW_PATH, RELEASE_PATH, PROGRESS_PATH = "/session/renew", "/session/release", "/session/progress"

#: ``post(path, body) -> the answer``; raises OSError (no answer, or not a 2xx) or ValueError (not JSON).
Post = Callable[[str, dict], Any]


class HolderWord(enum.Enum):
    """What the chat's holder last told this computer about a session (FAB-H3 supplies it)."""
    NOTHING = "nothing"
    COORDINATOR_UNREACHABLE = "coordinator_unreachable"
    LOST = "lost"


class LoopStillRunning(RuntimeError):
    """A release was asked for a session whose loop has not ended."""


@dataclass
class _Held:
    grant: dict
    acked_at: float
    confirmed_at: float
    progress_at_ms: int = 0
    frozen: bool = False
    stopped: str = ""       # "" = may work; else why it stopped
    ended: bool = False


def http_post(base_url: str, token: str = "", timeout_s: float = 5.0) -> Post:
    """A ``post`` that sends JSON to the coordinator at *base_url* (urllib's errors are OSErrors)."""
    def post(path: str, body: dict) -> Any:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(base_url.rstrip("/") + path, json.dumps(body).encode(), headers)
        with urllib.request.urlopen(request, timeout=timeout_s) as reply:
            return json.loads(reply.read())
    return post


class LeaseClient:
    def __init__(self, host: str, post: Post, *, clock: Optional[Callable[[], float]] = None,
                 holder_word: Callable[[str], HolderWord] = lambda _session_id: HolderWord.NOTHING,
                 on_stop: Callable[[str, str], None] = lambda _session_id, _reason: None,
                 keys: Optional[Mapping[str, bytes]] = None, grants_file: Optional[Path] = None):
        self.host, self._post, self._clock = host, post, clock or sleep_counting_clock()
        self._holder_word, self._on_stop, self._keys, self._grants_file = holder_word, on_stop, keys, grants_file
        self._held: dict[str, _Held] = {}
        self._arriving: dict[str, _Held] = {}   # renewed, and not held yet
        self._left: dict[str, dict] = {}    # the last grant of a session no longer held, newest last
        if grants_file is not None:         # what the process before this one held: its unpushed rows go under them
            with contextlib.suppress(OSError, ValueError):
                self._left = dict(json.loads(grants_file.read_text(encoding="utf-8")))
        self._lock = threading.Lock()
        self._renewed_at = self._clock()

    def now(self) -> float:
        """The lease clock. Read it BEFORE sending a grant request and pass it to ``adopt``."""
        return self._clock()

    def adopt(self, grant: Mapping[str, Any], sent_at: float) -> None:
        """Hold the session of *grant*, which the coordinator gave in answer to a request sent at *sent_at*."""
        with self.arriving(grant, sent_at):
            pass

    @contextlib.contextmanager
    def arriving(self, grant: Mapping[str, Any], sent_at: float) -> Iterator[None]:
        """Renew *grant* while the block pulls its session, and hold the session, as last renewed, once it is done. A
        block that raises holds nothing. A session that moved meanwhile is held stopped, until its next renewal."""
        if grant["host"] != self.host:
            raise ValueError(f"the grant is for {grant['host']}, not {self.host}")
        session_id, held = grant["session_id"], _Held(dict(grant), sent_at, self._clock())
        with self._lock:
            self._arriving[session_id] = held
        try:
            yield
        except BaseException:
            with self._lock:
                del self._arriving[session_id]
            raise
        with self._lock:
            del self._arriving[session_id]
            held.confirmed_at, self._held[session_id] = self._clock(), held
            self._left.pop(session_id, None)
        self._publish()

    def grant(self, session_id: str) -> Optional[dict]:
        """The grant this computer holds *session_id* under, as last renewed; None for a session it does not hold.
        A stopped session still has one: its last rows are pushed under it."""
        with self._lock:
            held = self._held.get(session_id)
            return dict(held.grant) if held is not None else None

    def _publish(self) -> None:
        """Write every held grant, and the last grant of each session that left, to ``grants_file``: whole, under a
        new name of its own first, readable by this user only."""
        if self._grants_file is None:
            return
        with self._lock:
            grants = {**self._left, **{session_id: held.grant for session_id, held in self._held.items()}}
            handle, fresh = tempfile.mkstemp(dir=self._grants_file.parent, prefix=self._grants_file.name + ".")
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as file:
                    file.write(json.dumps(grants))
                os.replace(fresh, self._grants_file)
            except BaseException:
                os.unlink(fresh)
                raise

    def confirm(self, sessions: Mapping[str, Optional[int]]) -> None:
        """The gateway, from the loop that runs them: these sessions are in a live process. Each value is the
        session's last progress time in ms since the Unix epoch, or None."""
        now = self._clock()
        with self._lock:
            for session_id, progress_at_ms in sessions.items():
                held = self._held.get(session_id)
                if held is not None:
                    held.confirmed_at = now
                    held.progress_at_ms = progress_at_ms or held.progress_at_ms

    def sessions(self) -> dict[str, dict]:
        with self._lock:
            return {sid: {"epoch": h.grant["epoch"], "stopped": h.stopped, "frozen": h.frozen, "ended": h.ended}
                    for sid, h in self._held.items()}

    def may_work(self, session_id: str) -> bool:
        """Ask before every model call and every tool call. False for a session this computer does not hold."""
        return self._check(session_id)

    def stop(self, session_id: str, reason: str) -> None:
        """Stop a session for a reason of the caller's (the holder link was lost for 30 s). It does not work again
        on this grant."""
        self._check(session_id, stop=reason)

    def ended(self, session_id: str) -> None:
        """The gateway: this session's loop has ended and its commands are dead. It is not renewed again."""
        with self._lock:
            held = self._held.get(session_id)
            if held is not None:
                held.ended, held.stopped = True, held.stopped or "ended"

    def release(self, session_id: str) -> bool:
        """Give the session back so that another computer need not wait for it. True when the coordinator took it."""
        with self._lock:
            held = self._held.get(session_id)
            if held is None:
                return False
            if not held.ended:
                raise LoopStillRunning(f"{session_id}: release only after its loop has ended")
            grant = held.grant
        answer = self._post(RELEASE_PATH, {"v": wire.VERSION, "host": self.host, "grants": [grant]})
        released = isinstance(answer, dict) and session_id in (answer.get("released") or [])
        if released:
            with self._lock:
                self._held.pop(session_id, None)
                self._leave(session_id, grant)
            self._publish()
        return released

    def _leave(self, session_id: str, grant: dict) -> None:
        """Under the lock: keep *grant* for the rows of *session_id* that are still to be pushed."""
        self._left[session_id] = grant
        while len(self._left) > LEFT_KEPT:
            del self._left[next(iter(self._left))]

    def _check(self, session_id: str, stop: str = "") -> bool:
        word = self._holder_word(session_id)
        with self._lock:
            held = self._held.get(session_id)
            if held is None:
                return False
            if word is HolderWord.LOST:
                held.frozen = False
            elif word is HolderWord.COORDINATOR_UNREACHABLE and not held.stopped:
                held.frozen = True
            was = held.stopped
            if stop and was in ("", "lease"):
                held.stopped = stop
            elif not was and not held.frozen and self._clock() - held.acked_at >= STOP_AFTER_S:
                held.stopped = "lease"
            now_stopped = held.stopped
        if now_stopped and now_stopped != was:
            self._on_stop(session_id, now_stopped)
        return not now_stopped

    def tick(self) -> None:
        """Call about once a second: stops what has run out, and renews when 15 s have passed."""
        with self._lock:
            sessions = list(self._held)
        for session_id in sessions:
            self._check(session_id)
        if self._clock() - self._renewed_at >= RENEW_EVERY_S:
            self.renew_once()

    def run(self, stop: threading.Event, tick_s: float = 1.0) -> None:
        while not stop.wait(tick_s):
            self.tick()

    def renew_once(self) -> None:
        sent = self._renewed_at = self._clock()
        with self._lock:
            shown = {sid: h.grant for sid, h in self._held.items()
                     if not h.ended and sent - h.confirmed_at <= CONFIRM_WITHIN_S}
            # Nothing confirms these: ``confirmed_at`` is when the pull began.
            shown.update({sid: h.grant for sid, h in self._arriving.items() if sent - h.confirmed_at <= ARRIVE_WITHIN_S})
            progress = {sid: h.progress_at_ms for sid, h in self._held.items() if sid in shown and h.progress_at_ms}
        if not shown:
            return
        try:
            answer = self._post(RENEW_PATH, {"v": wire.VERSION, "host": self.host, "grants": list(shown.values())})
        except (OSError, ValueError) as exc:  # the coordinator did not answer: nothing is acknowledged
            logger.warning("lease renewal for %d session(s) got no answer: %s", len(shown), exc)
            return
        errors = wire.validate("renew_answer", answer)
        if errors:
            logger.warning("lease renewal answer refused: %s", "; ".join(errors[:3]))
            return
        moved = []
        with self._lock:
            for item in answer["answers"]:
                arriving = self._arriving.get(item["session_id"])
                held = arriving or self._held.get(item["session_id"])
                if held is None or held.grant is not shown.get(item["session_id"]):
                    continue
                held.frozen = False
                if item["result"] == "moved" and arriving:
                    held.stopped = "lease"
                elif item["result"] == "moved":
                    moved.append(item["session_id"])
                    self._leave(item["session_id"], self._held.pop(item["session_id"]).grant)
                elif item["result"] == "renewed" and self._is_mine(item["grant"], held.grant):
                    held.grant, held.acked_at = item["grant"], sent
                    if held.stopped == "lease":
                        held.stopped = ""
                else:
                    logger.warning("lease renewal refused for one session: %s", item.get("reason", "not its grant"))
        for session_id in moved:
            self._on_stop(session_id, "moved")
        try:
            self._publish()
        except OSError as exc:  # the lease is held all the same; the next renewal writes the file again
            logger.warning("the grants file %s was not written: %s", self._grants_file, exc)
        if progress:
            try:
                self._post(PROGRESS_PATH, {"host": self.host, "progress_ms": progress})
            except (OSError, ValueError) as exc:  # shown only; the lease does not depend on it
                logger.debug("progress times not sent: %s", exc)

    def _is_mine(self, grant: Mapping[str, Any], old: Mapping[str, Any]) -> bool:
        if grant["host"] != self.host or grant["epoch"] != old["epoch"]:
            return False
        return self._keys is None or not wire.verify_grant(grant, self._keys)


def lease_client(profile_config: Any, host: str, post: Post, **options: Any) -> Optional[LeaseClient]:
    """The lease client for a profile whose ``placement.sessions`` reads ``fabric``; None for any other value
    (today's path: no lease, nothing sent)."""
    if wire.read_switch("placement.sessions", profile_config) != "fabric":
        return None
    return LeaseClient(host, post, **options)
