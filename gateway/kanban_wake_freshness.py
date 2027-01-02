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
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from utils.files import atomic_json_write, read_json_or_empty

logger = logging.getLogger(__name__)

FINAL_STATUSES = frozenset({"done", "archived"})
# Kinds that are themselves the transition to a final status: still news.
STILL_NEWS_KINDS = frozenset({"completed", "archived"})
# MessageEvent.metadata key: [{board, task_id, kinds, event_ts, text}, ...].
META_KEY = "kanban_wake_cards"
GONE = "gone"
#: The handback action of an event that went to the chat with no helper (``kanban_wake_route``, t_bde160ae).
STRAIGHT = "straight_to_chat"
OBLIGATION_META_KEY = "kanban_wake_obligations"
_OBLIGATION_HEADER = re.compile(
    r"\[obligations\] card (t_[0-9a-f]+) has (\d+) open decision\(s\); claim one to hold it:")
_OBLIGATION_ROW = re.compile(
    r"- (ob_[0-9a-f]+) \([^\n]*\): [\s\S]*?\n"
    r"  claim: hermes kanban --board (\S+) obligation claim \1")


def obligation_wake(text: str, *, now: Optional[float] = None, detail=None, board=None) -> tuple[str, dict]:
    """Stamp the control wake before it can wait in an adapter queue.

    Parse only the reconciler's complete wire format; arbitrary text/merged human
    messages must never be discarded because they happen to mention an obligation.
    """
    if detail and detail.get("obligation_ids"):
        _, parsed = obligation_wake(text, now=now)
        meta = parsed.get(OBLIGATION_META_KEY)
        if (meta and meta["task_id"] == detail["card_id"]
                and {r["id"] for r in meta["rows"]} == set(detail["obligation_ids"])):
            for r in meta["rows"]:
                if board and r["board"] != board:
                    # The sender's own field decides; the freshness check reads that board, so the command names it too.
                    named, claim = r["text"].rsplit("\n", 1)
                    r.update(board=board, text=named + "\n" + claim.replace(
                        f"--board {r['board']} ", f"--board {board} ", 1))
            meta["text"] = "\n".join([meta["header"], *(r["text"] for r in meta["rows"])])
            return meta["text"], parsed
        return text, {OBLIGATION_META_KEY: {
            "task_id": detail["card_id"], "sent_at": time.time() if now is None else now,
            "text": text, "rows": [{"id": i, "board": board or "default"} for i in detail["obligation_ids"]],
        }}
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


def _refuse_the_copy_left_behind() -> None:
    """Raises while the board is on another computer. The file here is the copy it left behind: a card made since
    is missing from it and every other card still holds its old status, so a read of it would drop live wakes.
    Each reader below treats a failed read as "keep the wake"."""
    from hermes_cli.kanban_coordinator import KanbanBoardAway, away

    pointer = away()
    if pointer is not None:
        raise KanbanBoardAway(pointer.line())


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
            _refuse_the_copy_left_behind()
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
    if "obligation_ids" in event.metadata:
        event.metadata["obligation_ids"] = [r["id"] for r in live]
    if "header" not in meta:  # opaque control text: only the ids can be narrowed
        return False
    header = re.sub(r"has \d+ open decision", f"has {len(live)} open decision", meta["header"], count=1)
    event.text = header + "\n" + "\n".join(r["text"] for r in live) + meta.get("saved_footer", "")
    meta.update(header=header, text=event.text)
    return False


def closed_card_news(kind: Any, payload: Any) -> bool:
    """A mechanical wake its sender meant for a closed card too, so a done/archived status does not make it stale.
    hermes-home wake_request writes the sender's ``closed_ok`` into the event (t_90bd3c58). main-train's owner notice
    (main_train.Kanban._boomerang, t_28b3f37c) calls card_mechanical_wake.emit itself and is known by its episode."""
    p = payload if isinstance(payload, dict) else {}
    return (kind == "mechanical_wake" and p.get("by") == "card-mechanical-wake"
            and (p.get("closed_ok") is True
                 or (p.get("source") == "main-train"
                     and str(p.get("episode") or "").startswith("main-train-owner:"))))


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


