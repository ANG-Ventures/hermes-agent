"""Merge-hold drafts: a worker's ``draft_ok`` becomes a ledger hold + ready PR + review (t_12401145).

A worker cannot set a ledger hold (hermes-home ``scripts/lib/pr_hold.py`` refuses in a kanban worker) and the
derived approver merges an unheld ready PR in ~2 min, so a worker that wants a merge hold leaves its PR a DRAFT and
completes with ``draft_ok``. That closed the card ``done`` with nothing reviewed, and a draft skips CI and Prism
(78 ``completion_draft_override`` events on 62 cards in 7 days to 2026-11-21).

``draft_kind`` on the completion says which override it is. It is an explicit field, never read from the reason:

- ``merge_hold`` (the default when unset): for each of the card's OWN draft PRs (handoff metadata /
  ``--survivor-pr`` / head branch names the card) the kernel (1) sets a ledger hold through ``pr_hold.write`` (the
  writer ``pr_hold.py set`` uses, from the BOARD root, read back through the readers' ``held()``; by = the
  worker run, why = the reason), (2) marks the PR ready through
  ``ace_gate.py ready`` so CI and Prism run, and (3) keeps it on the open-PR route, so the card goes to review
  through the review hold and the settle tick hands it to the operator. A PR whose hold could not be written is
  NOT flipped (an unheld ready PR merges); it stays draft and the card goes straight to the human reviewer.
- ``keep_draft``: a stacked/pinned PR that must stay draft. The operator form closes the card done; a worker's
  keep_draft on its OWN draft routes to review with the draft named (t_3846fcfa, :func:`worker_review_keys`).

A hold is only for a PR an operator read is owed on (t_c5548498): on any other one ``pr_hold.refusal`` says it lands
itself, and the completion is refused (:class:`HoldNotOwed`, nothing changed) unless the reason ends with
``until: <event>``, one a script can check: a PR merged, a card done, a time (t_757cb74c, ``pr_hold.event``; its off
switch, read by ``pr_hold.event_only``, lets any ``until:`` text hold again). A board root whose pr_hold.py has no
``refusal``, or a read that fails, holds as before.

A draft the card merely mentions, or one someone else re-drafted after this card flipped it (``draft_held``), keeps
today's override. Kill switch ``KANBAN_DRAFT_MERGE_HOLD=0``: every override behaves as ``keep_draft``.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import time
from typing import Callable, Iterable, Optional

from hermes_cli import kanban_close_dry_run as _dry
from hermes_cli.kanban_pr_freshness import DraftPrError

_log = logging.getLogger(__name__)

MERGE_HOLD = "merge_hold"
KEEP_DRAFT = "keep_draft"
KINDS = (MERGE_HOLD, KEEP_DRAFT)

HoldFn = Callable[[str, int, str, str], Optional[str]]  # (repo, number, why, by) -> until_cut(); raises on failure
ReadyFn = Callable[[str, int], Optional[int]]          # ace_gate.py ready rc, None = not run

# Stable causes that lead every pr_hold_set failure (and so the recorded ``hold: failed: ...`` text).
CAUSE_NO_WRITER = "no pr_hold.py under the board root"
CAUSE_READER_ROOT = "reader root is not the board root"
CAUSE_READ_BACK = "hold read-back failed"
CAUSE_LABEL_MISSING = "held, label missing"


class HeldLabelMissing(RuntimeError):
    """The ledger row is written and ``held()`` reads it back, but the ``hold`` label step failed. The ledger is
    what the readers gate on, so the PR IS held; recorded as such (not "failed") so event and ledger agree. The PR
    still stays draft and goes to the human: the label half of the operator's hold is missing. ``cut``: until_cut()."""

    def __init__(self, message: str, cut: Optional[str] = None):
        super().__init__(message)
        self.cut = cut


UNTIL = re.compile(r"(?i)\buntil:[ \t]*(\S[^\n]*)")


