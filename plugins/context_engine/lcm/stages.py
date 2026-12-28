"""Steps of one LCM compaction: each is reported to the host's watchdog and timed.

After the summary call returns, LCM still maps, stores and assembles. On a busy host that took minutes in silence, so
the host dropped the attempt and named the summary model, and no log line said where the time went (2026-12-28).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from typing import TypeVar

from agent.build_stage_clock import BuildStageClock
from agent.conversation_compression_deadline import note_local_progress as note_progress


_Row = TypeVar("_Row")


def reporting_progress(rows: Sequence[_Row], *, every: int) -> Iterator[_Row]:
    """*rows*, with a progress report before each *every* of them."""
    for start in range(0, len(rows), every):
        note_progress()
        yield from rows[start : start + every]


def describe_condensations(condensations: list[tuple[int, int]]) -> str:
    """`` condense=[d0→d1,d1→d2]``: each level is its own summary call, the usual reason a compaction is slow."""
    return " condense=[%s]" % ",".join(f"d{a}→d{b}" for a, b in condensations) if condensations else ""


class CompactionStages:
    def __init__(self) -> None:
        self._clock = BuildStageClock("lcm_compaction_stages")
        self._stage = "store input"
        self._summary_ready = False

    def enter(self, stage: str, *, summary_ready: bool = False, waits_for_model: bool = False) -> None:
        self._summary_ready |= summary_ready
        self._clock.lap(self._stage)
        step = f"{stage}, {'after the summary was ready' if self._summary_ready else 'before the summary'}"
        note_progress("" if waits_for_model and not self._summary_ready else step)  # raises when cancelled: the stage before is the last one
        self._stage = stage

    def finish(self, session: str, status: str) -> None:
        self._clock.lap(self._stage)
        self._clock.finish(session, status=status, last=self._stage)


# Per context, not on the engine: a dropped attempt still runs beside its retry on the same engine.
_stages: ContextVar[CompactionStages | None] = ContextVar("lcm_compaction_stages", default=None)


def enter_stage(stage: str, *, summary_ready: bool = False, waits_for_model: bool = False) -> None:
    """Start *stage*; raises when the host cancelled the attempt. ``summary_ready``: the attempt now has its summary.
    ``waits_for_model``: a timeout here is the summary model's, unless an earlier pass already got a summary."""
    stages = _stages.get()
    if stages is not None:
        stages.enter(stage, summary_ready=summary_ready, waits_for_model=waits_for_model)


@contextlib.contextmanager
def compaction_stages(engine) -> Iterator[None]:
    """Time one ``compress`` call: one ``PHASE=lcm_compaction_stages`` line when it took a second or more, also when
    it was cancelled or failed."""
    stages = CompactionStages()
    token = _stages.set(stages)
    status = "raised"
    try:
        note_progress("store input, before the summary")
        yield
        status = engine._last_compression_status
    finally:
        _stages.reset(token)
        stages.finish(engine._session_id, status)