def is_stale_item(status: Optional[str], item: dict, *, question_of_park: bool) -> bool:
    """For a held owner-wake item. What a deferred park asks is moot once the card has resumed (its timer ran out)."""
    if question_of_park and status not in ("blocked", "scheduled"):
        return True
    stale = is_stale_notice if item.get("kind") == "block_loop_detected" else is_stale
    return stale(status, str(item.get("kind") or ""), item.get("payload"))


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


def claimed_now(board: Optional[str]) -> dict:
    """The board a claim made in this tick names, with the pin it was named under."""
    from hermes_cli.kanban_db import claim_pin

    return {"board": board, "db_pin": claim_pin()}


def pin_of(record: dict) -> dict:
    """What a record made from ``record`` keeps of the pin its board was claimed under: nothing without one."""
    return {"db_pin": record["db_pin"]} if record.get("db_pin") else {}


def on_board(record: dict, func: Callable, *args: Any, **kwargs: Any) -> Any:
    """``func(...)``, which opens the board of a claim or handback ``record`` by name (blocking): the file it was claimed
    on, or a refusal (``kanban_db.claimed_board_resolution``). The scope ends with the call: a helper must not inherit it."""
    from hermes_cli.kanban_db import claimed_board_resolution

    with claimed_board_resolution(record):
        return func(*args, **kwargs)


def read_status(board: Optional[str], task_id: str) -> Optional[str]:
    """:func:`current_status` on ``board``. Raises if the board can't be read."""
    from hermes_cli import kanban_db as kb

    _refuse_the_copy_left_behind()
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


def log_stale(board: Optional[str], task_id: str, kind: str, event: int, stage: str, status: Optional[str],
              now: Optional[float] = None) -> None:
    """The row of an event whose wake :func:`log_dropped` says was never sent."""
    cls = STALE_TERMINAL if status in FINAL_STATUSES or status == GONE else STALE_NOTICE
    log_unsent(board, task_id, kind, event, cls=cls, stage=stage, status=status, now=now)


async def live_kinds(board: Optional[str], task_id: str, events: list, waking: dict) -> set:
    """t_07ffc6cb: the notifier re-reads the card at SEND time. The kinds of *waking* (event id -> kind) that are still
    news; the others are dropped, and their rows wait in :data:`PARKED` for the owner side's pass."""
    from hermes_cli.kanban_db import pin_first_board_resolution

    if not waking:
        return set()
    try:
        with pin_first_board_resolution():   # claimed in this tick
            status = await asyncio.to_thread(read_status, board, task_id)
    except Exception as exc:  # health: allow BLE001 -- an unreadable status keeps the wake: a duplicate is the safe failure
        logger.debug("kanban notifier: status re-read for %s failed: %s", task_id, exc)
        status = None
    gone = [ev for ev in events if ev.id in waking and is_stale_notice(status, ev.kind)]
    if gone:
        await asyncio.to_thread(load_parked)
        for ev in gone:
            log_dropped(task_id, ev.kind, ev.created_at, "notifier", status)
            PARKED[(board or "default", task_id, ev.id)] = (ev.kind, status, time.time())
        await asyncio.to_thread(save_parked)
    return {kind for kind in waking.values() if not is_stale_notice(status, kind)}


