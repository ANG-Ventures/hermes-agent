"""Kanban events WAKE the owning operator session (t_1ae0c35b, Ace 2026-10-03 11:05).

Incident 2026-10-03: Phase 4 (t_e6b3713d) sat BLOCKED 04:14 -> 10:18 with its
fix merged and deployed. The lifecycle only POSTED "blocked" to the home chat;
the Apollo session that owned the card never got a turn, and acted only when
Ace typed "Proceed". The pager and the digest notify a HUMAN. This module gives
the OWNING SESSION a turn.

A card's owner is its home session (``tasks.session_id``). When that session is
live in THIS gateway's session store, its origin is a messaging chat, and this
gateway runs an operator profile (``kanban.wake_owner_profiles``, default
default/aegis), these events enqueue one handoff turn into it:

(a) ``blocked`` with ``kind=needs_input``;
(b) ``blocked`` whose reason names a time or precondition ("respawn me at…",
    "waiting on PR#…", "deploy: …", "after the next restart window");
(c) ``stalled`` / ``crashed`` / ``gave_up`` / ``timed_out``, or a ``reclaimed``
    with a stale heartbeat;
(d) ``completed`` of a card that was the LAST ``blocks`` parent of one or more
    open children;
(e) ``review_requested`` whose fleet PR is red (a failed check-run) or dirty;
(f) ``schedule_elapsed`` on a card whose assignee the dispatcher never spawns
    (apollo / human:*, the dispatcher's own ``_profile_exists_fn`` predicate;
    t_a3fdba7e). The human-ready DB trigger demotes a woken human:* card to todo
    in the same statement, so the dispatcher never sees it ready and never writes
    ``skipped_nonspawnable``: the wake event itself is the trigger, written once
    per wake. A ``skipped_nonspawnable`` right after a ``schedule_elapsed``
    (t_affb1951) still wakes when the predicate here calls the assignee
    spawnable (another home's dispatcher wrote it), else that wake already fired;
(g) ``home_moved`` to a session other than the one that moved it, whatever the card's status (t_acf9069c):
    one wake per move, deduped on the event id.

A card homed to ``operator:<name>`` has no home session: its handbacks are turns in the subscribed session, its other
events lines in that chat, and with no chat subscribed they go to the agent inbox (``kanban_operator_home``).

Not on: heartbeats, a review handback whose PR is green or pending (the merge
pass owns it), a ``completed`` with no gated children (the digest covers it),
or an event the owning session made itself.

Coalescing: one wake per card per :data:`COALESCE_SECONDS`; events that arrive
inside the window are held and listed in the next turn. All cards due for one
session in a tick go out as ONE turn. The turn is an internal
``MessageEvent(allow_gateway_control=False)`` pinned to the session's key and
id (the plugin-injection shape), so a busy session queues it like any inbound
message and it can never run a slash command.

Opt-outs: ``kanban.wake_owner_session: false`` (global) or a card body line
``wake: off``. A card homed to a worker, cron or CLI session (not in a
gateway's store, or no chat origin) gets no wake: today's Discord line only.

State (board cursors, pending events, last-wake times) lives in
``<HERMES_HOME>/gateway/kanban_owner_wake.json`` so a restart neither replays
history nor drops held events. A first run with no state starts
:data:`FIRST_RUN_LOOKBACK_SECONDS` back.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from gateway import kanban_notify_suppress as _ns
from gateway import kanban_operator_home as _oph
from gateway import kanban_wake_freshness as _fresh
from gateway import kanban_owner_wake_rows as _rows
from gateway import wake_digest
from gateway.kanban_home_link import held_unread, wake_mode
from gateway.kanban_owner_wake_away import _lost_its_file, _RowByRow, _scan_boards, home_scan, restore_checkpoint, restore_file  # noqa: F401
from hermes_cli.kanban_pr_status_kinds import prism_text as _prism_text, split_review

logger = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"

COALESCE_SECONDS = 600.0
FIRST_RUN_LOOKBACK_SECONDS = 600
PENDING_MAX_AGE_SECONDS = 3600.0
ROW_RETRY_LIMIT = 10  # ~10 ticks: a row that keeps failing to classify is skipped, loudly
SCAN_LIMIT = 500
REASON_MAX = 1500
DEFAULT_OWNER_PROFILES = ("default", "aegis")
STATE_FILENAME = "kanban_owner_wake.json"

SCAN_KINDS = (
    "blocked", "stalled", "crashed", "gave_up", "timed_out", "reclaimed",
    "completed", "review_requested", "skipped_nonspawnable", "review_deadman",
    "mechanical_wake", "scheduled", "schedule_elapsed", "commented", "block_loop_detected",
    "home_moved", "changes_requested",
)
STUCK_KINDS = frozenset({"stalled", "crashed", "gave_up", "timed_out"})
# Kinds the per-subscription notify+wake path turns into a wake. The owner-wake
# defers to it only when that wake was DELIVERED into the owner's chat
# (mark_carried), never on the sub's existence: under host load the contention
# gate sends the sub's wake as a plain notify, and the block then reached no
# session (t_156cc147: t_e248dbe7's needs_input block, 2026-10-19 08:52, 1h40m).
# t_a80a80d1: the same loss for a repeat block routed to triage (5 of 68 in 14 d, ~20 min each).
SUB_WAKE_KINDS = frozenset({"blocked", "crashed", "gave_up", "timed_out", "block_loop_detected"})
# (e) red handback: the notifier's wake carries the red-PR state itself and
# marks the event (mark_carried); only an uncarried one wakes from here.
# (d) children-ready rides the notifier's ``completed`` wake the same way.
CARRIED_KINDS = frozenset({"review_requested", "completed"}) | SUB_WAKE_KINDS

TRIGGER_NEEDS_INPUT = "needs_input"
TRIGGER_PRECONDITION = "blocked_precondition"
TRIGGER_STUCK = "stuck"
TRIGGER_LAST_BLOCKER = "last_blocker_done"
TRIGGER_RED_HANDBACK = "red_handback"
TRIGGER_HANDBACK = "handback"  # t_f4e8ecde: any handback of an operator-homed card, on the hold lane too
TRIGGER_WOKE_NONSPAWNABLE = "woke_nonspawnable"
TRIGGER_REVIEW_DEADMAN = "review_deadman"
# t_6a70430e: a card-owned MECHANICAL wake (hermes-home scripts/lib/card_mechanical_wake.py: a detached job's
# failure/handoff, an obligation reconciler routine wake) on a boomerang-wake card, as an event instead of a
# direct control-socket turn. Off boomerang it is the owner turn, like every other row.
TRIGGER_MECHANICAL_WAKE = "mechanical_wake"
# t_83fe8bf2: a worker that ends its run by parking the card (``schedule`` / ``block --kind deferred``) writes
# ``scheduled``, not ``blocked``, so its handback woke nobody (42 of 45 in 7 d, none in 15 min). Only the
# worker's own park wakes: operator parks, mint ``--until`` and dispatcher re-schedules do not (see worker_park).
TRIGGER_PARKED_HANDBACK = "parked_handback"
# t_b087ccd7: a comment from ANOTHER session on a parked (blocked / scheduled) card woke nobody; three filer rulings
# on the review desk's parked cards sat ~6 h until each card's own timer fired (7 d: 588 such comments on 223 cards,
# median 70 min to the owner's next event). One wake per card per COMMENT_DEBOUNCE_SECONDS (by comment time).
TRIGGER_FOREIGN_COMMENT = "foreign_comment"
# t_acf9069c: a card another session handed to this one (``home_moved``) woke nobody: two operator hand-overs on
# todo human:apollo cards sat 4 h 12 min and 71 min until the receiver happened to look. One wake per move.
TRIGGER_HOME_MOVED = "home_moved"
HOME_MOVED_BODY_LINES = 5
HOME_MOVED_BODY_MAX = 500
HOME_MOVED_SEEN_SECONDS = 7 * 86400
TRIGGER_TRIAGE = "block_loop_triage"  # t_a80a80d1: a repeat block the kernel routed to triage
COMMENT_DEBOUNCE_SECONDS = 600
COMMENT_TEXT_MAX = 300
PARKED_STATUSES = frozenset({"blocked", "scheduled"})
# Automation that posts with a session-less or cron identity, or under one of these author names, is not a ruling.
_MACHINE_COMMENT_AUTHORS = frozenset({
    "detached-run", "review-hold", "deadman", "review-deadman", "obligations", "agent-inbox-triage", "pr-only-ci-reds",
})
# Event kinds whose producer resolves the recipient itself and may carry an alerts-home / fallback session key
# (t_3151f3fd review deadman; t_6a70430e mechanical wake). hermes-home card_mechanical_wake.consumer_ready() reads
# this name in the LOADED tree before a producer puts a routed recipient on a mechanical_wake event.
ROUTED_RECIPIENT_KINDS = (TRIGGER_REVIEW_DEADMAN, TRIGGER_MECHANICAL_WAKE)

_WAKE_OFF_RE = re.compile(r"^\s*wake\s*:\s*off\s*$", re.I | re.M)
# A block reason that names WHEN or ON WHAT the card can move again.
_PRECONDITION_RE = re.compile(
    r"respawn me|re-?spawn (at|after|when)|waiting (on|for)|\bwait(s)? (on|for)\b"
    r"|\bdeploy\s*:|unblock (me )?(after|when|once)|\bat or after\b|\buntil\b"
    r"|\bonce\b|after the next|\bnext (gateway )?restart\b|restart window"
    r"|\bPR\s*#?\d+|\b[\w.-]+/[\w.-]+#\d+|\b\d{1,2}:\d{2}\s*(PT|PDT|PST|UTC|Z)\b",
    re.I,
)
_NON_CHAT_PLATFORMS = frozenset({"local", "cli", "tui", "api_server", "webhook", "cron"})
_RED_CONCLUSIONS = frozenset({
    "failure", "timed_out", "cancelled", "action_required", "startup_failure",
})
_NO_VERDICT_CONCLUSIONS = frozenset({"cancelled", "skipped"})

PrHealthFn = Callable[[str, int], Optional[dict]]


class PrHealthUnknown(RuntimeError):
    """A fleet PR's health could not be read (timeout, rate limit). The event is
    retried on later ticks, not consumed as a green handback (Prism P1)."""


# --- pure classification ----------------------------------------------------


def wake_off(body: Optional[str]) -> bool:
    return bool(body) and bool(_WAKE_OFF_RE.search(body or ""))


def names_precondition(reason: Optional[str]) -> bool:
    return bool(reason) and bool(_PRECONDITION_RE.search(reason or ""))


def classify_block(legacy: Optional[str], *, conn: sqlite3.Connection, task_id: str,
                   event_id: int, mode: str, deferred: bool = False) -> Optional[str]:
    if mode == "off":
        return legacy
    from hermes_cli import kanban_db_waits as waits, kanban_records

    try:
        linked = [w for w in waits.open_waits(conn, task_id, scope="park")
                  if w.opened_event_id == event_id and w.kind in waits.KINDS]
    except kanban_records.RecordsUnreadable:
        return legacy
    kinds = {w.kind for w in linked}
    if legacy == TRIGGER_NEEDS_INPUT and any(
            w.release_by == "operator" and w.kind in ("capability", "external") for w in linked):
        return legacy
    if kinds & {"ruling", "person_step"} or any(w.on_actor == waits.ASKED for w in linked):
        typed = TRIGGER_NEEDS_INPUT   # a needs_input block asks the operator, whatever may release it first
    elif not deferred and kinds - {"unknown", "start_hold"}:
        typed = TRIGGER_PRECONDITION
    else:
        # A timer alone retains the scheduled worker handback policy.
        return legacy
    if mode == "on":
        return typed
    if legacy != typed:
        logger.warning("record_mismatch name=waits key=%s event=%s legacy=%s typed=%s",
                       task_id, event_id, legacy, typed)
    return legacy


def _legacy_block(payload: Optional[dict]) -> Optional[str]:
    p = payload or {}
    if str(p.get("kind") or "") == "needs_input" or p.get("asks") == "release":   # kanban_db_waits.PAST_DATE
        return TRIGGER_NEEDS_INPUT
    if names_precondition(str(p.get("reason") or "")):
        return TRIGGER_PRECONDITION
    return None


def machine_comment(author: Any, actor_sid: Any, *, conn: sqlite3.Connection, task_id: str,
                    comment_id: Any, mode: str) -> bool:
    """By the comment's stamp, read on this board only. Today's name rule answers without one (from before the switch,
    or archived since), and for a worker not proven to be this card's own: nobody else reads that note."""
    from hermes_cli import kanban_actors

    if mode != "off" and comment_id:
        try:
            from hermes_cli.kanban_archive_read import archived_comments
            # The public Comment model omits actor stamps; this accessor preserves them.
            row = next(iter(archived_comments(conn, [int(comment_id)]).values()), {})
        except (sqlite3.Error, OverflowError, TypeError, ValueError):
            row = {}
        kind, proof = row.get("actor_kind"), row.get("actor_proof")
        if row.get("task_id") == task_id and kind in kanban_actors.KINDS and proof in kanban_actors.PROOFS:
            typed = (proof == "cron" or (kind == "automation" and not row.get("via_child"))   # its child is not it
                     or (proof == "run" and row.get("run_id") is not None))
            # An unproven operator claim cannot clear the legacy machine filter.
            if typed or (kind not in ("unknown", "worker") and proof not in ("none", "run")):
                if mode == "on":
                    return typed
                if (legacy := _legacy_machine_comment(author, actor_sid)) != typed:
                    logger.warning("record_mismatch name=actors key=%s comment=%s legacy=%s typed=%s",
                                   task_id, comment_id, legacy, typed)
                return legacy
    return _legacy_machine_comment(author, actor_sid)


