"""Drop kanban wakes whose card went done/archived before the wake ran (t_07ffc6cb).

A wake is built from a card snapshot, then waits: in the owner-wake coalescing
window, or in a busy session's pending queue for many minutes. On 2026-10-03
four stuck/gave_up wakes for t_49ca79b8 / t_c459e6e6 (events 21:11-21:22) were
consumed after both cards were archived at 21:30. So the card's status is read
again at SEND time and again at DEQUEUE time. A wake about a card that is now
``done``/``archived`` is dropped, unless the event itself is the completion or
archive (that is still news). A status notice (review_requested, blocked, gave_up,
block_loop_detected) is also dropped once the card no longer holds that status
(t_05badfca, see :func:`is_stale_notice`). Every drop logs one ``kanban_wake_stale_dropped``
line. Any read failure keeps the wake: a duplicate turn is the safe failure.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

FINAL_STATUSES = frozenset({"done", "archived"})
# Kinds that are themselves the transition to a final status: still news.
STILL_NEWS_KINDS = frozenset({"completed", "archived"})
# MessageEvent.metadata key: [{board, task_id, kinds, event_ts, text}, ...].
META_KEY = "kanban_wake_cards"
GONE = "gone"
OBLIGATION_META_KEY = "kanban_wake_obligations"
_OBLIGATION_HEADER = re.compile(
    r"\[obligations\] card (t_[0-9a-f]+) has (\d+) open decision\(s\); claim one to hold it:")
_OBLIGATION_ROW = re.compile(
    r"- (ob_[0-9a-f]+) \([^\n]*\): [\s\S]*?\n"
    r"  claim: hermes kanban --board (\S+) obligation claim \1")


def obligation_wake(text: str, *, now: Optional[float] = None) -> tuple[str, dict]:
    """Stamp the control wake before it can wait in an adapter queue.

    Parse only the reconciler's complete wire format; arbitrary text/merged human
    messages must never be discarded because they happen to mention an obligation.
    """
    header, sep, body = text.partition("\n")
    match = _OBLIGATION_HEADER.fullmatch(header)
    if not match or not sep:
        return text, {}
    rows = list(_OBLIGATION_ROW.finditer(body))
    if not rows or len(rows) != int(match[2]) or "\n".join(r[0] for r in rows) != body:
        return text, {}
    sent_at = time.time() if now is None else now
    header += f" [sent-at={sent_at:.3f}]"
    tagged = header + "\n" + body
    return tagged, {OBLIGATION_META_KEY: {
        "task_id": match[1], "sent_at": sent_at, "header": header,
        "text": tagged, "rows": [
            {"id": r[1], "board": r[2], "text": r[0]} for r in rows],
    }}


def filter_obligations(event: Any, *, now: Optional[float] = None) -> bool:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_work_obligations import OPEN_STATES, post_logs

    meta = (getattr(event, "metadata", None) or {}).get(OBLIGATION_META_KEY)
    if not meta or event.text != meta["text"]:
        return False
    if not meta["rows"]:
        return True
    live, removed = [], []
    for row in meta["rows"]:
        try:
            conn = kb.connect_readonly(board=row["board"])
            try:
                current = conn.execute("SELECT state FROM obligations WHERE id = ? AND task_id = ?",
                                       (row["id"], meta["task_id"])).fetchone()
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("obligation wake freshness: cannot read %s (%s); keeping it", row["id"], exc)
            live.append(row)
            continue
        if current and current[0] in OPEN_STATES:
            live.append(row)
        else:
            removed.append(row)
    if not removed:
        return False
    delivered_at = time.time() if now is None else now
    receipt = (f"[obligations] stale wake {'suppressed' if not live else 'narrowed'} "
               f"card={meta['task_id']} rows={','.join(r['id'] for r in removed)} "
               f"sent-at={meta['sent_at']:.3f} delivered-at={delivered_at:.3f}")
    logger.info("%s", receipt)
    post_logs(receipt)
    meta["rows"] = live
    if not live:
        return True
    header = re.sub(r"has \d+ open decision", f"has {len(live)} open decision", meta["header"], count=1)
    event.text = header + "\n" + "\n".join(r["text"] for r in live)
    meta.update(header=header, text=event.text)
    return False


def closed_card_news(kind: Any, payload: Any) -> bool:
    """t_28b3f37c: main-train's owner notice (hermes-home main_train.Kanban._boomerang through
    card_mechanical_wake.emit) tells the session behind a merged PR that the PR turned main red. The
    card it names is usually closed already, so a done/archived status does not make it stale."""
    p = payload if isinstance(payload, dict) else {}
    return (kind == "mechanical_wake" and p.get("by") == "card-mechanical-wake"
            and p.get("source") == "main-train"
            and str(p.get("episode") or "").startswith("main-train-owner:"))


def is_stale(status: Optional[str], kind: str, payload: Any = None) -> bool:
    if status in FINAL_STATUSES and closed_card_news(kind, payload):
        return False
    return (status in FINAL_STATUSES or status == GONE) and kind not in STILL_NEWS_KINDS


def is_stale_notice(status: Optional[str], kind: str, payload: Any = None) -> bool:
    """:func:`is_stale`, and also a status notice whose status the card no longer holds.

    t_05badfca: on 11-18 house-voice t_305ecaca's review_requested wake (queued 16:24:25) ran at
    16:24:48, after the owner had requested changes (16:24:28) and the implementer's run had
    claimed the card. An unknown status (``None``, a read failure) keeps the wake."""
    if is_stale(status, kind, payload):
        return True
    held = NOTICE_STATUSES.get(kind)
    return bool(held) and bool(status) and status not in held


# The status each notice kind leaves the card in, measured from the board events (3 days, 11-18):
# blocked -> blocked, gave_up -> blocked, block_loop_detected -> triage, review_requested -> review.
NOTICE_STATUSES = {
    "review_requested": frozenset({"review"}),
    "blocked": frozenset({"blocked"}),
    "gave_up": frozenset({"blocked"}),
    "block_loop_detected": frozenset({"triage"}),
}


def current_status(conn: Any, task_id: str) -> str:
    """Status, ``GONE`` for a deleted row; a card RUNNING under a review claim (the claim's
    ``source_status`` is review) reads as ``review``: the review it was handed off for is underway."""
    row = conn.execute("SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return GONE
    status = str(row[0] or "")
    if status == "running" and row[1] is not None:
        claim = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'claimed' "
            "ORDER BY id DESC LIMIT 1", (task_id, row[1])).fetchone()
        try:
            payload = json.loads(claim[0]) if claim and claim[0] else {}
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict) and payload.get("source_status") == "review":
            return "review"
    return status


def read_status(board: Optional[str], task_id: str) -> Optional[str]:
    """:func:`current_status` on ``board``. Raises if the board can't be read."""
    from hermes_cli import kanban_db as kb

    conn = kb.connect_readonly(board=board or None)
    try:
        return current_status(conn, task_id)
    finally:
        conn.close()


