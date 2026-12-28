"""How long after a worker's launch the dispatcher takes a pid it cannot see for one that is not there yet."""

from __future__ import annotations

import time
from typing import Optional

_launches: dict[tuple[str, float], float] = {}      # (card, started_at) -> monotonic time this process first saw it running


def launching(task_id: str, started_at: Optional[float], grace: float) -> bool:
    """Whether the card's worker was started less than ``grace`` seconds ago, so that its pid may not be visible yet.
    ``started_at`` is wall time: once the clock was set back an hour a dead worker read as just started until the clock
    had caught up, and its card never started again. So the wait also ends once this process has seen the start for that
    long on the clock nothing can set."""
    if started_at is None:
        return False
    now = time.monotonic()
    if time.time() - started_at >= grace:
        _launches.pop((task_id, started_at), None)
        return False
    if len(_launches) > 1000:       # starts that ended before a later look
        for key in [k for k, seen in _launches.items() if now - seen > grace]:
            del _launches[key]
    return now - _launches.setdefault((task_id, started_at), now) < grace
