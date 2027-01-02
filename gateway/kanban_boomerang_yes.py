"""The boomerang wake's "yes" verb, re-verified by the executor (t_671c1ea1).

Ace 2026-12-07 (Discord msg 1579706639991312427, 1579709507519516702): children surfaced 87% of wakes because the
verdict table gave them no verb for the common positive outcome; 41% were a passing first read of a human-review
handback.

``approve`` on ``own_repo_review_human`` (:func:`approve_refusal` + :func:`stamp`): the PR the claim names is open,
not draft, its live head equals the verdict's 40-hex ``head``, and the verdict says what the read ``caught``; then
ONE operator APPROVE stamp through hermes-home ``scripts/lib/operator_approve.py --by boomerang/operator --release
--batch-id <delegation> --caught=<what>``, the hand-stamp writer: its own refusals (open Prism P0/P1, a standing
send-back, the read gate, a moved head) are the only extra gates, and the lander's own rules (a sensitive PR
still needs an independent reader) stand after it.

Any failed check, writer refusal or exception -> the verdict becomes ``surface`` naming it. Kill switch, read every
verdict: ``state/boomerang-wake-approve.disabled`` (unreadable = disabled).

``complete`` on mechanical_wake / review_park_return / blocked_assess was cut from this change (Apollo send-back
2026-12-07: it must route through the closer's own decision, not a second copy of it); it has its own card.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

APPROVE_STOP_FILE = "boomerang-wake-approve.disabled"
APPROVE_BY = "boomerang/operator"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
#: the writer's line when its send-back re-read failed AFTER the stamp was posted (operator_approve sendback_recheck)
LATE_PREFIX = "REFUSED-LATE"
#: :func:`approve_refusal`'s reason for a held card; the surface it becomes is owed to the owner (t_6586667c)
MERGE_HOLD_REFUSAL = "the card has an operator merge-hold comment, or its comments cannot be read"

#: the two fields an approve verdict adds (the child's brief prints this)
APPROVE_HINT = (
    'approve: add "head": "<full 40-hex PR head you read>" and "caught": "nothing", or "caught": "<one short line: the '
    'fault your read found that neither Prism nor CI had reported>". An approve without "caught" is not stamped.\n')
CAUGHT_MISSING = "the verdict carries no `caught` field (nothing, or what the read found)"


def caught_of(verdict: dict) -> str:
    """The verdict's ``caught`` as one line, "" = the child did not say. Never filled in for it (t_787a0c6c)."""
    caught = verdict.get("caught")
    return " ".join(caught.split())[:300] if isinstance(caught, str) else ""


def _stop(name: str, home: Any = None) -> bool:
    """True when the stop file is present OR cannot be read: an unknown switch is off (fail closed).
    ``home``: another home than the active profile's."""
    from hermes_constants import get_hermes_home

    try:
        os.stat((home or get_hermes_home()) / "state" / name)
    except FileNotFoundError:
        return False
    except Exception:   # noqa: BLE001 -- unreadable = disabled
        return True
    return True


# --- seams (tests) -----------------------------------------------------------------------------------------------