class HoldNotOwed(DraftPrError):
    """A merge hold on a PR no operator read is owed on, whose reason names no event that ends it. A DraftPrError, so every
    caller's draft refusal handling applies."""

    def __init__(self, task_id: str, refused: dict):
        self.task_id, self.prs, self.flipped = task_id, list(refused), {}
        ValueError.__init__(
            self,
            f"handoff refused, no hold set: {'; '.join(refused.values())}. In a completion: retry without draft_ok "
            f"(your draft is marked ready and lands itself), or end the draft_ok reason with `until: <event>`, or "
            f"use draft_kind keep_draft for a PR that must stay draft. {task_id} is still in-flight (no state change).")


def enabled() -> bool:
    return os.environ.get("KANBAN_DRAFT_MERGE_HOLD", "1").strip() != "0"


def normalize_kind(value) -> str:
    """``draft_kind`` -> one of :data:`KINDS`; unset/blank = :data:`MERGE_HOLD`. Raises ValueError otherwise."""
    if value is None or not str(value).strip():
        return MERGE_HOLD
    kind = str(value).strip().lower().replace("-", "_")
    if kind not in KINDS:
        raise ValueError(f"draft_kind must be one of {', '.join(KINDS)}, got {value!r}")
    return kind


def plan(overridden: Iterable[str], *, kind: str, own_keys: Iterable[str],
         held: Iterable[str] = (), why: Optional[str] = None, task_id: str = "") -> list:
    """The overridden draft keys this completion merge-holds (in order); [] = today's override for all.

    With ``why`` (the hold's reason): raises :class:`HoldNotOwed` when one of them is refused a hold."""
    if not enabled() or kind != MERGE_HOLD:
        return []
    own = {str(k).lower() for k in own_keys}
    skip = {str(k).lower() for k in held}
    keys = [k for k in overridden if k.lower() in own and k.lower() not in skip]
    ask = _default_refusal()
    refused = {k: no for k in keys
               if why and ask and (no := ask(k.rpartition("#")[0], int(k.rpartition("#")[2]), why))}
    if refused:
        raise HoldNotOwed(task_id, refused)
    return keys


def worker_review_keys(overridden: Iterable[str], *, worker: bool, own_keys: Iterable[str],
                       merge_held: Iterable[str] = (), held: Iterable[str] = ()) -> list:
    """The card's OWN overridden drafts a WORKER completion keeps on the open-PR route (t_3846fcfa): [] for the
    operator (no worker run), a mention-only draft, a merge-held one, one someone else re-drafted after this card
    flipped it (``held``: a reviewer hold the reviewer releases), or under the kill switch.

    2026-12-21: t_c3926bf4, t_4fe3c0fe, t_df0f30c0 read ``done`` with their own PRs still draft (``keep_draft``), so
    the review hung on a boomerang wake noticing. A worker's draft now leaves the card in review, draft named."""
    if not worker or not enabled():
        return []
    own = {str(k).lower() for k in own_keys}
    skip = {str(k).lower() for k in (*merge_held, *held)}
    return [k for k in overridden if k.lower() in own and k.lower() not in skip]


def by_of(assignee: Optional[str], run_id: Optional[int], task_id: str) -> str:
    """The ledger row's ``by``: the worker run that asked for the hold."""
    who = (assignee or "worker").strip() or "worker"
    return f"{who} run {run_id} ({task_id})" if run_id is not None else f"{who} ({task_id})"


def _board_root():
    """The root beside the board DB: where the hold's readers run (derived-approve-tick, land_on_approve).

    The kanban kernel runs in the worker PROCESS, which is always the dispatcher's child on the board host; a
    pool-placed worker gets only its terminal/file tools over ssh (``kanban_worker_hosts`` module docstring). The
    pr-hold ledger the readers use is ``<board root>/state/pr-hold.jsonl``, so the hold is written there or not at
    all."""
    from hermes_cli.kanban_db import kanban_home
    return kanban_home()


def _load_pr_hold(root):
    path = root / "scripts" / "lib" / "pr_hold.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_kanban_pr_hold", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)   # type: ignore[union-attr]
    return mod


def _same(a, b) -> bool:
    return os.path.realpath(str(a)) == os.path.realpath(str(b))


