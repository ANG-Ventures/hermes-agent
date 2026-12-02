"""Card lifecycle lines bound for a subscriber chat go to the agent inbox, not the chat (t_827efc7b).

Ace, 2026-12-01 22:46 (Discord 1577576721337819136): #apollo is a conversation. The notifier posted
``🛑 [default] Kanban t_x review requested changes/BLOCK ...`` there for cards homed in ANOTHER session
(t_92d0fd72, t_09df9eb7, t_9c1f1ff7 ...: home session 20261111_224326_f1a10ee6, Daemonarchy). The card was
created from the #apollo chat, so it carries a ``notify+wake`` subscriber row on #apollo, and
``kanban_home_route.route_lifecycle_line`` returns ``Route(None)`` (the subscriber's chat) for every kind
that is not a lifecycle-channel receipt: changes_requested above all (e.g. msg 1577571704417288245,
gateway.log 22:26:44 ``boomerang-wake t_9c1f1ff7 ... row=changes_requested path=notifier``).

A line that would post to a subscriber chat and whose kind is a card lifecycle notice (not an ask of a
person) is recorded instead as ONE fleet agent-inbox item per card (``<fleet root>/scripts/lib/
agent_inbox.py``), naming the card's owning session, and acked to the card: an open card owns its item,
so it never escalates on age; the inbox resolves it once the card is done (owner-done rule). The wake leg of
the subscription is unchanged. ``blocked`` and ``block_loop_detected`` are asks of a person and still post.

Kill switch: ``kanban.lifecycle_inbox: false``. Any failure to record falls back to the chat post (a
notice is never lost, the same rule as ``kanban_notify_suppress.record_suppressed``).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PRODUCER = "kanban-lifecycle"
# Lifecycle notices: news about a card, not a decision a person owes. A send-back (changes_requested, incl.
# the close-gate "landed · close on" line) is the incident case.
INBOX_KINDS = frozenset({
    "changes_requested", "completed", "review_requested", "status",
    "stalled", "crashed", "timed_out", "gave_up",
})


def parse_enabled(kcfg: Any) -> bool:
    """``kanban.lifecycle_inbox`` (default on). Only an explicit false/off/0/no turns it off."""
    raw = kcfg.get("lifecycle_inbox", True) if isinstance(kcfg, dict) else True
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "off", "no")
    return raw is not False


def resolve_enabled() -> bool:
    try:
        from hermes_cli.config import load_config_readonly

        kcfg = (load_config_readonly() or {}).get("kanban") or {}
    except Exception:
        kcfg = {}
    return parse_enabled(kcfg)


def wants_inbox(kind: Any, route_target: Any, enabled: bool) -> bool:
    """True when the line would go to the subscriber's chat (``route_target`` None) and is a lifecycle notice."""
    return bool(enabled) and route_target is None and str(kind or "") in INBOX_KINDS


def render(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str, stamp_key) -> str:
    """The inbox text. First line is fixed per card (the item key); the fault stamp makes it one item per card."""
    sid = str(session_id or "").strip() or "none"
    return (f"kanban lifecycle notice for {task_id} (owning session {sid})\n{line}\n"
            f"-# kind={kind} event={event_id} session={sid}\n"
            f"-# fault={stamp_key('kanban.' + task_id)}\n-# family=kanban:lifecycle")


def record(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str,
           root: Optional[Path] = None) -> Optional[str]:
    """Record the line as the card's agent-inbox item, acked to the card. -> item id, or None (post as before).
    Blocking; worker thread only. Never raises."""
    try:
        from cron.fork_ext.alerts_audience_gate import _fleet_root, _load_lib

        if root is None:
            from hermes_constants import get_hermes_home

            root = _fleet_root(Path(get_hermes_home()))
        lib = _load_lib(Path(root)) if root is not None else None
        if lib is None:
            logger.warning("kanban lifecycle-inbox: no agent inbox library; %s %s posts to the chat", kind, task_id)
            return None
        inbox = lib.Inbox(lib.inbox_dir(Path(root)))
        item = inbox.record(PRODUCER, "info", render(task_id, session_id, kind, event_id, line, lib.stamp_key))
        iid = item.get("id")
        if not iid:
            return None
        if item.get("state") != "acked" or item.get("owner") != task_id:
            inbox.ack(iid, task_id, note=f"owning session {str(session_id or '').strip() or 'none'}")
        logger.info("kanban lifecycle-inbox: %s event %s for %s -> agent inbox item %s (session %s), no chat post",
                    kind, event_id, task_id, iid, session_id or "none")
        return iid
    except Exception as exc:
        logger.warning("kanban lifecycle-inbox: could not record %s for %s, posting to the chat: %r",
                       kind, task_id, exc)
        return None
