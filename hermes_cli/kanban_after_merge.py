"""``after-merge`` link edges: gate a child on the parent's PR merging.

A ``blocks`` edge holds the child until the parent card is DONE. That is the
wrong gate for a child that is itself part of the parent's close condition
("Prism residue after merge", "acceptance drill after the PR lands"): the
parent cannot close until the child runs, and the child cannot start until
the parent closes. t_a0afd4d7 (2026-10-16) deadlocked exactly that way until
an operator unlinked by hand.

An ``after-merge`` edge gates like ``blocks`` (every gating query reads
:data:`kanban_db.GATING_LINK_KINDS`) until :func:`release_merged_edges`
sees every fleet PR the parent's runs recorded read MERGED. It then records a release
(legacy: rewrites the edge to ``derived-from``) and the same
dispatcher tick promotes the child. The parent's status does not release it:
a parent marked ``done`` while its PR is still open (t_ccdca9ef, completed at
2026-10-18 02:02 with hermes-home#4662 a reviewer-held draft) keeps the gate
until that PR merges (t_ab2499c5). Only a parent that closes with NO recorded
fleet PR releases the edge on close (:func:`release_prless_closed_parents`).

A recorded PR that was CLOSED unmerged sends the child to ``triage``, except
when it is settled another way (t_8fdda50c): its own trusted ``CLOSED:
SUPERSEDED-BY #N`` / ``RE-CARRIED-AS #N`` line names a MERGED PR of the same
repo, or an operator already ran ``triage-resolve`` on the escalation for that
PR, which waives it for that child.

:func:`refuse_close_condition_deadlock` is the link-time lint: a ``blocks``
edge whose child id appears in the parent's body is refused, naming this kind.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable, Optional

from hermes_cli import kanban_card_state as landing, kanban_records as records, record_switch
from hermes_cli import kanban_event_status as _status
from hermes_cli import kanban_superseded_open as _sopen
from hermes_cli.kanban_release_readers import releases_unreadable

QueryFn = Callable[[str, int], Optional[dict]]

# Bounded GitHub I/O per tick; the rest wait for a later tick.
MAX_LOOKUPS_PER_TICK = 10
# Non-MERGED states are re-read after this long; MERGED is cached for good.
CACHE_TTL_SECONDS = 300

# Keyed by (id(oracle), repo, pr): a sandbox/test oracle's synthetic MERGED must never release a live card
# read through the real oracle in the same interpreter (Prism 50dc72190d84). id() is unique only while the
# object lives, so each row RETAINS its oracle and a hit counts only when it ``is`` the caller's: a freed
# sandbox oracle's id reused by a new live one can never inherit its MERGED (Prism 7aaa3acdd804).
_CACHE: dict[tuple[int, str, int], tuple[QueryFn, str, float]] = {}
# The same-repo PR number a CLOSED PR's close line names (None: it names none), keyed and retained like _CACHE.
_SUCCESSORS: dict[tuple[int, str, int], tuple[_sopen.ThreadFn, Optional[int], float]] = {}
# parent id -> when its PRs were last looked up. Parents are checked oldest
# first, so a fixed budget cannot starve the parents that sort last.
_LAST_CHECKED: dict[str, float] = {}


def describe_gate(parent_id: str, child_id: str, kind: str) -> str:
    """The gate an edge creates, in the words a card author needs."""
    from hermes_cli import kanban_db as kb

    if kind == kb.LINK_KIND_AFTER_MERGE:
        return (f"{child_id} will not start until {parent_id}'s PR is MERGED "
                f"(or {parent_id} is DONE with no PR recorded)")
    if kind == kb.LINK_KIND_DERIVED_FROM:
        return f"{child_id} is not gated on {parent_id} (provenance only)"
    return f"{child_id} will not start until {parent_id} is DONE"


def refuse_close_condition_deadlock(conn: sqlite3.Connection, parent_id: str, child_id: str) -> None:
    """Raise ValueError when a ``blocks`` edge would gate a child the parent's
    body names. Such a child is (or reads as) part of the parent's close
    condition, so the parent waits on the child and the child on the parent.
    A parent already done/archived gates nothing and is let through."""
    row = conn.execute("SELECT status, body FROM tasks WHERE id = ?", (parent_id,)).fetchone()
    if row is None or row["status"] in ("done", "archived"):
        return
    if not re.search(rf"(?<![0-9A-Za-z_]){re.escape(child_id)}(?![0-9A-Za-z_])", row["body"] or ""):
        return
    raise ValueError(
        f"refusing `blocks` {parent_id} -> {child_id}: {parent_id}'s body names {child_id}, "
        f"so {child_id} reads as part of {parent_id}'s close condition, and a `blocks` edge "
        f"holds {child_id} until {parent_id} is DONE (deadlock, t_a0afd4d7). To start it once "
        f"the PR merges: `hermes kanban link {parent_id} {child_id} --kind after-merge`; "
        f"for lineage only: `--kind derived-from`"
    )


def _default_query() -> Optional[QueryFn]:
    # No live GitHub reads inside pytest: tests pass an explicit oracle.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    from hermes_cli import kanban_pr_gate as prg

    return prg.query_pr


def _cached(ref, query_fn: QueryFn, now: float) -> Optional[tuple]:
    # Keyed on the repo bytes as recorded (the identifier-key lint): a case variant of one repo is one extra read,
    # never a wrong verdict.
    hit = _CACHE.get((id(query_fn), ref.repo, ref.number))
    if hit is not None and hit[0] is query_fn and (hit[1] == "MERGED" or now - hit[2] < CACHE_TTL_SECONDS):
        return hit
    return None


def _state(ref, query_fn: QueryFn, now: float, budget: list,
           prefetched: Optional[dict] = None) -> Optional[str]:
    key = (id(query_fn), ref.repo, ref.number)
    hit = _cached(ref, query_fn, now)
    if hit is not None:
        return hit[1]
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    pkey = (ref.repo, ref.number)
    try:
        payload = prefetched[pkey] if prefetched is not None and pkey in prefetched else query_fn(ref.repo, ref.number)
    except Exception:
        return None
    state = str((payload or {}).get("state") or "").upper() or None
    if state:
        _CACHE[key] = (query_fn, state, now)
    return state


def _batch_reads(conn: sqlite3.Connection, parents: list, query_fn: QueryFn, now: float,
                 budget: int) -> Optional[dict]:
    """The real oracle only (t_97a78e19): the first ``budget`` uncached refs the loop below will read, fetched
    with one ``gh api graphql`` per repo (:func:`kanban_pr_gate.query_prs`) instead of one ``gh`` per PR. The loop
    still spends one lookup per ref, so the per-tick budget and every verdict are what per-PR reads give. A test
    oracle keeps the per-PR path (None)."""
    from hermes_cli import kanban_pr_gate as prg

    if query_fn is not prg._REAL_QUERY_PR or budget <= 0:
        return None
    plan: dict = {}
    for parent_id in parents:
        for ref in _fleet_refs(conn, parent_id) or ():
            key = (ref.repo, ref.number)
            if len(plan) < budget and key not in plan and _cached(ref, query_fn, now) is None:
                plan[key] = ref
        if len(plan) >= budget:
            break
    by_repo: dict = {}
    for key, ref in plan.items():
        by_repo.setdefault(key[0], (ref.repo, []))[1].append(ref.number)
    out: dict = {}
    for slug, (repo, numbers) in by_repo.items():
        try:
            answers = prg.query_prs(repo, numbers)
        except Exception:
            answers = {}
        for n in numbers:
            out[(slug, n)] = answers.get(n)
    return out


def _fleet_refs(conn: sqlite3.Connection, parent_id: str) -> Optional[list]:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_open_pr as _open_pr

    runs = kb.list_runs(conn, parent_id)
    refs = kb._card_recorded_pr_refs(conn, parent_id, runs=runs)
    # A PR-contract hand-back may name its PR in ``published_pr`` alone; no other record reads that key (t_8630d95f).
    published = [run.metadata.get("published_pr") for run in runs if isinstance(run.metadata, dict)]
    refs.extend(_sopen._legacy_successors(conn, parent_id, [pr for pr in published if isinstance(pr, str)]))
    if kb._landing_on(conn):
        try:
            rows = landing.implementing(conn, parent_id)
        except records.RecordsUnreadable:
            return None  # not evidence of a PR-less parent
        if record_switch.mode("prs") == "on":
            # Landing still gates abandoned implementations unless a park replaced them.
            closed = _sopen.superseded_prs(conn, parent_id)
            refs.extend(str(ref) for ref, reason in rows if reason == "abandoned" and str(ref) not in closed)
        else:
            # Never lose a legacy prerequisite during partial records coverage.
            refs = _sopen.honour_successors(conn, parent_id, [*refs, *(str(ref) for ref, _ in rows)])
    return _open_pr.split_fleet(_open_pr.extract_pr_refs(survivor_pr=refs))[0]


def _release(conn, parent, child, why):
    """Caller holds the write lock and has rechecked both the edge and the verdict."""
    mode = record_switch.mode("landing")
    if mode != "on":
        conn.execute("UPDATE task_links SET kind='derived-from' WHERE parent_id=? AND child_id=?",
                     (parent, child))
    # Shadow deletes are best-effort. A shadow observation must never grant readiness.
    if mode == "shadow":
        why = "shadow:" + why
    at = int(time.time())
    records.write(conn, "landing", lambda: conn.execute(
        "INSERT OR REPLACE INTO task_link_releases(parent_id,child_id,released_at,released_why) "
        "VALUES (?,?,?,?)", (parent, child, at, why)))


@dataclass(frozen=True)
class _Verdict:
    """One parent's recorded PRs, as read before the write txn."""

    recorded: list[str]
    closed: list[str]  # closed unmerged, no merged superseder
    superseded: dict[str, str]  # closed PR -> the merged PR its close line names
    settled: bool  # nothing left to wait for once every ``closed`` PR is waived


