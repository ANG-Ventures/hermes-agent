"""Resend claimed delivery-ledger rows: one queue per chat, chats side by side.

``ChatResends`` keeps the rows each chat is owed. A chat's *line* is the one task that sends them, oldest first,
so a blocked send holds its own chat only. A new reply waits until its chat's older rows are settled
(``older_replies_first``), for ``LINE_DEADLINE_SECONDS`` at most. Then it goes first, and the rows it went past stay
queued until it is out. A line that has run for that long makes room for the other chats and starts again later.
"""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from gateway.config import Platform
from gateway.inbound_reply_context import record_replayed_cron, recording_cron_delivery
from gateway.relay.obligation_replay import (
    record_delivered, relay_refused_before_sending, resolve_obligation_adapter, send_relay_obligation)

if TYPE_CHECKING:  # never at import: gateway.platforms imports this module while it is being imported itself
    from gateway.platforms._shared import SendProgress

logger = logging.getLogger("gateway.run")

# Resends in flight per bot. The key is (platform, profile), so an adapter and its replacement, which share the
# bot's token and its flood limits, share the count. A split reply sends its parts one after another inside its
# one slot, so this caps open requests; the request rate is at most this over the platform's round trip. It is
# also the most replies one crash can show twice.
MAX_CONCURRENT_RESENDS = 2
# For one send (from the start of its request, where the adapter tells it: ``request_starts``), for a line to start its
# last send, for a new reply to wait, and for the rows it went past to wait for it. Longer than one request may take
# on its own (Telegram gives up after 30 s, Matrix after 45 s), with room for a long split reply.
LINE_DEADLINE_SECONDS = 120.0
_FAILED_KEPT = 256  # failed tries whose parts are remembered
_UNWIND_SECONDS = 5.0  # how long a cancelled send may take to end
_HELD = "resend held back"  # an ordinary error to the ledger, so the retry timer owns the row
_CUT_OFF = "connection lost during the resend"  # the same, for a request that an adapter still in use lost

TEARDOWN = "adapter teardown"  # the cancel message of ``BasePlatformAdapter.cancel_background_tasks``

_OWED = "_owed"  # set on a claimed row by ChatResends.add

Bot = tuple[str, str]
Chat = tuple[str, str, str, str]


class AttemptNotSaved(Exception):
    """The store did not take the attempt, so its request was not made: the row goes back unspent."""


def chat_key(platform: Any, profile: Optional[str], chat_id: Any, thread_id: Any) -> Chat:
    """A thread or topic is its own conversation: replies in one wait only for each other."""
    return str(getattr(platform, "value", platform)), profile or "default", str(chat_id), str(thread_id or "")


def without_send_key(metadata: Any) -> Any:
    """For a text that is not the reply: posted under the reply's key, it would stand for the reply's first part."""
    return {k: v for k, v in metadata.items() if k != "send_key"} if isinstance(metadata, dict) else metadata


def keep_failed(runner: Any, obligation_id: str, result: Any) -> None:
    """Keep what a failed try says of its parts, for the next try of the same reply in this process."""
    raw = getattr(result, "raw_response", None)
    if runner is not None and isinstance(raw, dict) and (raw.get("undelivered_chunks") or raw.get("send_key")):
        kept = runner.__dict__.setdefault("_failed_sends", {})
        kept[obligation_id] = raw
        while len(kept) > _FAILED_KEPT:
            del kept[next(iter(kept))]


async def send_again(adapter: Any, row: dict, marker: str, metadata: Optional[dict], failed: dict) -> Any:
    """Send the parts of a reply that its last try (``keep_failed``) did not get confirmed. Where the platform posts a
    ``send_key`` once, a part that had arrived is not shown again, so until ``once_until`` no marker is needed."""
    from gateway.platforms._shared import note_send, request_starts
    from gateway.platforms.base import SendResult
    key = {name: failed[name] for name in ("send_key", "once_until") if name in failed}
    if key:
        metadata = {**(metadata or {}), "send_key": key["send_key"]}
    result = None
    if failed.get("undelivered_chunks"):
        if adapter.send_path_degraded:  # as its ``send()`` does: nothing is asked, so no attempt is spent
            note_send(waiting=True)
            return SendResult(success=False, error="send_path_degraded", retryable=True)
        await request_starts()
        result = await adapter._resume_partial_send(
            row["chat_id"], SendResult(success=False, raw_response=failed), reply_to=None, metadata=metadata)
    if result is None:
        once = time.monotonic() < key.get("once_until", 0)
        result = await adapter.send(
            chat_id=row["chat_id"], content=("" if once else marker) + row["content"], metadata=metadata)
    if not result.success:
        result.raw_response = {**(result.raw_response or {}), **key}
    return result


