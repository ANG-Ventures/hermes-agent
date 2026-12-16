"""A card's home change moves its chat subscription with it (t_5b6e3fc2).

Ruling (Apollo, 2026-12-15 16:30 PT): ``update --session`` / ``rehome`` move the
card's notify subscription to the new home's chat, and every chat that loses the
card gets ONE line naming the new home. An old home that later acts on the card
with ``--operator`` gets the same pointer in its tool output.

Measured on t_2bdb4c16: a 13:58 ``update --session`` moved ``tasks.session_id``
to the #bookkeeping session but left the only subscription on the Vcna thread,
so the Vcna session never heard the 15:00/15:13 handbacks it was waiting on.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

HOME_MOVED = "home_moved"


def chat_label(target: Any, row: Optional[dict]) -> str:
    """How a pointer line names the new home chat."""
    try:
        origin = json.loads((row or {}).get("origin_json") or "{}")
    except (TypeError, ValueError):
        origin = {}
    name = str((origin if isinstance(origin, dict) else {}).get("chat_name") or "").strip()
    chat = str(target.thread_id or target.chat_id)
    ref = f"<#{chat}>" if target.platform == "discord" else f"{target.platform}:{chat}"
    return f"{name} ({ref})" if name else ref


def pointer_line(task_id: str, label: str) -> str:
    return f"card {task_id} is now handled in {label}"


def send_pointer(sub: dict, line: str) -> tuple[bool, str]:
    """Post ``line`` to the chat a sub row names. Best effort: never raises."""
    chat, thread = str(sub["chat_id"]), str(sub.get("thread_id") or "")
    target = f"{sub['platform']}:{chat}" + (f":{thread}" if thread and thread != chat else "")
    try:
        from tools.send_message_tool import send_message_tool

        res = json.loads(send_message_tool({"action": "send", "target": target, "message": line}))
    except Exception as exc:  # a missing pointer must never fail the re-home
        return False, f"{type(exc).__name__}: {exc}"
    if isinstance(res, dict) and res.get("error"):
        return False, str(res["error"])[:200]
    return True, ""


def _same_chat(sub: dict, target: Any) -> bool:
    from gateway.kanban_home_route import same_chat

    return same_chat(target, sub.get("platform"), sub.get("chat_id"), sub.get("session_id"))


def finish_move(
    conn: sqlite3.Connection, task_id: str, *, prev_session: Optional[str], sid: str,
    target: Any, row: Optional[dict], before: Iterable[dict],
    send: Optional[Callable[[dict, str], tuple[bool, str]]] = None,
) -> dict:
    """After the new home's chat is subscribed: drop every chat the card left,
    post each one pointer line, and record ``home_moved``. Returns the payload."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_notify as kbn

    send = send or send_pointer
    label = chat_label(target, row)
    line = pointer_line(task_id, label)
    left = [dict(s) for s in before if not _same_chat(dict(s), target)]
    with kb.write_txn(conn, allow_nested=True):
        kbn._drop_notify_subs(conn, left)  # noqa: SLF001 - same-package helper
    pointers = []
    for sub in left:
        ok, err = send(sub, line)
        if not ok:
            logger.warning("kanban: %s home pointer to %s:%s not sent: %s",
                           task_id, sub["platform"], sub["chat_id"], err)
        pointers.append({"platform": sub["platform"], "chat_id": sub["chat_id"],
                         "thread_id": sub.get("thread_id") or "", "sent": ok,
                         **({"error": err} if err else {})})
    payload = {
        "previous_session": prev_session, "session_id": sid,
        "to": {"platform": target.platform, "chat_id": target.chat_id,
               "thread_id": target.thread_id or ""},
        "to_label": label, "pointers": pointers,
    }
    with kb.write_txn(conn, allow_nested=True):
        kb._append_event(conn, task_id, HOME_MOVED, payload)  # noqa: SLF001
    return payload


def old_home_pointer(
    conn: sqlite3.Connection, task_id: str, session_ids: Iterable[str],
) -> Optional[str]:
    """The pointer line for a session the card has moved away from, else None."""
    ids = {s for s in session_ids if s}
    if not ids:
        return None
    home = conn.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if home is None or (home[0] or "") in ids:
        return None
    moves = []
    for ev in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC",
        (task_id, HOME_MOVED),
    ):
        try:
            p = json.loads(ev[0] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(p, dict):
            moves.append(p)
    if not any(p.get("previous_session") in ids for p in moves):
        return None
    latest = moves[0]  # the label of the CURRENT home, not of the move this session lost
    return pointer_line(task_id, str(latest.get("to_label") or latest.get("session_id")))