def pr_hold_refusal(repo: str, number: int, why: str) -> Optional[str]:
    """Why the board root's pr_hold.py refuses the hold ``why`` asks for on this PR, or None (hold it).

    With no ``event_only`` there, or its off switch set, any ``until:`` text holds, as before t_757cb74c."""
    try:
        mod, until = _load_pr_hold(_board_root()), UNTIL.search(why)
        ask = getattr(mod, "refusal", None)
        if not ask or (until and not getattr(mod, "event_only", bool)()):
            return None
        return ask(repo, number, why=why, until=until.group(1).strip()) if until else ask(repo, number)
    except Exception:  # health: allow BLE001 -- unread is never "cannot hold"; logged with its traceback
        _log.warning("draft merge hold: %s#%s refusal read failed", repo, number, exc_info=True)
        return None


def until_cut(mod, repo: str, number: int, why: str, by: str) -> Optional[str]:
    """What pr_hold left out of the reason's ``until:`` when it wrote this hold, as text for the handback, or None.

    hermes-home#23948: an operator's read beside another PR's merge is dropped and the hold ends on the merge alone."""
    asked, sets = UNTIL.search(why), getattr(mod, "open_sets", None)
    if not asked or not sets:
        return None
    try:
        written = [r.get("until") for r in sets(repo, number) if (r.get("by"), r.get("why")) == (by, why)][-1:]
    except Exception:  # health: allow BLE001 -- the hold is set; only this line of the handback is lost
        _log.warning("draft merge hold: %s#%s written until not read", repo, number, exc_info=True)
        return None
    text = asked.group(1).strip()
    if not written or not written[0] or written[0] == text:
        return None
    return f'it ends when "{written[0]}"; the rest of your "until: {text}" was dropped'


def pr_hold_set(repo: str, number: int, why: str, by: str) -> Optional[str]:
    """Set the hold through the board root's ``pr_hold.write("set", ...)``, then read it back. Raises unless the
    readers' own ``held()`` now returns THIS hold. -> :func:`until_cut`.

    Refuses before any write when the ledger ``pr_hold`` resolves for its readers is not the board root's (a
    kernel off the board host, or a linked-worktree root): a hold in a ledger nobody reads, followed by a ready
    flip, is a PR the derived approver merges in ~2 min. After the write, ``held(repo, n)`` with NO root (the
    resolution derived-approve-tick and land_on_approve use) must name this run's ``by`` and ``why``; anything
    else (no hold, someone else's, an unreadable ledger) is a failed hold and the PR is not flipped."""
    # Each message LEADS with a short stable cause, paths after: apply() truncates, and the cause must survive.
    root = _board_root()
    mod = _load_pr_hold(root)
    if mod is None:
        raise RuntimeError(f"{CAUSE_NO_WRITER}: scripts/lib/pr_hold.py not found under {root}")
    reader_root = mod._root()
    if not _same(reader_root, root):
        raise RuntimeError(f"{CAUSE_READER_ROOT}; no write (readers {reader_root}, board {root})")
    def ours(got) -> bool:
        return isinstance(got, str) and got.startswith(f"operator hold ({by} at ") and got.endswith(f"): {why or '-'}")

    until = UNTIL.search(why) if hasattr(mod, "refusal") else None
    try:
        mod.write("set", repo, int(number), why, by, **({"until": until.group(1).strip()} if until else {}))
    except Exception as exc:  # noqa: BLE001 -- write() appends the row BEFORE the label: is the ledger hold there?
        try:
            got = mod.held(repo, int(number))
        except Exception:  # noqa: BLE001 -- unreadable: report the write failure as is
            got = None
        if ours(got):
            raise HeldLabelMissing(f"{CAUSE_LABEL_MISSING}: {exc}", until_cut(mod, repo, int(number), why, by)) from exc
        raise
    got = mod.held(repo, int(number))
    if not ours(got):
        raise RuntimeError(f"{CAUSE_READ_BACK}: held() = {str(got)[:120]!r}")
    return until_cut(mod, repo, int(number), why, by)


def _default_hold() -> Optional[HoldFn]:
    # Same seam as kanban_pr_freshness._default_gh: no live ledger or GitHub write from pytest.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return pr_hold_set


