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

D-2 (:func:`note_named_host`): when that block's reason (its ``unblock_when`` line included) names a
pool host the card is not pinned to, ONE comment per blocked run tells the operator the card is not
pinned there and gives the pin line. The body is never rewritten.

Kill switch: ``kanban.placement.capability_block_excludes_host`` (ROOT config, read per tick, default
true); false = both off, the behaviour before t_ab345afe.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
from typing import Iterable, List, Mapping, Optional, Tuple

from hermes_cli import kanban_placement_reasons as _pr

_log = logging.getLogger(__name__)

KNOB = "capability_block_excludes_host"
WAIT_CODE = "capability_host_excluded"
HINT_MARK = "[placement] capability block names a host the card is not pinned to"
HINT_EVENT = "capability_host_hint"
AUTHOR = "kanban-dispatcher"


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
    (the admit command, or the pin line)."""
    host, run_id, _reason = hit
    # Prism 486308f6fed0: everything after the code sits in ONE trailing group, so split_reason reads the code.
    return (f"{WAIT_CODE} ({host}: run {run_id} blocked kind=capability there; other hosts: {refusal or 'none'}; "
            f"once {host} can run it: hermes kanban admit {task_id} --host {host} --reason '<why>', "
            f"or add this line to the card body: host: {host})")


def named_hosts(text: str, pool_hosts: Iterable[str], *, exclude: Optional[str] = None) -> List[str]:
    """Pool host ids ``text`` names as whole words (``ace-ai`` does not match ``ace-ai-2``), in pool order,
    without ``exclude``."""
    out: List[str] = []
    skip = (exclude or "").lower()
    for h in pool_hosts:
        name = str(h)
        if not name or name.lower() == skip:
            continue
        if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)", text or "", re.IGNORECASE):
            out.append(name)
    return out


def note_named_host(conn, task_id: str, pool_hosts: Iterable[str]) -> Optional[str]:
    """D-2: ONE comment per blocked run when its capability-block reason names a pool host the card is not
    pinned to. ``pool_hosts`` may be a callable, called only when the card has a failed host (a tick with no
    pool plan reads the registry then, not per row). Returns the host commented about, or None (nothing to
    say, already said, pinned there, or the write failed: a hint never stops a placement)."""
    try:
        return _note_named_host(conn, task_id, pool_hosts)
    except Exception:
        _log.debug("capability host hint failed for %s", task_id, exc_info=True)
        return None


def _note_named_host(conn, task_id: str, pool_hosts: Iterable[str]) -> Optional[str]:
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_worker_pool as _kwp
    hit = failed_host(conn, task_id)
    if hit is None:
        return None
    failed, run_id, reason = hit
    hosts = list(pool_hosts() if callable(pool_hosts) else pool_hosts)
    names = named_hosts(reason, hosts, exclude=failed)
    if not names:
        return None
    row = conn.execute("SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()
    body = row[0] if row else None
    pin, _ign = _kwp.resolve_pin(body, hosts)
    if pin is not None and pin.lower() in {n.lower() for n in names}:
        return None
    if conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND run_id = ? LIMIT 1",
                    (task_id, HINT_EVENT, run_id)).fetchone():
        return None
    want = names[0]
    text = (f"{HINT_MARK}: run {run_id} blocked kind=capability on {failed} and its reason names {want}, "
            f"but this card is not pinned to {want}"
            + (f" (it is pinned to {pin})" if pin else "")
            + f". The next placement skips {failed} and may choose any other host. To run it on {want}, "
            f"add this line to the card body:\n\nhost: {want}")
    with _kb.write_txn(conn):
        _kb._append_event(conn, task_id, HINT_EVENT, {"host": want, "failed_host": failed}, run_id=run_id)
    _kb.add_comment(conn, task_id, AUTHOR, text)
    return want
