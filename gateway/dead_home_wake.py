"""A wake into a session whose home Discord channel is DELETED runs no turn (t_9aadce69).

Measured 12-06: 411 replies in the default gateway's delivery ledger were written by sessions homed
to deleted channels (send error ``Unknown Channel (deleted; cached 404 10003)``); one such channel
took ~80 full model turns a day (7 d: 571 turns, ~$488), every reply undeliverable.

The Discord adapter's ``handle_message`` is the one boundary every internal producer passes
(kanban notifier / owner-wake / boomerang, control-socket wakes, goal/loop, watchers). There, an
internal event whose chat or thread is in the 10003 negative cache is diverted:

* no turn runs;
* ONE line goes to the fleet #alerts channel naming the dead-homed session, the channel and the card
  (or the wake kind, for a wake with no card), at most once per card per ``WINDOW_S``; repeats in
  the window are logged and counted in the ledger (``held``), never dropped silently;
* ONE agent-inbox item per dead channel per window lists the open cards still pointing at it
  (home session or notify sub) so the operator can re-home or close them;
* if the #alerts line cannot be posted the wake is left un-accepted, so its sender retries.

Kill switch: ``GATEWAY_DEAD_HOME_WAKE=run`` in the gateway env restores the turn.
"""

from __future__ import annotations

import asyncio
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
LEDGER_FILENAME = "dead_home_wakes.json"
WINDOW_S = 24 * 3600
INBOX_PRODUCER = "gateway-dead-home-wake"
_OPEN_EXCLUDED = ("done", "archived", "cancelled")
_CARD_LIST_CAP = 40

_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get(KILL_SWITCH_ENV, "").strip().lower() != "run"


def dead_home_of(source: Any, is_dead) -> Optional[str]:
    """The source's thread or chat id when the 10003 cache holds it, else None."""
    for cid in (getattr(source, "session_id", None), getattr(source, "chat_id", None)):
        cid = str(cid or "").strip()
        if cid and is_dead(cid):
            return cid
    return None


def _ledger_path() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()) / "gateway" / LEDGER_FILENAME


