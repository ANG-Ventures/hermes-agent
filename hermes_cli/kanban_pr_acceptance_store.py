"""Persist acceptance with the same ownership snapshot as the terminal write."""
from __future__ import annotations

from hermes_cli.kanban_db_connect import write_txn
from hermes_cli.kanban_open_pr import RoutedPrOpenError
from hermes_cli.kanban_pr_acceptance import _PR, collect_acceptance


class RoutedPrBindError(RoutedPrOpenError):
    """A bare-repo contract may bind only to one of the card's routed own PRs (t_160bc2cf)."""

    def __init__(self, task_id, named, routed):
        ValueError.__init__(
            self, f"done refused: the card was routed to review on PR {', '.join(routed)}, not {named}; name that "
                  f"PR in published_pr, or abandon it with --abandon-routed-pr '<reason>'. {task_id} is still "
                  f"in-flight (no state change).")
        self.task_id, self.open, self.unverified, self.prs = task_id, [], [], list(routed)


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


def prepare_acceptance(conn, task_id, expected_run_id, metadata, superseded=(), routed=(), abandoned=False):
    """``superseded``: survivor refs ``complete_task``'s content gate verified this run (never caller metadata).
    A contract PR among them was closed unmerged and superseded on main, so its own head has no checks to read
    (t_1b2322fe): the receipt records the verified superseder instead.
    ``routed``: the card's routed own PRs; a bare contract binds only to one of them unless ``abandoned``
    (an audited ``--abandon-routed-pr``) lets another through. Refused before the bind writes (t_160bc2cf)."""
    snapshot = _snapshot(conn, task_id)
    if snapshot is None:
        return False
    run_id, status, contract = snapshot
    if not contract or contract == "local-only":
        return None
    if status not in {"running", "ready", "blocked", "review"} or (expected_run_id is not None and run_id != expected_run_id):
        return False
    published_pr = metadata.get("published_pr") if isinstance(metadata, dict) else None
    match = _PR.fullmatch(published_pr) if isinstance(published_pr, str) else None
    # Publication binds once. Retrying cannot replace the task's PR with a green sibling.
    if match and contract == match[1]:
        sibling = unrouted_bind(conn, task_id, metadata, routed)
        if sibling and not abandoned:
            from hermes_cli.kanban_db import _append_event
            with write_txn(conn):
                _append_event(conn, task_id, "completion_blocked_unrouted_pr",
                              {"named": sibling, "routed": list(routed)}, run_id=run_id)
            raise RoutedPrBindError(task_id, sibling, list(routed))
        if sibling:
            # An abandoned sibling binds only in the done txn, with its routed_pr_abandoned audit (the third
            # item, written by complete_task): a refused read leaves the bare contract, so a retry meets the
            # routed-PR rule again.
            assignee = conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()["assignee"]
            return snapshot, collect_acceptance(published_pr, published_pr, assignee=assignee), published_pr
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
        if cover is not None:
            return snapshot, {"ok": True, "classification": "superseded", "head_sha": None, "pr_url": contract,
                              "checks": [], "recovery": "", "superseded_by": cover["sha"],
                              "detail": f"closed unmerged; content gate verified superseder {cover['sha']}"}
    assignee = conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()["assignee"]
    return snapshot, collect_acceptance(contract, published_pr, assignee=assignee)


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
    return receipt["ok"]
