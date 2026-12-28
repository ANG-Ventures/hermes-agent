"""Archive a Discord thread after a delay, from the gateway (``discord_admin`` action ``archive_thread``).

Any message posted to an archived thread reopens it, so a chat cannot archive its own thread during its turn: the
final reply undoes it. The tool stores a request, one new file each under ``<HERMES_HOME>/state``, and answers at
once. The gateway archives the thread when the delay is over and no turn runs in it, then reads the thread back. A
request survives a gateway restart. One that fails pages #alerts, because the chat that asked is already closed.

The tool may run in another process than the gateway. It only adds files; only the watcher rewrites or removes them, so
a request made while an older one for the same thread is being carried out is never lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.error
from pathlib import Path
from typing import Any, Optional

from gateway.run_watchers_idle import _adapters
from hermes_constants import get_hermes_home
from utils import atomic_json_write

logger = logging.getLogger("gateway.run")

TICK_S = 5.0
SETTLE_S = 30.0  # after a turn was last seen running: its final messages are still being sent
RETRY_S = 30.0
MAX_ATTEMPTS = 4
_unreadable: set[Path] = set()  # logged once each, not on every tick


class ArchiveFailed(Exception):
    """The thread is not archived. ``retry``: the same call may work later."""

    def __init__(self, reason: str, *, retry: bool):
        super().__init__(reason)
        self.retry = retry


def _requests_dir(home: Path) -> Path:
    return home / "state" / "discord-thread-archives"


def gateway_serves_home() -> bool:
    """A request stored where no gateway runs would wait forever."""
    from gateway.status import resolve_gateway_liveness
    return bool(resolve_gateway_liveness(profile_dir=get_hermes_home()).running)


def request(thread_id: str, name: str, delay_s: int) -> float:
    """Store the request (a later one for the same thread replaces it); returns when it is due.

    Never sooner than SETTLE_S: the turn that asks can end, its reply unsent, before the watcher first looks."""
    due_at = time.time() + max(delay_s, SETTLE_S)
    atomic_json_write(_requests_dir(get_hermes_home()) / f"{thread_id}-{time.time_ns()}.json",
                      {"thread_id": thread_id, "name": name, "due_at": due_at, "attempts": 0})
    return due_at


def _pending(home: Path) -> list[tuple[Path, dict[str, Any]]]:
    """The newest request of each thread; older ones are removed."""
    found: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in sorted(_requests_dir(home).glob("[0-9]*.json")):  # by thread, then by time of the request
        try:
            entry = json.loads(path.read_text(encoding="utf-8-sig"))
            entry = {**entry, "due_at": float(entry["due_at"]), "thread_id": str(entry["thread_id"])}
        except OSError:
            if path not in _unreadable:
                _unreadable.add(path)
                logger.error("thread archive: request %s cannot be read; kept", path.name, exc_info=True)
            continue
        except (ValueError, KeyError, TypeError):
            logger.error("thread archive: request %s is not valid; dropped", path.name, exc_info=True)
            path.unlink(missing_ok=True)
            continue
        older = found.get(entry["thread_id"])
        if older:
            older[0].unlink(missing_ok=True)
        found[entry["thread_id"]] = (path, entry)
    return list(found.values())


def _is_archived(thread: dict[str, Any]) -> bool:
    return bool((thread.get("thread_metadata") or {}).get("archived"))


def _archive(thread_id: str) -> None:
    """Archive the thread and read it back. Runs under the scope of the profile that asked."""
    from tools.discord_tool import DiscordAPIError, _discord_request, _enrich_403, _get_bot_token
    token = _get_bot_token()
    if not token:
        raise ArchiveFailed("DISCORD_BOT_TOKEN is not configured", retry=False)
    try:
        thread = _discord_request("GET", f"/channels/{thread_id}", token)
        if not _is_archived(thread):  # Discord refuses some edits of an archived thread (400, code 50083)
            _discord_request("PATCH", f"/channels/{thread_id}", token, body={"archived": True})
            thread = _discord_request("GET", f"/channels/{thread_id}", token)
    except DiscordAPIError as exc:
        reason = _enrich_403("archive_thread", exc.body) if exc.status == 403 else str(exc)
        raise ArchiveFailed(reason, retry=exc.status == 429 or exc.status >= 500) from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise ArchiveFailed(f"Discord was not reachable: {exc}", retry=True) from exc
    if not _is_archived(thread):
        raise ArchiveFailed("Discord accepted the change, but the thread reads back as open", retry=True)


def _page(text: str) -> bool:
    """One #alerts line through the fleet's notify.py; False when it was not posted."""
    from gateway import kanban_watchers as kw
    script = kw._alert_notify_script()
    return script is not None and kw._notify_send(
        script, text, ["--target", kw._needs_input_channels()[0]], producer="discord-thread-archive")


