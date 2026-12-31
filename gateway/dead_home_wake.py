"""A wake into a session whose home Discord channel is DELETED runs no turn (t_9aadce69).

Measured 12-06: 411 replies in the default gateway's delivery ledger were written by sessions homed
to deleted channels (send error ``Unknown Channel (deleted; cached 404 10003)``); one such channel
took ~80 full model turns a day (7 d: 571 turns, ~$488), every reply undeliverable.

The Discord adapter's ``handle_message`` is the one boundary every internal producer passes
(kanban notifier / owner-wake / boomerang, control-socket wakes, goal/loop, watchers). There, an
internal event whose thread or chat is in the 10003 negative cache is diverted:

* no turn runs;
* one JSON line is appended (fsync'd) to ``gateway/dead_home_wakes.jsonl``: session, channel, and
  every card the wake carries (all cards of a batched owner wake);
* ONE agent-inbox item per dead channel per day (fault key carries the date; repeats fold) lists
  the open cards still pointing at it (home session id, gateway session key, notify sub).

The wake is accepted only after both succeed; if either fails the turn runs as before (fail open).
Nothing is posted to Discord and no subscription is touched.

Kill switch: ``GATEWAY_DEAD_HOME_WAKE=run`` in the gateway env restores the turn.

:func:`file_card_event` puts a card event nobody is subscribed to in the same two places (t_39664f57).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

KILL_SWITCH_ENV = "GATEWAY_DEAD_HOME_WAKE"
RECORD_FILENAME = "dead_home_wakes.jsonl"
INBOX_PRODUCER = "gateway-dead-home-wake"
_OPEN_EXCLUDED = ("done", "archived", "cancelled")
_CARD_LIST_CAP = 40

_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get(KILL_SWITCH_ENV, "").strip().lower() != "run"


def dead_home_of(source: Any, is_dead) -> Optional[str]:
    """The source's thread or chat id when the 10003 cache holds it, else None."""
    for cid in (getattr(source, "thread_id", None), getattr(source, "chat_id", None)):
        cid = str(cid or "").strip()
        if cid and is_dead(cid):
            return cid
    return None


def wake_cards(event: Any) -> List[str]:
    """Every card id a wake carries: the scalar ``card_id`` plus each ``kanban_wake_cards`` entry
    (a batched owner/notifier wake sets only the list)."""
    from gateway.kanban_wake_freshness import META_KEY

    meta = getattr(event, "metadata", None) or {}
    out: List[str] = []
    for tid in [meta.get("card_id")] + [e.get("task_id") for e in (meta.get(META_KEY) or ()) if isinstance(e, dict)]:
        tid = str(tid or "").strip()
        if tid and tid not in out:
            out.append(tid)
    return out


def record_path() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()) / "gateway" / RECORD_FILENAME


def append_record(row: dict) -> None:
    """Append one JSON line and fsync it. Raises on any failure (the caller then runs the turn)."""
    path = record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    with _lock:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            start = os.fstat(fd).st_size
            try:
                view = memoryview(data)
                while view:  # os.write may persist fewer bytes than asked (Prism f996b3e6977a)
                    n = os.write(fd, view)
                    if n <= 0:
                        raise OSError(f"short write: {len(data) - len(view)}/{len(data)} bytes")
                    view = view[n:]
                os.fsync(fd)
            except BaseException:
                os.ftruncate(fd, start)  # drop a torn prefix so the next record starts on a clean line
                raise
        finally:
            os.close(fd)


def divert(event: Any, dead_id: str, session_key: str, *, now: Optional[float] = None) -> bool:
    """Record the wake and file/fold the channel's inbox item; True = accepted, run no turn.
    False (record or inbox failed) = the caller runs the turn as before. Blocking: call off-loop."""
    now = time.time() if now is None else now
    cards: List[str] = []
    try:
        cards = wake_cards(event)
        meta = getattr(event, "metadata", None) or {}
        append_record({"at": round(now, 3), "session_key": session_key, "channel": dead_id, "cards": cards,
                       "wake_kind": getattr(event, "wake_kind", None) or "internal",
                       "wake_name": meta.get("wake_name") or None})
        item = file_channel_item(dead_id, session_key, now=now)
    except Exception as exc:  # noqa: BLE001 - fail open to the turn
        logger.warning("dead-home wake: %s (channel %s deleted) not recorded (%r); running the turn",
                       session_key, dead_id, exc)
        return False
    if item is None:
        logger.warning("dead-home wake: %s (channel %s deleted) inbox item not filed; running the turn",
                       session_key, dead_id)
        return False
    logger.warning("dead-home wake diverted: %s (channel %s deleted, cards %s): no turn, inbox %s",
                   session_key, dead_id, ",".join(cards) or "-", item)
    return True