def log_dropped(task_id: str, kind: str, event_ts: Any, stage: str, status: Optional[str],
                now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    try:
        age = int(now - float(event_ts))
    except (TypeError, ValueError):
        age = -1
    logger.info(
        "kanban_wake_stale_dropped task_id=%s kind=%s event_ts=%s age_s=%d stage=%s status=%s",
        task_id, kind, event_ts, age, stage, status,
    )


def card_entry(board: Optional[str], task_id: str, kinds: Iterable[str], event_ts: Any,
               text: str, closed_news: bool = False, *, delegation_id: Optional[str] = None,
               status: Optional[str] = None, action: Optional[str] = None, fork_died: bool = False) -> dict:
    # t_a5b60f4b: wake_id / enqueued_at / status_at_enqueue / delegation feed the release log and the
    # release-time checks (a card entry is built right before the wake is handed to the adapter).
    entry = {"board": board or "", "task_id": task_id, "kinds": sorted(set(kinds)),
             "event_ts": event_ts, "text": text, "wake_id": uuid.uuid4().hex[:12],
             "enqueued_at": time.time(), "status_at_enqueue": status}
    if delegation_id:
        entry["delegation_id"] = str(delegation_id)
        if action is not None:   # the boomerang handback's action (Prism 914ed5501793)
            entry["handback_action"] = str(action)
        if fork_died:   # a dead fork's original wake: the owner-comment rule does not apply (t_525de3f0)
            entry["fork_died"] = True
    if closed_news:   # t_28b3f37c: the wake carries an owner notice, news on a done/archived card
        entry["closed_news"] = True
    return entry


# --- t_a5b60f4b: release log + release-time classes ---------------------------------------------
#: One JSONL row per card of every kanban wake released to a session as a turn (or dropped at release),
#: in ``<HERMES_HOME>/logs/kanban-wake-releases/<YYYY-MM-DD>.jsonl`` (local date of the release). A dropped
#: boomerang row carries the turn's full text (``dropped_text``): ``grep <delegation id>`` that folder for it.
RELEASE_LOG_DIR = "kanban-wake-releases"
LIVE, STALE_TERMINAL, STALE_NOTICE = "live", "stale-terminal", "stale-notice"
STALE_SUPERSEDED, REDUNDANT = "stale-superseded", "redundant"
STALE_REPARKED = "stale-reparked"   # t_cf95bcf6: a timer turn on a card its own session re-timed since
BUSY_META_KEY = "kanban_wake_busy_at_enqueue"
#: The note busy-queue coalescing appends to a folded card wake (run_busy._coalesce_card_wake).
# run_busy._with_folded_note; the ``: <kinds>`` form is t_fae510f4's, the other one is t_4a891379's.
_FOLD_NOTE = re.compile(r"\n\n\[\d+ earlier notices? for this card(?: folded into this one|: [^\n\]]*)\]\Z")
# (board, card, delegation) -> wake_id of the boomerang wake released as a turn; wake ids already logged.
_RELEASED: dict = {}
_LOGGED: dict = {}
_MEMO_MAX = 4096


def release_log_dir():
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "logs" / RELEASE_LOG_DIR


def _log_release(row: dict) -> bool:
    """Append one row; best-effort (a failed write logs and never blocks the wake). True when it was written."""
    written = False
    try:
        root = release_log_dir()
        root.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.localtime(row.get("released_at") or time.time()))
        with open(root / f"{day}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        written = True
    except Exception as exc:
        logger.warning("kanban wake release log not written (%s): %s", row.get("card"), exc)
    logger.info("kanban_wake_release card=%s class=%s action=%s stage=%s wake=%s delegation=%s",
                row.get("card"), row.get("class"), row.get("action"), row.get("stage"),
                row.get("wake_id"), row.get("delegation"))
    return written


#: Off switch, read per release (no restart): while this file exists under the fleet root, the three
#: release-only drop classes (stale-superseded, redundant, stale-reparked) are log-only. Rows keep their class.
DROPS_OFF = ("state", "kanban-wake-release-drops-off")
#: A deciding action by the home session (Apollo 2026-12-03 05:26 on t_a5b60f4b). A plain comment is
#: not one: it shows neither a decision nor that the session read the wake.
_DECIDING_KINDS = ("completed", "archived", "changes_requested", "sendback")


def release_drops_off() -> bool:
    try:
        from hermes_constants import get_default_hermes_root

        return get_default_hermes_root().joinpath(*DROPS_OFF).exists()
    except Exception as exc:
        logger.debug("kanban wake freshness: drops-off switch unreadable (%s); drops stay on", exc)
        return False


def _session_acted(board: Optional[str], task_id: str, session_id: str, since: float) -> bool:
    """True when the target session took a DECIDING action on the card after ``since``: complete,
    archive, request-changes / sendback, or an operator APPROVE stamp (a comment carrying an APPROVE
    review_coverage record). A plain comment does not count."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_close_on_guard import is_operator_approve_stamp

    marks = ",".join("?" * len(_DECIDING_KINDS))
    conn = kb.connect_readonly(board=board or None)
    try:
        if conn.execute(f"SELECT 1 FROM task_events WHERE task_id = ? AND actor_session_id = ? AND created_at > ? "
                        f"AND kind IN ({marks}) LIMIT 1", (task_id, session_id, since, *_DECIDING_KINDS)).fetchone():
            return True
        # An approve stamp is a `commented` event; its comment row is written in the same txn and second.
        stamps = conn.execute(
            "SELECT c.author, c.body FROM task_comments c WHERE c.task_id = ? AND c.created_at > ? "
            "AND c.body LIKE '%review_coverage%' AND EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = c.task_id "
            "AND e.kind = 'commented' AND e.actor_session_id = ? AND e.created_at = c.created_at)",
            (task_id, since, session_id)).fetchall()
    finally:
        conn.close()
    return any(is_operator_approve_stamp(a, b) for a, b in stamps)


def _session_reparked(board: Optional[str], task_id: str, session_id: str, since: float,
                      now: Optional[float] = None) -> bool:
    """t_cf95bcf6: the card's LATEST timer change is the target session's own, made after ``since``, and the card's
    deadline is still ahead. A ``schedule_elapsed`` turn queued before it asks a question the session already
    answered, and the new timer wakes it again, so dropping the old turn loses nothing."""
    from hermes_cli import kanban_db as kb

    conn = kb.connect_readonly(board=board or None)
    try:
        row = conn.execute(
            "SELECT e.actor_session_id, e.created_at, t.next_eligible_at FROM task_events e JOIN tasks t "
            "ON t.id = e.task_id WHERE e.task_id = ? AND e.kind IN ('scheduled', 'schedule_wake_set') "
            "ORDER BY e.id DESC LIMIT 1", (task_id,)).fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == session_id and row[1] > since
                and row[2] and float(row[2]) > (time.time() if now is None else now))


def _remember(memo: dict, key: Any, value: Any) -> None:
    if len(memo) >= _MEMO_MAX:
        for old in list(memo)[: _MEMO_MAX // 2]:
            memo.pop(old, None)
    memo[key] = value


def _classify(card: dict, status: Optional[str], session_id: str) -> str:
    """The release class of one card of a wake (t_a5b60f4b). ``status`` None = unread (live)."""
    if status is None:
        return LIVE
    kinds = list(card.get("kinds") or [])
    news = card.get("closed_news") is True and status in FINAL_STATUSES
    if kinds and not news and all(is_stale_notice(status, k) for k in kinds):
        return STALE_TERMINAL if all(is_stale(status, k) for k in kinds) else STALE_NOTICE
    did = card.get("delegation_id")
    if did:
        prior = _RELEASED.get((card.get("board") or "", card.get("task_id"), did))
        if prior is not None and prior != card.get("wake_id"):
            return REDUNDANT
    since = card.get("enqueued_at")
    if session_id and since is not None:
        try:
            if kinds == ["schedule_elapsed"] and status == "scheduled" and _session_reparked(
                    card.get("board"), str(card.get("task_id") or ""), session_id, float(since)):
                return STALE_REPARKED
            if _session_acted(card.get("board"), str(card.get("task_id") or ""), session_id, float(since)):
                return STALE_SUPERSEDED
        except Exception as exc:
            logger.debug("kanban wake freshness: acted read for %s failed (%s)", card.get("task_id"), exc)
    return LIVE


def _drops(card: dict, cls: str, drops_off: bool = False) -> bool:
    """Terminal and notice classes drop every wake (t_07ffc6cb, t_05badfca). Superseded and redundant
    drop a BOOMERANG wake (it carries a delegation; its read is already on the card); for every other
    wake, and for every wake while the :data:`DROPS_OFF` switch is set, they are logged only."""
    if card.get("delegation_id") and card.get("handback_action") not in (None, "surface"):
        # Prism 914ed5501793: the same exemption as the send-time guard (_deliver_one): only a surface
        # (or a legacy row with no action) goes stale. A superseded_read, a lost-wake resurface or a write
        # receipt is delivered on a moved card on purpose, and it is the only copy of the child's read.
        return False
    if cls in (STALE_TERMINAL, STALE_NOTICE):
        return True
    if cls == STALE_REPARKED:
        return not drops_off
    if cls == STALE_SUPERSEDED and card.get("fork_died"):
        # Prism 914ed5501793 (round 2): the child died before handling the wake, so the home session
        # still owes that turn; an owner action after enqueue does not cover it (send-time t_525de3f0).
        return False
    return cls in (STALE_SUPERSEDED, REDUNDANT) and bool(card.get("delegation_id")) and not drops_off


def filter_event(event: Any, *, now: Optional[float] = None, stage: str = "dequeue") -> bool:
    """Re-check a wake event's cards at release. Returns True to DROP the event.

    Narrows ``event.text`` to the cards that are still live when only some went
    stale. Leaves the event alone when it carries no card metadata or when its
    text no longer equals the rendered cards (a human message merged into it);
    a busy-queue fold note at the end does not count as a merge. Every card of a
    wake is logged once to the release log with its class (t_a5b60f4b).
    """
    if filter_obligations(event, now=now):
        return True
    metadata = getattr(event, "metadata", None) or {}
    cards = metadata.get(META_KEY)
    if not cards or not isinstance(cards, list):
        return False
    text = _FOLD_NOTE.sub("", getattr(event, "text", None) or "")
    merged = text != "\n\n".join(str(c.get("text") or "") for c in cards)
    session_id = str(metadata.get("gateway_session_id") or "")
    released_at = time.time() if now is None else now
    drops_off = release_drops_off()
    live, rows = [], []
    for card in cards:
        try:
            status = read_status(card.get("board"), str(card.get("task_id") or ""))
        except Exception as exc:
            logger.debug("kanban wake freshness: cannot read %s (%s); keeping it",
                         card.get("task_id"), exc)
            status = None
        cls = _classify(card, status, session_id)
        drop = not merged and _drops(card, cls, drops_off)
        if drop and cls in (STALE_TERMINAL, STALE_NOTICE):
            for k in card.get("kinds") or []:
                log_dropped(str(card.get("task_id")), k, card.get("event_ts"), stage, status, now)
        if not drop:
            live.append(card)
        rows.append((card, cls, status, drop))
    if not merged and len(live) != len(cards):
        if live:
            event.text = "\n\n".join(str(c.get("text") or "") for c in live)
            event.metadata[META_KEY] = live
    for card, cls, status, drop in rows:
        wake_id = card.get("wake_id")
        action = "dropped" if drop else "delivered"
        prior = _LOGGED.get(wake_id) if wake_id else None
        # One row per wake and outcome: a second check of the same wake writes nothing more, except that a
        # wake logged delivered and dropped by a later check gets its drop row; the last row per wake_id is
        # the final outcome (Prism a385ed83c073).
        if prior == "dropped" or prior == action:
            continue
        if wake_id:
            _remember(_LOGGED, wake_id, action)
        memo_key = (card.get("board") or "", card.get("task_id"), card.get("delegation_id"))
        if card.get("delegation_id"):
            if not drop:
                _remember(_RELEASED, memo_key, wake_id)
            elif _RELEASED.get(memo_key) == wake_id:
                _RELEASED.pop(memo_key, None)   # never released after all: a later wake is not redundant
        _log_release({
            "wake_id": wake_id, "card": card.get("task_id"), "board": card.get("board") or "default",
            "kinds": card.get("kinds"), "delegation": card.get("delegation_id"),
            "enqueued_at": card.get("enqueued_at"), "released_at": released_at,
            "status_at_enqueue": card.get("status_at_enqueue"), "status_at_release": status,
            "session_busy_at_enqueue": metadata.get(BUSY_META_KEY), "session_id": session_id or None,
            "class": cls, "action": action, "stage": stage,
            **({"handback_action": card["handback_action"]} if card.get("handback_action") else {}),
            **({"fork_died": True} if card.get("fork_died") else {}),
            **({"revises": prior} if prior else {}),
            **({"drops_off": True} if drops_off and cls in (STALE_SUPERSEDED, REDUNDANT, STALE_REPARKED) else {}),
            # Prism b2bc0ac2d618: a dropped boomerang turn is the only full copy of the child's read (the card
            # comments carry the capped summary). Kept here, not on the card (child text stays out of comments).
            **({"dropped_text": card.get("text")} if drop and card.get("delegation_id") else {}),
            **({"merged": True} if merged else {})})
    return not merged and not live


# --- t_cf95bcf6: a green job result the session already read ------------------------------------
#: MessageEvent.metadata key of a ``--wake-on-exit`` job wake (hermes-home scripts/detached-run.py ``job_result``).
#: 12-16..12-23: 114 of 907 green job wakes ran a turn for output the session had itself read after the job
#: ended (157 M tokens, "already read, nothing to do"): the wake had waited behind the turn that read it.
JOB_META_KEY = "wake_job_result"
#: Off switch, read per release: while this file exists under the fleet root the drop is log-only.
JOB_DROPS_OFF = ("state", "job-wake-read-drops-off")
READ_BY_SESSION, PR_MERGED_BY_SESSION = "already-read", "pr-already-merged"
#: A shorter last line ("done", "rc=0") matches unrelated output, so it proves no read.
JOB_LAST_MIN = 8
_LAND_CALL = re.compile(r"operator[-_]approve")
_PR_REF = re.compile(r"[\w.-]+/[\w.-]+#\d+")


def job_result_meta(params: dict, text: str) -> dict:
    """Metadata for a control wake that reports a finished job, ``{}`` for every other wake.

    Only ``rc`` 0 is taken: a FAILED job's wake is never a candidate for the drop."""
    job = params.get("job_result")
    if not isinstance(job, dict) or str(job.get("rc")) != "0" or not str(job.get("name") or "").strip():
        return {}
    try:
        ended, queued = float(job["ended_at"]), float(job.get("queued_at") or job["ended_at"])
    except (KeyError, TypeError, ValueError):
        return {}
    pr = str(job.get("pr_wait") or "")
    return {JOB_META_KEY: {"name": str(job["name"]).strip(), "ended_at": ended, "queued_at": queued,
                           "last": str(job.get("last") or ""), "text": text,
                           "pr_wait": pr if _PR_REF.fullmatch(pr) else ""}}


def _squash(text: Any) -> str:
    """Letters and digits only: a tool result is JSON-escaped, the job's last line is not."""
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\\+(?:u[0-9a-f]{4}|[nrt])", " ", str(text or "").lower()))


def _job_handled(job: dict, session_id: str) -> Optional[str]:
    """Why the session needs no turn for this green job, read from its own transcript; None = deliver.

    ``already-read``: after the job ended the session called a tool naming the job, and THAT call's result shows the
    job's last log line. ``pr-already-merged``: the job only waited for one PR's checks, and since it was queued the
    result of the session's own ``operator-approve`` call has the line ``MERGED <repo>#<n> <sha>``."""
    import sqlite3
    from contextlib import closing

    from hermes_state import _default_db_path
    from hermes_state_holders import read_only_db_uri

    last = _squash(job["last"])
    last = last[:60] if len(last) >= JOB_LAST_MIN else ""
    merged = re.compile(r"(?:^|\n|\\n|\")MERGED %s [0-9a-f]{7,40}\b" % re.escape(job["pr_wait"])) if job["pr_wait"] else None
    if not last and merged is None:
        return None
    since = min(job["ended_at"], job["queued_at"]) if merged is not None else job["ended_at"]
    named = re.compile(r"(?<![\w.-])%s(?![\w-])" % re.escape(job["name"]))
    calls: set = set()
    lands: set = set()
    with closing(sqlite3.connect(read_only_db_uri(_default_db_path()), uri=True, timeout=5)) as conn:
        rows = conn.execute(
            "SELECT role, content, tool_calls, tool_call_id, timestamp FROM messages WHERE session_id = ? "
            "AND timestamp >= ? AND role IN ('assistant', 'tool') ORDER BY id", (session_id, since))
        for role, content, tool_calls, call_id, ts in rows:
            if role == "assistant":
                for c in json.loads(tool_calls or "[]"):
                    asked, cid = json.dumps(c.get("function") or c), c.get("id") or c.get("call_id")
                    if ts >= job["ended_at"] and named.search(asked):
                        calls.add(cid)
                    if merged is not None and _LAND_CALL.search(asked):
                        lands.add(cid)
            elif last and call_id and call_id in calls and last in _squash(content):
                return READ_BY_SESSION
            elif merged is not None and call_id in lands and merged.search(str(content or "")):
                return PR_MERGED_BY_SESSION
    return None


def filter_job(event: Any, session_id: Optional[str], *, now: Optional[float] = None) -> bool:
    """True to DROP a green job wake its session already handled. Any doubt (no session, unreadable transcript, a
    human message merged into the text) delivers it. Every match is one release-log row; a dropped one
    keeps its full text there."""
    job = (getattr(event, "metadata", None) or {}).get(JOB_META_KEY)
    if not isinstance(job, dict) or not session_id or getattr(event, "text", None) != job.get("text"):
        return False
    try:
        why = _job_handled(job, str(session_id))
    except Exception as exc:
        logger.debug("job wake freshness: transcript read for %s failed (%s); keeping it", job.get("name"), exc)
        return False
    if why is None:
        return False
    from hermes_constants import get_default_hermes_root

    off = get_default_hermes_root().joinpath(*JOB_DROPS_OFF).exists()
    # The row holds the only copy of a dropped wake's text: no row, no drop (Prism 05e0072849f0).
    written = _log_release({"card": None, "kinds": ["job_result"], "job": job["name"], "session_id": str(session_id),
                  "enqueued_at": job["ended_at"], "released_at": time.time() if now is None else now,
                  "class": why, "action": "delivered" if off else "dropped", "stage": "dequeue",
                  **({"drops_off": True} if off else {"dropped_text": job["text"]})})
    return written and not off


async def drop_handled_job(event: Any, session_id: Optional[str]) -> bool:
    """Async wrapper for :func:`filter_job`; ``session_id`` is the session the event is released to."""
    if not (getattr(event, "metadata", None) or {}).get(JOB_META_KEY):
        return False
    return await asyncio.to_thread(filter_job, event, session_id)


async def drop_stale(event: Any) -> bool:
    """Async wrapper for :func:`filter_event` (the status reads run off the loop)."""
    metadata = getattr(event, "metadata", None) or {}
    if not (metadata.get(META_KEY) or metadata.get(OBLIGATION_META_KEY)):
        return False
    return await asyncio.to_thread(filter_event, event)
