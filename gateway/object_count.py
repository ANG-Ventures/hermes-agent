"""Which objects the gateway process holds, as one log line every few hours. Off by default.

``gateway.object_count_interval_hours: N`` writes ``PHASE=object_count`` every N hours, first N hours after the start:
the types with the most live objects. Two lines apart in time name what a growing heap is made of (t_caf5855c).
Most of a heap is plain dicts, so those are also told apart by their first keys.
"""
from __future__ import annotations

import gc
import logging
import threading
import time
from collections import Counter
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

TOP_TYPES = 30
TOP_SHAPES = 15
SHAPE_KEYS = 4
SAMPLE_MAX = 1_000_000
# A dict shape is logged only when this share of the dicts has it: then its keys are field names written in code. The
# keys of a rarer one can be a person's data.
SHAPE_MIN_SHARE = 0.01


def _type_name(kind: type) -> str:
    return kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"


def _shape(found: dict) -> Optional[tuple[str, ...]]:
    """The first keys of a dict that looks like a record, else None."""
    keys = []
    try:
        for key in found:
            if type(key) is not str or len(key) > 40 or not key.isidentifier():
                return None
            keys.append(key)
            if len(keys) == SHAPE_KEYS:
                break
    except RuntimeError:  # another thread changed it meanwhile
        return None
    return tuple(keys) or None


def _top(counts: Iterable[tuple[str, int]], stride: int) -> str:
    return ",".join(f"{name}:{count * stride}" for name, count in counts) or "-"


def object_count_line() -> str:
    """Count the objects the collector tracks. What was frozen after boot is not among them. Listing them stops every
    thread (``stopped_ms``), for about a sixth of what a full collection of the same heap takes; types are then counted
    on an even sample."""
    started = time.perf_counter()
    objects = gc.get_objects()
    total = len(objects)
    stride = max(1, -(-total // SAMPLE_MAX))
    sample = objects[::stride]
    del objects
    stopped_ms = (time.perf_counter() - started) * 1000
    types: Counter[type] = Counter(map(type, sample))
    shapes = Counter(shape for found in sample if type(found) is dict and (shape := _shape(found)))
    del sample
    common = [("{" + "|".join(shape) + "}", count) for shape, count in shapes.most_common(TOP_SHAPES)
              if count >= types[dict] * SHAPE_MIN_SHARE]
    return (f"PHASE=object_count objects={total} stride={stride} stopped_ms={stopped_ms:.0f} "
            f"types={_top(((_type_name(kind), count) for kind, count in types.most_common(TOP_TYPES)), stride)} "
            f"dict_shapes={_top(common, stride)}")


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