def card_entry(board: Optional[str], task_id: str, kinds: Iterable[str], event_ts: Any,
               text: str, closed_news: bool = False, *, delegation_id: Optional[str] = None,
               status: Optional[str] = None, action: Optional[str] = None, fork_died: bool = False,
               events: Iterable[Optional[int]] = (), claim_key: Optional[str] = None,
               db_pin: Optional[str] = None) -> dict:
    # t_a5b60f4b: wake_id / enqueued_at / status_at_enqueue / delegation feed the release log and the
    # release-time checks (a card entry is built right before the wake is handed to the adapter).
    entry = {"board": board or "", "task_id": task_id, "kinds": sorted(set(kinds)),
             "event_ts": event_ts, "text": text, "wake_id": uuid.uuid4().hex[:12],
             "enqueued_at": time.time(), "status_at_enqueue": status}
    if db_pin:   # ``kanban_db.claimed_board_resolution``
        entry["db_pin"] = db_pin
    if ids := sorted({i for i in events if i is not None}):   # the board events it is about: one release row each
        entry["events"] = ids
    if delegation_id:
        entry["delegation_id"] = str(delegation_id)
        if action is not None:   # the boomerang handback's action (Prism 914ed5501793)
            entry["handback_action"] = str(action)
            if action == STRAIGHT:   # a drop at release writes its reason there
                entry["claim_key"] = claim_key
        if fork_died:   # a dead fork's original wake: the owner-comment rule does not apply (t_525de3f0)
            entry["fork_died"] = True
    if closed_news:   # t_28b3f37c: the wake carries an owner notice, news on a done/archived card
        entry["closed_news"] = True
    return entry


# --- t_a5b60f4b: release log + release-time classes ---------------------------------------------
#: One JSONL row per card and event (``event``; one row for a wake that names none) of every kanban wake: ``delivered``
#: to a session as a turn or into its running turn (stage ``steer``; a later ``dropped`` row of class ``unread`` when
#: the turn was stopped before it read the wake), ``dropped``, ``replaced`` in a chat's queue by the
#: wake ``replaced_by`` names, or ``deferred``: sent as a plain line for now (``reason``), its wake comes later.
#: ``chat``: where it was delivered; ``message`` / ``message_cards``: the combined message it was in, none if alone;
#: in ``<HERMES_HOME>/logs/kanban-wake-releases/<YYYY-MM-DD>.jsonl`` (local date of the release). A dropped
#: boomerang row carries the turn's full text (``dropped_text``): ``grep <delegation id>`` that folder for it.
RELEASE_LOG_DIR = "kanban-wake-releases"
LIVE, STALE_TERMINAL, STALE_NOTICE = "live", "stale-terminal", "stale-notice"
STALE_SUPERSEDED, REDUNDANT = "stale-superseded", "redundant"
REPLACED, REPEATED, EXPIRED = "replaced", "repeats-queued", "expired"
DOWNGRADED, UNDELIVERABLE, UNREAD = "downgraded", "undeliverable", "unread"
#: Event metadata: the id of a ``[wake digest]``; its cards' entries are under :data:`META_KEY`.
DIGEST_ID_KEY = "kanban_wake_digest_id"
#: In a card entry: the digest shows its wake, about several cards or itself a digest, as text, not in a card's line.
NO_LINE = "no_digest_line"
STALE_REPARKED = "stale-reparked"   # t_cf95bcf6: a timer turn on a card its own session re-timed since
BUSY_META_KEY = "kanban_wake_busy_at_enqueue"
#: The note busy-queue coalescing appends to a folded card wake (run_busy._coalesce_card_wake).
# run_busy._with_folded_note; the ``: <kinds>`` form is t_fae510f4's, the other one is t_4a891379's.
_FOLD_NOTE = re.compile(r"\n\n\[\d+ earlier notices? for this card(?: folded into this one|: [^\n\]]*)\]\Z")
# (board, card, delegation) -> wake_id of the boomerang wake released as a turn; wake ids already logged.
_RELEASED: dict = {}
_LOGGED: dict = {}
# (card, event) of every wake a chat, its wake window or a helper took: that wake writes the event's row.
_HANDED: dict = {}
# (board, card) -> when the notifier last ended a subscription of it: what became of the events until then is its to say.
_UNSUBSCRIBED: dict = {}
#: (board, card, event) -> (kind, status, time) of the notifier's drops. The owner side may still send a turn for the
#: event, so ``kanban_owner_wake_rows.settle_parked`` decides on the row (t_a4cb9b28). Kept in a file as well: a
#: gateway that stops before that pass leaves the row to the next one.
PARKED: dict = {}
PARKED_FILENAME = "kanban_parked_rows.json"
_parked_path: Optional[Path] = None   # of the gateway's own home: a wake is handed on in its chat's profile
_PARKED_LOCK = threading.Lock()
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