def _load() -> dict:
    try:
        data = json.loads(_ledger_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("wakes", {})
            data.setdefault("channels", {})
            return data
    except (OSError, ValueError):
        pass
    return {"wakes": {}, "channels": {}}


def _save(data: dict) -> None:
    path = _ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # best effort: the in-memory decision still stands for this wake
        logger.warning("dead-home wake: ledger %s not written (%s)", path, exc)


def _prune(table: dict, now: float) -> None:
    for k in [k for k, v in table.items() if now - float((v or {}).get("at") or 0) >= 7 * WINDOW_S]:
        table.pop(k, None)


def _claim(table_name: str, key: str, now: float, **extra) -> bool:
    """True when ``key`` has no stamp inside the window (and stamps it); else counts a hold."""
    with _lock:
        data = _load()
        table = data[table_name]
        _prune(table, now)
        row = table.get(key)
        if row and now - float(row.get("at") or 0) < WINDOW_S:
            row["held"] = int(row.get("held") or 0) + 1
            row["last_held_at"] = now
            _save(data)
            return False
        table[key] = {"at": now, "held": 0, **extra}
        _save(data)
        return True


def _unclaim(table_name: str, key: str) -> None:
    with _lock:
        data = _load()
        data[table_name].pop(key, None)
        _save(data)


def wake_key(event: Any, dead_id: str) -> Tuple[str, Optional[str]]:
    meta = getattr(event, "metadata", None) or {}
    card = str(meta.get("card_id") or "").strip() or None
    if card:
        return card, card
    kind = getattr(event, "wake_kind", None) or "internal"
    name = meta.get("wake_name") or ""
    return f"{dead_id}|{kind}|{name}", None


def notice_line(session_key: str, dead_id: str, event: Any, card: Optional[str]) -> str:
    meta = getattr(event, "metadata", None) or {}
    what = " ".join(str(v) for v in (getattr(event, "wake_kind", None) or "internal",
                                      meta.get("wake_sub"), meta.get("wake_name")) if v)
    subject = f"card `{card}`" if card else "no card"
    return (f"⚠️ wake not run: session `{session_key}` is homed to deleted Discord channel {dead_id} "
            f"({subject}, {what}); its reply could reach no one. Re-home or close the card; "
            f"further wakes for it are held for 24 h (counted in gateway/{LEDGER_FILENAME}).")


async def divert(adapter: Any, event: Any, dead_id: str, session_key: str) -> None:
    """Run no turn for ``event``; post the #alerts line (once per card per window) and file the
    channel's inbox item. Sets ``event._gateway_accepted`` True unless the #alerts post failed."""
    now = time.time()
    key, card = wake_key(event, dead_id)
    if not await asyncio.to_thread(_claim, "wakes", key, now, channel=dead_id, session_key=session_key):
        logger.info("dead-home wake held: %s (channel %s deleted, key %s already reported in 24 h)",
                    session_key, dead_id, key)
        event._gateway_accepted = True
        return
    from gateway.kanban_watchers import _needs_input_channels

    alerts = _needs_input_channels()[0]
    line = notice_line(session_key, dead_id, event, card)
    try:
        result = await adapter.send(alerts, line)
        ok = bool(getattr(result, "success", False))
        err = getattr(result, "error", None)
    except Exception as exc:  # noqa: BLE001 - the wake must stay retryable
        ok, err = False, repr(exc)
    if not ok:
        await asyncio.to_thread(_unclaim, "wakes", key)
        logger.warning("dead-home wake: #alerts line for %s (%s) not posted (%s); wake left for retry",
                       session_key, key, err)
        return
    event._gateway_accepted = True
    logger.warning("dead-home wake diverted: %s (channel %s deleted, key %s): no turn, #alerts line posted",
                   session_key, dead_id, key)
    if await asyncio.to_thread(_claim, "channels", dead_id, now, session_key=session_key):
        try:
            await asyncio.to_thread(file_channel_item, dead_id, session_key, card)
        except Exception as exc:  # noqa: BLE001 - inbox is best effort
            logger.warning("dead-home wake: inbox item for channel %s not filed: %r", dead_id, exc)


def open_cards_for_channel(dead_id: str, *, kanban_db: Optional[Path] = None,
                           state_db: Optional[Path] = None) -> List[Tuple[str, str, str]]:
    """``(id, status, title)`` of open cards whose home session lives in ``dead_id`` or that hold a
    notify sub on it. Read-only; an unreadable store contributes nothing."""
    from hermes_constants import get_hermes_home

    home = Path(get_hermes_home())
    sids: List[str] = []
    try:
        sc = sqlite3.connect((state_db or home / "state.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            sids = [r[0] for r in sc.execute(
                "select id from sessions where source='discord' and (chat_id=? or thread_id=?)", (dead_id, dead_id))]
        finally:
            sc.close()
    except sqlite3.Error as exc:
        logger.debug("dead-home wake: state.db unreadable (%s)", exc)
    try:
        if kanban_db is None:
            from hermes_cli.kanban_db import kanban_db_path

            kanban_db = kanban_db_path()
        kc = sqlite3.connect(Path(kanban_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except (sqlite3.Error, OSError) as exc:
        logger.debug("dead-home wake: kanban.db unreadable (%s)", exc)
        return []
    try:
        excl = ",".join("?" * len(_OPEN_EXCLUDED))
        sid_q = f"t.session_id in ({','.join('?' * len(sids))})" if sids else "0"
        rows = kc.execute(
            f"select distinct t.id, t.status, coalesce(t.title,'') from tasks t "
            f"where t.status not in ({excl}) and ({sid_q} or t.id in ("
            f"select task_id from kanban_notify_subs where platform='discord' and (chat_id=? or thread_id=?))) "
            f"order by t.id",
            (*_OPEN_EXCLUDED, *sids, dead_id, dead_id)).fetchall()
    except sqlite3.Error as exc:
        logger.debug("dead-home wake: kanban query failed (%s)", exc)
        rows = []
    finally:
        kc.close()
    return [(str(a), str(b), str(c)) for a, b, c in rows]


def channel_item_text(dead_id: str, session_key: str, cards: List[Tuple[str, str, str]],
                      fault: Optional[str] = None) -> str:
    shown = "\n".join(f"- `{tid}` {status}: {title[:100]}" for tid, status, title in cards[:_CARD_LIST_CAP])
    if len(cards) > _CARD_LIST_CAP:
        shown += f"\n- +{len(cards) - _CARD_LIST_CAP} more"
    body = shown or "- (no open card found; the wakes come from a watcher, goal or control caller)"
    return (f"gateway: Discord channel {dead_id} is deleted, but wakes still target session {session_key}\n"
            f"Its wakes now run no turn and post one #alerts line per card a day. {len(cards)} open card(s) "
            f"still point at it; re-home (`hermes kanban rehome <id> --session <sid>`) or close each:\n{body}\n"
            f"-# fault={fault or 'dead-channel-' + dead_id}\n-# family=gateway:dead-home-wake")


def file_channel_item(dead_id: str, session_key: str, card: Optional[str] = None) -> Optional[str]:
    """One agent-inbox item for ``dead_id`` (the fault key makes repeats the same item)."""
    from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib
    from hermes_constants import get_hermes_home

    root = _fleet_root(Path(get_hermes_home()))
    lib = _load_lib(root) if root is not None else None
    if lib is None:
        logger.warning("dead-home wake: no agent inbox library; channel %s item not filed", dead_id)
        return None
    cards = open_cards_for_channel(dead_id)
    text = channel_item_text(dead_id, session_key, cards, fault=lib.stamp_key(f"dead-channel-{dead_id}"))
    item = lib.Inbox(lib.inbox_dir(root)).record(INBOX_PRODUCER, "warn", text)
    logger.warning("dead-home wake: agent inbox item %s for channel %s (%d open cards)",
                   item.get("id"), dead_id, len(cards))
    return item.get("id")
