"""``hermes kanban complete --dry-run``: run the close checks of ``complete_task`` and leave nothing behind (t_9b1f298d).

The checks are the real ones, on the real path, so they cannot drift from the close. While a dry run is active:

* ``write_txn`` rolls every outer transaction back (:func:`discard`), audit events included;
* a check called through :func:`gate` / :func:`refuse` prints its refusal and the run goes on to the next check;
* what would write outside the board (GitHub, attachments, a survivor push, a spawned evaluator) asks :func:`active`;
* the close ends at :func:`stop` or :func:`finish`, which raise :class:`Ended` before anything is final.

Outside a dry run every function here does nothing, or just calls the check.
"""
from __future__ import annotations

import contextlib
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional


@dataclass
class _Run:
    task_id: str = ""
    refused: bool = False


_RUN: ContextVar[Optional[_Run]] = ContextVar("kanban_close_dry_run", default=None)


class Ended(Exception):
    """The dry run of one card reached its end. ``refused``: a check on the way refused the close."""

    def __init__(self, run: _Run, outcome: str):
        self.refused = run.refused
        verdict = f"REFUSED: {run.task_id}" if run.refused else f"OK: {run.task_id} {outcome}"
        super().__init__(f"{verdict} (dry run, nothing written)")


class Discarded(Exception):
    """Rolls the open ``write_txn`` back; only ``write_txn`` sees it."""


def active() -> bool:
    return _RUN.get() is not None


@contextlib.contextmanager
def scope(args: Any) -> Iterator[None]:
    """Around one CLI verb: a dry run when it is ``complete --dry-run``."""
    if getattr(args, "kanban_action", None) != "complete" or not getattr(args, "dry_run", False):
        yield
        return
    from hermes_cli import kanban_db as kb
    # A board's first open in this process may migrate its schema, and that must commit. An error here comes again,
    # and is reported, when the verb opens the board.
    with contextlib.suppress(Exception), kb.connect_closing():
        pass
    token = _RUN.set(_Run())
    try:
        yield
    finally:
        _RUN.reset(token)


def begin(task_id: str, refusal: Optional[str]) -> bool:
    """Start on ``task_id``, with the ``refusal`` the caller's own gates gave. False outside a dry run."""
    run = _RUN.get()
    if run is None:
        return False
    run.task_id, run.refused = task_id, bool(refusal)
    if refusal:
        print(refusal, file=sys.stderr)
    return True


def gate(check: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``check(...)``. In a dry run a refusal is printed and the result is None."""
    if not active():
        return check(*args, **kwargs)
    try:
        return check(*args, **kwargs)
    except Exception as exc:  # health: allow BLE001 -- whatever it is ends the real close too; its text is the answer
        refuse(exc)
        return None


def refuse(exc: Exception) -> None:
    """``raise exc``. In a dry run print it and go on."""
    run = _RUN.get()
    if run is None:
        raise exc
    from hermes_cli.kanban_survivor import render_override_hint
    run.refused = True
    print(f"cannot complete {run.task_id}: {render_override_hint(exc)}", file=sys.stderr)


def unchecked(what: str) -> None:
    """Say what only the real close can find out."""
    print(f"not checked by a dry run: {what}", file=sys.stderr)


def discard() -> None:
    """End of an outer ``write_txn``."""
    if active():
        raise Discarded


def stop(outcome: str) -> None:
    """The close would end here with ``outcome``."""
    run = _RUN.get()
    if run is not None:
        raise Ended(run, outcome)


def refuse_and_stop(why: str) -> None:
    """The close would end here, refused, with no exception of its own."""
    if active():
        refuse(ValueError(why))
        stop("")


def finish(conn: Any, task_id: str, metadata: Any) -> None:
    """Every check has run and the card would be done; what is left is whether its declared artifacts can be kept."""
    if active():
        from hermes_cli import kanban_db as kb
        gate(kb._persist_scratch_completion_artifacts, conn, task_id, dict(metadata or {}))
        stop("would be done")


def ready(repo: str, number: int | str) -> int:
    """Stands in for the flip of a draft PR to ready."""
    unchecked(f"whether the draft {repo}#{number} can be marked ready")
    return 0