def _legacy_machine_comment(author: Any, actor_sid: Any) -> bool:
    """t_b087ccd7: a comment no person or operator session wrote: kernel automation (``MACHINE_AUTHORS``), an
    unverified script (``unverified:*``), a named producer (:data:`_MACHINE_COMMENT_AUTHORS`), a cron session, or no
    session at all."""
    from hermes_cli.kanban_close_on_guard import MACHINE_AUTHORS

    a = str(author or "").strip().lower()
    sid = str(actor_sid or "").strip()
    return (not sid or sid.startswith("cron_") or a in MACHINE_AUTHORS or a in _MACHINE_COMMENT_AUTHORS
            or a.startswith("unverified:"))


def comment_text(conn: Any, task_id: str, comment_id: Any) -> str:
    """The first :data:`COMMENT_TEXT_MAX` characters of the comment a ``commented`` event records, by the
    ``comment_id`` the kernel puts on the event. A legacy event without one gets no excerpt: matching by author and
    second could quote another session's comment (Prism 7f4eb61c7063)."""
    try:
        cid = int(comment_id or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid <= 0:
        return ""
    from hermes_cli import kanban_db as kb

    body = next((c.body for c in kb.list_comments_after(conn, task_id, after_id=cid - 1) if c.id == cid), "")
    return str(body or "").strip()[:COMMENT_TEXT_MAX]


def debounce_comments(items: list[dict], last_ts: Optional[float]) -> list[dict]:
    """Comment items minus those within :data:`COMMENT_DEBOUNCE_SECONDS` (by comment time) of the card's last
    delivered comment wake or of a comment kept before them. Other items pass unchanged."""
    kept = []
    for i in items:
        if i.get("trigger") == TRIGGER_FOREIGN_COMMENT:
            ts = float(i.get("event_ts") or 0)
            if last_ts is not None and ts - last_ts < COMMENT_DEBOUNCE_SECONDS:
                continue
            last_ts = ts
        kept.append(i)
    return kept


def worker_park(conn: Any, run_id: Any, actor_profile: Any) -> bool:
    """A ``scheduled`` event the card's WORKER wrote at the end of its own run: the event names a run the
    dispatcher claimed (``task_runs.claim_lock``; an operator/CLI park synthesizes a run without one, and
    mint ``--until`` / dispatcher re-schedules carry no run) and its actor is that run's profile (an operator
    parking a running card ends the worker's run under the operator's profile)."""
    if run_id is None or not actor_profile:
        return False
    row = conn.execute("SELECT profile, claim_lock FROM task_runs WHERE id = ?", (int(run_id),)).fetchone()
    return row is not None and bool(row["claim_lock"]) and row["profile"] == actor_profile


def nonspawnable(assignee: Any) -> bool:
    """True when the dispatcher would bucket ``assignee`` as ``skipped_nonspawnable``: its own predicate,
    never a copied list. Unassigned, or the predicate unimportable (the dispatcher then trusts the
    assignee): False."""
    if not str(assignee or "").strip():
        return False
    from hermes_cli.kanban_db_dispatch import _profile_exists_fn

    exists = _profile_exists_fn()  # noqa: SLF001 -- the dispatcher's own spawn gate
    return exists is not None and not exists(str(assignee))


def park_facts(conn: Any, task_id: str, event_id: Any) -> dict:
    """Why the card was parked and how many schedule_elapsed wakes it has had, for the wake that just fired."""
    from hermes_cli import kanban_db as kb

    parked_for = None
    wakes = 0
    for row in kb.schedule_wake_history(conn, task_id, event_id):
        if row["kind"] == "schedule_elapsed":
            wakes += 1
            continue
        try:
            park = json.loads(row["payload"] or "{}")
        except ValueError:
            park = {}
        reason = park.get("reason") if isinstance(park, dict) else None
        if row["kind"] == "scheduled" or str(reason or "").strip():
            parked_for = reason
    return {"parked_for": _clip(parked_for, 400), "wakes": wakes}


def is_stuck(kind: str, payload: Optional[dict]) -> bool:
    if kind in STUCK_KINDS:
        return True
    return kind == "reclaimed" and bool((payload or {}).get("heartbeat_stale"))


# hermes-agent's review-labels.yml: a CI-sensitive diff is red on this gate (and the aggregator it fails) until
# a maintainer applies ``ci-reviewed``. On a review handback that is the review being asked for, not a PR that
# cannot land: the merge pass owns it (HELD-NEEDS-LABEL, or fleet-merge applies the label on an operator APPROVE).
_LABEL_GATE_RE = re.compile(r"^(?:.+ / )?Review label gate$")
_REQUIRED_ROLLUP_RE = re.compile(r"^(?:.+ / )?All required checks pass$")
REVIEW_LABEL = "ci-reviewed"


# scripts/ci/evaluate_needs.py prints ``::error::N job(s) failed: a, b`` on the aggregator run.
_ROLLUP_FAILED_RE = re.compile(r"^\d+ job\(s\) failed: (.+)$")
_LABEL_JOB = "review-labels"
# review-labels.yml "Fail on missing label": the ONE annotation that means the label is what is missing. A failed
# checkout / emit_review_status.py / timeout / cancel carries no such line and stays a real red (Prism P1 b796fe55bbc1).
_MISSING_LABEL_MSG = "CI-sensitive changes require the ci-reviewed label."


def rollup_failed_jobs(annotations: Optional[list]) -> Optional[frozenset]:
    """The jobs the aggregator run says failed, from its ``N job(s) failed: ...`` annotation, or None (unreadable)."""
    for a in annotations or []:
        m = _ROLLUP_FAILED_RE.match(str((a or {}).get("message") or "").strip())
        if m:
            return frozenset(x.strip() for x in m.group(1).split(",") if x.strip())
    return None


def missing_label_only(annotations: Optional[list]) -> bool:
    """True when a failed review-label gate run carries the workflow's explicit missing-label failure."""
    return any(_MISSING_LABEL_MSG in str((a or {}).get("message") or "") for a in annotations or [])


def _label_gate_red_only(run: dict, annotations: Optional[list]) -> bool:
    """One failing check run's verdict: is it red ONLY because ``ci-reviewed`` is missing?"""
    name, concl = str(run.get("name") or ""), str(run.get("conclusion") or "").lower()
    if concl != "failure":   # cancelled / timed_out / action_required: never evidence of a missing label
        return False
    if _LABEL_GATE_RE.match(name):
        return missing_label_only(annotations)
    if _REQUIRED_ROLLUP_RE.match(name):
        return rollup_failed_jobs(annotations) == frozenset({_LABEL_JOB})
    return False


def label_pending(health: Optional[dict]) -> bool:
    """True when the PR has no ``ci-reviewed`` label, a review-label gate is among the reds, and EVERY failing check
    run was verified (``label_only``, one bool per run of ``failing``) to be red only for the missing label: each gate
    run carries the workflow's missing-label annotation and each aggregator run says it failed on ``review-labels``
    alone (Prism P1 c585adb654b0, 7d6845520733, b796fe55bbc1). Unreadable annotations count as not verified."""
    health = health or {}
    names = [str(n) for n in health.get("failing") or [] if n]
    verdicts = list(health.get("label_only") or [])
    if REVIEW_LABEL in [str(x).strip().lower() for x in health.get("labels") or []]:
        return False
    if not names or len(verdicts) != len(names) or not any(_LABEL_GATE_RE.match(n) for n in names):
        return False
    return all(v is True for v in verdicts)


RED_LABELS_ENV = "PR_RED_LABELS"              # "0" = kill switch: the full failing list, as before
RED_LABELS_STATE_ENV = "PR_RED_LABELS_STATE"  # path override (tests); same name hermes-home reads


def red_labels_for(repo: str, number: int, head: Any) -> Optional[dict]:
    """The hermes-home ``state/pr-red-labels.json`` entry (t_a4c54629) for ``repo#number`` at ``head``, or None:
    kill switch, no head, unreadable file, no entry, another head, or unreadable counts. An all-zero entry
    (no CI red at this head) is returned too: :func:`pr_is_red_or_dirty` reads a failing Prism next to it as
    the round cap or a Prism refusal, never as a red (t_265197b1)."""
    if os.environ.get(RED_LABELS_ENV, "1").strip() == "0" or not head:
        return None
    path = os.environ.get(RED_LABELS_STATE_ENV)
    if not path:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return None  # hermetic: no live state from pytest unless a test points at a file
        from hermes_constants import get_default_hermes_root

        path = str(get_default_hermes_root() / "state" / "pr-red-labels.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    want = f"{repo}#{number}".lower()
    entry = next((v for k, v in data.items() if str(k).lower() == want), None)
    if not isinstance(entry, dict) or str(entry.get("head") or "") != str(head):
        return None
    counts = entry.get("counts")
    try:
        if not isinstance(counts, dict):
            return None
        sum(int(v or 0) for v in counts.values())
    except (TypeError, ValueError):
        return None
    return entry


def _all_zero(labels: Optional[dict]) -> bool:
    return bool(labels) and not sum(int(v or 0) for v in (labels.get("counts") or {}).values())


# The Prism review check (app ang-prism). It is not CI: hermes-home's red labeller never counts it.
_PRISM_CHECK_RE = re.compile(r"^(?:.+ / )?prism$", re.IGNORECASE)


def _labelled_red(labels: dict) -> str:
    """``red (OWN): a, b; MAIN reds: m`` (+ ``; STALE-BASE s: rebase``); ``red: 0 own (MAIN reds: m)`` when OWN is 0."""
    counts = labels.get("counts") or {}
    own = [str(n) for n in labels.get("own") or [] if n]
    n_own, n_main, n_stale = (int(counts.get(k) or 0) for k in ("OWN", "MAIN", "STALE-BASE"))
    text = (f"red (OWN): {', '.join(own[:6]) or n_own}; MAIN reds: {n_main}" if n_own
            else f"red: 0 own (MAIN reds: {n_main})")
    if n_stale:
        text += f"; STALE-BASE {n_stale}: rebase"
    return text


def pr_is_red_or_dirty(health: Optional[dict], labels: Optional[dict] = None) -> Optional[str]:
    """``"red: a, b"`` / ``"dirty"`` / ``"red: …; dirty"`` or None (green, pending, label pending, unknown).
    ``labels`` (:func:`red_labels_for` at this head) swaps the raw failing list for OWN names + the MAIN count.
    An all-zero ``labels`` names a failing Prism check as Prism's (cap / refusal), never ``red: prism``; any
    other failing check the labeller did not count stays in the raw list."""
    if not health or str(health.get("state") or "").lower() != "open":
        return None
    parts = []
    names = [] if label_pending(health) else list(health.get("failing") or [])
    pad = len(names)
    urls = list(health.get("failing_urls") or []) + [""] * pad
    titles = list(health.get("failing_titles") or []) + [None] * pad
    prism = []
    if _all_zero(labels):
        prism = [f"{_prism_text(t)} <{u}>" if u else _prism_text(t)
                 for n, u, t in zip(names, urls, titles) if n and _PRISM_CHECK_RE.match(str(n))]
        keep = [i for i, n in enumerate(names) if not (n and _PRISM_CHECK_RE.match(str(n)))]
        names, urls = [names[i] for i in keep], [urls[i] for i in keep] + [""] * pad
        labels = None
    failing = [f"{n} <{u}>" if u else str(n) for n, u in zip(names, urls) if n]
    if failing and labels:
        parts.append(_labelled_red(labels))
    elif failing:
        parts.append("red: " + ", ".join(failing[:6]))
    parts.extend(prism)
    parts.extend(health.get("review") or [])
    if str(health.get("mergeable_state") or "").lower() == "dirty":
        parts.append("dirty (merge conflict)")
    return "; ".join(parts) or None


def _clip(text: Any, limit: int = REASON_MAX) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def describe(item: dict) -> str:
    """One sentence for one triggering event (reason verbatim)."""
    trig = item["trigger"]
    reason = item.get("reason") or ""
    if trig == TRIGGER_NEEDS_INPUT:
        out = "blocked, needs_input"
    elif trig == TRIGGER_PRECONDITION:
        out = "blocked on a precondition"
    elif trig == TRIGGER_STUCK:
        out = f"stuck ({item.get('kind')})"
    elif trig == TRIGGER_TRIAGE:
        out = f"blocked again ({item.get('block_kind') or 'untyped'}) and routed to TRIAGE: it waits on your ruling"
    elif trig == TRIGGER_LAST_BLOCKER:
        kids = ", ".join(f"{c['id']} [{c['status']}]" for c in item.get("children") or [])
        out = (f"done, and it was the last blocker of {kids}; those children are now "
               "unblocked: arm or dispatch them")
    elif trig == TRIGGER_WOKE_NONSPAWNABLE:
        prefix = f"scheduled wake elapsed; card is assigned to {item.get('assignee') or '?'} and cannot auto-spawn"
        if item.get("assignee") != "human:apollo":
            return prefix + " — decide: reassign to a worker or do it"
        if item.get("idle_todo"):
            prefix = "undated human:apollo todo has been quiet for 24 hours"
        reason = json.dumps(item.get("parked_for") or "no reason given", ensure_ascii=False)
        history = f"; it was parked for: {reason}" if not item.get("idle_todo") else ""
        return (f"{prefix}. This is wake {item.get('wakes') or 1}{history}. Take the first that fits. "
                "(1) What was asked for is done: close the card and put any leftover on its own card. "
                "(2) The next step is ours: assign it to a worker or do it in this turn. "
                "(3) Someone outside the fleet owes the next move: park it again and name who and what")
    elif trig == TRIGGER_RED_HANDBACK:
        out = f"handed back for review but the PR cannot land ({item.get('pr_state')})"
    elif trig == TRIGGER_HANDBACK:
        out = "handed back for review"
        return out + (f'. Handback: "{reason}"' if reason else "")
    elif trig == TRIGGER_REVIEW_DEADMAN:
        out = (f"waiting {item.get('waiting_min') or '?'}m in review on you with no owner comment (review deadman "
               "tier 1): land it, request changes, or comment why it waits")
    elif trig == TRIGGER_MECHANICAL_WAKE:
        out = f"{item.get('source') or 'automation'} reported on this card: read it and decide what it needs"
    elif trig == TRIGGER_PARKED_HANDBACK:
        until = item.get("until")
        when = (time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(int(until))) if isinstance(until, (int, float))
                else "an event")
        out = (f"its worker ended the run and parked the card until {when}: read the handback "
               "(and any PR it names) now, do not wait for the wake")
    elif trig == TRIGGER_HOME_MOVED:
        out = (f"handed to this session by {item.get('sender') or '?'}"
               + (f" (previous home {item['previous']})" if item.get("previous")
                  and item.get("previous") != item.get("sender") else "")
               + ": it is yours now; read it and act on it or schedule it")
        return out + (f'. Body, first lines: "{reason}"' if reason else "")
    elif trig == TRIGGER_FOREIGN_COMMENT:
        out = (f"another session ({item.get('actor_sid') or '?'}) commented while the card is "
               f"{item.get('status') or 'parked'}: read the comment and act on it now, do not wait for the "
               "card's timer")
        return out + (f'. Comment, first {COMMENT_TEXT_MAX} chars: "{reason}"' if reason else "")
    else:
        out = str(item.get("kind"))
    if reason:
        out += f'. Reason, verbatim: "{reason}"'
    return out


def render_prompt(cards: list[dict]) -> str:
    """One paragraph per card. Not a question to Ace."""
    paras = []
    for card in cards:
        events = "; then ".join(describe(i) for i in card["items"])
        paras.append(
            f"[kanban wake] Card {card['task_id']} \"{_clip(card.get('title'), 160)}\" "
            f"(board {card.get('board') or 'default'}), a card this session owns: {events}. "
            "Resolve it and get the chain back on track; reply in the home chat with what you did."
        )
    return "\n\n".join(paras)


# --- PR health (REST only; GraphQL is the shared per-user bucket) ------------


def _gh_json(path: str) -> Optional[Any]:
    try:
        proc = subprocess.run(
            ["gh", "api", path], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout or "null")
    except ValueError:
        return None


def _gh_pages(path: str, key: str, max_pages: int = 10, read: Any = None) -> Optional[list]:
    """Every ``key`` row across REST pages of ``path`` (per_page=100), or None when
    any page is unreadable or the page cap is hit (a partial list is not a verdict). ``read``: default _gh_json.
    A head with >100 runs spills onto page 2+ (Prism P1)."""
    rows: list = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        data = (read or _gh_json)(f"{path}{sep}per_page=100&page={page}")
        if not isinstance(data, dict):
            return None
        batch = data.get(key) or []
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    return None


def red_check_names(runs: list, workflows: Optional[dict] = None,
                    superseded: frozenset = frozenset()) -> list[str]:
    """Names of the checks that grade the head red; see red_check_runs()."""
    return [str(r.get("name") or "?") for r in red_check_runs(runs, workflows, superseded)]


def red_check_runs(runs: list, workflows: Optional[dict] = None,
                   superseded: frozenset = frozenset()) -> list[dict]:
    """The check-run rows that grade the head red (t_65e5d76f, t_fb481152); the
    newest judging run per check, so its ``html_url`` is the one to open (t_121bd42e).

    A head carries every run ever started on it: override_lint runs twice per
    push and concurrency cancels the superseded one, so counting any red run
    read green PRs red. Per key = (workflow, name) the newest run (highest id)
    that is not cancelled/skipped decides. A key whose runs are ALL cancelled
    stays red unless the same check also has a newer skipped/neutral run (a
    re-trigger that skipped the job is not a cancelled check). A failure is
    only superseded by a later run of the SAME check.
    ``workflows`` maps check_suite id -> (workflow id, event); without an entry
    the key is the suite, so a duplicate in another suite is never merged
    (fails closed). ``superseded`` holds check_suite ids of CANCELLED workflow
    runs that a newer run of the same (workflow, event) replaced: every row in
    them (its cancelled jobs and the failure an ``if: always()`` aggregate
    wrote while cancelling) is dropped; the newer run decides, and while it is
    still running the check is pending, not red. Mirrors hermes-home
    kanban-review-merge-pass effective_checks().
    """
    workflows = workflows or {}
    live: dict = {}
    cancelled: dict = {}
    passed_over: dict = {}   # key -> newest id of a skipped/neutral run
    for i, run in enumerate(runs or []):
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "?")
        suite = (run.get("check_suite") or {}).get("id")
        if suite is not None and suite in superseded:
            continue
        if suite in workflows:
            key = ("wf", workflows[suite], name)
        elif suite is not None:
            key = ("suite", suite, name)
        else:
            key = ("row", i, name)
        concl = str(run.get("conclusion") or "").lower()
        rid = int(run.get("id") or 0)
        if concl in _NO_VERDICT_CONCLUSIONS:
            if concl == "cancelled":
                prev = cancelled.get(key)
                if prev is None or rid >= prev[0]:
                    cancelled[key] = (rid, run)
            else:
                passed_over[key] = max(rid, passed_over.get(key, 0))
            continue
        rank = (rid, i)
        if key not in live or rank > live[key][0]:
            live[key] = (rank, run, concl)
    red = [run for _rank, run, concl in live.values() if concl in _RED_CONCLUSIONS]
    return red + [run for key, (rid, run) in cancelled.items()
                  if key not in live and passed_over.get(key, -1) <= rid]


