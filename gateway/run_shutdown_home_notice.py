"""Home-channel half of the shutdown notice for GatewayRunner.

Split out of ``gateway/run_shutdown.py``; bound onto ``GatewayRunner`` via ``GatewayShutdownMixin``.
The broadcast is the one lifecycle message nobody asked for, so it is the one that must stay quiet when
a stop is not an outage (a ``--replace`` takeover) and when stops repeat in a loop, and the one that owes
a "Gateway online" on the next boot once it was delivered.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from typing import Optional

from gateway.config import Platform
from gateway.relay.holder_switch import connects_elsewhere

logger = logging.getLogger("gateway.run")

# Outcome of this stop's home-channel broadcast, read by ``_stop_persist_exit_state``.
HOME_NOTICE_SENT = "sent"
HOME_NOTICE_MUTED = "muted"
# Withheld by a quiet drain. Not MUTED: a running task's own notice still goes to a home chat.
HOME_NOTICE_QUIET = "quiet"

# Bound for ALL shutdown notices of one stop, active chats and home channels together. The drain waits for
# them and the watchdog's budget runs meanwhile: 24 chats one after the other took 11 s of 50 s (t_47b12167).
NOTICE_BATCH_S = 3.0


async def _send_at_once(chats: dict[tuple, list], notified: set) -> None:
    """Send to every chat at once; return when all are settled or ``NOTICE_BATCH_S`` is over.

    ``chats`` maps a delivery key to the chat's notices, tried in order until one puts the key in
    ``notified``. A chat still sending at the bound is cancelled and logged: the drain does not wait for it.
    """
    async def _one_chat(key, notices):
        for notice in notices:
            if key in notified:
                return
            await notice()

    tasks = {asyncio.create_task(_one_chat(key, notices)): key for key, notices in chats.items()}
    if not tasks:
        return
    try:
        done, late = await asyncio.wait(tasks, timeout=NOTICE_BATCH_S)
    finally:
        for task in tasks:
            task.cancel()  # no-op for a finished one; never awaited, an adapter may hold on to its cancel
    for task in late:
        platform, chat_id, thread_id = tasks[task]
        logger.warning("Shutdown notice dropped, still sending after %.1fs: %s:%s thread=%s",
                       NOTICE_BATCH_S, platform, chat_id, thread_id)
    for task in done:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("Shutdown notice to %s:%s failed: %s", *tasks[task][:2], error)


def home_told_goodbye(runner) -> Optional[bool]:
    """This stop's outcome as ``gateway.restart_notice.home_online_notice_owed`` takes it."""
    outcome = getattr(runner, "_home_shutdown_notice", None)
    return None if outcome is None else outcome == HOME_NOTICE_SENT


def settle_home_online_notice_debt(runner) -> None:
    """Make the next boot's "Gateway online" match this stop's "shutting down".

    A home chat told the gateway is going down is owed the matching "back online", whatever stopped
    it: a supervisor restart (``systemctl restart``, launchd, Docker) sets no restart flag and the CLI
    stamps nothing, so the next boot stayed silent after a delivered goodbye. A broadcast withheld by
    the loop cap or a quiet drain owes nothing, and drops a marker the CLI already stamped, so the stop
    is quiet on both ends.
    """
    from gateway.restart_notice import planned_restart_marker_path, write_planned_restart_marker
    told = home_told_goodbye(runner)
    if told is False:
        # Best-effort like the write: an undeletable marker costs one extra notice, never the stop.
        try:
            planned_restart_marker_path().unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not drop the planned-restart marker after a quiet stop", exc_info=True)
    elif told and not runner._restart_requested:
        write_planned_restart_marker(home_told=True, quiet_homes=runner._homes_kept_quiet)
    if told and getattr(runner, "_home_notice_loop_checked", False):
        # The loop cap counts goodbyes users saw, not stops that tried (a cycle with no adapter up).
        from gateway import restart_loop_guard as rlg
        rlg.record_notice_delivered()
    runner._home_notice_loop_checked = False


class _ThroughHolder:
    """``send`` to a chat of *platform* through *relay*, the adapter that is the link to the platform's holder."""

    def __init__(self, relay, platform) -> None:
        self._relay, self._platform = relay, platform

    async def send(self, chat_id: str, content: str, metadata=None):
        return await self._relay.send_for_platform(self._platform, chat_id, content, metadata=metadata)