def _default_pr_read(repo: str, number: int) -> Optional[dict]:
    """``{state: open|closed|merged, draft, head}`` from ONE REST read (never GraphQL), None = unknown."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    import json

    try:   # pinned to github.com like the kernel's reader: a GH_HOST in the env must not answer (Prism 74342424b7fd)
        proc = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{repo}/pulls/{int(number)}"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                              check=False)
        pr = json.loads(proc.stdout or "null") if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(pr, dict) or not pr.get("state"):
        return None
    return {"state": "merged" if pr.get("merged_at") else str(pr["state"]), "draft": bool(pr.get("draft")),
            "head": str((pr.get("head") or {}).get("sha") or "")}


#: ``(repo, number) -> dict | None``
pr_read_fn = _default_pr_read


def _default_stamp(card: str, head: str, pr: str, items: list, batch_id: str, caught: str) -> tuple:
    """``(posted, detail)``: ONE operator APPROVE stamp through hermes-home's writer, release decision included.
    ``posted`` is True (stamp on the card), False (nothing posted) or ``"late"`` (posted, then the writer's
    post-write send-back re-read refused it: the stamp is on the card and the operator must look)."""
    from hermes_constants import get_default_hermes_root

    script = Path(get_default_hermes_root()) / "scripts" / "lib" / "operator_approve.py"
    if not script.is_file():
        return False, f"stamp writer missing ({script})"
    argv = ["python3", str(script), "--card", card, "--head", head, "--pr", pr, "--by", APPROVE_BY, "--release",
            "--batch-id", batch_id, f"--caught={caught}"]   # one argv item: the child's text may begin with a dash
    for item in items:
        argv += ["--item", item]
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_TASK")}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=300, env=env, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"stamp writer failed: {type(exc).__name__}: {exc}"
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    late = next((ln for ln in lines if ln.startswith(LATE_PREFIX)), None) or (
        "RELEASE=REFUSED-LATE" if "RELEASE=REFUSED-LATE" in lines else None)
    if late:
        return "late", late[:300]
    refused = next((ln for ln in lines if ln.startswith(("REFUSED", "RELEASE=REFUSED"))), None)
    release = next((ln for ln in reversed(lines) if ln.startswith("RELEASE=")), "")
    if proc.returncode in (0, 3):   # 3 = posted, merge held by a label/ledger hold the writer may not lift
        return True, release or "posted"
    why = refused or (proc.stderr or "").strip().splitlines()[-1:] or [f"rc {proc.returncode}"]
    return False, (why if isinstance(why, str) else why[0])[:300]


#: ``(card, head, "owner/repo#n", items, batch_id, caught) -> (posted, detail)``
stamp_fn = _default_stamp


# --- the guard ---------------------------------------------------------------------------------------------------

def approve_refusal(entry: dict, verdict: dict) -> tuple:
    """``(None, pr, head)`` when the stamp may be posted, else ``(why, pr, head)``."""
    from gateway.kanban_wake_freshness import on_board
    from gateway.kanban_wake_queue import merge_hold
    from hermes_cli.kanban_db_notify import read_wake_card

    head = str(verdict.get("head") or "").strip().lower()
    pr = str(entry.get("pr") or "")
    if _stop(APPROVE_STOP_FILE):
        return f"approve disabled (state/{APPROVE_STOP_FILE} present or unreadable)", pr, head
    # The claim can be older than the hold: a restart starts it again without classifying the wake again (t_4759f1ab).
    tid, event_id = str(entry["task_id"]), int(entry["event_id"])
    card = functools.cache(lambda: on_board(entry, read_wake_card, tid, event_id, board=entry.get("board")))
    if merge_hold(tid, lambda: card().comments, lambda: card().hold_open):
        return MERGE_HOLD_REFUSAL, pr, head
    if not SHA40.match(head):
        return "the verdict carries no 40-hex head", pr, head
    if not caught_of(verdict):
        return CAUGHT_MISSING, pr, head
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", pr)
    if not m:
        return "the claim names no PR", pr, head
    live = pr_read_fn(m.group(1), int(m.group(2)))
    if not isinstance(live, dict):
        return f"PR {pr} unreadable", pr, head
    if live.get("state") != "open":
        return f"PR {pr} is {live.get('state')}", pr, head
    if live.get("draft"):
        return f"PR {pr} is a draft", pr, head
    if str(live.get("head") or "").lower() != head:
        return f"PR {pr} head moved: live {str(live.get('head') or '?')[:12]} != verdict {head[:12]}", pr, head
    return None, pr, head


def stamp(entry: dict, verdict: dict, pr: str, head: str) -> tuple:
    """Post the stamp. ``(None, None)`` when posted; ``(why, None)`` when nothing was posted; ``(None, why)`` when
    the stamp was posted and then refused late (the operator must check the card)."""
    items = [str(e).strip()[:300] for e in verdict.get("evidence") or [] if str(e).strip()][:5]
    try:
        posted, detail = stamp_fn(entry["task_id"], head, pr, items, str(entry["delegation_id"]),
                                  caught_of(verdict))
    except Exception as exc:   # noqa: BLE001 -- an unexpected failure is never a stamp
        return f"stamp failed: {type(exc).__name__}: {exc}", None
    logger.info("kanban boomerang-wake: %s approve stamp %s: %s", entry["task_id"],
                {True: "posted", "late": "posted then refused late"}.get(posted, "refused"), detail)
    if posted == "late":
        return None, f"stamp posted then refused late; operator check ({detail})"
    return (None, None) if posted is True else (f"stamp refused: {detail}", None)


def comment_line(verdict: dict) -> str:
    """The extra receipt detail for the one card comment."""
    return f"APPROVE stamp at {str(verdict.get('head') or '')[:12]} by {APPROVE_BY} (release)"
