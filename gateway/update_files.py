"""A message a platform has handed over stays on disk until it is answered.

Telegram counts an update as delivered at the next ``getUpdates`` call, long before the gateway has it in a
transcript. With ``platforms.telegram.extra.keep_updates_until_answered`` the adapter writes each fetched update
to a file of its own first (``UpdateFiles.store``). The file goes once its chat is idle again (``_sweep``), at once
for what must never run twice, or when the restart follow-up spool has taken the message over
(``drain_notice.stored_again``). What a killed process leaves is dispatched again by the next one
(``UpdateFiles.leftovers``), unless the transcript shows that the model took it up.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from gateway import drain_notice
from gateway.fork_ext import restart_followups as spool

logger = logging.getLogger(__name__)

_FOLDER = ("gateway", "unanswered_updates")
_NAME = re.compile(r"(\d{20})-(\d+)-(-?\d+)\.")  # time of the fetch in us, bot, update


@dataclass
class OpenUpdate(drain_notice._InWork):
    """One update on disk that this process fetched, or took over from a dead one."""

    path: str = ""
    key: tuple[int, int] = (0, 0)  # bot, update
    message_id: Optional[str] = None  # its own: an event that others were joined to has only the first one's
    leftover: bool = False  # a process that died had it
    dispatched: bool = False
    entering: int = 0  # calls that are handing it to the gateway now


class UpdateFiles:
    """The files of one bot. ``held()`` names those still in the adapter's own hands: ``(paths, moving)``, where
    ``moving`` says that events are between two of its buffers, so that one with no chat yet may be among them."""

    def __init__(self, runner: Any, adapter: Any, home: Path, bot_id: int,
                 held: Callable[[], tuple[set[str], bool]]) -> None:
        self.runner, self.adapter, self.bot_id, self.held = runner, adapter, bot_id, held
        self.directory = Path(home).joinpath(*_FOLDER)
        self.state = drain_notice.kept(runner)
        self.state.update_owners.add(self)

    def _find(self, update_id: int) -> Optional[OpenUpdate]:
        key = (self.bot_id, update_id)
        return next((w for w in (*self.state.updates.values(), *self.state.parked.values()) if w.key == key), None)

    # ---- writing ----

    async def store(self, updates: list[dict]) -> None:
        """All of *updates* are on disk when this returns. One that cannot be written is confirmed all the same,
        as without this store: a bot that stops reading helps nobody."""
        fresh: list[tuple[OpenUpdate, dict]] = []
        for update in updates:
            if self._find(update["update_id"]) is not None:
                continue
            self.state.last_ts = max(time.time(), self.state.last_ts + 2e-6)
            name = f"{int(self.state.last_ts * 1e6):020d}-{self.bot_id}-{update['update_id']}.json"
            fresh.append((self._open(str(self.directory / name), update["update_id"]), update))
        if not fresh:
            return
        failed = await asyncio.to_thread(self._write_all, fresh)
        for work in failed:
            self.state.updates.pop(work.path, None)
        if failed:
            logger.error("PHASE=update_not_kept count=%d of=%d: a process killed now loses them", len(failed), len(fresh))
        self._start_sweep()

    def _write_all(self, fresh: list[tuple[OpenUpdate, dict]]) -> list[OpenUpdate]:
        with contextlib.suppress(OSError):  # then every write below fails and says so
            self.directory.mkdir(parents=True, exist_ok=True)
            self.directory.chmod(0o700)  # message text
        return [work for work, update in fresh if spool._write(Path(work.path), update) is None]

    def _open(self, path: str, update_id: int, *, leftover: bool = False) -> OpenUpdate:
        work = OpenUpdate(None, self.adapter, set(), path=path, key=(self.bot_id, update_id), leftover=leftover)
        self.state.updates[path] = work
        return work

    # ---- the way of a message through the adapter ----

    def dispatching(self, update_id: int) -> tuple[Optional[OpenUpdate], bool]:
        """The update's file, and whether this is the first dispatch of one a dead process left."""
        work = self._find(update_id)
        if work is None:
            return None, False
        first, work.dispatched = not work.dispatched, True
        return work, first and work.leftover

    async def done(self, work: OpenUpdate) -> None:
        await forget(self.state, work.path)

    def failed(self, update_id: int) -> None:
        """Its preparation failed or was cancelled: nobody has the message. The next process tries again."""
        if (work := self._find(update_id)) is not None and work.event is None:
            _park(self.state, work.path)

    def attach(self, event: Any, update_id: Optional[int]) -> None:
        """*event* is made from that update: it carries the file's name through joins and queues."""
        work = self._find(update_id) if update_id is not None else None
        if work is not None:
            work.message_id = _message_id(event)
            event._update_files = (work.path,)
            event._maybe_answered = event._maybe_answered or work.leftover

    @contextlib.asynccontextmanager
    async def handing_over(self, event: Any):
        """Around the adapter's ``handle_message``: from here on the chat's lanes say whether it still waits."""
        works = [w for p in getattr(event, "_update_files", ()) if (w := self.state.updates.get(p)) is not None]
        if works and drain_notice._may_answer_a_prompt(self._route(event)):
            for work in works:  # the next process could only hand the model a bare "yes"
                await self.done(work)
            works = []
        for work in works:
            work.event, work.adapter, work.idle = event, self.adapter, False
            work.entering += 1
        try:
            if not self.runner._startup_restore_in_progress:  # else it is parked, and handed over again after the start
                await self._count_offer(event, [w for w in works if w.leftover])
            yield
        finally:
            for work in works:
                work.entering -= 1
                work.routes.add(self._route(event))  # after the intake: it can move an event to another topic

    async def _count_offer(self, event: Any, works: list[OpenUpdate]) -> None:
        """As in the spool: one that is handed over by ``MAX_OFFERS`` processes that all died may be what kills them."""
        for work in works:
            try:
                marked = await asyncio.to_thread(spool.mark_in_work, work.path, self.state.boot)
            except OSError:
                logger.warning("unanswered update %s could not be marked as in work", work.path, exc_info=True)
                continue
            self.state.updates.pop(work.path, None)
            event._update_files = tuple(marked if p == work.path else p for p in event._update_files)
            work.path = marked
            self.state.updates[marked] = work

    def _route(self, event: Any) -> str:
        """The chat's lane; "" when it cannot be told now: then the intake refuses the message and says so."""
        try:
            self.adapter._event_session_key(event)  # pins which bot received it, before any key
            return self.runner._session_key_for_source(event.source)
        except Exception:  # health: allow BLE001 -- the care of a file must not stop the message
            logger.debug("no session key for an update", exc_info=True)
            return ""

    # ---- the next process ----

    async def leftovers(self) -> list[tuple[OpenUpdate, dict, bool]]:
        """``(file, update, too_late)`` of what a dead process left of this bot, oldest first, and of what this one
        fetched for a connection that ended before the dispatch. ``too_late``: over the spool's age or offer limit."""
        taken = {p for p, w in (*self.state.updates.items(), *self.state.parked.items()) if w.dispatched or w.event}
        found = await asyncio.to_thread(self._load, taken | set(self.state.parked))
        out = []
        for path, update, late in found:
            work = self.state.updates.get(path) or self._open(path, update["update_id"], leftover=True)
            out.append((work, update, late))
        if any(w.leftover for w, _update, _late in out):
            logger.warning("PHASE=updates_offered_again count=%d too_late=%d: a process that died had not answered them",
                           len(out), sum(late for *_rest, late in out))
        self._start_sweep()
        return out

    def _load(self, taken: set[str]) -> list[tuple[str, dict, bool]]:
        out: list[tuple[str, dict, bool]] = []
        now = time.time()
        for path in sorted(self.directory.glob("*")):
            name = _NAME.match(path.name)
            if name is None or name[2] != str(self.bot_id) or str(path) in taken:
                continue
            try:
                if path.suffix != ".json":  # set aside, or half a write: Telegram still has that update
                    if path.stat().st_mtime < now - spool.SET_ASIDE_KEEP_S:
                        path.unlink()
                    continue
                if drain_notice.followup_id(path) in self.state.spooled_updates:
                    path.unlink()  # the spool has the message: the process was killed between the two writes
                    continue
                update = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(update, dict) or update.get("update_id") != int(name[3]):
                    raise ValueError("not an update")
                offers = spool._IN_WORK.search(path.name)
                late = now - int(name[1]) / 1e6 > spool.MAX_REPLAY_AGE_S or (
                    offers is not None and int(offers[2]) >= spool.MAX_OFFERS)
                out.append((str(path), update, late))
            except ValueError:
                logger.warning("unanswered update %s is not readable; set aside", path.name)
                with contextlib.suppress(OSError):
                    spool.set_aside(path, ".bad")
            except OSError:
                logger.warning("unanswered update %s could not be taken up", path.name, exc_info=True)
        return out

    async def answered(self, work: OpenUpdate, event: Any) -> bool:
        """The model took the message up before the other process died: it was answered, or the resume does it."""
        work.entering += 1  # it is in no lane yet, and a long transcript takes longer than two looks of the sweep
        try:
            return await asyncio.to_thread(_taken, self.runner, work.path, {self._route(event)}, _message_id(event))
        finally:
            work.entering -= 1

    async def unusable(self, work: OpenUpdate) -> None:
        """It cannot be made a message of: set aside, or it would fail every start."""
        logger.warning("unanswered update %s could not be taken up; set aside", Path(work.path).name, exc_info=True)
        self.state.updates.pop(work.path, None)
        with contextlib.suppress(OSError):
            await asyncio.to_thread(spool.set_aside, work.path, ".bad")

    async def too_late(self, work: OpenUpdate, event: Optional[Any]) -> None:
        """Set aside, and the chat is told once (``drain_notice.tell_missed``); *event* is
        None when its sender expects no answer."""
        self.state.updates.pop(work.path, None)
        if event is None:
            await asyncio.to_thread(spool.set_aside, work.path, ".stale")
            return
        event._spooled_updates = drain_notice.update_ids(event)
        event._followup_files, event._update_files = (work.path,), ()
        event._hermes_missed = event.internal = True
        self.state.parked[work.path] = work
        self.runner._queue_startup_restore_event(event)
        if not self.runner._startup_restore_in_progress:
            self.runner._schedule_startup_restore_queue_drain()

    def _start_sweep(self) -> None:
        if self.state.updates and (self.state.sweeping is None or self.state.sweeping.done()):
            self.state.sweeping = self.runner._retain_background_task(asyncio.create_task(_sweep(self.runner)))


