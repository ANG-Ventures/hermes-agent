"""Facts about an execution. Admission writes own note_admission, begin and discard."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class TurnFacts:
    turn_id: str
    session_id: str
    head_admission_id: str
    owner_epoch: int
    generation: int
    cause: str
    started_at: float
    resume_of: str | None = None
    attempt: int = 1
    stop_cause: str | None = None
    restart_id: str | None = None
    user_row: int | None = None
    reply_row: int | None = None
    ended_at: float | None = None


@runtime_checkable
class TurnFactsRepository(Protocol):
    def move(self, *, admission_id: str, before: str | None) -> bool:
        """Move within one queue, to its end if before is None. Refuse nonqueued ids."""
        ...

    def queued_with_key(self, *, session_id: str, coalesce_key: str) -> str | None: ...

    def stop(self, *, turn_id: str, cause: str, restart_id: str | None = None) -> bool:
        """Record only the first stop, including its optional restart identity."""
        ...

    def stop_running(self, *, turns: Sequence[tuple[str, int]], cause: str, restart_id: str | None = None) -> int:
        """``stop`` for the unfinished turn of each ``(session id, generation)``, all in one transaction. A turn that
        ended, was never recorded or already has a cause is left alone. How many took the cause."""
        ...

    def finish(self, *, turn_id: str, user_row: int | None, reply_row: int | None) -> bool: ...

    def get(self, turn_id: str) -> TurnFacts | None: ...

    def execution(self, *, session_id: str, generation: int, head_admission_id: str) -> tuple[TurnFacts, int | None] | None:
        """The claim's facts (even if ended) and transcript watermark, or None without a matching execution."""
        ...

    def cut(self, *, before_epoch: int) -> list[TurnFacts]:
        """Unfinished executions owned by earlier epochs, oldest first. One a surviving worker still runs for
        this epoch or a later one is not cut."""
        ...
