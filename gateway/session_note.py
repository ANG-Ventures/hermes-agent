"""One line from a script into a chat's record, with no turn (t_56947415): the control-socket verb ``note``.

``wake`` starts a turn; ``note`` only leaves a user row that the chat's next turn reads. The verb saves the line in
``<HERMES_HOME>/gateway/session_note.json`` and answers ``{"written": true}``; a loop then writes the row once the chat
has no running and no queued turn. It must not go in sooner: a message queued behind a running turn is answered from
the history in memory, so a row written meanwhile is missing from that request and then changes the history the model
already saw, and the prompt cache is lost from there on.

The saved line survives a restart. The row carries the note's id and ``append_completion_note`` writes an id once, so
a crash between the row and the state write does not repeat it.

A chat on (or pinned to) a pool computer is refused with that computer's name: it never reads the gateway's record.
So is a chat whose session another chat runs too, after a ``/resume`` there: the line would be in that conversation. A
line saved before the ``/resume`` waits until one of the two chats has left the session.
Every refusal is ``{"written": false, "error": <reason>}`` with nothing saved. Nothing here ever starts a turn.
Switch: ``gateway.control_note`` (default false), read on every request. Lines already saved are still written.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import secrets
import time
from pathlib import Path
from typing import Any

from gateway import host_pin
from gateway.control_address import AddressRefused, control_address
from gateway.inbound_record import off_loop
from gateway.kanban_boomerang_wake import BoomerangWakeState, _gateway_stopping
from utils import fsync_directory

logger = logging.getLogger(__name__)

STATE_FILENAME = "session_note.json"
TEXT_MAX = 400
RETRY_S = 1.0                   # between looks at a busy chat; no look at all while nothing is owed
FAST_FOR_S = 300.0              # so long after the start or the newest line; then a chat that is gone costs little
SLOW_RETRY_S = 30.0
GIVE_UP_S = 7 * 24 * 3600.0     # the chat is gone, or never free: kept under ``dead_letters``, logged


def new_state() -> BoomerangWakeState:
    from hermes_constants import get_hermes_home

    return BoomerangWakeState(Path(get_hermes_home()) / "gateway" / STATE_FILENAME)


def enabled() -> bool:
    from gateway.run import _load_gateway_config
    from utils import is_truthy_value

    return is_truthy_value((_load_gateway_config().get("gateway") or {}).get("control_note"), default=False)


# --- the verb ------------------------------------------------------------------------------

async def accept(runner: Any, params: dict) -> dict:
    """The row to save for a request, or :class:`AddressRefused`. Writes nothing."""
    text = str(params.get("text") or "").strip()
    if len(text) > TEXT_MAX:
        raise AddressRefused(f"text is over {TEXT_MAX} characters")
    address = control_address(runner, params)
    try:
        source, _identity = await off_loop(runner, runner._control_source, address.platform, address.adapter,
                                           address.sub, address.profile or None)
        key = await off_loop(runner, runner._session_key_for_source, source)
        entry = await off_loop(runner, runner.session_store.lookup_by_session_key, key)
        if entry is None:
            raise AddressRefused("this gateway has no session for that chat")
        if await off_loop(runner, _runs_elsewhere, runner, entry):
            raise AddressRefused("another chat runs that chat's session too")
        async with runner._async_profile_scope_for_source(entry.origin):
            far = await asyncio.to_thread(_pool_computer, runner, entry)
    except AddressRefused:
        raise
    except Exception as exc:  # health: allow BLE001 -- a rejected route, an unreadable pin or placed file: refuse
        raise AddressRefused(f"the chat could not be looked up: {type(exc).__name__}: {exc}") from exc
    if far is not None:
        raise AddressRefused(f"the chat runs on {far or 'a pool computer'}, which does not read this gateway's record")
    return {"session_key": entry.session_key, "text": text, "created_at": time.time()}


def _pool_computer(runner: Any, entry: Any) -> str | None:
    home = host_pin.home_of(runner.persistence)
    on = host_pin.placed_on(home, entry.session_id)
    return on if on is not None else host_pin.pinned_to(home, runner.session_store, entry.session_key)


def _runs_elsewhere(runner: Any, entry: Any) -> bool:
    """Whether another chat is on *entry*'s session: a ``/resume`` there leaves this chat's own route as it was."""
    return any(other.session_id == entry.session_id and other.session_key != entry.session_key
               for other in runner.session_store.list_sessions())


# --- the row -------------------------------------------------------------------------------

def _append(runner: Any, entry: Any, note_id: str, text: str) -> bool:
    if _runs_elsewhere(runner, entry):
        return False    # resumed in another chat since: a row here would be in that conversation
    store = runner.persistence
    home = host_pin.home_of(store)
    if (host_pin.placed_on(home, entry.session_id) is None
            and host_pin.pinned_to(home, runner.session_store, entry.session_key)):
        return False    # pinned since: a row here would keep its next message from being placed
    # Placed since: the row is written here as a mirrored message is, and the chat's next reply says it is unseen.
    with host_pin.writing_outside_a_turn(home, entry.session_id):
        store.messages.append_completion_note(
            entry.session_id, f"control-note:{note_id}", text, "internal_notification", {})
    return True


async def _write(runner: Any, note_id: str, row: dict) -> bool:
    """True once the row is in the chat's record; False while the chat is busy or cannot be reached."""
    from gateway.model_batch.turns import run_when_idle

    key, sessions = row["session_key"], runner.session_store
    entry = await off_loop(runner, sessions.lookup_by_session_key, key)
    source = runner._restored_source(entry)
    adapter = runner._delivery_adapter_for(source) if source is not None else None
    if adapter is None:
        return False

    async def between_turns() -> bool:
        # The chat's guard is held: a message that arrives now starts its turn, and reads the history, after this.
        now = await off_loop(runner, sessions.lookup_by_session_key, key)   # a /new may have come first
        if now is None or not await asyncio.to_thread(_append, runner, now, note_id, row["text"]):
            return False
        # Our own row: without this the next turn rebuilds the cached agent as for another process's write.
        await runner._refresh_agent_cache_message_count(key, now.session_id)
        return True

    async with runner._async_profile_scope_for_source(source):
        # No await from here until ``run_when_idle`` has the guard: nothing can be queued after this look.
        state = runner._peek_session_state(key)
        if adapter._pending_messages.get(adapter._source_session_key(source)) or (
                state is not None and state.conversation.queued_events):
            return False
        return await run_when_idle(runner, key, source, between_turns) is True


