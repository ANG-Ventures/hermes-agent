"""The boomerang wake's "yes" verbs, re-verified by the executor (t_671c1ea1).

Ace 2026-12-07 (Discord msg 1579706639991312427, 1579709507519516702): children surfaced 87% of wakes because the
verdict table gave them no verb for the common positive outcome. Two verbs, both checked HERE, in the gateway, from
GitHub and the board; the child's say-so is never the evidence:

``complete`` on ``mechanical_wake`` / ``review_park_return`` / ``blocked_assess`` (:func:`complete_refusal`):
  * the card is not running (a live worker owns it) and every blocking parent card is done;
  * the card has at least one PR of its own (declared in run metadata, or a named PR whose head branch names the
    card) and EVERY PR the card or the child's summary names is MERGED;
  * when the card owes a live proof or a code-loading restart (body, comments or run metadata say so), every merge
    sha is an ancestor of the live tree (hermes-agent: this gateway's booted code; hermes-home: the home checkout)
    and the verdict carries a ``proof`` line.

``approve`` on ``own_repo_review_human`` (:func:`approve_refusal` + :func:`stamp`): the PR the claim names is open,
not draft, and its live head equals the verdict's 40-hex ``head``; then ONE operator APPROVE stamp through
hermes-home ``scripts/lib/operator_approve.py --by boomerang/operator --release`` (the hand-stamp writer: its own
refusals, open Prism P0/P1, a standing send-back, the read gate, are the only extra gates).

Any failed check -> the verdict becomes ``surface`` naming it (the removed land_inherited guard's pattern).
Kill switches, read every verdict: ``state/boomerang-wake-guarded-complete.disabled`` and
``state/boomerang-wake-approve.disabled``.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

COMPLETE_ROWS = frozenset({"mechanical_wake", "review_park_return", "blocked_assess"})
COMPLETE_STOP_FILE = "boomerang-wake-guarded-complete.disabled"
APPROVE_STOP_FILE = "boomerang-wake-approve.disabled"
APPROVE_BY = "boomerang/operator"
#: complete_task closes these from the executor (a running card has a live worker: never).
CLOSABLE = frozenset({"review", "blocked", "ready", "todo", "done"})
SHA40 = re.compile(r"^[0-9a-f]{40}$")
#: The card owes an observation after the merge: a live proof, a live-evidence declaration or a code-loading restart.
#: ``LIVE:`` also as a list item (``- LIVE:``, ``1. LIVE:``; Prism 47d6bb89bd2b).
LIVE_RE = re.compile(r"live[- ]evidence:\s*yes|\blive[- ](?:proof|verif\w*)\b|^\s*(?:[-*+]\s+|\d+[.)]\s+)?LIVE:|\brestart",
                     re.I | re.M)
_MACHINE_AUTHORS = ("boomerang-wake", "kanban-dispatcher", "dispatcher")


def _stop(name: str) -> bool:
    from hermes_constants import get_hermes_home

    try:
        return (get_hermes_home() / "state" / name).exists()
    except Exception:   # unknown = on (the stop file is the only off switch)
        return False


# --- seams (tests) -----------------------------------------------------------------------------------------------

def _default_pr_read(repo: str, number: int) -> Optional[dict]:
    """``{state: open|closed|merged, draft, head, merge_sha, head_ref}`` from ONE REST read (never GraphQL), None = unknown."""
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
            "head": str((pr.get("head") or {}).get("sha") or ""), "merge_sha": str(pr.get("merge_commit_sha") or ""),
            "head_ref": str((pr.get("head") or {}).get("ref") or "")}


#: ``(repo, number) -> dict | None``
pr_read_fn = _default_pr_read


def _ancestor(cwd: Path, sha: str, target: str) -> Optional[bool]:
    try:
        rc = subprocess.run(["git", "-C", str(cwd), "merge-base", "--is-ancestor", sha, target],
                            capture_output=True, timeout=20, check=False).returncode
    except (OSError, subprocess.SubprocessError):
        return None
    return True if rc == 0 else False if rc == 1 else None


def _default_is_live(repo: str, sha: str) -> Optional[bool]:
    """Is ``sha`` in the code that runs now? hermes-agent: this gateway's BOOTED revision; hermes-home: the home
    checkout's HEAD. Any other repo has no live tree here -> None (unknown, never live)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    name = repo.rsplit("/", 1)[-1].lower()
    if name == "hermes-agent":
        from gateway import code_skew

        boot = code_skew._boot_fingerprint  # noqa: SLF001 -- the running code, not the checkout on disk
        boot_sha = boot.rsplit(":", 1)[-1] if boot else ""
        return _ancestor(code_skew._PROJECT_ROOT, sha, boot_sha) if boot_sha else None  # noqa: SLF001
    if name == "hermes-home":
        from hermes_constants import get_default_hermes_root

        return _ancestor(Path(get_default_hermes_root()), sha, "HEAD")
    return None


#: ``(repo, merge_sha) -> True | False | None``
is_live_fn = _default_is_live