def _needs_workflow_map(runs: list) -> bool:
    """Merging suites into workflows only changes the verdict when a name with a
    non-pass row spreads over >1 suite, or a cancelled row sits on a head with >1
    suite (a cancelled workflow run a re-trigger may have superseded); skip the
    REST read otherwise."""
    suites: dict = {}
    unsettled = set()
    any_cancelled = False
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        name = run.get("name")
        suites.setdefault(name, set()).add((run.get("check_suite") or {}).get("id"))
        concl = str(run.get("conclusion") or "").lower()
        if concl not in ("success", "skipped", "neutral"):
            unsettled.add(name)
        any_cancelled = any_cancelled or concl == "cancelled"
    if any(len(v) > 1 and k in unsettled for k, v in suites.items()):
        return True
    return any_cancelled and len(set().union(*suites.values())) > 1


def _superseded_suites(rows: list) -> frozenset:
    """check_suite ids of CANCELLED workflow runs with a newer run of the same
    (workflow, event) on the head: GitHub cancels the first of two near-identical
    triggers (t_fb481152: #1718 head 94ad2960, Docker/CI/override-lint/sast/
    secret-scan all cancelled at 08:19:23 and re-run at 08:19:24)."""
    newest: dict = {}
    for r in rows:
        wk = (r.get("workflow_id"), r.get("event"))
        newest[wk] = max(newest.get(wk, 0), int(r.get("id") or 0))
    return frozenset(
        r["check_suite_id"] for r in rows
        if str(r.get("conclusion") or "").lower() == "cancelled"
        and r.get("workflow_id") is not None and r.get("id") is not None
        and int(r["id"]) < newest[(r.get("workflow_id"), r.get("event"))])


def _workflow_runs(repo: str, sha: str, read: Any = None) -> tuple[dict, frozenset]:
    """(check_suite id -> (workflow id, event), superseded suite ids); ({}, {})
    when unreadable. A push run and a pull_request run of one workflow on one sha
    are separate checks, not re-runs."""
    rows = [r for r in (_gh_pages(f"repos/{repo}/actions/runs?head_sha={sha}", "workflow_runs", read=read) or [])
            if isinstance(r, dict) and r.get("check_suite_id") is not None]
    wf = {r["check_suite_id"]: (r.get("workflow_id"), r.get("event")) for r in rows}
    return wf, _superseded_suites(rows)


def query_pr_health(repo: str, number: int) -> Optional[dict]:
    """``{state, mergeable_state, failing: [check names]}`` or None (unknown)."""
    pr = _gh_json(f"repos/{repo}/pulls/{number}")
    if not isinstance(pr, dict) or not pr.get("state"):
        return None
    out = {"state": "merged" if pr.get("merged_at") else str(pr["state"]),
           "mergeable_state": str(pr.get("mergeable_state") or ""), "failing": [],
           "labels": [str((x or {}).get("name") or "") for x in pr.get("labels") or [] if isinstance(x, dict)]}
    sha = (pr.get("head") or {}).get("sha")
    out["head"] = str(sha or "")
    if out["state"] == "open" and sha:
        runs = _gh_pages(f"repos/{repo}/commits/{sha}/check-runs", "check_runs")
        if runs is None:
            return None  # unknown: retried, never read as green (Prism P1)
        wf, superseded = _workflow_runs(repo, sha) if _needs_workflow_map(runs) else ({}, frozenset())
        red = red_check_runs(runs, wf, superseded)
        red, out["review"] = split_review(red)  # an open Prism finding is a review, never red CI (t_ba39110a)
        out["failing"] = [str(r.get("name") or "?") for r in red]
        # the run each verdict came from, so the wake is verifiable in one click (t_121bd42e)
        out["failing_urls"] = [str(r.get("html_url") or "") for r in red]
        # Prism's own verdict line (round cap vs refusal), read by pr_is_red_or_dirty (t_265197b1)
        out["failing_titles"] = [str((r.get("output") or {}).get("title") or "") for r in red]
        if red and REVIEW_LABEL not in [x.strip().lower() for x in out["labels"]] and any(_LABEL_GATE_RE.match(n) for n in out["failing"]) \
                and all(_LABEL_GATE_RE.match(n) or _REQUIRED_ROLLUP_RE.match(n) for n in out["failing"]):
            # only when label_pending could hold: verify EVERY failing run's own annotations (unreadable -> False)
            out["label_only"] = [_label_gate_red_only(r, _run_annotations(repo, r)) for r in red]
    return out


def _run_annotations(repo: str, run: dict) -> Optional[list]:
    try:
        rid = int(run.get("id"))
    except (TypeError, ValueError):
        return None
    data = _gh_json(f"repos/{repo}/check-runs/{rid}/annotations?per_page=100")
    return data if isinstance(data, list) else None


def default_pr_health() -> Optional[PrHealthFn]:
    # Same seam as kanban_open_pr._default_query: no live GitHub from pytest.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return query_pr_health


def red_key(task_id: str, ref: str, health: dict) -> str:
    """S5 dedupe key of one bad PR on a handback: (card, PR, head, red-set, dirty).
    The same key twice is the same news twice (t_1ac4c83b: four turns, one red)."""
    names = [] if label_pending(health) else sorted(str(n) for n in health.get("failing") or [] if n)
    dirty = "dirty" if str(health.get("mergeable_state") or "").lower() == "dirty" else ""
    return f"{task_id}|{ref}@{health.get('head') or ''}|{','.join(names)}|{dirty}"


def handback_pr_verdict(kb: Any, conn: Any, task: dict, payload: Optional[dict],
                        run_id: Optional[int], pr_health: Optional[PrHealthFn],
                        memo: dict) -> dict:
    """``{"state": str|None, "keys": [red_key...]}`` for a review handback. Raises :class:`PrHealthUnknown`."""
    out = {"state": None, "keys": []}
    if pr_health is None:
        return out
    from hermes_cli import kanban_open_pr as _op

    meta = None
    if run_id is not None:
        try:
            run = kb.get_run(conn, int(run_id))
            meta = getattr(run, "metadata", None) if run else None
        except Exception:
            meta = None
    refs = _op.extract_pr_refs((payload or {}).get("summary"), task.get("result"),
                               metadata=meta if isinstance(meta, dict) else None)
    states = []
    for ref in refs:
        if not _op.is_fleet_ref(ref):
            continue
        key = (ref.repo.lower(), int(ref.number))
        if key not in memo:
            try:
                memo[key] = pr_health(ref.repo, int(ref.number))
            except Exception:
                memo[key] = None
        if memo[key] is None:
            raise PrHealthUnknown(f"{ref.repo}#{ref.number}")
        health = memo[key]
        bad = pr_is_red_or_dirty(health, red_labels_for(ref.repo, int(ref.number), health.get("head")))
        if bad:
            label = f"{ref.repo}#{ref.number}"
            states.append(f"{label} {bad}")
            out["keys"].append(red_key(str(task.get("id") or ""), label, health))
    out["state"] = "; ".join(states) or None
    return out