async def write_owed(runner: Any, state: BoomerangWakeState) -> bool:
    """Write every saved line whose chat is free, oldest first; True while some are still owed."""
    owed = await asyncio.to_thread(state.handbacks)
    waiting: set[str] = set()   # one line of a chat waits: its later ones wait behind it
    for note_id, row in sorted(owed.items(), key=lambda item: item[1]["created_at"]):
        key = row["session_key"]
        if key in waiting or _gateway_stopping(runner):
            waiting.add(key)
            continue
        try:
            written = await _write(runner, note_id, row)
        except Exception as exc:  # health: allow BLE001 -- a lease, a locked store, a broken profile: retried
            logger.info("control note %s: not written yet: %s", note_id, type(exc).__name__)
            written = False
        if written:
            await asyncio.to_thread(state.drop_handback, note_id)
            logger.info("control note %s: written after %.1f s", note_id, time.time() - row["created_at"])
        elif time.time() - row["created_at"] >= GIVE_UP_S:
            logger.warning("control note %s: gave up after %.0f days", note_id, GIVE_UP_S / 86400)
            await asyncio.to_thread(state.dead_letter, note_id, {**row, "dead_at": time.time()}, left=[])
        else:
            waiting.add(key)
    return bool(waiting)


async def _loop(runner: Any, state: BoomerangWakeState, saved: asyncio.Event) -> None:
    fast_from = time.monotonic()
    while True:     # for the life of the process: shutdown cancels the task
        saved.clear()
        try:
            owed = await write_owed(runner, state)
        except Exception:
            logger.exception("control note: the saved lines could not be read or updated")
            owed = True
        pause = RETRY_S if time.monotonic() - fast_from < FAST_FOR_S else SLOW_RETRY_S
        try:
            await asyncio.wait_for(saved.wait(), pause if owed else None)
            fast_from = time.monotonic()
        except TimeoutError:
            pass


def verb(runner: Any, loop: asyncio.AbstractEventLoop) -> Any:
    """The control socket's ``note`` handler (it runs on the socket's executor); starts the writing loop."""
    state, saved = new_state(), asyncio.Event()

    def start() -> None:
        task = runner._retain_background_task(asyncio.ensure_future(_loop(runner, state, saved)))
        task._hermes_supervised_watcher = True   # permanent: it must not keep a scale-to-zero gateway awake

    loop.call_soon_threadsafe(start)

    def refuse(error: str) -> dict:
        logger.info("control note refused: %s", error)
        return {"written": False, "error": error}

    def handler(params: dict) -> dict:
        from gateway.control_socket import WAKE_SERVER_TIMEOUT

        if not enabled():
            return refuse("gateway.control_note is off")
        future = asyncio.run_coroutine_threadsafe(accept(runner, params), loop)
        try:
            row = future.result(timeout=WAKE_SERVER_TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return refuse(f"the gateway did not answer within {WAKE_SERVER_TIMEOUT:.0f} s; nothing was saved")
        except AddressRefused as refused:
            return refuse(str(refused))
        note_id = secrets.token_hex(8)
        try:    # on this thread, after the wait above: a refused call can never have saved its line
            state.put_handback(note_id, row)
            fsync_directory(state.path.parent)  # the rename too, before the caller is told and forgets the line
        except OSError as exc:
            return refuse(f"the line could not be saved: {type(exc).__name__}")
        logger.info("control note %s: saved (%d characters)", note_id, len(row["text"]))
        loop.call_soon_threadsafe(saved.set)
        return {"written": True}

    return handler