@dataclass(eq=False)
class Owed:
    """One claimed row. ``settled`` is True once it was delivered, False once it went back to the ledger."""
    row: dict
    settled: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    @property
    def key(self) -> Chat:
        return chat_key(self.row["platform"], self.row.get("profile"), self.row["chat_id"], self.row.get("thread_id"))

    def settle(self, delivered: bool) -> None:
        if not self.settled.done():
            self.settled.set_result(delivered)


def chat_resends(runner) -> "ChatResends":
    return runner.__dict__.setdefault("_chat_resends", ChatResends(runner))


@asynccontextmanager
async def older_replies_first(runner, key: Chat, obligation_id: str):
    """Around a new reply's send: waits for the chat's older ones. Free when nothing is being resent."""
    resends = getattr(runner, "__dict__", {}).get("_chat_resends")
    if resends is None:
        yield
        return
    try:
        await resends.older_first(key, obligation_id)
    except asyncio.CancelledError as cut:
        if TEARDOWN in cut.args:  # never sent, and its sender dies with the old adapter. A user's /stop is not this.
            await runner._release_runtime_claim_quiet(obligation_id, "failed to hold back reply %s", error=_HELD)
            if not resends._closed:
                await runner._arm_flood_timers_quiet()
        raise
    try:
        yield
    finally:
        resends.new_reply_ended(obligation_id)


async def close_resends(runner) -> None:
    if (resends := runner.__dict__.get("_chat_resends")) is not None:
        await resends.close()