def _merged_successor(ref, query_fn: QueryFn, now: float, budget: list,
                      thread_fn: Optional[_sopen.ThreadFn] = None) -> tuple[bool, Optional[str]]:
    """``(known, successor)`` for a CLOSED ``ref``: the merged same-repo PR its trusted close line names, else None.
    ``known`` is False while GitHub is unreadable or the budget is spent: the caller retries on a later tick."""
    thread_fn = thread_fn or _sopen._default_thread()
    if thread_fn is None:
        return True, None
    key = (id(thread_fn), ref.repo, ref.number)
    hit = _SUCCESSORS.get(key)
    if hit is not None and hit[0] is thread_fn and now - hit[2] < CACHE_TTL_SECONDS:
        number = hit[1]
    else:
        if budget[0] <= 0:
            return False, None
        budget[0] -= 1
        thread = thread_fn(ref.repo, ref.number)
        if thread is None:
            return False, None
        named = _sopen.named_successor(ref, thread)
        same_repo = named is not None and _sopen._pr_key(named[0], 0) == _sopen._pr_key(ref.repo, 0)
        number = named[1] if named is not None and same_repo else None
        _SUCCESSORS[key] = (thread_fn, number, now)
    if number is None:
        return True, None
    successor = type(ref)(ref.repo, number)
    state = _state(successor, query_fn, now, budget)
    return state is not None, str(successor) if state == "MERGED" else None