def _turn_running(runner: Any, thread_id: str) -> bool:
    """A turn runs in the thread, or its adapter is still sending the reply (``_active_sessions``)."""
    keys = [key for key, _agent in runner._running_agent_items()]
    for adapter in _adapters(runner):
        keys.extend(getattr(adapter, "_active_sessions", None) or ())
    return any(thread_id in key.split(":") for key in keys)


async def _due(runner: Any, home: Path) -> list[tuple[Path, dict[str, Any]]]:
    """The requests to carry out now. One whose thread runs a turn is put off until SETTLE_S after that turn."""
    due = []
    for path, entry in await asyncio.to_thread(_pending, home):
        now = time.time()
        if "page" not in entry and _turn_running(runner, entry["thread_id"]):
            if entry["due_at"] < now + SETTLE_S:
                await asyncio.to_thread(atomic_json_write, path, {**entry, "due_at": now + SETTLE_S})
        elif entry["due_at"] <= now:
            due.append((path, entry))
    return due


async def _try_again(path: Path, entry: dict[str, Any], why: str) -> bool:
    """Keep the request for another attempt; False when the attempts are used up."""
    attempts = int(entry.get("attempts", 0)) + 1
    logger.warning("thread archive: %s attempt %d failed: %s", entry["thread_id"], attempts, why)
    if attempts >= MAX_ATTEMPTS:
        return False
    await asyncio.to_thread(atomic_json_write, path, {
        **entry, "attempts": attempts, "due_at": time.time() + RETRY_S * attempts})
    return True


async def _carry_out(path: Path, entry: dict[str, Any]) -> None:
    """Archive the thread and drop the request, or keep it for another attempt. A request that failed for good
    carries its #alerts line as ``page`` until that is posted."""
    thread_id = entry["thread_id"]
    if "page" not in entry:
        try:
            await asyncio.to_thread(_archive, thread_id)
        except ArchiveFailed as exc:
            if exc.retry and await _try_again(path, entry, str(exc)):
                return
            logger.error("thread archive: %s failed: %s", thread_id, exc)
            entry = {**entry, "attempts": 0, "page": (
                f"⚠️ Discord thread not archived: **{entry.get('name') or thread_id}** (<#{thread_id}>). {exc}")}
        else:
            logger.info("thread archive: %s archived, read back as archived", thread_id)
    if "page" in entry and not await asyncio.to_thread(_page, entry["page"]):
        if await _try_again(path, entry, "the #alerts line was not posted"):
            return
        logger.error("thread archive: gave up posting the #alerts line for %s", thread_id)
    await asyncio.to_thread(path.unlink, missing_ok=True)


def _profile_scope(profile_home: Optional[Path]) -> Any:
    if profile_home is not None:
        from gateway.run import _async_profile_runtime_scope
        return _async_profile_runtime_scope(profile_home)
    from tui_gateway.launch_profile_policy import async_launch_profile_scope_if_multiplexed
    return async_launch_profile_scope_if_multiplexed()


async def tick(runner: Any) -> None:
    from gateway.run import _resolve_handoff_watch_scopes
    for _name, profile_home in await _resolve_handoff_watch_scopes(runner):
        # The scope costs a config and .env load, so it is entered only for a profile with a due request.
        due = await _due(runner, profile_home or get_hermes_home())
        if not due:
            continue
        async with _profile_scope(profile_home):
            for path, entry in due:
                # Looked at again: the requests before this one can take a minute when Discord is slow.
                if "page" in entry or not _turn_running(runner, entry["thread_id"]):
                    await _carry_out(path, entry)


async def watch(runner: Any) -> None:
    await asyncio.sleep(SETTLE_S)  # turns the restart cut off start again first
    while runner._running:
        try:
            await tick(runner)
        except Exception:
            logger.exception("thread archive: tick failed")
        await asyncio.sleep(TICK_S)
