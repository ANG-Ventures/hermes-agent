"""``extra.keep_updates_until_answered``: what getUpdates returned is on disk before Telegram may forget it.

The adapter's side of ``gateway.update_files``: which updates are written, which are dispatched again after a kill,
and which of the adapter's buffers still hold one."""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

from gateway.platforms.event import MessageType
from gateway.update_files import OpenUpdate, UpdateFiles
from plugins.platforms.telegram.telegram_batching import resolve_routing

if TYPE_CHECKING:
    from telegram import Update  # ty: ignore[missing-module-member]  # python-telegram-bot is an extra

logger = logging.getLogger("plugins.platforms.telegram.adapter")

# How long a start waits until what a dead process left is in the gateway's queue, before it polls for new updates.
_LEFTOVERS_WAIT_S = 10.0


def _written(update: Update) -> Any:
    """The message someone wrote. ``effective_message`` of a button press is the bot's own."""
    return update.message or update.edited_message or update.channel_post or update.edited_channel_post


class TelegramUpdateFilesMixin:
    """``_update_files`` is None unless the switch is on, a gateway owns the adapter and it polls."""

    _update_files: Optional[UpdateFiles] = None
    _leftover_update_ids: frozenset[int] = frozenset()  # dispatched again after a kill

    async def _open_update_files(self: Any) -> None:
        """Right before the first poll: dispatch what a dead process left ahead of anything newer."""
        from telegram import Update  # ty: ignore[missing-module-member]
        from plugins.platforms.telegram.update_admission import _load_receipts
        runner = getattr(self, "gateway_runner", None)
        if runner is None or not self._coerce_bool_extra("keep_updates_until_answered", False):
            return
        app, bot_id = self._app, self._bot.id
        _load_receipts(self, bot_id)
        files = self._update_files = UpdateFiles(runner, self, self._update_receipt_dir, bot_id, self._held_update_files)
        fed: set[int] = set()
        for work, data, late in await files.leftovers():
            try:
                update = Update.de_json(data, self._bot)
                if late:
                    await files.too_late(work, self._leftover_event(update, told=True))
                    continue
            except Exception:  # health: allow BLE001 -- one bad file must not keep the bot offline
                await files.unusable(work)
                continue
            # Received while a gateway polled: only a command is too old to run, as after any other start.
            self._fetch_cutoffs[update.update_id] = time.time()
            fed.add(update.update_id)
            self._leftover_update_ids = frozenset(fed)
            await app.update_queue.put(update)
        if fed:
            # In the gateway's start queue before it looks for turns to resume: a chat with a waiting message is not
            # resumed, or the message would be answered twice.
            try:
                async with asyncio.timeout(_LEFTOVERS_WAIT_S):
                    await app.settle_fetched_updates()
                    await self._settle_delayed_inbound()
            except (TimeoutError, RuntimeError) as exc:
                logger.warning("[%s] Unanswered updates are still being dispatched (%s)", self.name, type(exc).__name__)

    async def _keep_fetched(self: Any, result: Any) -> None:
        """Called with each getUpdates answer before PTB sees it, so before the call that confirms it."""
        files = self._update_files
        if files is None or not isinstance(result, list):
            return
        try:
            await files.store([u for u in result if isinstance(u, dict) and isinstance(u.get("update_id"), int)
                               and self._may_keep(files.bot_id, u)])
        except Exception:  # health: allow BLE001 -- without the file it is main's delivery; a raise would stop polling
            logger.error("[%s] Fetched updates could not be kept on disk", self.name, exc_info=True)

    def _may_keep(self: Any, bot_id: int, update: dict) -> bool:
        key = f"{bot_id}:{update['update_id']}"
        if key in self._seen_update_ids or key in self._inflight_update_ids:
            return False  # a copy of one this bot has taken already
        # A one-time code typed for a vault card never touches the disk, nor does a late reply to such a card.
        message = update.get("message") or update.get("edited_message") or {}
        chat = str((message.get("chat") or {}).get("id"))
        replied_to = (chat, str((message.get("reply_to_message") or {}).get("message_id")))
        return not any(k[0] == chat for k in self._vault_code_replies()) and replied_to not in self._retired_vault_code_cards()

    def _held_update_files(self: Any) -> tuple[set[str], bool]:
        events = itertools.chain(self._pending_text_batches.values(), self._pending_photo_batches.values(),
                                 self._media_group_events.values(), self._held_inbound_events)
        held = {path for event in events for path in event._update_files}
        redispatch = self._held_inbound_redispatch_task
        moving = bool(getattr(self, "_committed_flush_tasks", None) or (redispatch is not None and not redispatch.done()))
        if self._update_files is not None and self._inflight_update_ids:
            bot_id = self._update_files.bot_id
            held |= {work.path for work in self._update_files.state.updates.values()
                     if work.key[0] == bot_id and f"{bot_id}:{work.key[1]}" in self._inflight_update_ids}
        return held, moving

    async def _claim_update_file(self: Any, update: Update) -> tuple[bool, bool]:
        """``(leftover, answered)`` of an update that is about to be dispatched. The file of a command or a button
        goes now: a process killed while it acts must not make the next one act again."""
        files = self._update_files
        work, leftover = files.dispatching(update.update_id) if files is not None else (None, False)
        if work is None:
            return False, False
        message = _written(update)
        if message is None or self._backlog_routes_as_command(message):
            await files.done(work)
            return leftover, False
        if leftover and await self._leftover_answered(files, work, update):
            await files.done(work)
            return True, True
        return leftover, False

    async def _leftover_answered(self: Any, files: UpdateFiles, work: OpenUpdate, update: Update) -> bool:
        try:
            event = self._leftover_event(update)
        except Exception:  # health: allow BLE001 -- nobody can tell, so it is offered
            logger.warning("[%s] No look for the answer to update %s", self.name, update.update_id, exc_info=True)
            return False
        return event is not None and await files.answered(work, event)

    def _leftover_event(self: Any, update: Update, *, told: bool = False) -> Any:
        """The event the update becomes, to know its chat. ``told``: None unless its sender expects an answer."""
        message = _written(update)
        if message is None or (told and (self._backlog_routes_as_command(message) or not self._should_process_message(message)
                                         or not self._is_user_authorized_from_message(message))):
            return None
        event = self._apply_telegram_group_observe_attribution(
            self._build_message_event(message, MessageType.TEXT, update_id=update.update_id))
        resolve_routing(self, event)
        return event
