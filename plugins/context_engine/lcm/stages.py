"""Steps of one LCM compaction: each is reported to the host's watchdog and timed.

After the summary call returns, LCM still maps, stores and assembles. On a busy host that took minutes in silence, so
the host dropped the attempt and named the summary model, and no log line said where the time went (2026-12-28).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar

from agent.build_stage_clock import BuildStageClock
from agent.conversation_compression_deadline import note_local_progress as note_progress


def note_row(place: int, *, every: int) -> None:
    """A progress report at every *every*-th row of a long loop."""
    if place % every == 0:
        note_progress()


def describe_condensations(condensations: list[tuple[int, int]]) -> str:
    """`` condense=[d0→d1,d1→d2]``: each level is its own summary call, the usual reason a compaction is slow."""
    return " condense=[%s]" % ",".join(f"d{a}→d{b}" for a, b in condensations) if condensations else ""


class CompactionStages:
    """One ``compress`` call: the step it is in, and what it stored so far."""

    def __init__(self, engine) -> None:
        self._clock = BuildStageClock("lcm_compaction_stages")
        self._stage = "store input"
        self._summary_ready = False
        self._session, self._frontier = engine._session_id, engine._last_compacted_store_id
        self.store_lock = threading.Lock()
        self.nodes: list[int] = []

    def enter(self, stage: str, *, summary_ready: bool = False, waits_for_model: bool = False) -> None:
        self._summary_ready |= summary_ready
        self._clock.lap(self._stage)
        step = f"{stage}, {'after the summary was ready' if self._summary_ready else 'before the summary'}"
        note_progress("" if waits_for_model else step)  # raises when cancelled: the stage before is the last one
        self._stage = stage

    def undo(self, engine) -> None:
        """Take back what an unfinished call stored. The host keeps the original messages, so a node left behind would
        cover them twice and an advanced frontier would leave the next summary without its source rows."""
        with self.store_lock:
            nodes, self.nodes = self.nodes, []
            if not nodes:
                return
            engine._dag.delete_nodes(nodes)
            engine._purge_embeddings_for_nodes(nodes)
            if engine._session_id == self._session:
                engine._last_compacted_store_id = self._frontier

    def finish(self, session: str, status: str) -> None:
        self._clock.lap(self._stage)
        self._clock.finish(session, status=status, last=self._stage)


# Per context, not on the engine: a dropped attempt still runs beside its retry on the same engine.
_stages: ContextVar[CompactionStages | None] = ContextVar("lcm_compaction_stages", default=None)


def enter_stage(stage: str, *, summary_ready: bool = False, waits_for_model: bool = False) -> None:
    """Start *stage*; raises when the host cancelled the attempt. ``summary_ready``: the attempt now has its summary.
    ``waits_for_model``: a timeout here is the summary model's, so the host asks the next one."""
    stages = _stages.get()
    if stages is not None:
        stages.enter(stage, summary_ready=summary_ready, waits_for_model=waits_for_model)


@contextlib.contextmanager
def storing(stage: str) -> Iterator[Callable[[int], None]]:
    """Start *stage*, which stores a node: pass its id to the yielded call. A cancelled attempt raises here and stores nothing;
    the lock keeps the retry's ``undo`` from running between that check and the write."""
    stages = _stages.get()
    if stages is None:
        yield lambda _node_id: None
        return
    with stages.store_lock:
        stages.enter(stage)
        yield stages.nodes.append


@contextlib.contextmanager
def compaction_stages(engine) -> Iterator[None]:
    """Time one ``compress`` call: one ``PHASE=lcm_compaction_stages`` line when it took a second or more, also when
    it was cancelled or failed. A call that raises leaves no node and no advanced frontier."""
    if engine._open_compaction is not None:
        engine._open_compaction.undo(engine)  # the attempt this one replaces may still be unwinding
    stages = engine._open_compaction = CompactionStages(engine)
    token = _stages.set(stages)
    status = "raised"
    try:
        note_progress("store input, before the summary")
        yield
        status = engine._last_compression_status
        if engine._open_compaction is stages:
            engine._open_compaction = None
    except BaseException:
        stages.undo(engine)
        raise
    finally:
        _stages.reset(token)
        stages.finish(engine._session_id, status)