def _chat_name(platform: Any, chat_id: Any, thread_id: Any) -> Optional[str]:
    """``platform:chat[:thread]``; a Discord thread is its own chat and is named once."""
    where = (getattr(platform, "value", platform), chat_id, thread_id if str(thread_id) != str(chat_id) else None)
    return ":".join(str(part) for part in where if part) or None


def _log_card(card: dict, metadata: dict, *, action: str, cls: str, stage: str, now: float,
              status: Optional[str] = None, **more: Any) -> None:
    """The rows of one card of a wake: one per event, once per wake and outcome. A second check of the same wake writes
    only the rows whose append failed, except that a wake logged delivered and dropped by a later check gets its drop
    row; the last row per wake_id and event is the final outcome (Prism a385ed83c073)."""
    wake_id = card.get("wake_id")
    for event in card.get("events") or (None,):
        prior = _LOGGED.get((wake_id, event)) if wake_id else None
        if prior == "dropped" or prior == action:
            continue
        if _log_release({
            "wake_id": wake_id, "card": card.get("task_id"), "board": card.get("board") or "default",
            "kinds": card.get("kinds"), "delegation": card.get("delegation_id"),
            "enqueued_at": card.get("enqueued_at"), "released_at": now,
            "status_at_enqueue": card.get("status_at_enqueue"), "status_at_release": status,
            "session_busy_at_enqueue": metadata.get(BUSY_META_KEY),
            "session_id": str(metadata.get("gateway_session_id") or "") or None,
            "class": cls, "action": action, "stage": stage,
            **({"handback_action": card["handback_action"]} if card.get("handback_action") else {}),
            **({"fork_died": True} if card.get("fork_died") else {}),
            **({"revises": prior} if prior else {}),
            **({"event": event} if event is not None else {}), **more}) and wake_id:
            _remember(_LOGGED, (wake_id, event), action)


def load_parked() -> None:
    """Blocking, in the gateway's own home: take over what the gateway before this one left. Once per home."""
    global _parked_path
    from hermes_constants import get_hermes_home

    path = get_hermes_home() / "gateway" / PARKED_FILENAME
    with _PARKED_LOCK:
        if path == _parked_path:
            return
        PARKED.clear()
        try:
            PARKED.update({(board, task_id, event): (kind, status, float(at)) for board, task_id, event, kind, status, at
                           in read_json_or_empty(path).get("rows") or ()})
        except (TypeError, ValueError) as exc:   # another version's file: its rows are lost, the wakes are not
            logger.warning("kanban wake rows: cannot read %s: %s", path, exc)
        _parked_path = path


def save_parked() -> None:
    """Blocking. A failed write costs a row only if the gateway stops before the owner side's pass."""
    with _PARKED_LOCK:
        if _parked_path is None:
            return
        try:
            atomic_json_write(_parked_path, {"rows": [[*key, *row] for key, row in list(PARKED.items())]}, indent=None)
        except OSError as exc:
            logger.warning("kanban wake rows: cannot save %s: %s", _parked_path, exc)


def note_handed(task_id: Any, events: Iterable[Any]) -> None:
    """On the event loop. The save is not awaited: a handed wake never waits for its record."""
    events = set(events)
    for event in events:
        _remember(_HANDED, (task_id, event), True)
    parked = [key for key in list(PARKED) if key[1] == task_id and key[2] in events]
    for key in parked:
        PARKED.pop(key, None)
    if parked:
        asyncio.get_running_loop().run_in_executor(None, save_parked)