def handback_pr_state(kb: Any, conn: Any, task: dict, payload: Optional[dict],
                      run_id: Optional[int], pr_health: Optional[PrHealthFn],
                      memo: dict) -> Optional[str]:
    return handback_pr_verdict(kb, conn, task, payload, run_id, pr_health, memo)["state"]


def gated_ready_children(kb: Any, conn: Any, task_id: str) -> list[dict]:
    """Open children whose every gating parent is now done/archived."""
    out = []
    for child_id, kind in kb.child_links(conn, task_id):
        if kind not in kb.GATING_LINK_KINDS or task_id not in kb.gating_parents(conn, child_id):
            continue
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (child_id,)).fetchone()
        if row is None or row["status"] in ("done", "archived", "running", "review"):
            continue
        if not kb._parents_satisfied(conn, child_id):  # noqa: SLF001 -- the dispatcher's own gate
            continue
        out.append({"id": child_id, "status": row["status"]})
    return out


# --- state ------------------------------------------------------------------


class WakeState:
    """Board cursors + held events + last-wake times, persisted as JSON."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.cursors: dict[str, int] = {}
        self.pending: dict[str, dict] = {}   # "board|task" -> card dict
        self.last_wake: dict[str, float] = {}
        # "board|event" -> failed reads. One behind its board's cursor (the scan on the board's home goes past a row
        # it cannot read) is still owed: saved with the cursor, read again by every scan, here or there.
        self.row_failures: dict[str, int] = {}
        self.red_seen: dict[str, float] = {}  # S5: red_key -> when it last woke an owner
        self.comment_wake: dict[str, float] = {}  # t_b087ccd7: card key -> comment time of its last comment wake
        # t_b087ccd7 (Prism eff0ec0a3b73): board -> last event id at the first tick that scanned comments. Comments
        # at or below it are history (588 in 7 d, 177 never answered) and never wake; the lifecycle cursor is untouched.
        self.comment_floor: dict[str, int] = {}
        self.moves_woken: dict[str, float] = {}  # t_acf9069c: "board|event" of a delivered home_moved wake -> when
        self.unread: dict[str, float] = {}  # board seen and not read yet -> since when; its first cursor looks back from there
        # Where a scan on the board's home ran out of time: board -> the owed row it read last, "|card" -> the held
        # card it read last. The next scan starts after it, so no owed row or held card waits behind the same one.
        self.resume: dict[str, Any] = {}
        self.declined: list = []     # kanban_owner_wake_rows.note_declined; not saved
        self.checkpoint_profile = None
        self.checkpoint_unread = False   # the board's copy could not be read: no scan and no write until it is
        self._file_sha: Optional[str] = None  # of the file as this process last read or wrote it
        self._persisted: Optional[str] = None
        self._load()

    def _load(self) -> None:
        try:
            blob = self.path.read_bytes()
            raw = json.loads(blob.decode("utf-8-sig"))
        except (OSError, ValueError):
            return
        self._file_sha = hashlib.sha256(blob).hexdigest()
        restore_file(self, raw)

    def checkpoint(self, snapshot=None) -> str:
        """The board's copy. It names the file it is newer than: when the write of the file then fails, the next
        process finds that same file and does not take it for the work of a gateway with the switch off."""
        return json.dumps({**json.loads(snapshot or self._serialize()), "supersedes": self._file_sha}, sort_keys=True)

    def prepare_checkpoint(self, profile):
        """Import the owner's held scan before the first pass, off the event loop. A copy that cannot be read holds the
        owner's wakes (``checkpoint_unread``): a file written from a scan without it would replace it."""
        from hermes_cli import kanban_wakes

        self.checkpoint_unread = False
        if self.checkpoint_profile == profile:
            return
        self.checkpoint_profile = None
        try:
            self._prepare_local_checkpoint(kanban_wakes, profile)
        except (ValueError, TypeError, AttributeError):   # read, but no checkpoint: waiting does not mend it
            logger.warning("owner checkpoint unusable; keeping file state", exc_info=True)
        except Exception:
            self.checkpoint_unread = True
            logger.warning("owner checkpoint unavailable; owner wakes wait for the next tick", exc_info=True)

    def _prepare_local_checkpoint(self, kanban_wakes, profile):
        snapshot = self.checkpoint()
        local, previous = kanban_wakes.local_owner_checkpoint(profile, snapshot, seed=True)
        if not local:
            return
        if previous is None:
            logger.info("owner checkpoint import: pending=%d cursors=%d", len(self.pending), len(self.cursors))
        elif (self._persisted is None or getattr(self, "_row_mirror", False)
              or json.loads(previous).get("supersedes") == self._file_sha):
            restore_checkpoint(self, json.loads(previous))
        elif previous != snapshot:
            # An intervening off/shadow writer owns the new scan position.
            local, _ = kanban_wakes.local_owner_checkpoint(profile, snapshot)
            if not local:
                return
        self.checkpoint_profile = profile

    def _restore(self, raw):
        if isinstance(raw, dict):
            new = copy.copy(self)   # an unreadable part raises before anything here, a pending wake included, is lost
            new._row_mirror = raw.get("rows") is True
            new.cursors = {str(k): int(v) for part in ("cursors", "reached") for k, v in (raw.get(part) or {}).items()}
            new.pending = dict(raw.get("pending") or {})
            for part in ("last_wake", "red_seen", "comment_wake", "moves_woken", "unread"):
                setattr(new, part, {str(k): float(v) for k, v in (raw.get(part) or {}).items()})
            new.comment_floor = {str(k): int(v) for k, v in (raw.get("comment_floor") or {}).items()}
            new.row_failures = {str(k): int(v) for k, v in (raw.get("owed") or {}).items()}
            new.resume = dict(raw.get("resume") or {})
            new._persisted = new._serialize()
            vars(self).update(vars(new))

    def _serialize(self) -> str:
        # Compare immutable snapshots: pending items can be edited in place.
        # ``cursors`` is what a gateway from before the keys below reads: it never names a place past a row that is
        # still owed. Such a gateway (a rollback) reads again from the oldest owed row: a wake twice, never a wake
        # lost. ``reached`` is how far the scan really got.
        first = {slug: ids[0] - 1 for slug in self.cursors if (ids := owed_ids(self, slug))}
        doc = {"cursors": {**self.cursors, **first}, "pending": self.pending,
               "last_wake": self.last_wake, "red_seen": self.red_seen,
               "comment_wake": self.comment_wake, "comment_floor": self.comment_floor,
               "moves_woken": self.moves_woken}
        # Written only when there is any (a board that was on another computer): without, the file is the one a
        # gateway from before these keys writes and reads.
        owed = {f"{slug}|{i}": self.row_failures[f"{slug}|{i}"] for slug in self.cursors for i in owed_ids(self, slug)}
        new = {"owed": owed, "reached": {slug: self.cursors[slug] for slug in first}, "unread": self.unread,
               "resume": self.resume}
        doc.update({name: part for name, part in new.items() if part})
        return json.dumps(doc, sort_keys=True)

    def write_owner_wake_state(self, now: float) -> None:
        """Checkpoint changed state. Blocking: call via ``asyncio.to_thread``."""
        if self.checkpoint_unread:
            return
        self.last_wake = {k: v for k, v in self.last_wake.items() if now - v < COALESCE_SECONDS * 6}
        _ns.note_red_seen(self.red_seen, (), now)
        self.comment_wake = {k: v for k, v in self.comment_wake.items() if now - v < COMMENT_DEBOUNCE_SECONDS * 6}
        self.moves_woken = {k: v for k, v in self.moves_woken.items() if now - v < HOME_MOVED_SEEN_SECONDS}
        snapshot = self._serialize()
        if snapshot == self._persisted:
            return
        if self.checkpoint_profile:
            from hermes_cli import kanban_wakes
            try:
                local, _ = kanban_wakes.local_owner_checkpoint(self.checkpoint_profile, self.checkpoint(snapshot))
            except Exception:
                logger.warning("owner checkpoint unavailable; writing file only", exc_info=True)
                local = False
            if not local:
                self.checkpoint_profile = None
        # A failed write (including a directory fsync after rename) cannot seed a cache hit.
        self._persisted = None
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".owner-wake-", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                text = (json.dumps({**json.loads(snapshot), "rows": True}, sort_keys=True)
                        if self.checkpoint_profile else snapshot)
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            tmp = None
            # Native Windows cannot open directories with os.open for fsync.
            if not _WINDOWS:
                dfd = os.open(str(self.path.parent), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        except OSError as exc:
            logger.warning("kanban owner-wake: cannot persist state %s: %s", self.path, exc)
            if tmp is not None:
                with suppress(OSError):
                    os.unlink(tmp)
            return
        self._persisted = snapshot
        self._file_sha = hashlib.sha256(text.encode()).hexdigest()
        self._row_mirror = bool(self.checkpoint_profile)


def state_path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "gateway" / STATE_FILENAME


def runner_state(runner: Any) -> WakeState:
    """The gateway's one :class:`WakeState`; the notifier reads its ``red_seen`` too (S5),
    so a red the notifier's wake carried does not wake the owner again from here."""
    state = getattr(runner, "_kanban_owner_wake_state", None)
    if state is None:
        state = WakeState(state_path())
        runner._kanban_owner_wake_state = state
    return state


def _record_noise(card: dict, items: list[dict], why: str) -> list[dict]:
    """Receipt each withheld item (``notify_suppressed``, path owner-wake); return the items that
    could NOT be receipted (a locked board keeps them deliverable). Blocking; worker thread."""
    class _Ev:
        def __init__(self, i: dict) -> None:
            self.id = i["event_id"]
            self.kind = i.get("kind")
            self.payload = i.get("payload")
            self.actor_session_id = i.get("actor_sid") or None
            self.actor_profile = i.get("actor_profile") or None

    return [i for i in items
            if not _ns.record_suppressed(card.get("board"), card["task_id"], _Ev(i), why, "owner-wake")]


def actionable_red_items(card: dict, items: list[dict], status: Optional[str],
                         seen: dict) -> list[dict]:
    """S5: red handbacks minus the non-actionable ones (a (card, PR, head, red-set) that already
    woke, a card no longer in review). Withheld ones get a receipt.
    Blocking; worker thread."""
    keep, noise = [], {}
    for i in items:
        why = None
        if i.get("trigger") == TRIGGER_RED_HANDBACK:
            why = _ns.red_handback_noise(i.get("red_keys") or (), seen, status)
        if why:
            noise.setdefault(why, []).append(i)
        else:
            keep.append(i)
    for why, group in noise.items():
        keep.extend(_record_noise(card, group, why))
    return keep


def is_review_lease_lapse(item: dict) -> bool:
    """A ``reclaimed`` of an operator ``claim --review`` lease that ran out (no worker pid, and the reclaimer's
    ``dead_claimer_release_basis`` is ``operator_claim_no_worker``; a NULL pid alone can be a failed reviewer launch).
    No worker existed, so nothing is stuck; its ``heartbeat_stale`` is the implementer run's old heartbeat
    (2026-10-13: every one of the 8 ``stuck (reclaimed)`` wakes 07:00-08:30 was this shape)."""
    p = item.get("payload") or {}
    return (item.get("kind") == "reclaimed" and p.get("retry_status") == "review"
            and "worker_pid" in p and p.get("worker_pid") is None
            and p.get("dead_claimer_release_basis") == "operator_claim_no_worker")


def terminal_pending_items(kb: Any, card: dict, items: list[dict], status: Optional[str]) -> list[dict]:
    """t_26ebe71a: ``stuck`` items (gave_up / reclaimed / ...) of a review card approved at its PR head with a land
    in flight there are withheld with a ``terminal-pending`` receipt; the lander owns the card, not the owner.
    A pid-less review-claim lapse is withheld with a ``review-lease-lapse`` receipt. Blocking; worker thread."""
    from hermes_cli import kanban_terminal_pending as _tp

    lapses = [i for i in items if i.get("trigger") == TRIGGER_STUCK and is_review_lease_lapse(i)]
    if lapses:
        unrecorded = _record_noise(card, lapses, _tp.REASON_LEASE_LAPSE)
        items = [i for i in items if not any(i is x for x in lapses)] + unrecorded
    stuck = [i for i in items if i.get("trigger") == TRIGGER_STUCK]
    if not stuck or status not in ("review", "running"):
        return items
    try:
        conn = kb.connect_readonly(board=card["board"])
    except Exception:
        return items
    try:
        pending = _tp.terminal_pending(conn, card["task_id"])
    finally:
        conn.close()
    if pending is None:
        return items
    unrecorded = _record_noise(card, stuck, _tp.REASON)
    return [i for i in items if i.get("trigger") != TRIGGER_STUCK] + unrecorded


def resolve_settings() -> tuple[bool, tuple[str, ...]]:
    """(``kanban.wake_owner_session``, ``kanban.wake_owner_profiles``). Errors -> defaults."""
    try:
        from hermes_cli.config import load_config_readonly

        kcfg = (load_config_readonly() or {}).get("kanban") or {}
        if not isinstance(kcfg, dict):
            kcfg = {}
    except Exception:
        kcfg = {}
    enabled = kcfg.get("wake_owner_session", True)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("0", "false", "off", "no")
    profiles = kcfg.get("wake_owner_profiles") or DEFAULT_OWNER_PROFILES
    if isinstance(profiles, str):
        profiles = [p.strip() for p in profiles.split(",")]
    return bool(enabled), tuple(str(p).strip() for p in profiles if str(p).strip())


def _active_profile(runner: Any) -> str:
    try:
        return runner._active_profile_name() or "default"  # noqa: SLF001
    except Exception:  # health: allow BLE001 -- a runner that cannot name its profile runs the default one
        return "default"


def owner_profile_of(runner: Any, entry: Any) -> str:
    """The profile the ``kanban.wake_owner_profiles`` gate judges a home session by: its own, else the gateway's."""
    return str(getattr(getattr(entry, "origin", None), "profile", None) or _active_profile(runner))


# --- scan (worker thread) ---------------------------------------------------


def owed_ids(state: Any, slug: str) -> list:
    """The ids of the board's rows that failed before and are behind its cursor: still owed."""
    ids = (int(key[len(slug) + 1:]) for key in state.row_failures if key.startswith(f"{slug}|"))
    return sorted(i for i in ids if i <= state.cursors.get(slug, -1))


def _initial_cursor(conn: sqlite3.Connection, now: float) -> int:
    row = conn.execute(
        "SELECT MIN(id) FROM task_events WHERE created_at >= ?",
        (int(now - FIRST_RUN_LOOKBACK_SECONDS),),
    ).fetchone()
    if row and row[0] is not None:
        return int(row[0]) - 1
    row = conn.execute("SELECT MAX(id) FROM task_events").fetchone()
    return int(row[0] or 0) if row else 0


def scan(state: WakeState, now: float, pr_health: Optional[PrHealthFn],
         boards: Optional[Iterable[dict]] = None, *, each: Optional[_RowByRow] = None) -> int:
    """Read new events on every board into ``state.pending``. Returns events queued. A board's new rows are read
    and the rows still owed behind its cursor (:func:`owed_ids`) in turn, one of each, so that neither kind holds
    up the other (``_RowByRow.in_turn``). ``each``: read row by row and say what was left out (:class:`_RowByRow`, ``home_scan``); a block
    only a boomerang-wake child would assess is then not queued for one (the asking gateway starts none)."""
    from gateway.kanban_watchers_notifier import BoardsLeftOut
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_notify as kbn
    from hermes_cli import kanban_delegations_board as _kdb, record_switch

    modes = record_switch.modes()

    if boards is None:
        boards = kb.sweep_boards()
    if each is not None:
        boards = list(boards)
        each.boards_left = len(boards)
    queued = 0
    seen: set[str] = set()
    memo: dict = {}
    for meta in boards:
        slug = str(meta.get("slug") or kb.DEFAULT_BOARD)
        stop = each.share() if each is not None else None
        if _kdb.is_delegations_board(slug):
            continue  # a background unit reports through its own outbox; its card never wakes the session
        try:
            path = Path(meta["db_path"]).expanduser() if meta.get("db_path") else kb.kanban_db_path(slug)
            resolved = str(path.resolve())
        except Exception:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            if _lost_its_file(kb, state, slug, path, each):
                continue
            conn = kb.connect_readonly(db_path=path)
        except Exception as exc:
            logger.debug("kanban owner-wake: cannot open board %s: %s", slug, exc)
            if each is not None:
                each.left.note(slug, exc)
                state.unread.setdefault(slug, now)
            continue
        conn.row_factory = sqlite3.Row
        try:
            # A board seen and not read (``state.unread``, set by a scan on its home) looks back from when it was seen.
            since = state.unread.get(slug, now)
            if slug not in state.cursors:
                state.cursors[slug] = _initial_cursor(conn, since)
            cursor = state.cursors[slug]
            if slug not in state.comment_floor:
                state.comment_floor[slug] = kb.max_event_id(conn) if since == now else cursor
            comment_floor = state.comment_floor[slug]
            state.unread.pop(slug, None)
            late = each or _RowByRow(BoardsLeftOut(), None, gives_up=True)     # reads the rows still owed
            owed = late.owed_next(state, slug)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(task_events)")}
            actor = "e.actor_session_id" if "actor_session_id" in cols else "NULL"
            actor_profile = "e.actor_profile" if "actor_profile" in cols else "NULL"
            marks = ",".join("?" for _ in SCAN_KINDS)
            select = (f"SELECT e.id, e.task_id, e.kind, e.payload, e.run_id, e.created_at, "
                      f"{actor} AS actor_sid, {actor_profile} AS actor_profile, "
                      f"t.session_id AS home_sid, t.title, t.body, t.boomerang_wake, t.result, t.assignee ")
            events = "FROM task_events e JOIN tasks t ON t.id = e.task_id "
            new = f"WHERE e.id > ? AND e.kind IN ({marks}) ORDER BY e.id LIMIT ?"
            params = (cursor, *SCAN_KINDS, SCAN_LIMIT)
            one = select + events + "WHERE e.id = ?"
            fresh = (conn.execute(select + events + new, params).fetchall() if each is None
                     else each.rows(state, slug, stop, kbn.rows_one_by_one(
                         conn, one, ids_sql="SELECT e.id " + events + new, params=params)))
            again = late.rows(state, slug, stop, kbn.rows_one_by_one(conn, one, ids=owed), owed=True) if owed else ()
            waits = False   # a new row failed: the new rows after it wait for it, the owed rows do not
            for r in late.in_turn(state, slug, fresh, again) if owed else fresh:
                _oph.file_unread_event(kb, slug, r)     # never raises, holds nothing
                # The cursor passes a row only once it is classified and queued; a failure leaves it for the next tick.
                fkey = f"{slug}|{r['id']}"
                passed = each is not None or int(r["id"]) <= cursor     # a row the cursor goes past, or went past
                if waits and not passed:
                    continue
                try:
                    item = (None if r["kind"] == "commented" and int(r["id"]) <= comment_floor
                            else _classify_row(kb, conn, r, pr_health, memo, each, modes))
                    queued += _queue_row(state, slug, r, item, now)
                except Exception as exc:
                    if passed:  # that row only: named, passed, and read again
                        late.failed(state, slug, int(r["id"]), exc)
                        continue
                    n = state.row_failures.get(fkey, 0) + 1
                    state.row_failures[fkey] = n
                    if n < ROW_RETRY_LIMIT:
                        logger.warning("kanban owner-wake: event %s on %s failed to classify "
                                       "(%s); retrying next tick", r["id"], slug, exc)
                        waits = True
                        continue
                    logger.warning("kanban owner-wake: event %s on %s failed %d times (%s); "
                                   "skipping it", r["id"], slug, n, exc)
                state.row_failures.pop(fkey, None)
                state.cursors[slug] = max(state.cursors[slug], int(r["id"]))
            # A busy board drains over several ticks, LIMIT rows at a time.
        except Exception as exc:  # health: allow BLE001 -- a board whose scan fails costs that board only
            logger.warning("kanban owner-wake: scan of board %s failed: %s", slug, exc)
            if each is not None:
                each.left.note(slug, exc)
                if slug not in state.cursors or slug not in state.comment_floor:    # both first marks, or neither
                    state.unread.setdefault(slug, now)
        finally:
            conn.close()
    return queued


def _queue_row(state: WakeState, slug: str, r: Any, item: Optional[dict], now: float) -> int:
    """Hold one classified event for its card's owner. Returns events queued (0 or 1). Raises, with nothing held,
    when what it would hold cannot be written as JSON: one BLOB in there and no state is saved."""
    if item is None or "declined" in item:
        return _rows.note_declined(state, slug, r, item)
    rkey = routed_recipient(item)
    line = not rkey and _oph.is_line(item["kind"]) and _oph.routes(r["home_sid"])
    key = f"{slug}|{r['task_id']}" + (f"|to:{rkey}" if rkey else _oph.LINE_KEY if line else "")
    if item.get("trigger") == TRIGGER_HOME_MOVED and (
            f"{slug}|{item['event_id']}" in state.moves_woken
            or any(i.get("event_id") == item["event_id"] for i in (state.pending.get(key) or {}).get("items") or [])):
        return 0   # a replayed move: one wake per home_moved event
    item["queued_at"] = now
    card = state.pending.get(key) or {
        "board": slug, "task_id": r["task_id"], "home_sid": "", "title": r["title"] or "", "items": [],
    }
    home_sid = rkey or r["home_sid"] or card.get("home_sid") or ""
    json.dumps([item, card["task_id"], home_sid, card["title"]])
    card["home_sid"] = home_sid
    if rkey:
        card["recipient"] = rkey  # t_3151f3fd: woken in place of the home, never re-homed
    card["items"].append(item)
    state.pending[key] = card
    return 1


class _Board:
    """How one :func:`tick` reads the board after its scan: on this computer, or, with the board on another one,
    from its home's answer (``cards``, :func:`home_scan`). What else a tick reads of the board (the redundancy
    filter, the land in flight) would read the copy left here, so away it is off: a wake too many, never one too few.
    ``helpers``: away, a boomerang child may take an event (both computers keep its claims as rows of the board)."""

    def __init__(self, cards: Optional[dict] = None, helpers: bool = False) -> None:
        self.cards, self.helpers = cards, helpers

    def read_card(self, kb: Any, key: str, card: dict) -> Optional[dict]:
        if self.cards is None:
            return read_card(kb, card["board"], card["task_id"])
        return self.cards[key]      # no entry: the home could not read it, and the tick asks again

    def suppress_config(self, home: Any) -> _ns.SuppressConfig:
        cfg = _ns.resolve_config(home)
        return cfg if self.cards is None else dataclasses.replace(cfg, enabled=False)

    def boomerang_on(self) -> bool:
        from gateway import kanban_boomerang_wake as _ah
        return (self.cards is None or self.helpers) and _ah.enabled()

    @staticmethod
    def keeps(item: dict, now: float) -> bool:
        """Whether a held event is still owed. It ages out, unless it was held while the board was on another
        computer (``held_away``, saved with it): then it is kept until it is delivered or its card is gone, also
        after the board is back. The time it was held is the time the home was silent or the board was moving, not
        its owner's. The same for ``held_new_session``: the conversation store is behind the chat's own session."""
        return bool(item.get("held_away") or item.get("held_new_session")) or now - float(item.get("queued_at", now)) <= PENDING_MAX_AGE_SECONDS


def routed_recipient(item: dict) -> str:
    """t_3151f3fd: the session KEY a review_deadman event names as its recipient, else "".

    hermes-home's review deadman resolves the recipient itself (recipient(): a card whose
    home lives in #alerts, or whose home has no live gateway, pages the newest live operator
    wake sub). On a boomerang card it now emits the event on those routes too, carrying
    ``recipient_session_key``; the owner-wake then wakes THAT session (or hands it to a
    boomerang child routed there), never the #alerts home. Any other kind: ""."""
    if item.get("kind") not in ROUTED_RECIPIENT_KINDS:
        return ""
    p = item.get("payload") or {}
    if p.get("recipient_route") not in ("alerts-home", "fallback"):
        return ""
    return str(p.get("recipient_session_key") or "").strip()


def _classify_handback(kb: Any, conn: Any, r: Any, item: dict, pr_health: Optional[PrHealthFn],
                       memo: dict) -> dict:
    payload = item["payload"] or {}
    if _oph.is_handback(item["actor_profile"], r["home_sid"]):
        return {**item, "trigger": TRIGGER_HANDBACK, "reason": _clip(payload.get("summary"), 400)}
    # t_54f4fde6: a handback parked on the review-hold lane is no decision yet; the hand-off to the
    # operator writes a fresh review_requested that wakes as usual.
    if kb.review_on_hold(conn, r["task_id"], payload.get("reviewer")):
        return {**item, "declined": "review-hold"}
    verdict = handback_pr_verdict(kb, conn, {"id": r["task_id"], "result": r["result"]}, payload,
                                  r["run_id"], pr_health, memo)
    if not verdict["state"]:
        return {**item, "declined": "pr-not-red"}
    return {**item, "trigger": TRIGGER_RED_HANDBACK, "pr_state": verdict["state"], "red_keys": verdict["keys"]}


def _from_home_chat(item: dict) -> bool:
    """Whether a comment on a card with a recorded home (``home_chat``) was made in that chat: no news to it. Only the
    gateway's computer has the conversations: a scan on the board's home queues the comment with both chats named."""
    from hermes_cli import conversations

    try:
        actor = item["actor_chat"] or conversations.of_session(item["actor_sid"])
    except conversations.ConversationConflict:
        return False
    return bool(actor) and actor in conversations.ids_for(item["home_chat"])


def _from_other_chats(items: list[dict]) -> list[dict]:
    """The items without the comments their card's own chat made, as far as the board's home left that to be asked."""
    kept = [i for i in items if "home_chat" not in i or not _from_home_chat(i)]
    for i in kept:
        i.pop("home_chat", None)
        i.pop("actor_chat", None)
    return kept


def _classify_row(kb: Any, conn: Any, r: Any, pr_health: Optional[PrHealthFn],
                  memo: dict, each: Optional[_RowByRow], modes: Mapping[str, str]) -> Optional[dict]:
    if wake_off(r["body"]):
        return None
    try:
        payload = json.loads(r["payload"]) if r["payload"] else None
    except ValueError:
        payload = None
    kind = r["kind"]
    item = {"event_id": int(r["id"]), "kind": kind, "actor_sid": r["actor_sid"] or "",
            "actor_profile": (r["actor_profile"] if "actor_profile" in r.keys() else None) or "",
            "event_ts": r["created_at"], "payload": payload if isinstance(payload, dict) else None}
    if kind == "blocked":
        trig = classify_block(_legacy_block(payload), conn=conn, task_id=r["task_id"],
                              event_id=item["event_id"], mode=modes["waits"])
        if trig is None and "boomerang_wake" in r.keys() and r["boomerang_wake"]:
            # Admission only: the boomerang classifier still owns the disposition.
            from gateway.kanban_boomerang_wake import enabled

            if enabled() if each is None else each.assess:      # the asking gateway's stop file, not this home's
                trig = "blocked_assess"
        if trig is None:
            return None
        item.update(trigger=trig, reason=_clip((payload or {}).get("reason")))
    elif kind == "block_loop_detected":
        from types import SimpleNamespace

        from gateway import kanban_wake_defer as _defer

        if _defer.human_owner(SimpleNamespace(assignee=r["assignee"]), ()):
            return None  # the human-owner deferral owns this wake: at most one turn per event
        p = payload or {}
        item.update(trigger=TRIGGER_TRIAGE, block_kind=str(p.get("kind") or ""), reason=_clip(p.get("reason")))
    elif is_stuck(kind, payload):
        err = (payload or {}).get("error") or (payload or {}).get("reason") or ""
        item.update(trigger=TRIGGER_STUCK, reason=_clip(err, 400))
    elif kind == "completed":
        kids = gated_ready_children(kb, conn, r["task_id"])
        if not kids:
            return None
        item.update(trigger=TRIGGER_LAST_BLOCKER, children=kids)
    elif kind == "skipped_nonspawnable":
        prev = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? AND id < ? AND kind IN "
            "('schedule_elapsed', 'skipped_nonspawnable', 'claimed') ORDER BY id DESC LIMIT 1",
            (r["task_id"], r["id"])).fetchone()
        if prev is None or prev["kind"] != "schedule_elapsed":
            return None   # a plain ready card on a human assignee, not a scheduled wake
        if nonspawnable(r["assignee"]):
            return None   # that schedule_elapsed already woke the owner (one turn per wake)
        item.update(trigger=TRIGGER_WOKE_NONSPAWNABLE, assignee=str((payload or {}).get("assignee") or ""))
    elif kind == "schedule_elapsed":
        if not nonspawnable(r["assignee"]):
            return None   # a worker card: the dispatcher spawns it
        if conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND id > ? AND kind = 'claimed' LIMIT 1",
                        (r["task_id"], r["id"])).fetchone():
            return None   # another home's dispatcher on a shared board claimed it after the wake
        item.update(trigger=TRIGGER_WOKE_NONSPAWNABLE, assignee=str(r["assignee"]))
        if r["assignee"] == "human:apollo":
            item.update(idle_todo=bool((payload or {}).get("idle_todo")), **park_facts(conn, r["task_id"], r["id"]))
    elif kind == "review_requested":
        return _classify_handback(kb, conn, r, item, pr_health, memo)
    elif kind == "review_deadman":
        # t_1e0ffee4: the review deadman's tier-1 page as an event (hermes-home kanban-review-deadman.py)
        item.update(trigger=TRIGGER_REVIEW_DEADMAN, waiting_min=(payload or {}).get("waiting_min"))
    elif kind == "mechanical_wake":
        p = payload or {}
        item.update(trigger=TRIGGER_MECHANICAL_WAKE, source=_clip(p.get("source"), 80),
                    reason=_clip(p.get("text")))
    elif kind == "scheduled":
        p = payload or {}
        trig = TRIGGER_PARKED_HANDBACK if worker_park(conn, r["run_id"], item["actor_profile"]) else None
        if p.get("kind") == "deferred":
            trig = classify_block(trig, conn=conn, task_id=r["task_id"], event_id=item["event_id"],
                                  mode=modes["waits"], deferred=True)
        if trig is None:
            return None
        item.update(trigger=trig, reason=_clip(p.get("reason")), until=p.get("until"))
    elif kind == "commented":
        p = payload or {}
        # The status recorded WITH the comment (kernel payload), never the current row: a card that crossed the
        # parked boundary between the comment and this scan must not misclassify it. No recorded status: no wake.
        status = p.get("status")
        if status not in PARKED_STATUSES or machine_comment(
                p.get("author"), item["actor_sid"], conn=conn, task_id=r["task_id"],
                comment_id=p.get("comment_id"), mode=modes["actors"]):
            return None
        from hermes_cli import kanban_db_notify

        if kanban_db_notify.homes_mode() == "on":
            home = kanban_db_notify.inherited_home(conn, r["task_id"]).get("home_conversation_id")
            if home:
                chats = {"home_chat": home, "actor_chat": p.get("actor_conversation_id") or ""}
                if each is not None:    # a scan on the board's home: the gateway that asks has the conversations
                    item.update(chats)
                elif _from_home_chat({**item, **chats}):
                    return None
                item["foreign_chat"] = True
        if not item.get("foreign_chat") and item["actor_sid"] == str(r["home_sid"] or ""):
            return None   # the owner's own comment
        item.update(trigger=TRIGGER_FOREIGN_COMMENT, status=status,
                    reason=comment_text(conn, r["task_id"], p.get("comment_id")))
    elif kind == "home_moved":
        p = payload or {}
        new, prev = str(p.get("session_id") or ""), str(p.get("previous_session") or "")
        if not new or new == prev or item["actor_sid"] == new:
            return None   # no change of home, or the receiver took the card itself
        lines = [ln.strip() for ln in str(r["body"] or "").splitlines() if ln.strip()]
        item.update(trigger=TRIGGER_HOME_MOVED, sender=item["actor_sid"] or prev, previous=prev,
                    reason=_clip("\n".join(lines[:HOME_MOVED_BODY_LINES]), HOME_MOVED_BODY_MAX))
    else:
        return None
    return item


