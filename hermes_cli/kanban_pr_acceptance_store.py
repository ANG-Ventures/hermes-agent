"""Persist acceptance with the same ownership snapshot as the terminal write."""
from __future__ import annotations

import json

from hermes_cli import kanban_close_dry_run as _dry
from hermes_cli.kanban_db_connect import write_txn
from hermes_cli.kanban_open_pr import RoutedPrOpenError
from hermes_cli.kanban_pr_acceptance import _PR, collect_acceptance


class RoutedPrBindError(RoutedPrOpenError):
    """A bare-repo contract may bind only to one of the card's routed own PRs (t_160bc2cf)."""

    def __init__(self, task_id, named, routed, *, all_closed=False):
        # t_db947ef8 D-2: a routed PR closed unmerged cannot be accepted, so when every one is, abandon is the only way.
        way = ("they are all closed unmerged; abandon them with" if all_closed
               else "name that PR in published_pr, or abandon it with")
        ValueError.__init__(
            self, f"done refused: the card was routed to review on PR {', '.join(routed)}, not {named}; {way} "
                  f"--abandon-routed-pr '<reason>'. {task_id} is still in-flight (no state change).")
        self.task_id, self.open, self.unverified, self.prs = task_id, [], [], list(routed)


def _all_closed_unmerged(routed, query_fn):
    """True when GitHub reports EVERY routed PR closed unmerged; no oracle or an unreadable PR reads False."""
    from hermes_cli import kanban_open_pr as _open_pr
    refs = _open_pr.extract_pr_refs(*routed)
    unverified: list = []
    closed = _open_pr.closed_unmerged_refs(refs, query_fn=query_fn, unverified=unverified) if refs else []
    return bool(refs) and not unverified and len(closed) == len(refs)


def _closed_unmerged(pr, query_fn):
    """True only when the oracle positively reports ``pr`` CLOSED (not merged); no oracle reads False."""
    from hermes_cli import kanban_open_pr as _open_pr
    if query_fn is None:
        query_fn = _open_pr._default_query()
    refs = _open_pr.extract_pr_refs(pr)
    return bool(query_fn and refs) and len(_open_pr.closed_unmerged_refs(refs, query_fn=query_fn)) == len(refs)


def _snapshot(conn, task_id):
    row = conn.execute("SELECT current_run_id, status, completion_contract FROM tasks WHERE id=?", (task_id,)).fetchone()
    return tuple(row) if row else None


def unrouted_bind(conn, task_id, metadata, routed):
    """The ``owner/repo#N`` a bare OWNER/REPO contract would bind to when ``routed`` (the card's routed own PRs)
    is non-empty and does not hold it; else None. Only ever read before the bind, so a bound card returns None."""
    row = conn.execute("SELECT completion_contract FROM tasks WHERE id=?", (task_id,)).fetchone()
    published_pr = metadata.get("published_pr") if isinstance(metadata, dict) else None
    match = _PR.fullmatch(published_pr) if isinstance(published_pr, str) else None
    if not (row and match and routed and row[0] == match[1]):
        return None
    named = f"{match[1]}#{match[2]}"
    own = {str(pr).lower() for pr in routed}
    return None if named.lower() in own or published_pr.lower() in own else named