def note_unsubscribed(board: Optional[str], task_id: str) -> None:
    _remember(_UNSUBSCRIBED, (board or "default", task_id), time.time())


def notifier_read(board: Optional[str], task_id: str, created_at: Any) -> bool:
    """Whether the card still had the subscription this gateway has ended since when its event was made."""
    return float(created_at or 0) <= _UNSUBSCRIBED.get((board or "default", task_id), 0.0)


def note_accepted(event: Any) -> None:
    """A chat, or its wake window, took the wake *event*."""
    for card in (getattr(event, "metadata", None) or {}).get(META_KEY) or ():
        note_handed(card.get("task_id"), card.get("events") or ())


def log_unsent(board: Optional[str], task_id: str, kind: str, event: int, *, cls: str, stage: str,
               status: Optional[str] = None, now: Optional[float] = None) -> None:
    """The row of an event dropped before a wake was sent for it, once per event. None when another wake of the event
    was handed on: that one has the row."""
    if (task_id, event) in _HANDED:
        return
    now = time.time() if now is None else now
    _log_card({"wake_id": f"{board or 'default'}|{event}", "board": board, "task_id": task_id, "kinds": [kind],
               "events": [event], "enqueued_at": now}, {}, action="dropped", cls=cls, stage=stage, now=now, status=status)


def log_line(card: dict, item: dict, sub: dict, thread_id: Any) -> None:
    """The row of an event the chat of *sub* got as a plain line in *thread_id*, with no wake.
    ``profile``: the one whose bot sent it, when the subscription names one."""
    now = time.time()
    where = {"chat": _chat_name(sub.get("platform"), sub.get("chat_id"), thread_id)}
    if sub.get("notifier_profile"):
        where["profile"] = sub["notifier_profile"]
    _log_card({"wake_id": f"{card.get('board') or 'default'}|{item['event_id']}", "board": card.get("board"),
               "task_id": card["task_id"], "kinds": [item["kind"]], "events": [item["event_id"]], "enqueued_at": now},
              {}, action="delivered", cls=LIVE, stage="line", now=now, **where)


def log_steered(event: Any) -> None:
    """The rows of a wake that went into the chat's running turn. No board is read: the turn has the text already."""
    metadata = getattr(event, "metadata", None) or {}
    cards = metadata.get(META_KEY) or ()
    for card in cards:
        _log_card(card, metadata, action="delivered", cls=LIVE, stage="steer", now=time.time(),
                  **_message_of(event, cards))


def log_steer_dropped(steer: Any, reason: str) -> None:
    """The last rows of the wakes in *steer* (``inbound_record.steered_wakes``), thrown away before a model read it: they
    correct the ``delivered`` rows of ``log_steered`` (t_379c0175)."""
    from gateway.inbound_record import steered_wakes

    for event in steered_wakes(steer):
        metadata = getattr(event, "metadata", None) or {}
        for card in metadata.get(META_KEY) or ():
            _log_card(card, metadata, action="dropped", cls=UNREAD, stage="steer", now=time.time(), reason=reason)


def log_deferred(row: dict, action: str = "deferred", cls: str = DOWNGRADED, *, reason: str, events: Any = None) -> None:
    """The rows of a wake the contention gate held back, ``row`` of ``kanban_wake_defer``, and of its end when that is
    no delivery. *events* (``[id, kind]``): these of them only."""
    now = time.time()
    for event, kind in row.get("events") or () if events is None else events:
        _log_card({"wake_id": f"{row.get('board') or 'default'}|{event}|deferred", "board": row.get("board"),
                   "task_id": row["task_id"], "kinds": [kind], "events": [event],
                   "enqueued_at": row.get("first_seen") or now}, {}, action=action, cls=cls, stage="notifier", now=now,
                  reason=reason)


