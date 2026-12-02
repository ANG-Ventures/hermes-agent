"""A lifecycle notice for a card the subscriber chat does not own goes to the agent inbox (t_16b4b185).

Ace, 2026-12-01 22:46 (Discord 1577576721337819136), option A. Cards homed in session
20261111_224326_f1a10ee6 (#alerts) carry a ``notify+wake`` subscriber row on #apollo, so their send-backs
posted in #apollo, a chat that does not own them. The row is written by hermes-home's
``scripts/kanban-notify-route-sweep.py`` (cron 134d2db8b625), which moves every live #alerts sub to #apollo.

Rule, applied at the notifier's post site only: when the card's home session resolves to a chat and the
subscriber chat is NOT that chat, a notice (``changes_requested``, ``completed``, ``review_requested``,
``status``) is recorded as one agent-inbox item per card naming the owning session, acked to the card, and is
not posted. A fault (``crashed``, ``timed_out``, ``gave_up``, ``stalled``) is recorded at ``warn`` and left
unacked, so the inbox's own age escalation pages if nobody handles it. ``blocked`` and
``block_loop_detected`` always post. Nothing else about the event changes: the wake, the cursor and the
unsubscribe run exactly as for a delivered post.

A card the subscriber chat owns, or a card with no resolvable home chat, posts as before.

Kill switch: ``kanban.lifecycle_inbox: false``, read from the subscription's notifier profile. A failed
record returns None and the line posts as before (a notice is never lost).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

PRODUCER = "kanban-lifecycle"
NOTICE_KINDS = frozenset({"changes_requested", "completed", "review_requested", "status"})
FAULT_KINDS = frozenset({"stalled", "crashed", "timed_out", "gave_up"})
INBOX_KINDS = NOTICE_KINDS | FAULT_KINDS
_ENABLED_TTL_S = 60.0
_enabled_cache: dict[str, tuple[float, bool]] = {}


def foreign_card(kind: Any, home_res: Any, sub: dict) -> bool:
    """True when ``kind`` is a notice/fault and the card's home chat is known and is not the sub's chat.
    Pure. A card with no owning session, an unknown/chatless session or a failed lookup is never foreign."""
    if str(kind or "") not in INBOX_KINDS:
        return False
    target = getattr(home_res, "target", None)
    if target is None:
        return False
    from gateway import kanban_home_route as _hr

    return not _hr.same_chat(target, sub.get("platform"), sub.get("chat_id"), sub.get("session_id"))


def parse_enabled(kcfg: Any) -> bool:
    """``kanban.lifecycle_inbox`` (default on). Only an explicit false/off/0/no turns it off."""
    raw = kcfg.get("lifecycle_inbox", True) if isinstance(kcfg, dict) else True
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "off", "no")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw != 0
    return raw is not False


def resolve_enabled(profile: Optional[str] = None, multiplex: bool = False) -> bool:
    """The switch for the subscription's profile. A multiplexing gateway reads THAT profile's config;
    otherwise the process home. Cached 60 s. Unreadable config = on (the default)."""
    name = (profile or "").strip() or "default"
    key = f"{name}|{int(bool(multiplex))}"
    hit = _enabled_cache.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _ENABLED_TTL_S:
        return hit[1]
    try:
        from hermes_cli.config import load_config_readonly

        if multiplex:
            from hermes_cli.profiles import get_profile_dir
            from hermes_constants import reset_hermes_home_override, set_hermes_home_override

            token = set_hermes_home_override(str(get_profile_dir(name)))
            try:
                kcfg = (load_config_readonly() or {}).get("kanban") or {}
            finally:
                reset_hermes_home_override(token)
        else:
            kcfg = (load_config_readonly() or {}).get("kanban") or {}
    except Exception:
        kcfg = {}
    on = parse_enabled(kcfg)
    _enabled_cache[key] = (now, on)
    return on


def render(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str, stamp_key) -> str:
    """Inbox text. The first line and the fault stamp are fixed per card, so it stays one item per card."""
    sid = str(session_id or "").strip() or "none"
    fault = kind in FAULT_KINDS
    head = "kanban worker fault" if fault else "kanban lifecycle notice"
    key = f"kanban.{task_id}.fault" if fault else f"kanban.{task_id}"
    return (f"{head} for {task_id} (owning session {sid})\n{line}\n"
            f"-# kind={kind} event={event_id} session={sid}\n"
            f"-# fault={stamp_key(key)}\n-# family=kanban:lifecycle")


def record(task_id: str, session_id: Optional[str], kind: str, event_id: Any, line: str,
           profile: Optional[str] = None, multiplex: bool = False,
           root: Optional[Path] = None) -> Optional[str]:
    """Record the line as the card's agent-inbox item when the switch is on. -> item id, or None (post
    as before). Blocking; worker thread only. Never raises."""
    try:
        if not resolve_enabled(profile, multiplex):
            return None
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
        logger.info("kanban lifecycle-inbox: %s event %s for %s -> agent inbox item %s (owning session %s, %s); "
                    "not posted to the subscriber chat", kind, event_id, task_id, iid, session_id or "none",
                    "unacked warn" if fault else "acked")
        return iid
    except Exception as exc:
        logger.warning("kanban lifecycle-inbox: could not record %s for %s, posting to the chat: %r",
                       kind, task_id, exc)
        return None