def _default_refusal() -> Optional[Callable[[str, int, str], Optional[str]]]:
    return pr_hold_refusal if _default_hold() else None   # one seam: no writer (pytest), nothing to ask


def apply(keys: Iterable[str], *, why: str, by: str, hold: Optional[HoldFn] = None,
          ready: Optional[ReadyFn] = None) -> dict:
    """Hold then flip each ``"o/r#n"`` key. -> ``{key: {"hold", "ready", "ok", "at", "until_cut"}}``; never raises.

    The hold is written first and the flip runs only after it succeeded: a ready PR with no hold is exactly what
    the derived approver merges. ``ok`` = held AND ready (CI and Prism will run)."""
    if _dry.active():
        return {key: {"ok": _dry.ready(*key.rsplit("#", 1)) == 0} for key in keys}
    if hold is None:
        hold = _default_hold()
    if ready is None:
        from hermes_cli import kanban_pr_freshness as _fresh
        ready = _fresh._default_ready()
    out: dict = {}
    for key in keys:
        repo, _, num = key.rpartition("#")
        entry: dict = {"ok": False}
        out[key] = entry
        try:
            if hold is None:
                raise RuntimeError("no pr_hold writer")
            cut = hold(repo, int(num), why, by)
            entry["hold"] = "set"
            if cut:
                entry["until_cut"] = cut
        except HeldLabelMissing as exc:   # ledger-held, label absent: say so; no flip, the human takes it
            entry["hold"] = str(exc)[:200]
            if exc.cut:
                entry["until_cut"] = exc.cut
            _log.warning("draft merge hold: %s %s", key, exc)
            continue
        except Exception as exc:  # noqa: BLE001 -- recorded; the PR stays draft
            entry["hold"] = f"failed: {str(exc)[:160]}"
            _log.warning("draft merge hold: %s hold failed: %s", key, exc)
            continue
        entry["at"] = int(time.time())   # BEFORE the flip: every post-ready run starts after it
        try:
            rc = ready(repo, int(num)) if ready is not None else None
        except Exception as exc:  # noqa: BLE001 -- held, still draft: the human takes it (Prism b4aec6063a55)
            rc = f"raised: {str(exc)[:160]}"
            _log.warning("draft merge hold: %s ready flip raised: %s", key, exc)
        entry["ready"] = rc
        entry["ok"] = rc == 0
    return out


def note(result: dict) -> list:
    """One handback line per merge-held PR."""
    lines = []
    for key, e in sorted(result.items()):
        if e.get("ok"):
            lines.append(f"{key}: merge hold set (pr_hold ledger) and marked ready; CI and Prism run, "
                         f"the operator lifts the hold to land")
        elif str(e.get("hold") or "").startswith(CAUSE_LABEL_MISSING):
            lines.append(f"{key}: merge hold in the pr_hold ledger but the `hold` label add failed ({e.get('hold')}); "
                         f"left DRAFT, needs the operator (pr_hold.py status reads held)")
        elif e.get("hold") == "set":
            lines.append(f"{key}: merge hold set but ready flip failed (ace_gate rc={e.get('ready')}); "
                         f"still DRAFT, needs the operator")
        else:
            lines.append(f"{key}: merge hold NOT set ({e.get('hold')}); left DRAFT, needs the operator")
        if e.get("until_cut"):
            lines[-1] += f"; {e['until_cut']}"
    return lines


def replay_route(payload: dict, own_keys: Iterable[str]) -> str:
    """How a recorded ``completion_draft_override`` event routes under this change (the 7-day replay).

    ``merge_hold`` events with an own draft go to review (``review_hold`` when hold+flip work); everything else
    keeps today's ``done``. Old events carry no ``kind``, so they read as the default."""
    try:
        kind = normalize_kind(payload.get("kind"))
    except ValueError:
        kind = KEEP_DRAFT
    keys = plan(payload.get("prs") or [], kind=kind, own_keys=own_keys,
                held=(payload.get("held") or {}).keys())
    return "review" if keys else "done"