# --- owner resolution + delivery (event loop) -------------------------------


def read_card(kb: Any, board: str, task_id: str) -> Optional[dict]:
    """Current ``{session_id, body, title, status, assignee, subs}`` of a card, or None if it is gone. ``subs``:
    its notify subscriptions.

    Read at DELIVERY time: a held event must follow a re-homed card and honour a
    ``wake: off`` added after it was queued (Prism P1s)."""
    from hermes_cli import kanban_db_notify as kbn

    conn = kb.connect_readonly(board=board)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT session_id, body, title, status, assignee FROM tasks WHERE id = ?",
                           (task_id,)).fetchone()
        if row is None:
            return None
        home = kbn.inherited_home(conn, task_id) if kbn.homes_mode() == "on" else {}
        return {**dict(row), "subs": kbn.list_notify_subs(conn, task_id), **home}
    finally:
        conn.close()


def mark_red_carried(runner, board, sub, ids, recorded, delivery):
    """Only a delivered turn counts toward red-handback suppression."""
    if not ids:
        return
    if not recorded:
        mark_carried(runner, board, sub["task_id"], ids,
                     sub.get("platform"), sub.get("chat_id"), sub.get("thread_id"),
                     who=(sub.get("user_id"), sub.get("user_id_alt")), profile=sub.get("notifier_profile"))
    seen = runner_state(runner).red_seen
    for event_id in ids:
        _ns.note_red_seen(seen, (delivery.get("red_keys") or {}).get(event_id) or (), time.time())


