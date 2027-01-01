"""Which objects the gateway process holds, as one log line every few hours. Off by default.

``gateway.object_count_interval_hours: N`` writes ``PHASE=object_count`` every N hours, first N hours after the start:
the types with the most live objects. Two lines apart in time name what a growing heap is made of (t_caf5855c).
Most of a heap is plain dicts, so those are also told apart by their first keys.
"""
from __future__ import annotations

import gc
import logging
import random
import sys
import threading
import time
from collections import Counter
from itertools import islice
from types import CodeType, FunctionType, ModuleType
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

TOP_TYPES = 30
TOP_SHAPES = 15
SHAPE_KEYS = 4
SAMPLE_MAX = 1_000_000
# A dict shape is logged only when this share of the dicts has it.
SHAPE_MIN_SHARE = 0.01


def _type_name(kind: type) -> str:
    return kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"


def _words_in_code() -> set[str]:
    """The identifiers that loaded code spells out as string constants. Any other dict key can be a person's data."""
    held = [found for module in list(sys.modules.values()) if isinstance(module, ModuleType)
            for found in list(vars(module).values())]
    held += [found for kind in held if issubclass(type(kind), type) for found in list(vars(kind).values())]
    todo: list[Any] = []
    for found in held:  # type(), not isinstance: that would ask a lazy proxy to resolve
        if type(found) in (staticmethod, classmethod):
            found = found.__func__
        elif type(found) is property:
            found = found.fget
        if type(found) is FunctionType:
            todo.append(found)
    words: set[str] = set()
    seen: set[int] = set()
    while todo:
        found = todo.pop()
        if type(found) is str:
            if len(found) <= 40 and found.isidentifier():
                words.add(found)
        elif type(found) in (tuple, frozenset):
            todo += found
        elif type(found) in (FunctionType, CodeType) and id(found) not in seen:
            seen.add(id(found))  # functions can wrap each other in a circle
            todo += found.co_consts if type(found) is CodeType else (found.__code__, vars(found).get("__wrapped__"))
    return words


def _shape(found: dict, words: set[str]) -> Optional[tuple[str, ...]]:
    """The first keys of a dict, ``?`` for each that is not a word in the code."""
    try:
        keys = list(islice(found, SHAPE_KEYS))
    except RuntimeError:  # another thread changed it meanwhile
        return None
    return tuple(key if type(key) is str and key in words else "?" for key in keys) or None


def _top(counts: Iterable[tuple[str, int]], scale: float) -> str:
    return ",".join(f"{name}:{count * scale:.0f}" for name, count in counts) or "-"


def object_count_line() -> str:
    """Count the objects the collector tracks. What was frozen after boot is not among them. Listing them stops every
    thread (``stopped_ms``), for less than half of what a full collection of the same heap takes; types are then
    counted on a random sample."""
    started = time.perf_counter()
    objects = gc.get_objects()
    listed = time.perf_counter()
    total = len(objects)
    # Random, not every n-th: types allocated in turn would fall in step with a fixed distance.
    sample = random.choices(objects, k=SAMPLE_MAX) if total > SAMPLE_MAX else objects
    sampled_at = time.perf_counter()
    del objects
    stopped_ms = (listed - started + time.perf_counter() - sampled_at) * 1000
    scale = total / len(sample)
    types: Counter[type] = Counter(map(type, sample))
    words = _words_in_code()
    shapes = Counter(shape for found in sample if type(found) is dict and (shape := _shape(found, words)))
    sampled = len(sample)
    del sample
    common = [("{" + "|".join(shape) + "}", count) for shape, count in shapes.most_common(TOP_SHAPES)
              if count >= types[dict] * SHAPE_MIN_SHARE]
    return (f"PHASE=object_count objects={total} sampled={sampled} stopped_ms={stopped_ms:.0f} "
            f"types={_top(((_type_name(kind), count) for kind, count in types.most_common(TOP_TYPES)), scale)} "
            f"dict_shapes={_top(common, scale)}")


class ObjectCounter:
    """Armed on construction, on its own thread; :meth:`stop` ends it."""

    def __init__(self, every_s: float) -> None:
        self._every_s, self._stopped = every_s, threading.Event()
        # health: allow HX012 -- counts the whole process and reads no profile state
        threading.Thread(target=self._run, name="object-count", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(self._every_s):
            try:
                logger.info("%s", object_count_line())
            except Exception:
                logger.warning("object count failed", exc_info=True)


def start_object_counter(config: Any) -> Optional[ObjectCounter]:
    hours = getattr(config, "object_count_interval_hours", 0)
    return ObjectCounter(hours * 3600.0) if hours else None