def log_refused(entry: dict, reason: str) -> None:
    """The row of a helper's report that was not sent: the card moved on while it waited (t_3df05052)."""
    now = time.time()
    did = entry.get("delegation_id")
    _log_card({"wake_id": f"{did}|refused", "board": entry.get("board"), "task_id": entry["task_id"],
               "kinds": [entry.get("kind")], "delegation_id": did, "enqueued_at": entry.get("created_at") or now,
               "events": [entry["event_id"]] if entry.get("event_id") is not None else None,
               "handback_action": entry.get("action")},
              {}, action="dropped", cls=STALE_SUPERSEDED, stage="handback", now=now, reason=reason)


def log_replaced(gone: Any, by: Any, cls: str = REPLACED) -> None:
    """The rows of a wake that takes no turn of its own: *by* has its card's slot in the chat's queue."""
    kept = getattr(by, "metadata", None) or {}
    ids = {c.get("task_id"): c.get("wake_id") for c in kept.get(META_KEY) or ()}
    other = kept.get("wake_name") or kept.get("wake_sub") or getattr(by, "wake_kind", None)   # a wake without an id
    meta = getattr(gone, "metadata", None) or {}
    for card in meta.get(META_KEY) or ():
        _log_card(card, meta, action="replaced", cls=cls, stage="queue", now=time.time(),
                  replaced_by=ids.get(card.get("task_id")) or other)


def carry_cards(digest: Any, event: Any, *, as_text: bool = False) -> dict:
    """*digest* takes over the card entries of *event*, for their rows when it is delivered. Not their text: the
    digest has what it shows of it. An event that went straight to the chat keeps it, one line: :func:`_drop_digest_lines`
    compares it. *as_text*: the digest shows *event* whole, in no card's line. Returns the digest's state."""
    cards = (getattr(event, "metadata", None) or {}).get(META_KEY) or ()
    if cards:
        if as_text:
            for card in cards:
                card[NO_LINE] = True
        digest.metadata[META_KEY] = [*(digest.metadata.get(META_KEY) or ()), *(
            c if c.get("handback_action") == STRAIGHT else {**c, "text": ""} for c in cards)]
    return digest._wake_digest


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