class UnlistedOwner(RuntimeError):
    """No conversation for a legacy owner session key."""


def take_owner(runner, entry, board, task_id, events, checkpoint=None, **news):
    """Use the actual destination, including deadman reroutes and #alerts redirects. ``news``: of
    ``kanban_notify_suppress.news_after_notifier``."""
    from gateway.kanban_watchers_notifier import claimant_id
    from hermes_cli import conversations, kanban_wakes

    cid = conversations.of_key(entry.session_key, profile=owner_profile_of(runner, entry))
    if not cid:
        raise UnlistedOwner("owner conversation not listed")
    options = {"checkpoint": checkpoint} if checkpoint else {}
    return kanban_wakes.gateway_op("owner", board, task_id=task_id, recipient=cid,
                                   events=events, boot_id=claimant_id(), **news, **options)


def resolve_owner(store: Any, home_sid: str, read_row: Callable[[str], Optional[dict]],
                  conversation_id: Optional[str] = None, *, recorded: bool = False):
    """The live session-store entry that owns a card, or None.

    ``tasks.session_id`` is either a raw session id or (gateway-created cards)
    a session KEY. A raw id whose session was rotated (compression, /new)
    is followed through the state.db row's ``session_key``. Raises
    ``kanban_home_route.SessionLookupError`` if state.db cannot be read. ``recorded``: ``records.owed_wakes`` is *on*
    where the board is (``kanban_home_link.wake_mode``)."""
    sid = (home_sid or "").strip()
    if store is None or (not (recorded and conversation_id) and (not sid or sid.startswith("operator:"))):
        return None
    if conversation_id:
        from gateway.kanban_home_route import recorded_chat

        chat = recorded_chat(conversation_id)
        if not chat or not chat.session_key or (recorded and chat.state != "live"):
            return None
        entry = store.lookup_by_session_key(chat.session_key)
        return entry if getattr(entry, "session_id", None) == chat.current_session_id else None
    if not sid or sid.startswith("operator:"):
        return None
    if ":" in sid:
        return store.lookup_by_session_key(sid)
    entry = store.lookup_by_session_id(sid)
    if entry is not None:
        return entry
    row = read_row(sid)
    key = str((row or {}).get("session_key") or "").strip()
    return store.lookup_by_session_key(key) if key else None


def subscription_entry(runner: Any, sub: dict) -> Any:
    """The live session the notifier's own wake of ``sub`` goes to (same source, same session key), or None."""
    from gateway.config import Platform
    from gateway.kanban_watchers_notifier import _adapter_for_subscription
    from gateway.profile_routing import ProfileRouteRejected

    profile = sub.get("notifier_profile") or None
    try:
        plat = Platform(str(sub.get("platform") or "").lower())
    except ValueError:
        return None
    adapter = _adapter_for_subscription(runner, plat, sub, profile)
    if adapter is None:
        return None
    try:
        source, _identity = runner._build_wake_source(plat, adapter, sub, profile=profile)  # noqa: SLF001
    except ProfileRouteRejected as exc:   # this chat only: raised further it ends the tick for every card
        logger.warning("kanban owner-wake: subscription of %s has no served profile (%s)", sub.get("task_id"), exc)
        return None
    return runner.session_store.lookup_by_session_key(runner._session_key_for_source(source))  # noqa: SLF001


def resolve_card_owner(kb: Any, runner: Any, card: dict, current: dict,
                       read_row: Callable[[str], Optional[dict]], recorded: bool):
    """:func:`resolve_owner`, and for a needs_input block or a handback (t_f4e8ecde) of an ``operator:<name>`` card the
    live session of the chat that is subscribed to be woken (t_9d1c4129). Such a card has no session of its own, so
    when the contention gate sent the subscription's wake as a notify, the block reached nobody (t_b8cc2b1e,
    2026-12-28 11:37, 2 h 20).
    A human-owned card is left out: the notifier defers that wake itself (``kanban_wake_defer``)."""
    from types import SimpleNamespace

    from gateway import kanban_wake_defer as _defer

    cid = None if card.get("recipient") else current.get("home_conversation_id")
    entry = resolve_owner(getattr(runner, "session_store", None), card["home_sid"], read_row, cid, recorded=recorded)
    if cid and entry is None and recorded:
        from gateway.kanban_home_route import recorded_chat

        if (chat := recorded_chat(cid)) and chat.state == "live":
            return None     # its session is loading here, or another gateway has it: not a subscriber's turn
    if entry is not None or not kb.is_operator_home(card["home_sid"]) \
            or _defer.human_owner(SimpleNamespace(assignee=current.get("assignee")), ()):
        return entry
    asks = [i for i in card["items"] if i.get("trigger") in (TRIGGER_NEEDS_INPUT, TRIGGER_HANDBACK)]
    if not asks:
        return None
    subs = [s for s in current.get("subs") or [] if s.get("delivery_mode") in ("notify+wake", "wake")]
    for sub in _oph.newest_first(subs):
        entry = subscription_entry(runner, sub)
        if entry is not None:
            # No turn for the card's other events: the notifier posts a line for its TERMINAL_KINDS, and the rest
            # (a comment, a changed home) are lines of kanban_operator_home.
            card["items"] = asks
            return entry
    return None