def prepare_acceptance(conn, task_id, expected_run_id, metadata, superseded=(), routed=(), abandoned=False,
                       query_fn=None, closable=("running", "ready", "blocked", "review")):
    """``closable``: the statuses this close may start from; ``complete_task`` passes its own list, so an operator's
    close of a ``scheduled`` or human ``todo`` card reaches the PR read too (t_7ccfade5).
    ``superseded``: survivor refs ``complete_task``'s content gate verified this run (never caller metadata).
    A contract PR among them was closed unmerged and superseded on main, so its own head has no checks to read
    (t_1b2322fe): the receipt records the verified superseder instead.
    ``routed``: the card's routed own PRs; a bare contract binds only to one of them unless ``abandoned``
    (an audited ``--abandon-routed-pr``) lets another through. Refused before the bind writes (t_160bc2cf).
    With ``routed`` non-empty the bind is returned as a third item and commits in complete_task's done txn, so a
    refused completion leaves the contract as it was (t_db947ef8); with none it binds here, once, as before.
    ``query_fn``: the PR-state oracle, read only to word a refusal."""
    snapshot = _snapshot(conn, task_id)
    if snapshot is None:
        return False
    run_id, status, contract = snapshot
    if not contract or contract == "local-only":
        return None
    if status not in closable or (expected_run_id is not None and run_id != expected_run_id):
        return False
    published_pr = metadata.get("published_pr") if isinstance(metadata, dict) else None
    match = _PR.fullmatch(published_pr) if isinstance(published_pr, str) else None
    # Publication binds once. Retrying cannot replace the task's PR with a green sibling.
    bind = None
    if match and contract == match[1]:
        sibling = unrouted_bind(conn, task_id, metadata, routed)
        if sibling and not abandoned:
            from hermes_cli.kanban_db import _append_event
            with write_txn(conn):
                _append_event(conn, task_id, "completion_blocked_unrouted_pr",
                              {"named": sibling, "routed": list(routed)}, run_id=run_id)
            raise RoutedPrBindError(task_id, sibling, list(routed),
                                    all_closed=_all_closed_unmerged(routed, query_fn))
        if routed or _dry.active():
            # A routed card (its own PR or an abandoned sibling) binds only in the done txn (the third item,
            # written by complete_task): a refused read leaves the bare contract, so a retry is not pinned to a
            # PR that can never be accepted (t_db947ef8). The snapshot stays bare for record_acceptance.
            bind = published_pr
        else:
            with write_txn(conn):
                if _snapshot(conn, task_id) != snapshot:
                    return False
                conn.execute("UPDATE tasks SET completion_contract=? WHERE id=?", (published_pr, task_id))
            snapshot = (run_id, status, published_pr)
        contract = published_pr
    # The assignee profile's gh login owns the repo: acceptance must not run as
    # the ambient login of whichever process completes the card (#122689).
    declared = _PR.fullmatch(contract)
    if declared:
        key = f"{declared[1]}#{declared[2]}".lower()
        cover = next((s for s in superseded or () if str(s.get("pr") or "").lower() == key and s.get("sha")), None)
        # Prism a4a5000f339f: the content gate proves the diff is on main, not the PR's state. The receipt is for a
        # PR GitHub positively reports closed unmerged; an open, merged or unreadable one takes normal acceptance.
        if cover is not None and _closed_unmerged(contract, query_fn):
            receipt = {"ok": True, "classification": "superseded", "head_sha": None, "pr_url": contract,
                       "checks": [], "recovery": "", "superseded_by": cover["sha"],
                       "detail": f"closed unmerged; content gate verified superseder {cover['sha']}"}
            return (snapshot, receipt) + ((bind,) if bind else ())
    assignee = conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()["assignee"]
    from hermes_cli.kanban_db import has_checks_wait
    options = {'checks_wait': True} if has_checks_wait(conn, task_id) else {}
    return (snapshot, collect_acceptance(contract, published_pr, assignee=assignee, **options)) + ((bind,) if bind else ())


def recorded_refusal(last):
    """The reason a refused close left as ``last``, the card's newest event row (t_b5b407c8), else None: the PR
    acceptance receipt, or why the card could not go to review."""
    if last is None or last["kind"] not in ("pr_acceptance", "completion_route_refused"):
        return None
    try:
        data = json.loads(last["payload"] or "{}")
    except (TypeError, ValueError):
        data = {}
    if last["kind"] == "completion_route_refused":
        return data.get("reason")
    if data.get("ok"):
        return None
    stage = f" at stage '{data['stage']}'" if data.get("stage") else ""
    return (f"PR acceptance refused ({data.get('classification', 'unknown')}{stage}): "
            f"{data.get('detail') or ''} {data.get('recovery') or ''}").strip()


def record_acceptance(conn, task_id, acceptance):
    """Called under complete_task's write_txn, before its terminal UPDATE."""
    from hermes_cli.kanban_db import _append_event
    snapshot, receipt = acceptance[:2]
    if _snapshot(conn, task_id) != snapshot:
        return False
    _append_event(conn, task_id, "pr_acceptance", receipt, run_id=snapshot[0])
    if not receipt["ok"]:
        detail = f"PR acceptance {receipt['classification']}: {receipt.get('detail', '')} {receipt['recovery']}"
        conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (detail, task_id))
        _dry.refuse_and_stop(detail)
    return receipt["ok"]
