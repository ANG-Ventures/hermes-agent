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
import re
import subprocess
from typing import Optional

REVIEW_CONTEXT = "prism"
REVIEW_APP_BOT = 333972100  # hermes-home config/landing-policy.json prism_record_reader.bot_id
REVIEW_APP = 5078964  # the App's own id: ``app.id`` of its check runs
_GREEN = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_SEEN: dict[tuple, bool] = {}  # (repo, head, kind, its red `prism` rows) -> the review App set them all
_SEEN_KEEP = 512  # one entry per review of an open PR's head; the oldest goes first


def is_review(status) -> bool:
    """True for a row of ``commits/<sha>/statuses`` that the review App set."""
    return (isinstance(status, dict) and status.get("context") == REVIEW_CONTEXT
            and (status.get("creator") or {}).get("id") == REVIEW_APP_BOT)


def is_review_run(run) -> bool:
    """True for a row of ``commits/<sha>/check-runs`` that the review App made."""
    return run.get("name") == REVIEW_CONTEXT and (run.get("app") or {}).get("id") == REVIEW_APP


def _prism_rows(rows) -> list:
    return [s for s in rows if isinstance(s, dict) and s.get("context") == REVIEW_CONTEXT] if isinstance(rows, list) else []


def newest_is_review(rows) -> Optional[bool]:
    """Who set the newest ``prism`` row of a status list (newest first): True, the review App. None: unknown, the list was
    not read or its one page no longer holds the row."""
    mine = _prism_rows(rows)
    return is_review(mine[0]) if mine else None


def ci_statuses(current, rows) -> list:
    """The CI rows of a head's CURRENT statuses (``commits/<sha>/status``, one row for each context) when `rows`, its
    status list, says the ``prism`` one is the review App's. GitHub shows only the newest row of a context, so a
    ``prism`` that someone else set earlier is hidden under the review: it is CI and takes the review's place."""
    other = next((s for s in _prism_rows(rows) if not is_review(s)), None)
    return [s for s in current if s.get("context") != REVIEW_CONTEXT] + ([other] if other else [])


def ci_state(statuses) -> str:
    """The combined state of ``ci_statuses``: failure, pending or success."""
    states = {s.get("state") for s in statuses}
    return "failure" if states & {"failure", "error"} else "pending" if "pending" in states else "success"


def _set_by_review_app(repo: str, head: str, kind: str, timeout: float) -> Optional[bool]:
    """Who made the head's ``prism`` row of `kind` (StatusContext or CheckRun) that is not green, read from the list that
    says so: True, the review App. False too when a status that is not green and not the App's is hidden under it. None:
    unknown."""
    path = ("check-runs?check_name=" + REVIEW_CONTEXT + "&per_page=100") if kind == "CheckRun" else "statuses?per_page=100"
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/commits/{head}/{path}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False)
        rows = json.loads(proc.stdout or "null") if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if kind != "CheckRun":
        mine = newest_is_review(rows)
        return mine and ci_state(ci_statuses([], rows)) == "success"
    runs = rows.get("check_runs") if isinstance(rows, dict) else None
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        return None
    runs = [r for r in runs if _state(r) not in _GREEN]  # another App's passed run says nothing about this one
    return all(map(is_review_run, runs)) if runs else None  # another App's run of that name: CI


def _state(row: dict) -> str:
    return str(row.get("conclusion") or row.get("state") or "").upper()


def without_review(payload: dict, repo: str, timeout: float) -> tuple:
    """``gh pr view``'s (mergeStateStatus, statusCheckRollup) as they are without the review App's status and check run.
    GitHub calls a PR UNSTABLE for ANY row that is not green; with nothing else in the way it is CLEAN."""
    state, rollup = str(payload.get("mergeStateStatus") or "").upper() or None, payload.get("statusCheckRollup")
    head = payload.get("headRefOid")
    if not isinstance(rollup, list) or not head:
        return state, rollup
    drop, unknown = [], False
    for kind, field in (("StatusContext", "context"), ("CheckRun", "name")):
        mine = [r for r in rollup if isinstance(r, dict) and r.get("__typename") == kind
                and r.get(field) == REVIEW_CONTEXT and _state(r) not in _GREEN]
        if not mine:
            continue
        key = (repo, head, kind, *((r.get("startedAt"), _state(r)) for r in mine))  # a rerun of either is a new question
        if key not in _SEEN:
            answer = _set_by_review_app(repo, head, kind, timeout)
            if answer is not None:
                _SEEN[key] = answer
            while len(_SEEN) > _SEEN_KEEP:
                _SEEN.pop(next(iter(_SEEN)))
            unknown |= answer is None
        if _SEEN.get(key) is not False:
            drop += mine
    if not drop:
        return state, rollup
    rest = [r for r in rollup if r not in drop]
    if state == "UNSTABLE" and all(isinstance(r, dict) and _state(r) in _GREEN for r in rest):
        state = None if unknown else "CLEAN"  # None: unknown, so the guard holds and the next tick asks again
    return state, rest


# The check-run title Prism writes when its round cap is spent at this head (home#12163 @ 94859564).
_PRISM_CAP_RE = re.compile(r"no further review|round cap", re.IGNORECASE)


def prism_text(title: object) -> str:
    """t_265197b1: a failing Prism check at a head the labeller graded all-zero is not a red of the PR."""
    if _PRISM_CAP_RE.search(str(title or "")):
        return "Prism: no further review at this head (operator finalizes)"
    return "Prism check failed"


def split_review(red: list) -> tuple[list, list]:
    """(the red check runs that are CI, what to tell the owner of the App's own). An open finding is not told: the
    review says it. A spent round cap is: the operator has to act."""
    mine = [((r.get("output") or {}).get("title"), r.get("html_url") or "") for r in red if is_review_run(r)]
    return ([r for r in red if not is_review_run(r)],
            [f"{prism_text(title)} <{url}>" for title, url in mine if _PRISM_CAP_RE.search(str(title or ""))])