def is_chat_origin(entry: Any) -> bool:
    origin = getattr(entry, "origin", None)
    if origin is None or not getattr(origin, "chat_id", None):
        return False
    plat = str(getattr(getattr(origin, "platform", None), "value", getattr(origin, "platform", "")))
    return plat.lower() not in _NON_CHAT_PLATFORMS


def sub_wake_kinds(task: Any) -> frozenset:
    """:data:`SUB_WAKE_KINDS`, and on an operator-homed card every handback: the owner-wake gives each one a turn too."""
    from hermes_cli.kanban_db import is_operator_home

    return SUB_WAKE_KINDS | {"review_requested"} if is_operator_home(getattr(task, "session_id", None)) else SUB_WAKE_KINDS


def _log_needs_input_cut(key: str, before: list[dict], after: list[dict], why: str) -> None:
    """INFO line for each needs_input item a stage removes (t_156cc147: the 08:52 drop left no line)."""
    kept = {id(i) for i in after}
    ids = [i.get("event_id") for i in before
           if i.get("trigger") == TRIGGER_NEEDS_INPUT and id(i) not in kept]
    if ids:
        logger.info("kanban owner-wake: needs_input event(s) %s of %s dropped without an owner-wake turn: %s",
                    ",".join(str(x) for x in ids), key, why)


def mark_carried(runner: Any, board: str, task_id: str, event_ids: Iterable[int],
                 platform: Any, chat_id: Any, thread_id: Any = "",
                 now: Optional[float] = None, who: Iterable[Any] = (),
                 profile: Any = "") -> None:
    """t_b1d26df7: the notifier's DELIVERED wake into this chat already carried the
    red-PR state (or, t_f3323c8a, the ready children; t_156cc147, a block or stuck
    wake) of these events, so the owner-wake must not wake that chat again.
    ``who``/``profile`` are the sub's participant ids and notifier profile (same
    platform, chat, thread, participant and profile must match the owner), kept
    here because a terminal ``completed`` unsubscribes the sub before the
    owner-wake runs. In-memory: a restart loses it (cost: one duplicate turn)."""
    now = time.time() if now is None else now
    seen = getattr(runner, "_kanban_red_carried", None)
    if seen is None:
        seen = {}
        runner._kanban_red_carried = seen
    for k in [k for k, v in seen.items() if now - v[0] > PENDING_MAX_AGE_SECONDS]:
        seen.pop(k, None)
    ids = frozenset(str(w or "").strip() for w in who) - {""}
    prof = str(profile or "").strip() or "default"
    for eid in event_ids:
        seen[_carried_key(board, task_id, eid, platform, chat_id, thread_id)] = (now, ids, prof)


def _carried_key(board: Any, task_id: Any, event_id: Any, platform: Any, chat_id: Any,
                 thread_id: Any) -> str:
    plat = str(getattr(platform, "value", platform) or "").strip().lower()
    chat = str(chat_id or "").strip()
    thread = str(thread_id or "").strip()
    if thread == chat:
        thread = ""
    return f"{board}|{task_id}|{int(event_id)}|{plat}|{chat}|{thread}"


def mark_sent(runner: Any, card: dict, entry: Any) -> None:
    """The other way round: this side's DELIVERED turn carried these events, so the notifier's wake that waits for a
    busy host (``kanban_wake_defer``) does not say them again. In-memory as above."""
    now, origin, profile = time.time(), entry.origin, owner_profile_of(runner, entry)
    seen = getattr(runner, "_kanban_owner_sent", None) or {}
    runner._kanban_owner_sent = seen = {k: v for k, v in seen.items() if now - v[0] <= PENDING_MAX_AGE_SECONDS}
    ids = frozenset(str(getattr(origin, k, None) or "").strip() for k in ("user_id", "user_id_alt")) - {""}
    for item in card.get("items") or ():
        seen[_carried_key(card["board"], card["task_id"], item["event_id"], getattr(origin, "platform", ""),
                          getattr(origin, "chat_id", ""), getattr(origin, "thread_id", ""))] = (now, ids, profile)


def is_sent(runner: Any, row: dict, event_id: Any, profile: str) -> bool:
    """Whether :func:`mark_sent` has the event for the chat of the deferred wake *row*, whose turn *profile* runs: one
    chat can have a session in each of two profiles (Prism 40cfdc19e67c). A subscription that names a participant is
    that participant's: another one's turn in the chat is not its."""
    hit = (getattr(runner, "_kanban_owner_sent", None) or {}).get(_carried_key(
        row.get("board") or "default", row["task_id"], event_id, row["platform"], row["chat_id"], row["thread_id"]))
    who = {str((row.get("sub") or {}).get(k) or "").strip() for k in ("user_id", "user_id_alt")} - {""}
    return bool(hit) and hit[2] == profile and (not who or bool(who & hit[1]))


def is_carried(runner: Any, board: str, task_id: str, event_id: Any, origin: Any,
               profile: Any = "") -> bool:
    """Carried into the OWNER's session: same chat, a participant id shared with
    ``origin`` and the owner's profile. An identity-less mark never counts (a
    duplicate turn is the safe failure, a lost one is not)."""
    seen = getattr(runner, "_kanban_red_carried", None) or {}
    hit = seen.get(_carried_key(board, task_id, event_id, getattr(origin, "platform", ""),
                                getattr(origin, "chat_id", ""), getattr(origin, "thread_id", "")))
    if hit is None:
        return False
    _t, ids, prof = hit
    owner_ids = {str(getattr(origin, a, "") or "").strip() for a in ("user_id", "user_id_alt")} - {""}
    return bool(ids & owner_ids) and prof == (str(profile or "").strip() or "default")


def _owner_home(runner: Any, entry: Any, owner_profile: str) -> Optional[Path]:
    """The owner profile's HERMES_HOME under multiplex (its config.yaml holds its
    policy), else None (= this process's own home)."""
    if not getattr(getattr(runner, "config", None), "multiplex_profiles", False):
        return None
    try:
        from hermes_cli.profiles import get_profile_dir

        return get_profile_dir(owner_profile or "default")
    except Exception:
        return None


def _drop_redundant(kb: Any, card: dict, items: list[dict], own: set, owner_profile: str,
                    cfg: _ns.SuppressConfig) -> list[dict]:
    """Items minus the ones :func:`kanban_notify_suppress.is_redundant` calls the
    owner's own doing; each dropped item gets a ``notify_suppressed`` receipt.
    Blocking (board read + write); worker thread only."""
    class _Ev:
        def __init__(self, i: dict) -> None:
            self.id = i["event_id"]
            self.kind = i.get("kind")
            self.payload = i.get("payload")
            self.created_at = i.get("event_ts")
            self.actor_session_id = i.get("actor_sid") or None
            self.actor_profile = i.get("actor_profile") or None

    ctx = None
    kept = []
    for i in items:
        if i.get("trigger") in (TRIGGER_FOREIGN_COMMENT, TRIGGER_HOME_MOVED):
            kept.append(i)   # foreign by construction; an operator-profile author is the point, not redundancy
            continue
        ev = _Ev(i)
        if ctx is None:
            try:
                conn = kb.connect_readonly(board=card["board"])
                try:
                    ctx = _ns.card_context(conn, card["task_id"], card.get("home_sid"), owner_profile)
                finally:
                    conn.close()
            except Exception as exc:
                logger.debug("kanban owner-wake: suppress context for %s unreadable (%s); not suppressing",
                             card["task_id"], exc)
                return items
        red, why = _ns.is_redundant(ev, ctx, {"session_ids": own}, cfg, trigger=i.get("trigger"))
        # Withheld only once the receipt is persisted: a failed write (locked
        # board) keeps the item deliverable rather than losing the audit row
        # (Prism P1 91fac1e92097).
        if red and _ns.record_suppressed(card.get("board"), card["task_id"], ev, why, "owner-wake"):
            continue
        kept.append(i)
    return kept


async def deliver_turn(runner: Any, entry: Any, text: str,
                       cards: Optional[list[dict]] = None) -> bool:
    """Enqueue one handoff turn into ``entry``'s session. Raises on no route.

    Header: ``kanban wake · <sub> · <card>``: the sub-kind from the items' kinds/triggers
    (``gateway.wake_kind.kanban_wake_sub``), the card only when the turn carries exactly one.

    Returns the adapter's admission receipt (``event._gateway_accepted is True``): False when the
    turn was not taken, e.g. a busy session whose queue is at ``_BUSY_QUEUE_MAX_PENDING``."""

    from gateway.platforms.base import MessageEvent, MessageType
    from gateway.wake_kind import KANBAN, kanban_wake_sub, single_card, wake_meta

    source = dataclasses.replace(entry.origin)
    adapter = runner._adapter_for_source(source)  # noqa: SLF001
    if adapter is None:
        raise RuntimeError(f"no live adapter for {getattr(source.platform, 'value', source.platform)}")
    _items = [i for c in cards or [] for i in c.get("items") or []]
    # t_a5b60f4b: the release log records the card's status and whether the session was mid-turn here.
    statuses: dict = {}
    for c in cards or []:
        try:
            statuses[c["task_id"]] = await asyncio.to_thread(_fresh.on_board, c, _fresh.read_status, c.get("board"), c["task_id"])
        except Exception:
            statuses[c["task_id"]] = None
    try:
        busy = runner._running_agents.get(entry.session_key) is not None  # noqa: SLF001
    except Exception:
        busy = None
    one = len(cards or []) == 1
    event = MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=source,
        internal=True,
        allow_gateway_control=False,
        wake_kind=KANBAN,
        metadata={
            **wake_meta(
                sub=kanban_wake_sub([i.get("kind") for i in _items], [i.get("trigger") for i in _items]),
                card_id=single_card(c.get("task_id") for c in cards or []),
            ),
            "kanban_owner_wake": True,
            **(wake_digest.mechanical_line_meta(_items, describe) if one else {}),
            **wake_digest.child_read_meta(_items),
            # t_fae510f4 (Prism 9f4bb886b423): a turn made ONLY of review-deadman pages may be folded into
            # the card's queued wake; a mixed batch (or a boomerang re-surface of a deadman row) never is.
            **({"wake_deadman_only": True} if _items and all(
                i.get("trigger") == TRIGGER_REVIEW_DEADMAN for i in _items) else {}),
            "gateway_session_key": entry.session_key,
            # Not strict: a turn queued behind a busy session survives a
            # compression rotation. run.py follows the pinned id through its
            # verified compression lineage and still drops it after a /new
            # (_resolve_async_delegation_session; Prism P1).
            "gateway_session_id": entry.session_id,
            _fresh.BUSY_META_KEY: busy,
            # Re-checked when a busy session dequeues the turn (t_07ffc6cb). t_a5b60f4b: a one-card turn's
            # entry carries the turn's own text (a boomerang turn is the child's finding, not render_prompt);
            # the re-check acts only when the event text equals its cards' text.
            _fresh.META_KEY: [
                _fresh.card_entry(c.get("board"), c["task_id"],
                                  [i.get("kind") for i in c.get("items") or []],
                                  max((i.get("event_ts") or 0 for i in c.get("items") or []),
                                      default=None),
                                  text if one else render_prompt([c]),
                                  # Prism 914ed5501793 r3: a boomerang card says so itself (resurface).
                                  closed_news=c.get("closed_news") is True
                                  or any(_fresh.closed_card_news(i.get("kind"), i.get("payload"))
                                         for i in c.get("items") or []),
                                  delegation_id=c.get("delegation_id"), status=statuses.get(c["task_id"]),
                                  action=c.get("handback_action"), fork_died=bool(c.get("fork_died")),
                                  events=c.get("event_ids") or [i.get("event_id") for i in c.get("items") or []],
                                  claim_key=c.get("claim_key"), db_pin=c.get("db_pin"))
                for c in cards or []
            ],
        },
    )
    from gateway.wake import offer
    return await offer(adapter, event)


def _scan_inputs(state, now, pr_health, default_health, runner):
    """``(board, mode)``: ``records.owed_wakes`` where the board is, which its home says with the scan. No board while
    that is not known: a turn the other mode does not know of is sent twice."""
    from gateway import kanban_wake_defer
    # A local checkpoint supplies the cursors consumed by the very first scan.
    mode, known = wake_mode(runner)
    if known and mode == "on":
        state.prepare_checkpoint(_active_profile(runner))
        if state.checkpoint_unread:
            return None, mode
    else:
        state.checkpoint_profile, state.checkpoint_unread = None, False
    board = _scan_boards(state, now, pr_health, default_health, runner)
    mode, known = wake_mode(runner)
    if not known or mode != "on":
        state.checkpoint_profile = None
    if board is not None and mode == "on":    # a deferred wake is owned before this tick can claim its event
        kanban_wake_defer.prepare(runner)
    return (board if known else None), mode


def _owner_of_items(kb, runner, card, current, read_row, mode):
    card["items"] = _from_other_chats(card["items"])
    return resolve_card_owner(kb, runner, card, current, read_row, mode == "on")


