"""A kind=capability block on pool host H keeps H out of the card's next placement (t_ab345afe).

t_fad10d6b, 2026-12-21: a run placed on msa2-3 blocked kind=capability (the host lacked what the card
needed), the operator ruled and unblocked, and the next placement chose msa2-3 again by
``points:continuity``: :func:`kanban_headroom.previous_host` feeds ``Job.continuity`` from the last
``worker_allocated`` event and nothing on the placement path read the block. ``kanban_placement_block``
reads such blocks only to re-route a still-blocked card by a ``host:`` line in the reason.

D-1 (:func:`exclude`): when the card's LATEST run ended blocked kind=capability on pool host H, an
unpinned (portable) placement drops H from the candidates and from ``Job.continuity``. When no other
host takes it the card waits :data:`WAIT_CODE` (:func:`wait_reason`): no last-resort spawn, never H.
A ``host:`` pin routes before this and still wins.

D-2 (a card comment when the block reason names another host) was cut by the operator: it read the
block for every ready row on every tick, for advice.

Kill switch: ``kanban.placement.capability_block_excludes_host`` (ROOT config, read per tick, default
true); false = the behaviour before t_ab345afe.
"""
from __future__ import annotations

import dataclasses
import json
from typing import Iterable, Mapping, Optional, Tuple

from hermes_cli import kanban_placement_reasons as _pr

KNOB = "capability_block_excludes_host"
WAIT_CODE = "capability_host_excluded"


def enabled(kanban_cfg: Optional[Mapping]) -> bool:
    """``kanban.placement.capability_block_excludes_host`` (default True)."""
    pl = kanban_cfg.get("placement") if isinstance(kanban_cfg, Mapping) else None
    return bool(pl.get(KNOB, True)) if isinstance(pl, Mapping) else True


def _json(raw) -> dict:
    try:
        v = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def failed_host(conn, task_id: str) -> Optional[Tuple[str, int, str]]:
    """``(host, run_id, reason)`` when the card's latest run ended blocked kind=capability on a pool host
    (its ``worker_allocated`` event names the host); None otherwise (no run, a later run, another block
    kind, a local run). Unreadable rows read as None: this only ever narrows a pick."""
    try:
        run = conn.execute("SELECT id, outcome FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                           (task_id,)).fetchone()
        if run is None or run[1] != "blocked":
            return None
        run_id = int(run[0])
        blk = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
            "AND kind IN ('blocked', 'block_loop_detected') ORDER BY id DESC LIMIT 1",
            (task_id, run_id)).fetchone()
        payload = _json(blk[0]) if blk else {}
        if payload.get("kind") != "capability":
            return None
        placed = conn.execute(
            f"SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
            f"AND kind IN ({_pr.kind_marks(_pr.WORKER_PLACED_EVENT)}) ORDER BY id DESC LIMIT 1",
            (task_id, run_id, *_pr.kind_names(_pr.WORKER_PLACED_EVENT))).fetchone()
    except Exception:
        return None
    host = _json(placed[0]).get("host") if placed else None
    if not isinstance(host, str) or not host:
        return None
    return host, run_id, str(payload.get("reason") or "")


def exclude(conn, row, only, job, pool_hosts: Iterable[str]):
    """``(only, job, hit)`` for a portable row. ``hit`` = :func:`failed_host` (None = unchanged inputs).
    With a hit, ``only`` is the candidate list without the failed host (None = every pool host; an empty
    list makes ``take()`` refuse) and ``job`` has that host's continuity cleared. A prose preference
    (``kanban_db_dispatch._ProsePreferred``) keeps its type, its hard ``fallback`` set narrowed too."""
    hit = failed_host(conn, row["id"])
    if hit is None:
        return only, job, None
    low = hit[0].lower()
    pool = list(pool_hosts)

    def _drop(hosts):
        return [h for h in hosts if str(h).lower() != low]

    cleared = job is not None and str(getattr(job, "continuity", "") or "").lower() == low
    cands = list(only) if only is not None else pool
    prose = only is not None and hasattr(only, "fallback")
    # Prism 79ed06fca8c9: a prose preference's fallback None means "any pool host"; narrow that, not drop it.
    fallback = (pool if only.fallback is None else list(only.fallback)) if prose else []
    if not cleared and len(_drop(cands)) == len(cands) and len(_drop(fallback)) == len(fallback):
        # Prism 6cc7c1735f44: nothing removed, so no exclusion: the card keeps main's waits and last resort.
        return only, job, None
    if cleared:
        job = dataclasses.replace(job, continuity=None)
    if prose:
        return type(only)(_drop(cands), _drop(fallback)), job, hit
    return _drop(cands), job, hit


def wait_reason(task_id: str, hit: Tuple[str, int, str], refusal: Optional[str]) -> str:
    """The ``allocation_wait`` reason when no other host took the card: :data:`WAIT_CODE` names the excluded
    host and the run, what the remaining hosts said, then the way back to that host once its gap is fixed
    (the admit command)."""
    host, run_id, _reason = hit
    # Prism 486308f6fed0: everything after the code sits in ONE trailing group, so split_reason reads the code.
    return (f"{WAIT_CODE} ({host}: run {run_id} blocked kind=capability there; other hosts: {refusal or 'none'}; "
            f"once {host} can run it: hermes kanban admit {task_id} --host {host} --reason '<why>')")