def _park(state: Any, path: str) -> None:
    """The file waits for the next process; this one does not touch it again."""
    if (work := state.updates.pop(path, None)) is not None:
        state.parked[path] = work


async def forget(state: Any, path: str) -> None:
    if path in state.updates:
        await asyncio.to_thread(spool.acknowledge_followup, path)
        state.updates.pop(path, None)


def _message_id(event: Any) -> Optional[str]:
    """The id by which a transcript row names the message of *event*, which is made from one update. None for an
    edit: it has the id of the message it changes, and only the file's own id tells the two apart."""
    return None if getattr(event, "edit_revision", None) else getattr(event, "message_id", None)


def _taken(runner: Any, path: str, routes: set[str], message_id: Optional[str]) -> bool:
    """The transcript shows that the model took the message up. One that cannot be read shows nothing.
    *message_id*: that of the file's own message."""
    try:
        return any(drain_notice._taken_up(runner, r, drain_notice.followup_id(path), message_id) for r in routes)
    except Exception:  # health: allow BLE001 -- whatever failed: answered twice, and marked so, beats lost
        logger.warning("no look into the transcript for %s; it counts as unanswered", Path(path).name, exc_info=True)
        return False


def offered_again(event: Any) -> bool:
    return bool(getattr(event, "_maybe_answered", False) and getattr(event, "_update_files", ()))