def _judge(refs: list, states: list, query_fn: QueryFn, now: float, budget: list,
           thread_fn: Optional[_sopen.ThreadFn] = None) -> _Verdict:
    closed: list[str] = []
    superseded: dict[str, str] = {}
    settled = True
    for ref, state in zip(refs, states):
        if state != "CLOSED":
            settled = settled and state == "MERGED"
            continue
        known, successor = _merged_successor(ref, query_fn, now, budget, thread_fn)
        if successor is not None:
            superseded[str(ref)] = successor
        elif known:
            closed.append(str(ref))
        else:
            settled = False
    return _Verdict([str(r) for r in refs], closed, superseded, settled)


def _waived_prs(events: list, parent_id: str) -> set[str]:
    """PRs whose ``after_merge_prerequisite_closed`` escalation a ``triage_resolved`` answered. An escalation the
    card left another way is not a waiver, so a later triage for an unrelated reason cannot turn into one."""
    waived: set[str] = set()
    pending: set[str] = set()
    for ev in events:
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if ev.kind == "after_merge_prerequisite_closed":
            pending = set(payload.get("prs") or ()) if payload.get("parent") == parent_id else set()
        elif ev.kind == "triage_resolved":
            waived |= pending
            pending = set()
        elif ev.kind in _status.STATUS_CHANGING_KINDS and payload.get(_status.STATUS_AFTER_KEY) != "triage":
            pending = set()
    return waived