def _session_acted(board: Optional[str], task_id: str, session_id: str, since: float, timer: bool = False) -> bool:
    """True when the target session took a DECIDING action on the card after ``since``: complete,
    archive, request-changes / sendback, or an operator APPROVE stamp (a comment carrying an APPROVE
    review_coverage record). A plain comment does not count. ``timer``: ask :func:`_reparked` instead."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_close_on_guard import is_operator_approve_stamp

    marks = ",".join("?" * len(_DECIDING_KINDS))
    _refuse_the_copy_left_behind()
    conn = kb.connect_readonly(board=board or None)
    try:
        if timer:
            conn.row_factory = sqlite3.Row   # the store readers address columns by name
            return _reparked(kb.get_task(conn, task_id), kb.list_events(conn, task_id), session_id, since)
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


def _reparked(task: Any, events: list, session_id: str, since: float) -> bool:
    """t_cf95bcf6: the card's LATEST timer change is the target session's own, made after ``since``, and the card's
    deadline is still ahead. A ``schedule_elapsed`` turn queued before it asks a question the session already
    answered, and the new timer wakes it again, so dropping the old turn loses nothing."""
    timers = [e for e in events if e.kind in ("scheduled", "schedule_wake_set")]
    return bool(task and task.status == "scheduled" and (task.next_eligible_at or 0) > time.time() and timers
                and timers[-1].actor_session_id == session_id and timers[-1].created_at > since)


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
    if card.get("handback_action") == STRAIGHT:   # its card is the event itself, which is older than its line
        since = card.get("event_ts") or since
    if session_id and since is not None:
        try:
            if kinds == ["schedule_elapsed"] and on_board(card, _session_acted,
                    card.get("board"), str(card.get("task_id") or ""), session_id, float(since), timer=True):
                return STALE_REPARKED
            if on_board(card, _session_acted, card.get("board"), str(card.get("task_id") or ""), session_id, float(since)):
                return STALE_SUPERSEDED
        except Exception as exc:
            logger.debug("kanban wake freshness: acted read for %s failed (%s)", card.get("task_id"), exc)
    return LIVE


def _drops(card: dict, cls: str, drops_off: bool = False) -> bool:
    """Terminal and notice classes drop every wake (t_07ffc6cb, t_05badfca). Superseded and redundant
    drop a BOOMERANG wake (it carries a delegation; its read is already on the card); for every other
    wake, and for every wake while the :data:`DROPS_OFF` switch is set, they are logged only."""
    if card.get("delegation_id") and card.get("handback_action") not in (None, "surface", STRAIGHT):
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


def _close_dropped(card: dict, cls: str, status: Optional[str]) -> None:
    """t_bde160ae: the reason of a drop at release, on the ledger row of an event that went straight to the chat."""
    from gateway import kanban_boomerang_wake as ah
    from gateway.kanban_watchers_common import _run_in_fresh_context

    why = (f"the card is {status}" if cls in (STALE_TERMINAL, STALE_NOTICE)
           else f"the chat acted on the card after this event ({cls})")
    try:   # an empty context: the claim is in the gateway's own state, not in that of the profile that runs the turn
        _run_in_fresh_context(lambda: ah.BoomerangWakeState().update_claim(
            card["claim_key"], outcome="dropped", reason=why))
    except Exception as exc:  # health: allow BLE001 -- the release log has the drop too
        logger.warning("kanban wake freshness: drop of %s not in the ledger: %s", card.get("claim_key"), exc)


def holds_read(card: dict) -> bool:
    """The wake of this card entry is a helper's read: its text is the only full copy."""
    return bool(card.get("delegation_id")) and card.get("handback_action") != STRAIGHT


def _message_of(event: Any, cards: Any) -> dict:
    """Where *event* was delivered, and the combined message when it holds more than one of *cards*."""
    source, digest = getattr(event, "source", None), event.metadata.get(DIGEST_ID_KEY)
    where = {"chat": _chat_name(*(getattr(source, k, None) for k in ("platform", "chat_id", "thread_id")))}
    if digest or len(cards) > 1:
        where.update(message=digest or cards[0].get("wake_id"), message_cards=len({c.get("task_id") for c in cards}))
    return where


def _leaves_digest(card: dict, cls: str, drops_off: bool) -> bool:
    """A card's wake in a digest is over: its card closed with no news for a closed card (t_88c1c931), or it went
    straight to the chat and is overtaken (t_bde160ae). A helper's read never is."""
    return not holds_read(card) and _drops(card, cls, drops_off) and (cls == STALE_TERMINAL or card.get("handback_action") == STRAIGHT)


def _drop_digest_lines(event: Any, judged: list) -> set:
    """A combined message that waited behind the chat's turn loses the line of each card whose wakes are all over.
    *judged*: ``(card, over)``. Every other line stays whole, also one that holds a helper's read or a text with no
    entry, and so does a message that is no longer the digest's own text. Returns the cards whose line is gone. A
    message with nothing left keeps its text: a /stop can hold it during this check, and it is then checked again."""
    from gateway.run_busy import _render_wake_digest

    state = getattr(event, "_wake_digest", None)
    if not state or event.text != _render_wake_digest(state):
        return set()
    gone = set()
    for task_id, line in state["cards"].items():
        mine = [(card, over) for card, over in judged if card.get("task_id") == task_id and not card.get(NO_LINE)]
        # A text kept from the card's queue slot, a helper's read or an older event, has no entry (Prism a862afbae078).
        lines = [card.get("text") for card, _over in mine if card.get("handback_action") == STRAIGHT]
        own = all(read in lines for read in line.get("full") or ())
        # a wake in the line that left no entry keeps it
        if own and all(over for _card, over in mine) and len(mine) == len(line["kinds"]):
            gone.add(task_id)
    if gone and (state["other"] or len(gone) < len(state["cards"])):
        state["cards"] = {task_id: line for task_id, line in state["cards"].items() if task_id not in gone}
        event.text = _render_wake_digest(state)
    return gone


