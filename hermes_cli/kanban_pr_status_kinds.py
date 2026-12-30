"""What a commit status or check run on a PR head IS: the review App's ``prism`` rows are a REVIEW, never CI (t_ba39110a).

It says ``failure`` while a finding is open and ``pending`` while a review did not finish. Read as red CI it sent cards
back to their workers with no red check (2026-12-29). The same rule as hermes-home ``scripts/lib/status_kinds.py``: the
context AND the creator, so a ``prism`` status from anyone else is CI. ``gh pr view`` and the combined
``commits/<sha>/status`` answer name no creator, so a head that has the context is asked for its status list, once for
each status. The App posts a CHECK RUN named ``prism`` on every head too, known by its App id: a head where only the App
reported has no CI result. While that list cannot be read (a spent GitHub budget), the status alone never says "CI red".

Every reader of commit statuses goes through here (tests/hermes_cli/test_kanban_pr_status_kinds.py).
"""

from __future__ import annotations

import json
import subprocess
from typing import Optional

REVIEW_CONTEXT = "prism"
REVIEW_APP_BOT = 333972100  # hermes-home config/landing-policy.json prism_record_reader.bot_id
REVIEW_APP = 5078964  # the App's own id: ``app.id`` of its check runs
_GREEN = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_SEEN: dict[tuple, bool] = {}  # (repo, head, startedAt) of a rollup's `prism` row -> the review App set it
_SEEN_KEEP = 512  # one entry per review of an open PR's head; the oldest goes first


def is_review(status) -> bool:
    """True for a row of ``commits/<sha>/statuses`` that the review App set."""
    return (isinstance(status, dict) and status.get("context") == REVIEW_CONTEXT
            and (status.get("creator") or {}).get("id") == REVIEW_APP_BOT)


def is_review_run(run) -> bool:
    """True for a row of ``commits/<sha>/check-runs`` that the review App made."""
    return run.get("name") == REVIEW_CONTEXT and (run.get("app") or {}).get("id") == REVIEW_APP


def newest_is_review(rows) -> Optional[bool]:
    """Who set the newest ``prism`` row of a status list (newest first): True, the review App. None: unknown, the list was
    not read or its one page no longer holds the row."""
    newest = next((s for s in rows if isinstance(s, dict) and s.get("context") == REVIEW_CONTEXT), None) if isinstance(
        rows, list) else None
    return None if newest is None else is_review(newest)


def ci_state(current) -> str:
    """The combined state of a head's CURRENT statuses (``commits/<sha>/status``, one row for each context) when its
    ``prism`` row is the review App's: failure, pending or success."""
    states = {s.get("state") for s in current if isinstance(s, dict) and s.get("context") != REVIEW_CONTEXT}
    return "failure" if states & {"failure", "error"} else "pending" if "pending" in states else "success"


def _set_by_review_app(repo: str, head: str, timeout: float) -> Optional[bool]:
    """newest_is_review() of the head's status list."""
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{head}/statuses?per_page=100"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False)
        rows = json.loads(proc.stdout or "null") if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return newest_is_review(rows)


def without_review(payload: dict, repo: str, timeout: float) -> tuple:
    """``gh pr view``'s (mergeStateStatus, statusCheckRollup) as they are without the review App's status. GitHub calls a
    PR UNSTABLE for ANY status that is not green; with nothing else in the way it is CLEAN."""
    state, rollup = str(payload.get("mergeStateStatus") or "").upper() or None, payload.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return state, rollup
    mine = [r for r in rollup if isinstance(r, dict) and r.get("__typename") == "StatusContext"
            and r.get("context") == REVIEW_CONTEXT]
    head = payload.get("headRefOid")
    if not head or all(r.get("state") == "SUCCESS" for r in mine):
        return state, rollup
    key = (repo, head, mine[0].get("startedAt"))
    if key not in _SEEN:
        answer = _set_by_review_app(repo, head, timeout)
        if answer is not None:
            _SEEN[key] = answer
        while len(_SEEN) > _SEEN_KEEP:
            _SEEN.pop(next(iter(_SEEN)))
    if _SEEN.get(key) is False:
        return state, rollup
    rest = [r for r in rollup if r not in mine]
    if state == "UNSTABLE" and all(isinstance(r, dict) and str(r.get("conclusion") or r.get("state") or "").upper()
                                   in _GREEN for r in rest):
        state = "CLEAN" if key in _SEEN else None  # None: unknown, so the guard holds and the next tick asks again
    return state, rest