def board_stores() -> List[Tuple[str, Path]]:
    """``(slug, db_path)`` of every active board the owner-wake producer scans (delegations excluded)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_delegations_board as _kdb

    out: List[Tuple[str, Path]] = []
    for meta in kb.sweep_boards():
        slug = str(meta.get("slug") or kb.DEFAULT_BOARD)
        if _kdb.is_delegations_board(slug):
            continue
        path = Path(meta["db_path"]).expanduser() if meta.get("db_path") else kb.kanban_db_path(slug)
        out.append((slug, path))
    return out


def open_cards_for_channel(dead_id: str, *, kanban_dbs: Optional[List[Tuple[str, Path]]] = None,
                           state_db: Optional[Path] = None) -> List[Tuple[str, str, str, str]]:
    """``(board, id, status, title)`` of open cards, on every active board, whose home session lives
    in ``dead_id`` or that hold a notify sub on it. Read-only; an unreadable store contributes nothing."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    from hermes_constants import get_hermes_home

    home = Path(get_hermes_home())
    sids: List[str] = []
    try:
        sdb = (state_db or home / "state.db").resolve()
        sc = connect_tracked(sdb.as_uri() + "?mode=ro", tracking_path=sdb, uri=True, timeout=5)
        try:
            # tasks.session_id is a raw session id or (gateway-created cards) the session KEY.
            for sid, skey in sc.execute(
                    "select id, session_key from sessions where source='discord' and (chat_id=? or thread_id=?)",
                    (dead_id, dead_id)):
                for v in (sid, skey):
                    if v and v not in sids:
                        sids.append(str(v))
        finally:
            sc.close()
    except sqlite3.Error as exc:
        logger.debug("dead-home wake: state.db unreadable (%s)", exc)
    if kanban_dbs is None:
        kanban_dbs = board_stores()
    excl = ",".join("?" * len(_OPEN_EXCLUDED))
    sid_q = f"t.session_id in ({','.join('?' * len(sids))})" if sids else "0"
    sql = (f"select distinct t.id, t.status, coalesce(t.title,'') from tasks t "
           f"where t.status not in ({excl}) and ({sid_q} or t.id in ("
           f"select task_id from kanban_notify_subs where platform='discord' and (chat_id=? or thread_id=?))) "
           f"order by t.id")
    out: List[Tuple[str, str, str, str]] = []
    seen: set = set()
    for slug, db in kanban_dbs:
        try:
            resolved = Path(db).resolve()
            if resolved in seen or not resolved.exists():
                continue
            seen.add(resolved)
            kc = connect_tracked(resolved.as_uri() + "?mode=ro", tracking_path=resolved, uri=True, timeout=5)
        except (sqlite3.Error, OSError) as exc:
            logger.debug("dead-home wake: board %s unreadable (%s)", slug, exc)
            continue
        try:
            rows = kc.execute(sql, (*_OPEN_EXCLUDED, *sids, dead_id, dead_id)).fetchall()
        except sqlite3.Error as exc:
            logger.debug("dead-home wake: board %s query failed (%s)", slug, exc)
            rows = []
        finally:
            kc.close()
        out.extend((slug, str(a), str(b), str(c)) for a, b, c in rows)
    return out


def channel_item_text(dead_id: str, session_key: str, cards: List[Tuple[str, str, str, str]], fault: str) -> str:
    shown = "\n".join(f"- `{tid}` ({board}) {status}: {title[:100]}"
                      for board, tid, status, title in cards[:_CARD_LIST_CAP])
    if len(cards) > _CARD_LIST_CAP:
        shown += f"\n- +{len(cards) - _CARD_LIST_CAP} more"
    body = shown or "- (no open card found; the wakes come from a watcher, goal or control caller)"
    return (f"gateway: Discord channel {dead_id} is deleted, but wakes still target session {session_key}\n"
            f"Its wakes now run no turn (recorded in gateway/{RECORD_FILENAME}). {len(cards)} open card(s) "
            f"still point at it; re-home (`hermes kanban rehome <id> --session <sid>`) or close each:\n{body}\n"
            f"-# fault={fault}\n-# family=gateway:dead-home-wake")


def _inbox() -> Optional[Tuple[Any, Any]]:
    """The fleet's agent inbox library and its inbox, or None on an install without them."""
    from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib
    from hermes_constants import get_hermes_home

    root = _fleet_root(Path(get_hermes_home()))
    lib = _load_lib(root) if root is not None else None
    return None if lib is None else (lib, lib.Inbox(lib.inbox_dir(root)))


def file_card_event(board: str, task_id: str, home: str, event_id: int, headline: str, detail: str) -> str:
    """One agent-inbox item for one card event, plus its line in :data:`RECORD_FILENAME`; -> the item id. The
    board's event id is the item's fault key, and the inbox is shared by every gateway of the fleet: an event that has
    an item, open or resolved, is never sent again. The text is the same from every gateway, so two that send it at the
    same moment still make one item. Raises when either write failed or there is no inbox library. Blocking."""
    found = _inbox()
    if found is None:
        raise LookupError("no agent inbox library")
    lib, inbox = found
    fault = lib.stamp_key(f"card-event-{board}-{event_id}")
    text = f"{headline}\n{detail}\n-# fault={fault}\n-# family=gateway:card-event"
    item = inbox.get(lib.item_id(INBOX_PRODUCER, lib.family_key(text)))
    if item is None:
        item = inbox.record(INBOX_PRODUCER, "warn", text)
        append_record({"at": round(time.time(), 3), "session_key": home, "channel": None, "cards": [task_id],
                       "wake_kind": "kanban", "wake_name": None, "board": board, "event_id": event_id})
    return item["id"]


def file_channel_item(dead_id: str, session_key: str, *, now: Optional[float] = None) -> Optional[str]:
    """One agent-inbox item for ``dead_id`` per UTC day (the dated fault key folds repeats)."""
    found = _inbox()
    if found is None:
        logger.warning("dead-home wake: no agent inbox library; channel %s item not filed", dead_id)
        return None
    lib, inbox = found
    cards = open_cards_for_channel(dead_id)
    text = channel_item_text(dead_id, session_key, cards, fault=lib.stamp_key(
        f"dead-channel-{dead_id}-{time.strftime('%Y%m%d', time.gmtime(time.time() if now is None else now))}"))
    item = inbox.record(INBOX_PRODUCER, "warn", text)
    logger.warning("dead-home wake: agent inbox item %s for channel %s (%d open cards)",
                   item.get("id"), dead_id, len(cards))
    return item.get("id")
