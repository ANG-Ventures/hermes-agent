"""What a draining gateway answers to a message it does not run."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from agent.i18n import t
from gateway.platforms.base import EphemeralReply

logger = logging.getLogger(__name__)


def drain_notice(runner: Any, event: Any, key: str) -> Optional[EphemeralReply]:
    """The ``gateway.busy.<key>`` notice for a person; nothing for an internal turn.

    Ephemeral (with no auto-delete) because it is no turn's answer: in the delivery ledger it would read
    as one, and the next boot would clear ``resume_pending`` of the turn the drain cut."""
    if getattr(event, "internal", False):
        return None
    return EphemeralReply(t(f"gateway.busy.{key}", action=runner._status_action_gerund()), ttl_seconds=0)


@dataclass
class _Kept:
    """What one process keeps for ``gateway_restart_notification: false`` chats (``kept``)."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one spool write or load at a time, in arrival order
    owed: bool = False  # something was kept in a drain and no replay has been started for it
    queued: set[str] = field(default_factory=set)  # spool files this process has already queued
    since: dict[str, float] = field(default_factory=dict)  # route -> time of its first message kept in this drain
    before: dict[str, int] = field(default_factory=dict)  # route -> older messages spooled after ``since``
    told: set[tuple] = field(default_factory=set)  # chats that got ``MISSED``


MISSED = "I missed your message while restarting, please send it again"


def kept(runner: Any) -> _Kept:
    return runner.__dict__.setdefault("_kept_messages", _Kept())


def restart_notices_off(runner: Any, source: Any) -> bool:
    """True when the chat's platform sets ``gateway_restart_notification: false`` (a served profile's own
    entry first, as the shutdown notices read it): a planned restart says nothing there, replies included.
    What still speaks: the notice of a restart nobody planned, and the old reply to a message that could
    not be kept."""
    platform = getattr(source, "platform", None)
    if platform is None:
        return False
    profile_cfg = (getattr(runner, "_profile_configs", None) or {}).get(getattr(source, "profile", None))
    platform_cfg = profile_cfg.platforms.get(platform) if profile_cfg is not None else None
    if platform_cfg is None:
        return not runner._restart_notification_allowed(platform)
    return not platform_cfg.gateway_restart_notification


def _may_answer_a_prompt(route: str) -> bool:
    """An approval or a clarify waits in this chat, so its next message may be the answer. The next process
    could only hand that to the model as a bare "yes": it is never kept."""
    from approval.clarify_gateway import has_pending
    from approval.gate import has_blocking_approval
    return has_blocking_approval(route) or has_pending(route)


def queues_in_drain(runner: Any, event: Any, route: str, mode: str) -> bool:
    """``_queue_during_drain_enabled``, except that a possible answer (above) is refused, not queued as text."""
    if not runner._queue_during_drain_enabled(mode):
        return False
    return (getattr(event, "internal", False) or not restart_notices_off(runner, event.source)
            or not _may_answer_a_prompt(route))


async def carry_silently(runner: Any, event: Any, route: str) -> bool:
    """With restart notices off, keep a person's message for the next process instead of answering it with a
    drain notice. False when the caller must answer as usual: notices on, an internal turn, a possible answer
    to a waiting prompt, or a message that could not be stored (silence would then lose it)."""
    from gateway.session_ingress import executing_admission
    if getattr(event, "internal", False) or not restart_notices_off(runner, event.source):
        return False
    if executing_admission.get():
        # Its FIFO row settles with this reply, and the replay would be refused as already admitted.
        return False
    if _may_answer_a_prompt(route):
        return False
    state = kept(runner)
    async with state.lock:
        began = time.time()
        if not await runner._preserve_followup_across_restart(route, event, None, kept=True):
            return False
        state.owed = True
        if getattr(event, "_hermes_kept_ts", None) is None:
            state.since.setdefault(route, began)
    replay_carried(runner)  # the restart may have been called off during the write
    return True


def park_during_start(runner: Any, event: Any) -> None:
    """Queue inbound until the start is done. It waits in memory: with restart notices off it is stored too, so
    that the next process answers it if this one dies first, and only then is nobody told that it waits.
    Not awaited: the chat would count as busy meanwhile, and its next message would get a busy reply."""
    runner._queue_startup_restore_event(event)
    if restart_notices_off(runner, event.source):
        event._hermes_storing = runner._retain_background_task(asyncio.create_task(_store_or_tell(runner, event)))


async def _store_or_tell(runner: Any, event: Any) -> None:
    route, state = runner._session_key_for_source(event.source), kept(runner)
    async with state.lock:
        if not await runner._authorize_source_prepared(event.source):
            return  # a stranger: never stored, and refused once the queue drains
        event._hermes_kept_ts = time.time()
        if not _may_answer_a_prompt(route) and await runner._preserve_followup_across_restart(
                route, event, None, kept=True):
            event._hermes_restart_followup_path = event._hermes_spooled_as
            state.queued.add(event._hermes_spooled_as)
            return
    runner._maybe_ack_startup_restore_queue(event.source)


