"""What the checks of one command share: the CPU time one terminal call has used, and the refusal of a check that ran
out of memory or stack.

Imports nothing from this package, for the reason :mod:`approval.detection.match_steps` gives.
"""

import contextlib
import functools
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

# CPU seconds the checks of the current terminal call have used, in a list: the lifecycle guard runs in a thread of its
# own, with a copy of the caller's context, and adds to the same one.
call_cpu: ContextVar[list[float] | None] = ContextVar("approval_terminal_call_cpu", default=None)


@contextlib.contextmanager
def one_terminal_call() -> Iterator[None]:
    """Every ``parser_budget.time_limit(whole_command=True)`` inside gets what the ones before it left."""
    token = call_cpu.set([0.0])
    try:
        yield
    finally:
        call_cpu.reset(token)


def refuse_without_room(refuse: Callable[[], Any]) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Decorator: a check that runs out of memory or stack ends in *refuse*, called once the check has let go of what
    it held. Build the refusal's text beforehand: there may be no room for it by then."""
    def decorate(check: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(check)
        def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
            try:
                return check(*args, **kwargs)
            except (MemoryError, RecursionError):
                pass
            return refuse()
        return guarded
    return decorate