def _release_payload(parent_id: str, verdict: _Verdict) -> dict:
    payload: dict = {"parent": parent_id, "prs": verdict.recorded}
    why = [f"{old} closed SUPERSEDED-BY merged {new}" for old, new in verdict.superseded.items()]
    if verdict.superseded:
        payload["superseded"] = verdict.superseded
    if verdict.closed:
        payload["waived"] = verdict.closed
        why.append(f"{', '.join(verdict.closed)} closed unmerged, waived by triage-resolve")
    if why:
        payload["reason"] = "; ".join(why)
    return payload


def release_merged_edges(
    conn: sqlite3.Connection,
    *,
    query_fn: Optional[QueryFn] = None,
    thread_fn: Optional[_sopen.ThreadFn] = None,
    max_lookups: int = MAX_LOOKUPS_PER_TICK,
    now: Optional[float] = None,
) -> list[tuple[str, str]]:
    """Release every ``after-merge`` edge whose parent's recorded fleet PRs all
    read MERGED (or closed and settled another way, see the module docstring);
    return the released ``(parent, child)`` pairs. An OPEN (draft or not) or unreadable PR keeps the gate, open
    parent or done one alike. A parent with no recorded PR is left to
    :func:`release_prless_closed_parents`. Lookups happen before the short
    write txn, which re-reads the parent's PR set and skips any parent whose
    set changed meanwhile."""
    from hermes_cli import kanban_db as kb

    kb._landing_on(conn, refresh=True)
    if releases_unreadable(conn):
        return []
    edges = conn.execute(
        "SELECT l.parent_id, l.child_id FROM task_links l "
        "JOIN tasks c ON c.id = l.child_id "
        f"WHERE l.kind = ?{kb.unreleased_sql(conn)} "
        "AND c.status NOT IN ('done', 'archived') ORDER BY l.parent_id, l.child_id",
        (kb.LINK_KIND_AFTER_MERGE,),
    ).fetchall()
    if not edges:
        return []
    query_fn = query_fn or _default_query()
    if query_fn is None:
        return []
    from hermes_cli import kanban_pr_gate as prg

    # A stubbed oracle must never release real cards (the 2026-09-21 probe).
    prg.assert_write_allowed(query_fn)
    now = time.time() if now is None else now
    budget = [max(0, int(max_lookups))]
    verdicts: dict[str, _Verdict] = {}
    parents = sorted(dict.fromkeys(e["parent_id"] for e in edges),
                     key=lambda pid: (_LAST_CHECKED.get(pid, 0.0), pid))
    prefetched = _batch_reads(conn, parents, query_fn, now, budget[0])
    for parent_id in parents:
        if budget[0] <= 0:
            break
        refs = _fleet_refs(conn, parent_id)
        if not refs:
            continue
        _LAST_CHECKED[parent_id] = now
        # No short-circuit: every ref is read, so the cache fills evenly.
        states = [_state(r, query_fn, now, budget, prefetched) for r in refs]
        verdict = _judge(refs, states, query_fn, now, budget, thread_fn)
        if verdict.closed or verdict.settled:
            verdicts[parent_id] = verdict
    released: list[tuple[str, str]] = []
    if not verdicts:
        return released
    with kb.write_txn(conn):
        for edge in edges:
            parent_id, child_id = edge["parent_id"], edge["child_id"]
            verdict = verdicts.get(parent_id)
            # The lookups ran outside the txn: a parent that recorded a new PR,
            # or closed/reopened since, is re-judged next tick, never released
            # on the stale read.
            if verdict is None or [str(r) for r in _fleet_refs(conn, parent_id) or ()] != verdict.recorded:
                continue
            if parent_id not in kb.gating_parents(conn, child_id):
                continue
            waived = _waived_prs(kb.list_events(conn, child_id), parent_id) if verdict.closed else set()
            closed = [pr for pr in verdict.closed if pr not in waived]
            if closed:
                reason = (f"prerequisite {', '.join(closed)} closed unmerged: "
                          "name a replacement PR or waive (triage-resolve --to todo waives it)")
                cur = conn.execute(
                    "UPDATE tasks SET status='triage', result=? WHERE id=? "
                    "AND status IN ('todo', 'ready') AND EXISTS ("
                    "SELECT 1 FROM task_links WHERE parent_id=? AND child_id=? AND kind=?)",
                    (reason, child_id, parent_id, child_id, kb.LINK_KIND_AFTER_MERGE),
                )
                if cur.rowcount:
                    kb._append_event(conn, child_id, "after_merge_prerequisite_closed",
                                     {"parent": parent_id, "prs": closed, "reason": reason})
                continue
            if not verdict.settled:
                continue
            if conn.execute(
                "SELECT 1 FROM task_links l JOIN tasks c ON c.id=l.child_id "
                "WHERE l.parent_id=? AND l.child_id=? AND l.kind=? AND c.status NOT IN ('done', 'archived')",
                (parent_id, child_id, kb.LINK_KIND_AFTER_MERGE),
            ).fetchone():
                payload = _release_payload(parent_id, verdict)
                _release(conn, parent_id, child_id, payload.get("reason", "merged"))
                kb._append_event(conn, child_id, "after_merge_released", payload)
                released.append((parent_id, child_id))
    return released


