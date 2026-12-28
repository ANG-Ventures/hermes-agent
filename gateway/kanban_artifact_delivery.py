"""Uploads the files of a handoff beside its posted line (t_cb0d6d9b).

An adapter reports a refused upload in its ``SendResult``, not by raising. Every result is read here: a file that
certainly did not arrive is tried again, alone, and the chat is told about each file that never arrived.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import quote

from gateway.kanban_watchers_common import logger

__all__ = ["deliver_artifacts"]

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
# The notifier loop waits these out, and only after a refused upload.
_RETRY_DELAYS_S = (2.0, 5.0)
# Refusals another try cannot change.
_FINAL_KINDS = {"too_long", "forbidden", "not_found"}


class _Upload(Enum):
    SENT = "sent"        # arrived, or the adapter told the chat itself
    OWED = "owed"        # refused; worth another try
    FAILED = "failed"    # refused for good
    UNKNOWN = "unknown"  # no answer: the file may have arrived, so it is never sent again


def _outcome(result: Any, path: str) -> _Upload:
    from gateway.platforms._shared import WarnedInstead
    from gateway.platforms.base import BasePlatformAdapter, classify_send_error

    warning = getattr(result, "error", None)
    if isinstance(warning, WarnedInstead):  # some warnings do not say which file
        return _Upload.SENT if os.path.basename(path) in warning else _Upload.FAILED
    raw = getattr(result, "raw_response", None)
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("ambiguous") or raw.get("delivery_uncertain"):  # Telegram and Relay call a lost receipt a success
        return _Upload.UNKNOWN
    # Adapters that return nothing keep the "no exception == delivered" contract of the text send.
    if getattr(result, "success", True) is not False:
        return _Upload.SENT
    if result.link_fallback or any(raw.get(key) for key in ("failure_notice_sent", "linked", "deferred")):
        return _Upload.SENT
    error = str(result.error or "")
    # discord.py's request timeout has no text, so an empty error is one too.
    if not error or BasePlatformAdapter._is_timeout_error(error):
        return _Upload.UNKNOWN
    if result.message_id or (result.error_kind or classify_send_error(None, error)) in _FINAL_KINDS:
        return _Upload.FAILED
    return _Upload.OWED


async def _upload(send: Any, what: str, **kwargs: Any) -> Any:
    from gateway.platforms.base import SendResult

    try:
        result = await send(**kwargs)
    except Exception as exc:  # health: allow BLE001 -- any adapter fault is this file's failure, not the batch's
        result = SendResult(success=False, error="" if isinstance(exc, TimeoutError) else str(exc) or type(exc).__name__)
    if getattr(result, "success", True) is False:
        logger.warning("kanban notifier: artifact upload (%s) failed: %s", what, result.error or "no answer in time")
    return result


async def _send_images(adapter: Any, target: dict, paths: list[str]) -> dict[str, _Upload]:
    """One batch (an album on Signal, Slack, Discord, Telegram). ``raw_response`` gives the error of each image that did
    not arrive: ``undelivered_images`` by URL, or Telegram's ``failed``, where ``deferred`` ones are on their way."""
    from gateway.platforms.base import SendResult

    urls = {f"file://{quote(path)}": path for path in paths}
    result = await _upload(adapter.send_multiple_images, f"{len(paths)} image(s)",
                           images=[(url, "") for url in urls], **target)
    raw = getattr(result, "raw_response", None)
    raw = raw if isinstance(raw, dict) else {}
    missed = {**dict(raw.get("failed") or ()), **(raw.get("undelivered_images") or {})}
    # A batch that names its unconfirmed images confirms the others.
    rest = replace(result, raw_response={**raw, "ambiguous": False}) if raw.get("undelivered_images") else result
    outcomes = {}
    for url, path in urls.items():
        error = missed.get(url, missed.get(path))
        if url in (raw.get("deferred") or ()) or url in (raw.get("linked") or ()):
            outcomes[path] = _Upload.SENT
        else:
            outcomes[path] = _outcome(rest if error is None else SendResult(success=False, error=error), path)
    return outcomes


async def _send_each(adapter: Any, target: dict, paths: list[str]) -> dict[str, _Upload]:
    images = [path for path in paths if Path(path).suffix.lower() in _IMAGE_EXTS]
    outcomes = await _send_images(adapter, target, images) if images else {}
    for path in paths:
        if path in outcomes:
            continue
        if Path(path).suffix.lower() in _VIDEO_EXTS:
            result = await _upload(adapter.send_video, path, video_path=path, **target)
        else:
            result = await _upload(adapter.send_document, path, file_path=path, **target)
        outcomes[path] = _outcome(result, path)
    return outcomes


async def _tell(adapter: Any, target: dict, task_id: str, lead: str, paths: list[str]) -> None:
    if not paths:
        return
    names = ", ".join(os.path.basename(path) for path in paths)
    result = await _upload(adapter.send, "notice", content=f"⚠️ {task_id}: {lead}: {names}", **target)
    if getattr(result, "success", True) is False:
        logger.error("kanban notifier: %s: %s (%s) and the chat could not be told", task_id, lead, names)


async def deliver_artifacts(adapter: Any, *, chat_id: str, metadata: dict, paths: list[str], task_id: str) -> None:
    """Upload ``paths``; never raises for a refused file. Only the files still owed are tried again."""
    from gateway.platforms.docker_media_paths import stage_docker_media

    target = {"chat_id": chat_id, "metadata": metadata}
    dropped: set[str] = set()  # changed since they were approved: not sent
    async with contextlib.AsyncExitStack() as cleanup:
        _, owed = await stage_docker_media([], list(paths), cleanup, dropped_paths=dropped)
        failed, unknown = sorted(dropped), []
        for delay in (*_RETRY_DELAYS_S, None):
            outcomes = await _send_each(adapter, target, owed)
            failed += [path for path in owed if outcomes[path] is _Upload.FAILED]
            unknown += [path for path in owed if outcomes[path] is _Upload.UNKNOWN]
            owed = [path for path in owed if outcomes[path] is _Upload.OWED]
            if not owed or delay is None:
                break
            await asyncio.sleep(delay)
    await _tell(adapter, target, task_id, "could not send", failed + owed)
    await _tell(adapter, target, task_id, "no confirmation that this arrived", unknown)
