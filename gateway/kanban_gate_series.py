"""The per-tick gate series ``<root>/var/gate-ticks.jsonl`` (Fleet Work
Allocation spec v0.3 §3.6, I-8, AC-12; card t_90887924).

ONE line per GATEWAY tick, appended by the tick loop in
``gateway.kanban_watchers`` after the per-board ``dispatch_once`` loop. Never
from ``GateTickBuilder.build()``: ``build()`` is shared with the standalone
daemon and the one-shot CLI (``standalone_builder``), so an append there would
make every ``kanban dispatch --dry-run`` write a line.

Nothing at runtime reads this file. Its readers are offline queries (the I-0
query: ``portable_waiting > 0 AND allowance_unused > 0`` must never hold), the
Phase 0a tick-cost harness and the Phase 5 views. A missing or corrupt series
changes no decision, so every write here is best-effort.

Rotation: the writer renames the live file once per UTC day
(``gate-ticks.<YYYY-MM-DD>.jsonl``, the UTC date of its last write) and keeps
``KEEP_DAYS`` rotated files.

``var/dispatcher-tick.json`` (t_d8da4bc1) is the same tick for a reader that wants one small file instead of
the series: the last tick's wall and slowest step, and the median and p95 of the ticks that ended in the last
``TICK_WINDOW_S``, next to ``TICK_TARGET_S``. :func:`publish` replaces it on every gateway tick; a monitor reads
``median_s`` against ``target_s`` and the age of ``ts``.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import deque
from pathlib import Path
from typing import Any, Mapping, Optional

from utils.files import atomic_json_write

SERIES_FILE = "gate-ticks.jsonl"
KEEP_DAYS = 14
STATUS_FILE = "dispatcher-tick.json"
# The tick's target: a ready card waits at most one tick to be placed, a dead worker one tick to be seen.
TICK_TARGET_S = 20.0
TICK_WINDOW_S = 900.0
# What a restarted gateway reads back to refill the window: 900 s of ticks at ~2 KB a line fits many times over.
_SEED_TAIL_BYTES = 512 * 1024

# Every key a line carries (spec §3.6, v0.3). ``pcore_busy`` is optional:
# written only when the gate samples it (Phase S2).
FIELDS = (
    "ts", "path", "band", "spill_reason", "load1", "cpu_busy", "running",
    "running_local", "running_remote_by_host", "running_last_resort",
    "portable_waiting", "allowance", "allowance_unused", "pool_budget",
    "pool_free_by_host", "tick_ms_cpu", "tick_ms_wall", "boards",
    "rows_routed", "queries",
    # Momus pass 3 on spec v0.3 (t_667f1f6a). R1: the I-0 gate key is
    # per board (``portable_waiting_with_room``); host residual left while a
    # portable row waited is reported apart (``stranded_allowance``). R2:
    # every line says whether a pool plan ran (``pool_planned`` /
    # ``pool_reason``) so an unplanned tick is counted, never silently passed.
    # ``placement_default`` is the flag the tick ran under.
    "portable_waiting_with_room", "stranded_allowance", "pool_planned",
    "pool_reason", "placement_default",
    # t_915b8d2d: the routing pass's wall and the carry size walks inside it (a stage split of tick_ms_wall).
    "route_ms", "carry_scan_ms", "carry_scans_deferred",
    # t_915b8d2d: wall the tick itself spent on pool-host worktree clones.
    "clone_ms",
    # t_97a78e19: wall ms per tick step, summed over boards, plus ``unattributed`` (kanban_tick_steps.record).
    "steps_ms",
    # t_d8da4bc1: the top-level step that took the most wall this tick (``unattributed`` included), and its ms.
    "slowest_step", "slowest_ms",
)


def series_path(root: Path) -> Path:
    return Path(root) / "var" / SERIES_FILE


def _utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def rotate(path: Path, now: float, keep: int = KEEP_DAYS) -> Optional[Path]:
    """Rename ``path`` to ``gate-ticks.<day>.jsonl`` when its last write was on
    an earlier UTC day than ``now``; prune rotated files past ``keep``.
    Returns the rotated path, or None when nothing was renamed."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    day = _utc_day(mtime)
    if day >= _utc_day(now):
        return None
    stem = path.name[: -len(".jsonl")]
    dest = path.with_name(f"{stem}.{day}.jsonl")
    if dest.exists():
        # A clock step back across midnight can give the live file a day that
        # already has an archive: merge into it, never overwrite it.
        _merge_into(dest, path)
    else:
        os.replace(path, dest)
    rotated = sorted(p for p in path.parent.glob(f"{stem}.????-??-??.jsonl"))
    for old in rotated[: max(0, len(rotated) - keep)]:
        old.unlink(missing_ok=True)
    return dest