def _default_stamp(card: str, head: str, pr: str, items: list, batch_id: str) -> tuple:
    """``(posted, detail)``: ONE operator APPROVE stamp through hermes-home's writer, release decision included."""
    from hermes_constants import get_default_hermes_root

    script = Path(get_default_hermes_root()) / "scripts" / "lib" / "operator_approve.py"
    if not script.is_file():
        return False, f"stamp writer missing ({script})"
    argv = ["python3", str(script), "--card", card, "--head", head, "--pr", pr, "--by", APPROVE_BY, "--release",
            "--batch-id", batch_id]
    for item in items:
        argv += ["--item", item]
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_TASK")}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=300, env=env, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"stamp writer failed: {type(exc).__name__}: {exc}"
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    refused = next((ln for ln in lines if ln.startswith(("REFUSED", "RELEASE=REFUSED"))), None)
    release = next((ln for ln in reversed(lines) if ln.startswith("RELEASE=")), "")
    if proc.returncode in (0, 3):   # 3 = posted, merge held by a label/ledger hold the writer may not lift
        return True, release or "posted"
    why = refused or (proc.stderr or "").strip().splitlines()[-1:] or [f"rc {proc.returncode}"]
    return False, (why if isinstance(why, str) else why[0])[:300]


#: ``(card, head, "owner/repo#n", items, batch_id) -> (posted, detail)``
stamp_fn = _default_stamp


def _default_close_gate(conn: Any, task_id: str) -> Optional[str]:
    """None when the card's effective ``close-on:`` gate lets a merged card close (no gate, or ``merged``); else why
    not (Prism d6a1ffe3e929: a manual or predicate gate is the closer's, never this executor's). The closer's own
    reader (hermes-home ``close_on.latest`` with the merge pass's gate-setter rule); unloadable = refused."""
    from hermes_cli import kanban_close_on_guard as _g

    lib, authors, ops = _g._load("close_on"), _g._load("our_authors"), _g._load("operator_identity")  # noqa: SLF001
    setter = _g.gate_setter_from(authors, ops) if lib is not None and authors is not None else None
    if setter is None or not hasattr(lib, "latest") or not hasattr(lib, "parse_release"):
        return "the close-on reader is unavailable"
    st = lib.latest(conn, task_id, trusted=lambda a: setter(a, ""), is_machine=authors.is_machine)
    if not st:
        return None
    raw = " ".join(str(st.get("raw") or "").split())
    if (lib.parse_release(raw) or {}).get("kind") == "merged":
        return None
    return f"the card's close-on gate holds it: {raw[:160] or '(unparseable)'}"


#: ``(conn, task_id) -> None | why`` (the card's close-on gate)
close_gate_fn = _default_close_gate


def _default_kernel_open(result: Optional[str], summary: str, metadata: dict, task_id: str) -> list:
    """The open PRs ``complete_task`` would route this exact handoff to review on: the kernel's own reader over the
    exact text it is about to be given (Prism 47b2e2074759). Unreadable = open there, so it is open here too."""
    from hermes_cli import kanban_open_pr as _op

    query = _op._default_query()   # noqa: SLF001 -- None inside pytest: the seam is replaced there
    if query is None:
        return []
    return [f"{r.repo}#{r.number}" for r in _op.open_pr_refs(result, summary, metadata=metadata, query_fn=query,
                                                              task_id=task_id)]


#: ``(result, summary, metadata, task_id) -> ["o/r#n", ...]``
kernel_open_fn = _default_kernel_open


# --- the card's PRs ----------------------------------------------------------------------------------------------

def _refs(texts: list, metadata: Optional[dict] = None) -> list:
    """``[(repo, n, is_fleet)]``: every PR reference, fleet or not (Prism 1a234ec78985: a foreign PR the card names
    must be merged too; only ``own`` is fleet-restricted)."""
    from hermes_cli import kanban_open_pr as _op

    return [(r.repo, int(r.number), _op.is_fleet_ref(r)) for r in _op.extract_pr_refs(*texts, metadata=metadata)]


def card_prs(kb: Any, conn: Any, task: Any) -> tuple:
    """``(own, named)``: ``named`` = every PR the card's handbacks, runs, result and body mention; ``own`` = the
    fleet PRs the card's work produced. Prose is not provenance (Prism 3354b3de6e8c, the kernel's rule in
    ``kanban_open_pr.open_pr_refs``): a ref counts as own only when run metadata declares it (``pr_url`` /
    ``own_prs`` / ...) or its head branch names this card; a mentioned dependency stays in ``named`` only.
    Deduped, first-seen order."""
    from hermes_cli import kanban_open_pr as _op

    tid = task.id
    texts = [getattr(task, "result", None)]
    texts += [(ev.payload or {}).get("summary") for ev in kb.list_events(conn, tid)
              if ev.kind in ("review_requested", "completed") and isinstance(ev.payload, dict)]
    prose: list = _refs(texts)
    declared: list = []
    for run in kb.list_runs(conn, tid):
        prose += _refs([run.summary])
        if isinstance(run.metadata, dict):
            declared += _refs([], run.metadata)
            # Prism a4931117b696: survivor refs/claims the board records are named (must be merged), never own.
            prose += _refs(_op.recorded_pr_refs(run.metadata))
    named = declared + prose + _refs([getattr(task, "body", None)])
    dedup = lambda xs: list(dict.fromkeys((r.lower(), n) for r, n, _f in xs))   # noqa: E731
    own = dedup([x for x in declared if x[2]])
    for repo, n in dedup([x for x in prose if x[2]]):
        if (repo, n) in own:
            continue
        pr = pr_read_fn(repo, n)
        if isinstance(pr, dict) and _op.branch_names_card(pr.get("head_ref"), tid):
            own.append((repo, n))
    return own, dedup(named)


