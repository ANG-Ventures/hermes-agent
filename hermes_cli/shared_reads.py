"""One picker listing reads each settings file once, not once per provider.

A listing asks the same questions for every provider row: the profile's secrets, whether its plugin config changed.
Each answer costs several stats and file reads, and each of those gives up the GIL, so on a gateway with hundreds of
threads a listing of ~320 rows took more than five minutes (t_84b088a6).
"""

import contextvars
import threading
from contextlib import contextmanager
from typing import Callable, Hashable, Optional, TypeVar

T = TypeVar("T")


class _Reads:
    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.values: dict[Hashable, object] = {}


_reads: contextvars.ContextVar[Optional[_Reads]] = contextvars.ContextVar("shared_reads", default=None)


def _active() -> Optional[dict[Hashable, object]]:
    # A thread started with a copied context outlives the listing: it reads the live files.
    reads = _reads.get()
    return reads.values if reads is not None and reads.owner == threading.get_ident() else None


@contextmanager
def shared_reads():
    """Let :func:`shared_read` answer from the first read until the block ends. A nested block joins the outer one."""
    if _active() is not None:
        yield
        return
    token = _reads.set(_Reads())
    try:
        yield
    finally:
        _reads.reset(token)


def shared_read(key: Hashable, read: Callable[[], T]) -> T:
    """``read()``, once per *key* inside a :func:`shared_reads` block and on every call outside one. *key* must name
    everything that picks the answer (the home above all: one process serves many profiles)."""
    values = _active()
    if values is None:
        return read()
    if key not in values:
        values[key] = read()
    return values[key]


def already_read(key: Hashable) -> bool:
    """Whether this block has recorded *key* (:func:`record_read`)."""
    values = _active()
    return values is not None and key in values


def record_read(key: Hashable) -> None:
    values = _active()
    if values is not None:
        values[key] = True