def _merge_into(dest: Path, live: Path) -> None:
    """Merge ``live`` onto the end of ``dest`` and remove ``live``, crash-safe.

    The merged archive is written to a temp file and swapped in with one
    ``os.replace``, so ``dest`` is always either the old archive or the whole
    merge. A crash after that swap but before ``live`` is unlinked leaves
    ``dest`` already ending in ``live``'s bytes; the retry sees that suffix and
    only unlinks, so no tick record is ever counted twice (the I-0 query sums
    this series)."""
    old = dest.read_bytes()
    data = live.read_bytes()
    if data and old.endswith(data):
        live.unlink()
        return
    if old and not old.endswith(b"\n"):
        old += b"\n"
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink(missing_ok=True)
        _append_all(tmp, old + data)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    live.unlink()


def append_record(path: Path, record: Mapping[str, Any], now: Optional[float] = None) -> None:
    """Append one JSON line (rotating first). Single ``write`` of a line under
    ``O_APPEND``: one gateway writes, so lines never interleave."""
    now = time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True)
    rotate(path, now)
    line = json.dumps(dict(record), separators=(",", ":"), sort_keys=False) + "\n"
    _append_all(path, line.encode("utf-8"))


def _append_all(path: Path, data: bytes) -> None:
    """Append ``data`` whole or not at all: a short or failed write is
    truncated back to the pre-append size, so the file keeps its JSONL
    boundaries and a retried rotation never duplicates records."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        start = os.fstat(fd).st_size
        done = 0
        try:
            while done < len(data):
                n = os.write(fd, data[done:])
                if n <= 0:
                    raise OSError("short write")
                done += n
        except OSError:
            os.ftruncate(fd, start)
            raise
    finally:
        os.close(fd)


def _steps_record(steps: Optional[Mapping[str, float]], wall_ms: float) -> dict:
    from hermes_cli.kanban_tick_steps import record
    return record(dict(steps or {}), wall_ms)


def slowest_step(steps_ms: Mapping[str, float]) -> tuple:
    """``(name, ms)`` of the largest top-level step of a ``steps_ms`` record (no ``/``: those partition the
    tick), ``(None, 0.0)`` for an empty one."""
    top = {k: float(v) for k, v in steps_ms.items() if "/" not in k}
    if not top:
        return None, 0.0
    name = max(top, key=lambda k: (top[k], k))
    return name, top[name]


class TickWindow:
    """``(ts, wall s)`` of the gateway ticks that ended in the last ``TICK_WINDOW_S``. One per series file, in
    the one process that writes it; the first use refills it from the file's tail, so a restart or a rotation
    does not empty the monitor's window."""

    def __init__(self) -> None:
        self._ticks: deque = deque()
        self._seeded_from: Optional[Path] = None

    def _seed(self, path: Path, now: float) -> None:
        self._seeded_from = path
        try:
            with open(path, "rb") as fh:
                fh.seek(max(0, os.fstat(fh.fileno()).st_size - _SEED_TAIL_BYTES))
                lines = fh.read().splitlines()
        except OSError:
            return
        for raw in lines:
            try:
                rec = json.loads(raw)
                ts, wall = float(rec["ts"]), float(rec["tick_ms_wall"]) / 1000.0
            except (ValueError, KeyError, TypeError):
                continue                           # the tail's first line is usually cut mid-record
            if now - TICK_WINDOW_S <= ts <= now:
                self._ticks.append((ts, wall))

    def status(self, path: Path, record: Mapping[str, Any]) -> dict:
        """Add ``record``'s tick and return the status document. ``path`` is the series file BEFORE this
        record is appended to it."""
        now = float(record["ts"])
        if self._seeded_from != path:
            self._ticks.clear()
            self._seed(path, now)
        self._ticks.append((now, float(record["tick_ms_wall"]) / 1000.0))
        while self._ticks and self._ticks[0][0] < now - TICK_WINDOW_S:
            self._ticks.popleft()
        walls = sorted(w for _ts, w in self._ticks)
        median = statistics.median(walls)
        return {
            "ts": round(now, 3),
            "tick_s": round(float(record["tick_ms_wall"]) / 1000.0, 3),
            "slowest_step": record.get("slowest_step"),
            "slowest_s": round(float(record.get("slowest_ms") or 0.0) / 1000.0, 3),
            "target_s": TICK_TARGET_S,
            "window_s": TICK_WINDOW_S,
            "ticks": len(walls),
            "median_s": round(median, 3),
            "p95_s": round(walls[min(len(walls) - 1, int(0.95 * len(walls)))], 3),
            "max_s": round(walls[-1], 3),
            "over_target": median > TICK_TARGET_S,
        }


_WINDOW = TickWindow()


