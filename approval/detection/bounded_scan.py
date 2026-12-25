"""One CPU limit for a whole scan, and the refusal of a scan that did not finish.

For the scans outside the approval gate: the gateway-lifecycle guard as the terminal, cron and execute_code run it.
Its own module for the reason :mod:`approval.detection.match_steps` gives.
"""

import ast
import contextlib
import logging
from collections.abc import Callable, Iterator

from approval.detection import parser_budget as _parser_budget

logger = logging.getLogger(__name__)

_SCAN_TIME_REFUSAL = "the scan ran out of CPU time before it had read everything; use smaller, simpler commands or scripts"
_SCAN_ROOM_REFUSAL = "the scan ran out of memory or stack before it had read everything; retry, or use smaller, simpler commands or scripts"


@contextlib.contextmanager
def scan_clock() -> Iterator[_parser_budget._Budget]:
    """Run the scans inside on one CPU clock, the enclosing scan's if there is one: ``ScanTimeExceeded`` once
    ``parser_budget.SCAN_CPU_SECONDS`` are used up. Steps are not limited, so a scan that ends in time is unchanged."""
    if (clock := _parser_budget._active.get()) is not None:
        yield clock
        return
    clock = _parser_budget._Budget(1 << 62)
    token = _parser_budget._active.set(clock)
    try:
        yield clock
    finally:
        _parser_budget._active.reset(token)


def scan_within_limit(
    scan: Callable[[], tuple[bool, str | None, str | None]],
) -> tuple[bool, str | None, str | None]:
    """The ``(unsafe, refusal, hit)`` of *scan*, run on one :func:`scan_clock`. A scan that uses up its CPU time,
    memory or stack, or meets text it cannot read, refuses."""
    nested = _parser_budget._active.get() is not None  # part of another scan (a plist's argv): its limit, and its answer
    try:
        with scan_clock() as clock:
            verdict = scan()
            if not verdict[0]:
                clock.check_time()  # a best-effort step on the way may have dropped the exception
            return verdict
    except (_parser_budget.ScanTimeExceeded, MemoryError, RecursionError) as stop:
        if nested:
            raise
        refusal = (str(stop) or _SCAN_TIME_REFUSAL) if isinstance(stop, _parser_budget.ScanTimeExceeded) else _SCAN_ROOM_REFUSAL
        with contextlib.suppress(MemoryError, RecursionError):
            logger.warning("lifecycle guard scan stopped: %s; failing closed", refusal)
        return True, refusal, None


def parse_python(source: str) -> ast.Module:
    """``ast.parse`` for a scan: source nested thousands of levels deep (Python cannot run it either) is unreadable."""
    try:
        return ast.parse(source)
    except (MemoryError, RecursionError):
        raise _parser_budget.UnreadableCommand(
            "Python source nested too deeply to parse; write it with less nesting") from None
