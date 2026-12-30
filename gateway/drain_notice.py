"""What a draining gateway answers to a message it does not run."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from agent.i18n import t
from gateway.platforms.base import EphemeralReply


def drain_notice(runner: Any, event: Any, key: str) -> Optional[EphemeralReply]:
    """The ``gateway.busy.<key>`` notice for a person; nothing for an internal turn.

    Ephemeral (with no auto-delete) because it is no turn's answer: in the delivery ledger it would read
    as one, and the next boot would clear ``resume_pending`` of the turn the drain cut."""
    if getattr(event, "internal", False):
        return None
    return EphemeralReply(t(f"gateway.busy.{key}", action=runner._status_action_gerund()), ttl_seconds=0)


def restart_notices_off(runner: Any, source: Any) -> bool:
    """True when the chat's platform sets ``gateway_restart_notification: false`` (a served profile's own
    entry first, as the shutdown notices read it): a restart says nothing there, replies included."""
    platform = getattr(source, "platform", None)
    if platform is None:
        return False
    profile_cfg = (getattr(runner, "_profile_configs", None) or {}).get(getattr(source, "profile", None))
    platform_cfg = profile_cfg.platforms.get(platform) if profile_cfg is not None else None
    if platform_cfg is None:
        return not runner._restart_notification_allowed(platform)
    return not platform_cfg.gateway_restart_notification


async def carry_silently(runner: Any, event: Any, route: str) -> bool:
    """With restart notices off, keep a person's message for the next process instead of answering it with a
    drain notice. False when the caller must answer as usual: notices on, an internal turn, or a message that
    could not be stored (silence would then lose it)."""
    from gateway.session_ingress import executing_admission
    if getattr(event, "internal", False) or not restart_notices_off(runner, event.source):
        return False
    if executing_admission.get():
        # Its FIFO row settles with this reply, and the replay would be refused as already admitted.
        return False
    if not await runner._preserve_followup_across_restart(route, event, None):
        return False
    runner._carried_silently = True
    return True


def replay_carried(runner: Any) -> None:
    """The restart was called off: answer what ``carry_silently`` kept now. Nobody was told to wait, and the
    next boot may be days away. While the boot's own replay still runs, its records wait for that boot."""
    if not runner.__dict__.pop("_carried_silently", False):
        return
    if runner._startup_restore_in_progress or runner._startup_restore_queue:
        return

    async def _replay() -> None:
        await runner._load_restart_followups()
        runner._schedule_startup_restore_queue_drain()

    runner._retain_background_task(asyncio.create_task(_replay()))