class ChatResends:
    def __init__(self, runner):
        self.runner = runner
        self.owed: dict[Chat, list[Owed]] = {}
        self.lines: dict[Chat, asyncio.Task] = {}
        self._passes: dict[Bot, asyncio.Lock] = {}
        self._pass_tasks: set[asyncio.Task] = set()
        self._refunded: set[str] = set()  # last attempts given back once after a hung send
        self._waiters: dict[Chat, list[float]] = {}  # when each new reply stops waiting for its chat's older ones
        self._going_first: dict[str, tuple[Chat, asyncio.TimerHandle]] = {}  # new replies being sent; older ones wait
        self._closed = False
        self._moved = asyncio.Event()
        # By session key: the wait for what a stopped chat was owed at boot (``session_settlement_recovery``).
        self.stopped_chats: dict[str, asyncio.Task] = {}
        # Failed rows that only a reconnect or the next boot sends, while their adapter is up: neither may ever come.
        self.left_over: set[str] = set()

    def moved(self) -> asyncio.Event:
        """Set when a pass ends, rows are queued or a row settles. Take it before reading the ledger."""
        return self._moved

    def _wake(self) -> None:
        self._moved.set()
        self._moved = asyncio.Event()

    async def run_pass(self, bot: Bot, claim: Callable[[], Awaitable[int]]) -> int:
        """Run one claiming pass of ``bot`` after the ones before it, so rows join their chats in claim order.
        It is its own task: a cancelled caller (/stop, a retired adapter) takes no other chat's rows with it."""
        async def in_turn() -> int:
            async with self._passes.setdefault(bot, asyncio.Lock()):
                try:
                    async with asyncio.timeout(LINE_DEADLINE_SECONDS):  # a hung store must not hold the next pass
                        return 0 if self._closed else await claim()
                except TimeoutError:
                    logger.warning("a %s redelivery pass hung; its rows wait for the next one", bot[0])
                    return 0
                finally:
                    self._wake()
        task = asyncio.create_task(in_turn(), name="resend-pass:{}:{}".format(*bot))
        return await asyncio.shield(self.runner._track_task_in(self._pass_tasks, task))

    def add(self, rows: list[dict]) -> list[Owed]:
        """Own these claimed rows from here on. ``fill`` starts them; so does a new reply in their chat."""
        for row in rows:
            self.left_over.discard(row["obligation_id"])
            if _OWED not in row:
                row[_OWED] = owed = Owed(row)
                self.owed.setdefault(owed.key, []).append(owed)
        self._wake()
        return [row[_OWED] for row in rows]

    def fill(self, bot: Bot) -> None:
        """Start waiting chats of ``bot``, longest waiting first, up to the bound."""
        free = MAX_CONCURRENT_RESENDS - sum(key[:2] == bot for key in self.lines)
        waiting = [key for key in self.owed if key[:2] == bot and key not in self.lines and not self._gives_way(key)]
        for key in waiting[:max(free, 0)]:
            self._start(key)

    async def older_first(self, key: Chat, obligation_id: str) -> None:
        """Wait until every row the chat was owed before now is settled, or this reply has waited for one deadline
        and goes first. It starts the chat's line even with every slot taken: a new reply must not wait for other
        chats' blocked sends."""
        before, loop, waited = time.time(), asyncio.get_running_loop(), False
        until = loop.time() + LINE_DEADLINE_SECONDS
        waiters = self._waiters.setdefault(key, [])
        waiters.append(until)
        try:
            while not self._closed:
                # Asked again after every wait: a running pass may hold rows of this chat that are not queued yet.
                claiming = self._passes.get(key[:2])
                if claiming is not None and claiming.locked():
                    with suppress(TimeoutError):
                        async with asyncio.timeout_at(until), claiming:
                            pass
                older = [o.settled for o in self.owed.get(key, ()) if o.row["created_at"] < before]
                if not older:
                    break
                waited = True
                if key not in self.lines:
                    if loop.time() + LINE_DEADLINE_SECONDS / 2 >= until:
                        break
                    if not self._gives_way(key):
                        self._start(key)
                # A running line ends by itself when this reply has waited long enough.
                line = self.lines.get(key)
                await asyncio.wait([line, *older] if line else older, return_when=asyncio.FIRST_COMPLETED,
                                   timeout=None if line else until - loop.time())
            if waited:  # a row that a timer or a reconnect brings back now does not go past it
                self._going_first[obligation_id] = key, loop.call_later(
                    LINE_DEADLINE_SECONDS, self.new_reply_ended, obligation_id)
        finally:
            waiters.remove(until)
            if not waiters:
                self._waiters.pop(key, None)
            self.fill(key[:2])

    def new_reply_ended(self, obligation_id: str) -> None:
        """A new reply is out, stopped, or has taken too long: the rows it went past may go."""
        if (went := self._going_first.pop(obligation_id, None)) is not None:
            key, timer = went
            timer.cancel()
            self.fill(key[:2])

    def _gives_way(self, key: Chat) -> bool:
        """No resend of the chat may start: a new reply is going first, or would before the send is over."""
        return (any(chat == key for chat, _timer in self._going_first.values())
                or asyncio.get_running_loop().time() + LINE_DEADLINE_SECONDS / 2 >= self._waited_until(key))

    def _waited_until(self, key: Chat) -> float:
        """When the first new reply of the chat stops waiting. No resend starts in the last half of its wait: it
        might be cut in the middle of a healthy request."""
        return min(self._waiters.get(key, ()), default=math.inf)

    async def close(self) -> None:
        """Gateway stop: end every pass and send, wait for them, and give every unsent row back."""
        self._closed = True
        tasks = [*self._pass_tasks, *self.lines.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_UNWIND_SECONDS)
        for key in list(self.owed):
            await self._park(key)

    def _start(self, key: Chat) -> None:
        if key not in self.lines and not self._closed:
            line = self.lines[key] = asyncio.create_task(self._line(key), name="resend:{}:{}".format(*key[:2]))
            background = getattr(self.runner, "_background_tasks", None)
            if background is not None:  # scale-to-zero reads this set: a gateway that still owes replies is busy
                self.runner._track_task_in(background, line)

    async def _line(self, key: Chat) -> None:
        clock, refused = asyncio.get_running_loop().time, False
        until = clock() + LINE_DEADLINE_SECONDS
        try:
            while rows := self.owed.get(key):
                owed = min(rows, key=lambda o: o.row["created_at"])
                delivered = await self._resend(owed) if clock() < until and not self._gives_way(key) else None
                if delivered is None:
                    self.owed[key] = self.owed.pop(key)  # behind the other waiting chats
                    break
                rows.remove(owed)
                owed.settle(delivered)
                self._wake()
                refused |= not delivered
                if refused and not rows:
                    refused = False
                    await self.runner._arm_flood_timers_quiet()
            else:
                self.owed.pop(key, None)
            if refused:
                await self.runner._arm_flood_timers_quiet()
        except Exception:
            logger.exception("resending to one %s chat failed; its rows go back to the ledger", key[0])
            await self._park(key)
        finally:
            self.lines.pop(key, None)
            if not self._closed:
                self.fill(key[:2])

    async def _park(self, key: Chat) -> None:
        """Give the chat's unsettled rows back without spending an attempt (the ledger skips the settled ones)
        and arm their timer. One thread hop, which a cancel cannot cut short."""
        from gateway.delivery_ledger import MAX_ATTEMPTS, is_reconnect_only, release_runtime_claim
        parked = self.owed.pop(key, [])

        def release() -> None:
            for row in (owed.row for owed in parked):
                error = row.get("last_error") or _HELD
                # A reconnect-only error has no timer. It stays only on a last attempt, which timers leave to a boot.
                if is_reconnect_only(error) and row["attempts"] < MAX_ATTEMPTS:
                    error = _HELD
                try:
                    release_runtime_claim(row["obligation_id"], error)
                except Exception:
                    logger.warning("obligation %s: held resend not released", row["obligation_id"], exc_info=True)
        try:
            await asyncio.to_thread(release)
        finally:
            for owed in parked:
                owed.settle(False)
            self._wake()
        if not self._closed:
            await self.runner._arm_flood_timers_quiet()

    async def _resend(self, owed: Owed, cut_by=None) -> Optional[bool]:
        """True: delivered. False: not, and the ledger knows why. None: no request was made; the row stays queued.
        ``cut_by`` is the adapter whose teardown ended the send before this one."""
        from gateway.delivery_ledger import MAX_ATTEMPTS, is_flood_error, is_reconnect_only
        from gateway.platforms._shared import SendProgress
        row, runner = owed.row, self.runner
        adapter = await resolve_obligation_adapter(runner, row)
        if adapter is None:
            return False
        if adapter is cut_by:
            raise RuntimeError("the adapter is being torn down")
        relay = getattr(adapter, "platform", None) is Platform.RELAY and row["platform"] != "relay"
        clock = asyncio.get_running_loop().time
        progress = SendProgress(clock(), partial(self._spend, row["obligation_id"]))
        send = asyncio.create_task(self._send(adapter, row, relay, progress), name="resend-send")
        # Only the adapter that sends may cut the send: a replaced one's teardown must not.
        if isinstance(tasks := getattr(adapter, "_background_tasks", None), set):
            runner._track_task_in(tasks, send)
        try:
            # A new reply that has waited long enough cuts the send too.
            while not send.done() and (left := min(
                    progress.at + LINE_DEADLINE_SECONDS, self._waited_until(owed.key)) - clock()) > 0:
                await asyncio.wait({send}, timeout=left)
        except asyncio.CancelledError:
            await self._cut(send)
            if _succeeded(send):  # the platform answered as the gateway stopped
                await record_delivered(row["obligation_id"])
            raise
        if not send.done():
            await self._cut(send)
            if not _succeeded(send):
                if progress.waiting:  # nothing was sent, so no attempt is spent, however often this happens
                    return None
                oid, error = row["obligation_id"], str(row.get("last_error") or "")
                if row["attempts"] < MAX_ATTEMPTS or oid in self._refunded:
                    await self._refused(row, "resend timed out")
                    return False
                # It may never have started (not every adapter says), and a spent last attempt is never sent again:
                # refund it, once. A flood row keeps its timer; any other goes at the next reconnect or boot.
                self._refunded.add(oid)
                await runner._release_runtime_claim_quiet(
                    oid, "failed to refund resend %s", error=error if is_flood_error(error) else "send_path_degraded")
                if not is_flood_error(error) and not adapter.send_path_degraded:
                    self.left_over.add(oid)
                return False
        if send.cancelled():
            row["needs_marker"] = True  # the platform may have accepted the cut one
            return await self._resend(owed, cut_by=adapter)
        if isinstance(failure := send.exception(), AttemptNotSaved):
            raise failure
        if failure is not None:
            logger.warning("obligation %s: redelivery send raised: %s", row["obligation_id"], failure)
        result = None if failure else send.result()
        if relay and result is None and not failure:
            self.left_over.add(row["obligation_id"])
            return False  # deferred before sending; the claim's attempt was refunded
        if getattr(result, "success", False):
            await record_delivered(row["obligation_id"])
            logger.info("Redelivered recovered final response to %s:%s (obligation %s, attempt %d)",
                        row["platform"], row["chat_id"], row["obligation_id"], row["attempts"])
            return True
        keep_failed(runner, row["obligation_id"], result)
        error = str(getattr(result, "error", "") or "send failed")
        # ``waiting``: an adapter published before its send path is proven refused without a request. Its healthy edge
        # claims the row again, and the last attempt must still be there then.
        if relay_refused_before_sending(adapter, row, result) or (progress.waiting and is_reconnect_only(error)):
            await runner._release_runtime_claim_quiet(
                row["obligation_id"], "failed to refund unsent obligation %s", error=error)
        else:
            if is_reconnect_only(error) and not adapter.send_path_degraded:
                # One lost request on an adapter that stays in use (Discord's client reconnects by itself): no
                # reconnect pass follows, so a timer retries. The last attempt is left to a reconnect or a boot.
                if row["attempts"] < MAX_ATTEMPTS - 1:
                    error = _CUT_OFF
                else:
                    self.left_over.add(row["obligation_id"])
            await self._refused(row, error, error_kind=getattr(result, "error_kind", None),
                                retry_after=getattr(result, "retry_after", None))
        return False

    async def _send(self, adapter, row: dict, relay: bool, progress: "SendProgress") -> Any:
        from gateway.delivery_ledger import RECOVERED_MARKER
        from gateway.platforms._shared import request_starts, send_progress
        item = (row.get("routing_metadata") or {}).get("attachment")
        send_progress.set(progress)  # this task's own context
        if item or getattr(adapter, "tells_request_start", False) is not True:
            await request_starts()
            send_progress.set(None)  # a file that falls back to ``send()`` is not back to "nothing sent"
        marker = row.get("marker", RECOVERED_MARKER) if row.get("needs_marker") else ""
        content, send_file = marker + row["content"], None
        metadata = {"thread_id": row["thread_id"]} if row.get("thread_id") else None
        if item:
            from gateway.platforms.base import _media_failure_text
            from gateway.platforms.base_attachment_ledger import attachment_name, attachment_resend
            send_file = await attachment_resend(self.runner, adapter, row, item, marker)
            content = _media_failure_text("file", attachment_name(item))  # said when the file is gone
        if relay:
            send = send_relay_obligation(self.runner, adapter, row, content, metadata, send_file)
        elif send_file is not None:
            send = send_file(metadata)
        elif failed := self.runner.__dict__.get("_failed_sends", {}).get(row["obligation_id"]):  # a cut try reads it again
            send = send_again(adapter, row, marker, metadata, failed)
        else:
            send = adapter.send(chat_id=row["chat_id"], content=content, metadata=metadata)
        if (row.get("session_key") or "").startswith("cron:"):
            send = recording_cron_delivery(send, partial(record_replayed_cron, row))
        return await send

    @staticmethod
    async def _spend(obligation_id: str) -> None:
        from gateway.delivery_ledger import spend_claim
        try:
            await asyncio.to_thread(spend_claim, obligation_id)
        except Exception as exc:
            raise AttemptNotSaved(obligation_id) from exc

    @staticmethod
    async def _cut(send: asyncio.Task) -> None:
        send.cancel()
        await asyncio.wait({send}, timeout=_UNWIND_SECONDS)

    @staticmethod
    async def _refused(row: dict, error: str, **typed) -> None:
        from gateway.delivery_ledger import mark_failed
        try:
            await asyncio.to_thread(mark_failed, row["obligation_id"], error, **typed)
        except Exception:
            logger.debug("delivery ledger update failed", exc_info=True)


def _succeeded(send: asyncio.Task) -> bool:
    return (send.done() and not send.cancelled() and send.exception() is None
            and bool(getattr(send.result(), "success", False)))