def release_prless_closed_parents(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Release every ``after-merge`` edge whose parent is
    ``done``/``archived`` and recorded NO fleet PR: there is nothing to merge,
    so the close is the release (the pre-t_ab2499c5 behaviour for that case).
    A closed parent WITH a recorded PR is left to :func:`release_merged_edges`.
    No GitHub I/O; opens its own write txn only when something is released."""
    from hermes_cli import kanban_db as kb

    kb._landing_on(conn, refresh=True)
    if releases_unreadable(conn):
        return []
    # Start from the few open children, not the ~32k closed parents (56 -> 0.2 ms per tick,
    # t_f6296902). CROSS JOIN pins that order; the IN list is the complement of done/archived.
    open_statuses = sorted(kb.VALID_STATUSES - {"done", "archived"})
    edges = conn.execute(
        "SELECT l.parent_id, l.child_id FROM tasks c "
        "CROSS JOIN task_links l ON l.child_id = c.id JOIN tasks p ON p.id = l.parent_id "
        f"WHERE c.status IN ({', '.join('?' * len(open_statuses))}) AND l.kind = ?{kb.unreleased_sql(conn)} "
        "AND p.status IN ('done', 'archived') ORDER BY l.parent_id, l.child_id",
        (*open_statuses, kb.LINK_KIND_AFTER_MERGE),
    ).fetchall()
    prless = {pid for pid in dict.fromkeys(e["parent_id"] for e in edges) if _fleet_refs(conn, pid) == []}
    released: list[tuple[str, str]] = []
    if not prless:
        return released
    with kb.write_txn(conn):
        for edge in edges:
            parent_id, child_id = edge["parent_id"], edge["child_id"]
            if parent_id not in prless:
                continue
            # The PR-less read ran outside the txn: a parent that recorded a PR
            # meanwhile waits for that PR to merge, never released on the stale read.
            if _fleet_refs(conn, parent_id) != [] or parent_id not in kb.gating_parents(conn, child_id):
                continue
            if conn.execute(
                "SELECT 1 FROM task_links l JOIN tasks p ON p.id=l.parent_id "
                "WHERE l.parent_id=? AND l.child_id=? AND l.kind=? AND p.status IN ('done', 'archived')",
                (parent_id, child_id, kb.LINK_KIND_AFTER_MERGE),
            ).fetchone():
                payload = {"parent": parent_id, "prs": [], "reason": "parent_closed_without_pr"}
                _release(conn, parent_id, child_id, payload.get("reason", "merged"))
                kb._append_event(conn, child_id, "after_merge_released", payload)
                released.append((parent_id, child_id))
    return released
