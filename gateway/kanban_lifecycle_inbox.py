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
so it never escalates on age; the inbox resolves it once the card is done (owner-done rule). ``blocked`` and
``block_loop_detected`` are asks of a person and still post.

Faults (``crashed``, ``timed_out``, ``gave_up``, ``stalled``) are recorded at sev ``warn`` under their own
per-card fault key and NOT acked: if the owning session does not resolve the item, the inbox tick's own age
escalation sends one #alerts line (Ace: notices to the inbox, failures to #alerts). That is chosen over paging
directly because a crash the woken owner retries within the hour is not a page; the inbox clock is the
existing, deduped path for "nobody handled it".

Only a line that WOULD be posted now, on a subscription whose wake leg fires for the event, takes the inbox
route: the wake is what reaches the subscriber's session. A notify-only subscription (or a wake sent as notify
under load) posts as before, since the chat line is its only delivery; a wake-only subscription posts nothing
and keeps its wake. If the wake is refused, the held lines post to the chat after all (Prism P1 8b42022bd988).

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
NOTICE_KINDS = frozenset({"changes_requested", "completed", "review_requested", "status"})
# Failures: recorded unacked at warn so the inbox's age escalation pages #alerts if nobody handles them.
FAULT_KINDS = frozenset({"stalled", "crashed", "timed_out", "gave_up"})
INBOX_KINDS = NOTICE_KINDS | FAULT_KINDS


def parse_enabled(kcfg: Any) -> bool:
    """``kanban.lifecycle_inbox`` (default on). Only an explicit false/off/0/no turns it off."""
    raw = kcfg.get("lifecycle_inbox", True) if isinstance(kcfg, dict) else True
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "off", "no")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw != 0  # an unquoted YAML ``0`` (Prism P2 27e77bd1d876)
    return raw is not False


def resolve_enabled(profile_home: Optional[Any] = None) -> bool:
    """``profile_home``: read THAT profile's config. A multiplexing gateway serves several profiles from one
    notifier, so each subscription's owner sets its own switch (Prism P1 cbb21280e244; same rule as
    ``kanban_notify_suppress.resolve_config``). ``None`` = the current scope's home."""
    try:
        from hermes_cli.config import load_config_readonly

        if profile_home is not None:
            from hermes_constants import reset_hermes_home_override, set_hermes_home_override

            token = set_hermes_home_override(str(profile_home))
            try:
                kcfg = (load_config_readonly() or {}).get("kanban") or {}
            finally:
                reset_hermes_home_override(token)
        else:
            kcfg = (load_config_readonly() or {}).get("kanban") or {}
    except Exception:
        kcfg = {}
    return parse_enabled(kcfg)


def wants_inbox(kind: Any, route_target: Any, enabled: bool, wakes: bool = True) -> bool:
    """True when the line would go to the subscriber's chat (``route_target`` None), is a lifecycle notice or
    fault, and the subscription's wake leg fires for it (``wakes``). Without a wake the post is the delivery."""
    return bool(enabled) and bool(wakes) and route_target is None and str(kind or "") in INBOX_KINDS


def render(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str, stamp_key) -> str:
    """The inbox text. First line is fixed per card (the item key); the fault stamp makes it one item per card."""
    sid = str(session_id or "").strip() or "none"
    fault = kind in FAULT_KINDS
    head = "kanban worker fault" if fault else "kanban lifecycle notice"
    key = f"kanban.{task_id}.fault" if fault else f"kanban.{task_id}"
    return (f"{head} for {task_id} (owning session {sid})\n{line}\n"
            f"-# kind={kind} event={event_id} session={sid}\n"
            f"-# fault={stamp_key(key)}\n-# family=kanban:lifecycle")


def record(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str,
           root: Optional[Path] = None) -> Optional[str]:
    """Record the line as the card's agent-inbox item. A notice is acked to the card; a fault stays unacked at
    warn so it escalates on age. -> item id, or None (post as before). Blocking; worker thread only. Never raises."""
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
        fault = kind in FAULT_KINDS
        item = inbox.record(PRODUCER, "warn" if fault else "info",
                            render(task_id, session_id, kind, event_id, line, lib.stamp_key))
        iid = item.get("id")
        if not iid:
            return None
        if not fault and (item.get("state") != "acked" or item.get("owner") != task_id):
            inbox.ack(iid, task_id, note=f"owning session {str(session_id or '').strip() or 'none'}")
        logger.info("kanban lifecycle-inbox: %s event %s for %s -> agent inbox item %s (session %s, %s), no chat post",
                    kind, event_id, task_id, iid, session_id or "none", "unacked warn" if fault else "acked")
        return iid
    except Exception as exc:
        logger.warning("kanban lifecycle-inbox: could not record %s for %s, posting to the chat: %r",
                       kind, task_id, exc)
        return None