def publish(path: Path, record: Mapping[str, Any], *, window: Optional[TickWindow] = None) -> dict:
    """The gateway tick's two writes: the series line, then the status file next to it (:class:`TickWindow`).
    Returns the status document. The window is read before the line is appended, so a first use that refills
    it from the series counts this tick once; the line is written first, so a failed status write loses none."""
    status = (_WINDOW if window is None else window).status(path, record)
    append_record(path, record)
    atomic_json_write(path.with_name(STATUS_FILE), status, indent=None)
    return status


def tick_record(*, ts: float, gate, tick, builder, allowance: Optional[int],
                pool_budget: Optional[int],
                spawn_paused: Optional[str], local_spawned: int, results,
                tick_ms_cpu: float, tick_ms_wall: float, boards: int,
                queries: Optional[int], steps: Optional[Mapping[str, float]] = None) -> dict:
    """The §3.6 line for one gateway tick.

    ``allowance_unused`` = the local allowance granted minus the local spawns
    every board made, i.e. AFTER the per-board split and the ``_spare``
    redistribution: a board-local surplus another board consumed is not
    unused host allowance. 0 while spawning is paused, None when the gate is
    disabled (no allowance exists).
    ``portable_waiting`` = portable rows still in ``placement_waits`` at the
    end of the tick, summed over boards.
    ``pool_budget`` is the plan's free slots read right after ``build()``,
    before any board took one (``take()`` does not count every placement in
    ``taken``), None without a plan.
    ``running_last_resort`` is None until Phase 2 records a ``last-resort``
    spawn reason (there is no such spawn before the flip).
    ``portable_waiting_with_room`` = portable rows the pool refused that then
    waited while their OWN board's local allowance had room (the I-0 gate
    key, Momus pass 3 R1: must be 0). ``stranded_allowance`` = host
    ``allowance_unused`` left while other portable rows waited without room on
    their board (quota stranded by the forward-only ``_spare`` split): a
    defect to report, not the I-0 violation.
    """
    running_local = getattr(builder, "running_local", None)
    remote = dict(getattr(builder, "_remote_by_host", {}) or {})
    plan = getattr(tick, "remote_plan", None)
    free = {n: int(v) for n, v in plan.slots.items()} if plan is not None else {}
    if allowance is None:
        unused: Optional[int] = None
    elif spawn_paused:
        unused = 0
    else:
        unused = max(0, int(allowance) - int(local_spawned))
    res = [r for _slug, r in (results or []) if r is not None]
    waiting = sum(int(getattr(r, "portable_waiting", 0) or 0) for r in res)
    with_room = sum(int(getattr(r, "portable_waiting_with_room", 0) or 0) for r in res)
    pool = getattr(gate, "pool", None)
    pool = pool if isinstance(pool, dict) else {}
    rec = {
        "ts": round(ts, 3),
        "path": "gateway",
        "band": getattr(tick, "band", None),
        "spill_reason": getattr(tick, "spill_reason", None),
        "load1": getattr(gate, "load1", None),
        "cpu_busy": getattr(gate, "cpu_busy", None),
        "running": None if running_local is None else running_local + sum(remote.values()),
        "running_local": running_local,
        "running_remote_by_host": remote,
        "running_last_resort": None,
        "portable_waiting": waiting,
        "allowance": allowance,
        "allowance_unused": unused,
        "pool_budget": pool_budget,
        "pool_free_by_host": free,
        "tick_ms_cpu": round(tick_ms_cpu, 3),
        "tick_ms_wall": round(tick_ms_wall, 3),
        "boards": boards,
        "rows_routed": sum(int(getattr(r, "rows_routed", 0) or 0) for r in res),
        "queries": queries,
        "portable_waiting_with_room": with_room,
        "stranded_allowance": (unused or 0) if waiting > with_room else 0,
        "pool_planned": plan is not None,
        "pool_reason": None if plan is not None else pool.get("reason"),
        "placement_default": "remote" if getattr(plan, "default_remote", False) else "local",
        "route_ms": round(sum(float(getattr(r, "route_ms", 0) or 0) for r in res), 3),
        "carry_scan_ms": round(sum(float(getattr(r, "carry_scan_ms", 0) or 0) for r in res), 3),
        "carry_scans_deferred": sum(int(getattr(r, "carry_scans_deferred", 0) or 0) for r in res),
        "clone_ms": round(sum(float(getattr(r, "clone_ms", 0) or 0) for r in res), 3),
        "steps_ms": _steps_record(steps, tick_ms_wall),
    }
    rec["slowest_step"], slowest_ms = slowest_step(rec["steps_ms"])
    rec["slowest_ms"] = round(slowest_ms, 3)
    pcore = getattr(gate, "pcore_busy", None)
    if pcore is not None:
        rec["pcore_busy"] = pcore
    return rec