def _live_items(card, current, now):
    # t_07ffc6cb: a card that went done/archived while its events were held
    # needs nothing from its owner any more.
    live = []
    for i in card["items"]:
        moot = i.get("kind") == "scheduled" and i.get("trigger") == TRIGGER_NEEDS_INPUT   # a deferred park's question
        if _fresh.is_stale_item(current.get("status"), i, question_of_park=moot):
            _fresh.log_dropped(card["task_id"], str(i.get("kind")), i.get("event_ts"),
                               "owner-wake", current.get("status"), now)
        else:
            live.append(i)
    return live


async def _posted_as_lines(runner, state, key, card, current, now):
    """Whether these are the lines of an operator-homed card. Not any more, once the card has a session for its home
    or the switch is off: then they take the owner path. A line whose send failed stays in ``card``."""
    if not key.endswith(_oph.LINE_KEY) or current.get("home_conversation_id") or not _oph.routes(card["home_sid"]):
        return False
    owed = await _oph.post_lines(runner, card, current, now)
    for i in card["items"]:
        if i["trigger"] == TRIGGER_HOME_MOVED and i not in owed:
            state.moves_woken[f"{card['board']}|{i['event_id']}"] = now
    card["items"] = owed
    return True


async def _claim_owner(runner, state, key, card, items, entry, mode, now, auto_on, finish):
    from gateway import kanban_boomerang_wake as _ah

    refs = []
    if mode != "off":
        try:
            checkpoint = (state.checkpoint_profile, state.checkpoint()) if state.checkpoint_profile else None
            held = await asyncio.to_thread(take_owner, runner, entry, card["board"], card["task_id"],
                                           [(i["event_id"], i["kind"]) for i in items],
                                           checkpoint=checkpoint,
                                           **_ns.news_after_notifier(items, state.red_seen))
        except Exception as exc:
            if mode == "on" and held_unread(runner, exc):
                return None
            logger.exception("kanban owner-wake: cannot claim %s (%s)", key, exc)
            if mode == "on":
                if isinstance(exc, UnlistedOwner):
                    await _rows.expire_held(runner, state, key, now, mode)
                return None
            held = {}
        if mode == "on":
            if held is None:
                return None
            items = [i for i in items if str(i["event_id"]) in held]
            if not items:
                state.pending.pop(key, None)
                return None
        refs = list((held or {}).values())
    if items:
        before = items
        items = await _ah.owner_wake_filter(runner, card, items, entry, dispatch_on=auto_on)
        _log_needs_input_cut(key, before, items, "a boomerang-wake claim owns it")
        _fresh.note_handed(card["task_id"], [i["event_id"] for i in before if i not in items])
        if mode == "shadow" and any(str(i["event_id"]) not in (held or {}) for i in items):
            logger.warning("record_mismatch name=owed_wakes key=%s owner claim differs", key)   # of what is left to send
        if refs:
            keep = {str(i["event_id"]) for i in items}
            handled = [ref for eid, ref in held.items() if eid not in keep]
            if handled:
                await finish(card["board"], handled, "handled")
                refs = [ref for eid, ref in held.items() if eid in keep]
        if not items:
            state.pending.pop(key, None)
            return None
    return dict(card, items=items, wake_refs=refs)


async def tick(runner: Any, *, now: Optional[float] = None,
               pr_health: Optional[PrHealthFn] = None, use_default_pr_health: bool = True,
               state: Optional[WakeState] = None) -> int:
    """One owner-wake pass. Returns the number of turns enqueued."""

    from gateway import kanban_home_route as _hr, kanban_wake_window
    from hermes_cli import kanban_db as kb

    enabled, profiles = resolve_settings()
    if not enabled:
        return 0
    suppress_cfgs: dict[str, _ns.SuppressConfig] = {}
    hosted = {_active_profile(runner)} | {str(p) for p in (getattr(runner, "_profile_adapters", None) or {})}
    if not hosted & set(profiles):
        return 0  # a worker-only gateway hosts no operator session: skip the scan
    if getattr(runner, "_draining", False):
        return 0
    now = time.time() if now is None else now
    if state is None:
        state = runner_state(runner)
    from hermes_cli import conversations, kanban_wakes
    board, mode = await asyncio.to_thread(_scan_inputs, state, now, pr_health, use_default_pr_health, runner)
    if board is None:
        await asyncio.to_thread(state.write_owner_wake_state, now)  # what the tick marked as held (board away)
        return 0
    # Checkpoint queued inputs before dispatch when storage is available, but
    # don't withhold an owner wake if the checkpoint fails.
    if state.pending:
        await asyncio.to_thread(state.write_owner_wake_state, now)

    async def finish(board, refs, disposition):
        try:
            await asyncio.to_thread(kanban_wakes.gateway_op, "finish", board, refs=refs, state=disposition)
        except Exception as exc:
            if mode != "shadow":
                raise
            logger.warning("record_mismatch name=owed_wakes key=%s shadow finish: %s", board, exc)

    auto_on = board.boomerang_on()
    # With ``kanban.wake_window.min_wait`` above 0 the wakes wait in the chat's window, and a blocked one not at all.
    windowed = bool(state.pending) and (await asyncio.to_thread(kanban_wake_window.read_settings)).min_wait > 0
    by_session: dict[str, tuple[Any, list[tuple[str, dict]]]] = {}
    for key, card in list(state.pending.items()):
        if mode != "on":
            await _rows.expire_held(runner, state, key, now, mode)
        if not card.get("items"):
            state.pending.pop(key, None)
            continue
        if not windowed and now - state.last_wake.get(key, 0.0) < COALESCE_SECONDS:
            continue  # held: the next turn after the window lists it
        try:
            if mode == "on":
                current = await asyncio.to_thread(kanban_wakes.gateway_op, "card", card["board"], task_id=card["task_id"])
            else:
                current = await asyncio.to_thread(board.read_card, kb, key, card)
        except Exception as exc:
            logger.warning("kanban owner-wake: cannot re-read %s (%s); retrying", key, exc)
            continue
        if current is None or wake_off(current.get("body")):
            await _rows.drop_card(runner, state, key, current, "wake-off" if current else "card-gone", now, mode)
            continue
        card["items"] = await _rows.live_items(runner, card, current, now, mode)
        # t_3151f3fd: a routed review_deadman keeps the recipient the producer resolved
        card["home_sid"] = card.get("recipient") or str(current.get("session_id") or "")
        card["title"] = next((x for x in (current.get("title"), card.get("title")) if x and isinstance(x, str)), "")  # no BLOB
        if not card["items"] or await _posted_as_lines(runner, state, key, card, current, now):
            await _rows.expire_held(runner, state, key, now, mode)
            continue
        try:
            entry = await asyncio.to_thread(_owner_of_items, kb, runner, card, current, _hr.read_session_row, mode)
            cid = None if card.get("recipient") else current.get("home_conversation_id")
            if cid and entry is None and await asyncio.to_thread(
                    _hr.owner_unsettled, getattr(runner, "session_store", None), cid, hosted, card, mode):
                await _rows.expire_held(runner, state, key, now, mode)
                continue
        except (_hr.SessionLookupError, conversations.ConversationStoreUnavailable) as exc:
            if not held_unread(runner, exc):
                logger.warning("kanban owner-wake: home of %s unknown (%s); retrying", key, exc)
            continue
        # The operator gate applies to the OWNER's profile: one multiplexing
        # gateway serves several profiles from one store (Prism P1).
        owner_profile = owner_profile_of(runner, entry)
        if entry is None or not is_chat_origin(entry) or owner_profile not in profiles:
            why = ("no live session-store entry for home " + repr(card["home_sid"]) if entry is None
                   else "home is not a chat origin" if not is_chat_origin(entry)
                   else f"owner profile {owner_profile!r} is not an operator profile")
            _log_needs_input_cut(key, card["items"], [], why)
            await _rows.drop_card(runner, state, key, current, "no-live-home", now, mode)
            continue
        own = {str(card.get("home_sid") or ""), str(getattr(entry, "session_id", "") or "")}
        # t_f3323c8a W8b: "children ready" is news even to the session that closed
        # the last blocker, so protected triggers skip the own-session cut too.
        items = [i for i in card["items"]
                 if i.get("trigger") in _ns.NEVER_SUPPRESS_TRIGGERS
                 or i.get("foreign_chat") or not (i.get("actor_sid") and i["actor_sid"] in own)]
        _log_needs_input_cut(key, card["items"], items, "made by the owner session itself")
        # t_b087ccd7: one comment wake per card per debounce window, by comment time, counted only after the
        # owner's own comments are cut so one cannot reserve the window (Prism d393bbec54a2).
        items = debounce_comments(items, state.comment_wake.get(key))
        # t_4c7da648: the shared redundancy predicate (operator profile / closer
        # after the operator's APPROVE). Protected triggers never drop here.
        if items:
            # Policy of the OWNER's profile (one multiplexing gateway serves several).
            if owner_profile not in suppress_cfgs:
                suppress_cfgs[owner_profile] = await asyncio.to_thread(
                    board.suppress_config, _owner_home(runner, entry, owner_profile))
            if suppress_cfgs[owner_profile].enabled:
                before = items
                items = await asyncio.to_thread(
                    _drop_redundant, kb, card, items, own, owner_profile, suppress_cfgs[owner_profile])
                _log_needs_input_cut(key, before, items, "redundant (notify_suppressed receipt)")
        # t_b1d26df7 / t_f3323c8a W8c / t_156cc147: an event the notifier's wake
        # already DELIVERED into the owner's session (same event id, marked by
        # mark_carried) is one wake, not two. A sub whose wake the contention gate
        # sent as a notify marks nothing, so the owner-wake still fires for it.
        before = items
        items = [i for i in items
                 if not (i["kind"] in CARRIED_KINDS
                         and is_carried(runner, card["board"], card["task_id"], i["event_id"],
                                        entry.origin, owner_profile))]
        _log_needs_input_cut(key, before, items, "the notifier's delivered wake carried it")
        # S5 (t_4f6afb67): a red handback the owner cannot act on is a ledger row.
        if items and any(i.get("trigger") == TRIGGER_RED_HANDBACK for i in items):
            if owner_profile not in suppress_cfgs:
                suppress_cfgs[owner_profile] = await asyncio.to_thread(
                    board.suppress_config, _owner_home(runner, entry, owner_profile))
            if suppress_cfgs[owner_profile].actionable_only:
                items = await asyncio.to_thread(
                    actionable_red_items, card, items, current.get("status"), state.red_seen)
        if items and any(i.get("trigger") == TRIGGER_STUCK for i in items):
            if owner_profile not in suppress_cfgs:
                suppress_cfgs[owner_profile] = await asyncio.to_thread(
                    board.suppress_config, _owner_home(runner, entry, owner_profile))
            # Same kill switch as the notifier's terminal-pending branch (``_s5``).
            if suppress_cfgs[owner_profile].enabled and suppress_cfgs[owner_profile].actionable_only:
                items = await asyncio.to_thread(terminal_pending_items, kb, card, items, current.get("status"))
        # Boomerang v2 P3b (spec §5.5), AFTER the suppressor: a boomerang-wake item is a
        # child's, not a turn; one the notifier already claimed is skipped here.
        if not items:
            state.pending.pop(key, None)
            continue
        ready = await _claim_owner(runner, state, key, card, items, entry, mode, now, auto_on, finish)
        if ready is None:
            continue
        card = ready
        by_session.setdefault(entry.session_key, (entry, []))[1].append((key, card))

    return await _deliver_sessions(runner, by_session, state, now, finish)


async def _deliver_sessions(runner, by_session, state, now, finish):
    turns = 0
    for session_key, (entry, cards) in by_session.items():
        text = render_prompt([c for _k, c in cards])
        try:
            accepted = await deliver_turn(runner, entry, text, [c for _k, c in cards])
        except Exception as exc:
            logger.exception("kanban owner-wake: wake of %s failed (%s); held for retry",
                           session_key, exc)
            continue
        if not accepted:
            logger.debug("kanban owner-wake: wake of %s not accepted; held for retry", session_key)
            continue
        turns += 1
        for key, card in cards:
            if card["wake_refs"]:
                await finish(card["board"], card["wake_refs"], "delivered")
            state.pending.pop(key, None)
            state.last_wake[key] = now
            mark_sent(runner, card, entry)
            for i in card.get("items") or []:
                _ns.note_red_seen(state.red_seen, i.get("red_keys") or (), now)
                if i.get("trigger") == TRIGGER_HOME_MOVED:
                    state.moves_woken[f"{card['board']}|{i['event_id']}"] = now
                if i.get("trigger") == TRIGGER_FOREIGN_COMMENT:
                    state.comment_wake[key] = max(state.comment_wake.get(key, 0.0), float(i.get("event_ts") or 0))
        logger.info(
            "kanban owner-wake: woke %s for %s",
            session_key,
            ", ".join(f"{c['task_id']}({'+'.join(i['trigger'] for i in c['items'])})"
                      for _k, c in cards),
        )
    await asyncio.to_thread(state.write_owner_wake_state, now)
    return turns