def spool_time(runner: Any, route: Optional[str], event: Any, keep: bool) -> float:
    """The time a spooled message sorts by at the replay: when it was sent, not when it was written. A drain
    writes what a chat had queued BEFORE it only at the stop, after the messages kept meanwhile."""
    now, state = time.time(), kept(runner)
    if keep:
        event._hermes_sent_in_drain = True
        return getattr(event, "_hermes_kept_ts", None) or now  # a replay the next drain caught keeps its place
    since = state.since.get(route or "")
    if since is None or getattr(event, "_hermes_sent_in_drain", False):
        return now
    older = state.before[route or ""] = state.before.get(route or "", 0) + 1
    return since - 0.002 + min(older, 900) * 2e-6


async def load_kept(runner: Any) -> tuple[list[dict], int]:
    """``take_followups`` without the files this process has already queued. A person's stale message on a
    platform with restart notices off comes back too, marked ``_missed``."""
    from gateway.fork_ext.restart_followups import restored_admission, take_followups
    from gateway.session import SessionSource

    def missed(record: dict) -> bool:
        if (record.get("event") or {}).get("internal") or restored_admission(record).get("is_bot"):
            return False
        return restart_notices_off(runner, SessionSource.from_dict(record["source"]))

    state = kept(runner)
    async with state.lock:
        records, stale = await asyncio.to_thread(take_followups, missed=missed)
        records = [r for r in records if r["_spool_path"] not in state.queued]
        state.queued.update(r["_spool_path"] for r in records)
        state.since.clear()
        state.before.clear()
    return records, stale


def mark_loaded(event: Any, record: dict) -> None:
    event._hermes_restart_followup_path = record["_spool_path"]
    event._hermes_kept_ts = record.get("ts")
    if record.get("_missed"):
        event._hermes_missed = True
        event.internal = True  # nobody waits for a turn on it: it must not hold back the chat's own resume


async def hand_over(runner: Any, adapter: Any, event: Any) -> None:
    """The startup queue's next event: a message becomes a turn, a missed one its notice."""
    if (storing := getattr(event, "_hermes_storing", None)) is not None:
        await asyncio.wait({storing})  # its file must be known, or it would be left behind and answered again
    if getattr(event, "_hermes_missed", False):
        await tell_missed(runner, adapter, event)
    else:
        await adapter.handle_message(event)


async def tell_missed(runner: Any, adapter: Any, event: Any) -> None:
    """Tell the chat, once, that its message was too old to answer. The file is set aside only after that:
    a send that fails is tried again at the next boot."""
    from gateway.fork_ext.restart_followups import set_aside
    source, state = event.source, kept(runner)
    path, event._hermes_restart_followup_path = event._hermes_restart_followup_path, None  # not the queue's to delete
    chat = (source.platform, str(source.chat_id), getattr(source, "thread_id", None))
    if chat not in state.told:
        try:
            result = await adapter._send_with_retry(
                chat_id=source.chat_id, content=MISSED, metadata=runner._thread_metadata_for_source(source))
            error = None if result.success else (result.error or "refused")
        except Exception as exc:  # health: allow BLE001 -- any adapter's send failure means the same: not told
            error = type(exc).__name__
        if error is not None:
            logger.warning("Missed-message notice not delivered (%s); it is tried again at the next boot", error)
            return
        state.told.add(chat)
    await asyncio.to_thread(set_aside, path, ".stale")


def planned_notice_muted(runner: Any, source: Any, session_key: str, verdict: Any) -> bool:
    """A restart we requested is not a page: no "Restarted at" line in an act-now channel (t_75a91ccc), nor on
    a platform with restart notices off. An UNPLANNED one still posts."""
    if not verdict.planned or source is None:
        return False
    from gateway.response_filters import lifecycle_notice_muted
    from gateway.warning_notifications import effective_user_config
    if not (restart_notices_off(runner, source)
            or lifecycle_notice_muted(source.platform, source.chat_id, effective_user_config())):
        return False
    logger.info("PHASE=restart_notice_muted key=%s by=%s page_channel=%s",
                session_key, verdict.planned_by or "-", source.chat_id)
    return True


def replay_carried(runner: Any) -> None:
    """Answer what ``carry_silently`` kept, as soon as this process accepts work again: nobody was told to
    wait, and the next boot may be days away. Called wherever a block ends; a no-op while another one holds."""
    state = kept(runner)
    if not state.owed or runner._draining or runner._external_drain_active or runner._stop_task is not None:
        return
    state.owed = False

    async def _replay() -> None:
        await runner._load_restart_followups()
        if not runner._startup_restore_in_progress:  # else the start's own release of the queue answers it
            runner._schedule_startup_restore_queue_drain()

    runner._retain_background_task(asyncio.create_task(_replay()))
