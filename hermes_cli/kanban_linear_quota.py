"""One view of Linear's request quota for every process with the same credentials (t_bffe6909).

Linear gives the app one bucket of requests for all boards, refills it evenly over the hour and says on every reply how
much is left. The last reply is kept in ``kanban_home()/cache/linear-quota/<credentials key>.json``: ``limit``,
``remaining``, ``points_remaining``, ``read_at``, and ``wait_until`` after a refusal (times in epoch seconds). Whoever
sends next adds the refill since then, and pauses while less than its reserve is left. A missing or unreadable file means
unknown: send. No limit is assumed anywhere, it is read from the header.
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Optional

from hermes_cli.kanban_linear_rebuild import SyncLockRefused, board_sync_lock
from hermes_cli.kanban_linear_token import replace_private
from hermes_cli.linear_client import retry_after

PACED = "linear_quota_paced"   # the reason code of everything that waits for the quota
# The share of the limit each caller leaves for the ones after it: a first enrolment, then linear-sync. Claims, inline
# verbs and --rebuild go on until nothing is left.
ENROL_RESERVE, SYNC_RESERVE = 0.40, 0.10
BATCH_REQUESTS = 10   # a batch is checked before it starts and must end above the reserve
MAX_WAIT_S = 3600.0   # the bucket is full again after an hour, whatever a header says
LONG_PAUSE_S = 600.0   # from here on a paused linear-sync is a failed one
STATES_KEPT_S = 300.0   # how long a claim uses the workflow states the last tick read
now = time.time


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def fresh(rec: dict) -> bool:
    """``rec`` has no read time ``at``, or one of the last :data:`STATES_KEPT_S` seconds."""
    return "at" not in rec or 0 <= now() - (_number(rec["at"]) or 0.0) <= STATES_KEPT_S


def _until_reset(headers: dict) -> float:
    """Seconds to the reset Linear names (``X-RateLimit-Requests-Reset``: epoch milliseconds, or seconds), for a refusal
    without a Retry-After; 60 when it names none, or one that is not ahead of this clock."""
    reset = _number(headers.get("x-ratelimit-requests-reset"))
    if reset is None:
        return 60.0
    ahead = (reset / 1000 if reset > 1e11 else reset) - now()
    return ahead if ahead > 0 else 60.0


class SharedFile:
    """A small JSON record under ``kanban_home()/cache/<kind>``, named after the credentials of ``token_source`` (mode
    0600, changed under a lock and replaced by rename). What cannot be written, or has no credentials key (an injected
    token), is kept in this object alone."""

    def __init__(self, token_source: Any, kind: str, suffix: str = "") -> None:
        self.key, self.kind, self.suffix = getattr(token_source, "key", None), kind, suffix
        self._own: dict = {}

    def path(self):
        from hermes_cli.kanban_db import kanban_home
        return kanban_home() / "cache" / self.kind / f"{(self.key or '')[:32]}{self.suffix}.json"

    def read(self) -> dict:
        try:
            rec = json.loads(self.path().read_text(encoding="utf-8-sig")) if self.key else {}
        except (OSError, ValueError):
            rec = {}
        return {**(rec if isinstance(rec, dict) else {}), **self._own}

    def change(self, **fields: Any) -> None:
        self._own.update(fields)
        if not self.key:
            return
        path = self.path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with board_sync_lock(str(path)):
                replace_private(path, self.read())
        except (OSError, SyncLockRefused):
            return
        self._own = {}


class Quota:
    def __init__(self, token_source: Any) -> None:
        self.file = SharedFile(token_source, "linear-quota")

    def note(self, headers: dict) -> None:
        """Keep what one reply says is left."""
        limit, left = (_number(headers.get(f"x-ratelimit-requests-{name}")) for name in ("limit", "remaining"))
        if limit and left is not None:
            self.file.change(limit=limit, remaining=left, read_at=now(),
                             points_remaining=_number(headers.get("x-ratelimit-complexity-remaining")))

    def refused(self, headers: dict) -> float:
        """Linear refused a whole request: until when nobody sends."""
        until = max(now() + min(retry_after(headers, _until_reset(headers)), MAX_WAIT_S), self.wait_until())
        self.file.change(wait_until=until)
        return until

    def left(self) -> Optional[tuple[float, float]]:
        """``(requests left now, limit)``, None when unknown (a read time ahead of this clock says nothing)."""
        rec = self.file.read()
        limit, remaining, at = (_number(rec.get(k)) for k in ("limit", "remaining", "read_at"))
        if not limit or remaining is None or at is None or at > now() + 60:
            return None
        return min(limit, remaining + max(0.0, now() - at) * limit / 3600), limit

    def wait_until(self, reserve: float = 0.0) -> float:
        """0.0: a request may go. Else when one may that leaves ``reserve`` of the limit."""
        until = _number(self.file.read().get("wait_until")) or 0.0
        if now() < until <= now() + MAX_WAIT_S:
            return until
        got = self.left()
        if got is None:
            return 0.0
        left, limit = got
        need = min(limit, reserve * limit + BATCH_REQUESTS if reserve else 1.0)
        return 0.0 if left >= need else now() + (need - left) * 3600 / limit

    def long_pause(self, board: str, until: float, moved: bool) -> bool:
        """Book how the run of ``board`` ended (``until`` 0.0: not paused). True for a pause of :data:`LONG_PAUSE_S`
        or more, counted from the first of its runs in a row that sent nothing (``moved``: this one sent something)."""
        kept = self.file.read().get("paused")
        kept = kept if isinstance(kept, dict) else {}
        since = now() if moved else min(now(), _number(kept.get(board)) or now())
        paused = {**{b: at for b, at in kept.items() if b != board}, **({board: since} if until else {})}
        if paused != kept:
            self.file.change(paused=paused)
        return bool(until) and until - since >= LONG_PAUSE_S