def owes_live_proof(kb: Any, conn: Any, task: Any) -> bool:
    texts = [str(getattr(task, "body", None) or "")]
    texts += [str(c.body or "") for c in kb.list_comments(conn, task.id)
              if not str(c.author or "").startswith(_MACHINE_AUTHORS) and not str(c.author or "").startswith("unverified:")]
    if any(LIVE_RE.search(t) for t in texts):
        return True
    for run in kb.list_runs(conn, task.id):
        md = run.metadata if isinstance(run.metadata, dict) else {}
        if str(md.get("live_evidence") or "").strip().lower().startswith("yes"):
            return True
    return False


# --- the guards --------------------------------------------------------------------------------------------------

def complete_refusal(entry: dict, verdict: dict, kb: Any, conn: Any) -> Optional[str]:
    """None when the executor may close the card; else the failed check, named."""
    if _stop(COMPLETE_STOP_FILE):
        return f"guarded complete disabled (state/{COMPLETE_STOP_FILE} present)"
    task = kb.get_task(conn, entry["task_id"])
    if task is None:
        return "card not found"
    if task.status not in CLOSABLE:
        return f"card is {task.status}: a live worker or a park owns it"
    open_parents = kb.unsatisfied_parents(conn, task.id)
    if open_parents:
        return "blocking parent not done: " + ", ".join(f"{p} ({s})" for p, s in open_parents[:3])
    own, named = card_prs(kb, conn, task)
    if not own:
        return "the card names no PR of its own (no run declares one, no named PR's branch names the card)"
    # Prism 47b2e2074759: complete_task routes a card to review when the summary it is given names an open PR, so
    # a PR the child's summary names must be merged too (the write below stays done-only).
    named = list(dict.fromkeys(named + [(r.lower(), n) for r, n, _f in _refs([verdict.get("summary")])]))
    gate = close_gate_fn(conn, task.id)
    if gate:
        return gate
    live_owed = owes_live_proof(kb, conn, task)
    proof = str(verdict.get("proof") or "").strip()
    if live_owed and not proof:
        return "the card owes a live proof or restart and the verdict carries no proof line"
    for repo, n in named:
        ref = f"{repo}#{n}"
        pr = pr_read_fn(repo, n)
        if not isinstance(pr, dict):
            return f"PR {ref} unreadable"
        if pr.get("state") != "merged":
            return f"PR {ref} is {pr.get('state')}, not merged"
        if live_owed:
            sha = str(pr.get("merge_sha") or "")
            live = is_live_fn(repo, sha) if sha else None
            if live is not True:
                return (f"PR {ref} merge {sha[:10] or '?'} is not in the live tree"
                        f"{'' if live is False else ' (unknown live tree)'}")
    return None


def approve_refusal(entry: dict, verdict: dict) -> tuple:
    """``(None, pr, head)`` when the stamp may be posted, else ``(why, pr, head)``."""
    head = str(verdict.get("head") or "").strip().lower()
    pr = str(entry.get("pr") or "")
    if _stop(APPROVE_STOP_FILE):
        return f"approve disabled (state/{APPROVE_STOP_FILE} present)", pr, head
    if not SHA40.match(head):
        return "the verdict carries no 40-hex head", pr, head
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


def stamp(entry: dict, verdict: dict, pr: str, head: str) -> Optional[str]:
    """Post the stamp; None when posted, else the writer's refusal."""
    items = [str(e).strip()[:300] for e in verdict.get("evidence") or [] if str(e).strip()][:5]
    try:
        posted, detail = stamp_fn(entry["task_id"], head, pr, items, str(entry["delegation_id"]))
    except Exception as exc:   # an unexpected failure is never a stamp
        return f"stamp failed: {type(exc).__name__}: {exc}"
    logger.info("kanban boomerang-wake: %s approve stamp %s: %s", entry["task_id"],
                "posted" if posted else "refused", detail)
    return None if posted else f"stamp refused: {detail}"


def comment_line(action: str, verdict: dict) -> str:
    """The extra receipt detail for the one card comment."""
    if action == "approve":
        return f"APPROVE stamp at {str(verdict.get('head') or '')[:12]} by {APPROVE_BY} (release)"
    proof = str(verdict.get("proof") or "").strip().splitlines()
    return f"guarded complete{'; proof: ' + proof[0][:200] if proof else ''}"