def filter_event(event: Any, *, now: Optional[float] = None, stage: str = "dequeue") -> bool:
    """Re-check a wake event's cards at release. Returns True to DROP the event.

    Narrows ``event.text`` to the cards that are still live when only some went
    stale (:func:`_drop_digest_lines` for a combined message). Leaves the event
    alone when it carries no card metadata or when its text no longer equals the rendered cards (a human message merged into it);
    a busy-queue fold note at the end does not count as a merge. Every card of a
    wake is logged once to the release log with its class (t_a5b60f4b). ``stage="window"``: the wake goes on to
    the chat's queue, so only a drop is its outcome.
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
    live, rows, read = [], [], []
    for card in cards:
        try:
            status = on_board(card, read_status, card.get("board"), str(card.get("task_id") or ""))
        except Exception as exc:
            logger.debug("kanban wake freshness: cannot read %s (%s); keeping it",
                         card.get("task_id"), exc)
            status = None
        read.append((card, status, _classify(card, status, session_id)))
    gone = _drop_digest_lines(event, [(c, _leaves_digest(c, cls, drops_off)) for c, _status, cls in read]) if merged else set()
    for card, status, cls in read:
        drop = card.get("task_id") in gone and not card.get(NO_LINE) if merged else _drops(card, cls, drops_off)
        if drop and cls in (STALE_TERMINAL, STALE_NOTICE):
            for k in card.get("kinds") or []:
                log_dropped(str(card.get("task_id")), k, card.get("event_ts"), stage, status, now)
        if drop and card.get("claim_key"):
            _close_dropped(card, cls, status)
        if not drop:
            live.append(card)
        rows.append((card, cls, status, drop))
    # A combined message can still hold a wake that has no entry here (Prism 5bb39e42500c).
    left = bool(live or (merged and (event._wake_digest["cards"].keys() - gone or event._wake_digest["other"])))
    if left and len(live) != len(cards):
        if not merged:
            event.text = "\n\n".join(str(c.get("text") or "") for c in live)
        event.metadata[META_KEY] = live
    digest = metadata.get(DIGEST_ID_KEY)
    message = _message_of(event, live)
    for card, cls, status, drop in rows:
        wake_id = card.get("wake_id")
        memo_key = (card.get("board") or "", card.get("task_id"), card.get("delegation_id"))
        if card.get("delegation_id") and not digest:
            if not drop:
                _remember(_RELEASED, memo_key, wake_id)
            elif _RELEASED.get(memo_key) == wake_id:
                _RELEASED.pop(memo_key, None)   # never released after all: a later wake is not redundant
        if stage == "window" and not drop:
            continue
        _log_card(
            card, metadata, action="dropped" if drop else "delivered", cls=cls, stage="digest" if digest else stage,
            now=released_at, status=status, **({} if drop else message),
            **({"drops_off": True} if drops_off and cls in (STALE_SUPERSEDED, REDUNDANT, STALE_REPARKED) else {}),
            # Prism b2bc0ac2d618: a dropped boomerang turn is the only full copy of the child's read (the card
            # comments carry the capped summary). Kept here, not on the card (child text stays out of comments).
            **({"dropped_text": card.get("text")} if drop and card.get("delegation_id") else {}),
            **({"merged": True} if merged and not digest else {}))
    return not left


async def drop_stale(event: Any) -> bool:
    """Async wrapper for :func:`filter_event` (the status reads run off the loop)."""
    metadata = getattr(event, "metadata", None) or {}
    if not (metadata.get(META_KEY) or metadata.get(OBLIGATION_META_KEY)):
        return False
    return await asyncio.to_thread(filter_event, event)