class GatewayHomeShutdownNoticeMixin:
    """Broadcast "shutting down" to every served profile's home channel, loop- and takeover-aware."""

    # Set by the signal handler when SIGTERM is a planned ``--replace`` takeover (gateway/run_bootstrap.py).
    _planned_takeover_shutdown: bool = False
    _home_shutdown_notice: Optional[str] = None
    _homes_kept_quiet: tuple = ()  # homes a quiet drain told nothing while another home got a task's notice
    _home_notice_loop_checked: bool = False  # this stop was linked into the notice chain

    def _home_shutdown_notice_muted_by_loop(self) -> bool:
        """Record this broadcast in the persisted notice chain; True once the chain is a loop.

        A supervisor that keeps killing the gateway (a stuck post-update helper, two services fighting
        over one home) otherwise posts one notice per cycle into the home chat, thousands overnight. The
        chain and its limits are the restart-loop breaker's (``gateway.restart_loop_guard``)."""
        from gateway import restart_loop_guard as rlg
        max_restarts, window, max_gap = self._restart_loop_guard_config()
        self._home_notice_loop_checked = True
        return rlg.notice_loop_tripped(max_restarts, window, max_gap_seconds=max_gap)

    def _home_shutdown_broadcast_skip_reason(self) -> Optional[str]:
        """Why this stop sends no home-channel notice, or None to broadcast."""
        if self._restart_requested and self._restart_command_source is not None:
            return "in-chat restart"
        if self._planned_takeover_shutdown:
            # Another gateway is taking this home over: the service never went away.
            return "planned --replace takeover"
        # A quiet drain (routine fleet auto-update) suppresses ONLY the home-channel broadcast; per-session
        # pings stay. Current-epoch marker only; a failing check fails toward the louder behaviour.
        from gateway.run_shutdown import _log_suppressed
        with _log_suppressed(logging.DEBUG, "drain_notification_suppressed check failed: %s"):
            from gateway.drain_control import drain_notification_suppressed
            if drain_notification_suppressed():
                self._home_shutdown_notice = HOME_NOTICE_QUIET
                return "drain marker (suppress_notification=true)"
        with _log_suppressed(logging.DEBUG, "Lifecycle notice loop check failed: %s"):
            if self._home_shutdown_notice_muted_by_loop():
                self._home_shutdown_notice = HOME_NOTICE_MUTED
                return "restart loop (gateway.restart_loop_guard)"
        return None

    def _told_chat_key(self, platform_value: str, chat_id, thread_id, *, bot_profile: Optional[str]) -> tuple:
        """The conversation a notice landed in, so a task's notice and a configured home compare equal.

        ``bot_profile`` is the profile whose bot sends (``adapter._owner_profile``), not the session's: a
        routed DM runs under one profile and is answered by another's bot. A Telegram forum's General topic
        arrives as thread ``1`` and is sent to without a thread, like a home configured by chat id alone.
        """
        from gateway.run_shutdown import _delivery_target_key
        if platform_value == "telegram" and str(thread_id or "") in self._TELEGRAM_GENERAL_TOPIC_IDS:  # ty: ignore[unresolved-attribute]
            thread_id = None
        return _delivery_target_key(platform_value, chat_id, thread_id, profile=bot_profile)

    def _settle_active_session_notices(self, delivered: set) -> None:
        """A home chat the active-session pass told (a task was running there) is owed "online".

        Under a quiet drain only that home is: the others were told nothing, so they are recorded and the
        next boot leaves them alone. A loop-muted stop owes nothing, whatever a task's notice reached.
        """
        from gateway.run_notifications import _served_notice_target_key
        if self._home_shutdown_notice == HOME_NOTICE_MUTED:
            return
        told, untold = [], []
        for profile, platform, cfg in self._served_home_channel_configs():  # ty: ignore[missing-attribute]
            home = cfg.home_channel
            if home and home.chat_id:
                chat = self._told_chat_key(platform.value, home.chat_id, home.thread_id, bot_profile=profile)
                (told if chat in delivered else untold).append(
                    _served_notice_target_key(profile, platform.value, home.chat_id, home.thread_id))
        if not told:
            return
        if self._home_shutdown_notice == HOME_NOTICE_QUIET:
            self._homes_kept_quiet = tuple(untold)
        self._home_shutdown_notice = HOME_NOTICE_SENT

    async def _send_shutdown_notices(
        self, chats: dict[tuple, list], notified: set, delivered: set, *, home_skip_reason: Optional[str]
    ) -> None:
        """Send the queued active-session notices and the home broadcast, all chats at once.

        ``delivered`` holds the chats that really got an active-session notice (``_told_chat_key``): a home
        among them is owed "online" like one the broadcast reaches.
        """
        self._queue_home_channel_notices(chats, notified, skip_reason=home_skip_reason)
        await _send_at_once(chats, notified)
        self._settle_active_session_notices(delivered)

    def _queue_home_channel_notices(
        self, chats: dict[tuple, list], notified: set, *, skip_reason: Optional[str]
    ) -> None:
        """Queue the notice for EVERY served profile's home channel, through that profile's OWN bot.

        Appended to ``chats`` behind the chat's active-session notices, so a home chat that one of them
        reached (its key is in ``notified``) gets no second one. ``self.adapters`` and
        ``self.config`` are the launch profile's alone, so iterating them left the secondaries' channels
        silent (#118233). ``list(...)`` snapshots the adapter maps: adapter.send() can hit a fatal path
        (_handle_fatal) that pops the adapter -> "dictionary changed size during iteration".
        """
        from gateway.run import _async_profile_runtime_scope
        from gateway.response_filters import lifecycle_notice_muted
        from gateway.run_shutdown import _delivery_target_key
        from gateway.warning_notifications import effective_user_config, present_notification

        if skip_reason is not None:
            logger.info("Home-channel shutdown broadcast suppressed: %s", skip_reason)
            return
        profile_adapters = getattr(self, "_profile_adapters", None) or {}
        for profile, platform, platform_cfg in list(self._served_home_channel_configs()):  # ty: ignore[missing-attribute]
            home = platform_cfg.home_channel
            if not home or not home.chat_id:
                continue
            adapter = (self.adapters if profile is None else profile_adapters.get(profile) or {}).get(platform)  # ty: ignore[missing-attribute]
            if adapter is None and profile is None and connects_elsewhere(platform_cfg):
                # A holder has this platform's connection: its home is told through the link to it. No adapter
                # of the platform's own is here, and the stop said nothing, nor the next start "online".
                relay = self.adapters.get(Platform.RELAY)  # ty: ignore[missing-attribute]
                adapter = _ThroughHolder(relay, platform) if relay is not None else None
            if adapter is None or not self._notice_allowed(platform, "home channel", platform_cfg):  # ty: ignore[missing-attribute]
                continue
            dedup_key = _delivery_target_key(platform.value, home.chat_id, home.thread_id, profile=profile)
            try:
                metadata = self._thread_metadata_for_target(platform, home.chat_id, home.thread_id, adapter=adapter)  # ty: ignore[missing-attribute]
            except Exception as e:  # health: allow BLE001 -- moved verbatim from run_shutdown.py: one bad home channel never blocks the rest of shutdown
                logger.debug(
                    "Failed to send shutdown notification to home channel %s:%s: %s", platform.value, home.chat_id, e,
                )
                continue

            async def _send_home(adapter=adapter, home=home, platform=platform, metadata=metadata,
                                 dedup_key=dedup_key):
                if await self._send_shutdown_notice(  # ty: ignore[missing-attribute]
                    adapter, str(home.chat_id), self._shutdown_notice_text(active=False),  # ty: ignore[missing-attribute]
                    "home channel", platform.value, metadata=metadata,
                ):
                    notified.add(dedup_key)
                    self._home_shutdown_notice = HOME_NOTICE_SENT

            # present_notification reads the ACTIVE profile's display settings: bind the served one's.
            profile_home = (getattr(self, "_served_profile_homes", None) or {}).get(profile) if profile else None

            async def _notice(profile_home=profile_home, send=_send_home, platform=platform, home=home):
                async with _async_profile_runtime_scope(profile_home) if profile_home else nullcontext():
                    if lifecycle_notice_muted(platform, home.chat_id, effective_user_config()):  # page channel (fork)
                        logger.info("Shutdown notice not posted to page channel %s:%s (home)", platform.value, home.chat_id)
                        return
                    await present_notification(send, platform=platform, chat_id=home.chat_id,
                                               thread_id=getattr(home, "thread_id", None))
            chats.setdefault(dedup_key, []).append(_notice)