def answered_meanwhile(runner: Any, event: Any) -> bool:
    """A leftover is about to become a turn. The resume of the cut turn may have answered it since it was read."""
    route = runner._session_key_for_source(event.source)
    updates = drain_notice.kept(runner).updates
    return all(_taken(runner, p, {route}, getattr(updates.get(p), "message_id", None)) for p in event._update_files)


async def _sweep(runner: Any) -> None:
    """Delete the file of each update that waits nowhere any more: its chat is idle, or it never became a message."""
    state = drain_notice.kept(runner)
    while state.updates:
        await asyncio.sleep(drain_notice.SETTLE_POLL_S)
        try:
            await _sweep_once(runner, state)
        except Exception:  # health: allow BLE001 -- one bad look must not keep every later file for ever
            logger.warning("the look for answered updates failed; it is tried again", exc_info=True)


async def _sweep_once(runner: Any, state: Any) -> None:
    looks = [owner.held() for owner in list(state.update_owners)]
    waiting = {p for paths, _moving in looks for p in paths}
    waiting.update(p for e in runner._startup_restore_queue for p in getattr(e, "_update_files", ()))
    moving = any(m for _paths, m in looks)
    for path, work in list(state.updates.items()):
        was_idle, work.idle = work.idle, not (
            not work.dispatched or work.entering or path in waiting or (moving and not work.routes)
            or drain_notice._chat_busy(runner, work))
        if not (was_idle and work.idle):  # twice: a message may be between two of its owners
            continue
        if (runner._draining and work.event is not None and not work.replied
                and not await asyncio.to_thread(_taken, runner, path, work.routes, work.message_id)):
            continue  # the shutdown empties the lanes: that is no answer
        await forget(state, path)
