"""Discord REST pacing for the out-of-process sender (``hermes send``, the send_message tool, cron).

Without the live client there is no discord.py rate-limit bucket, so a long text sent as many
messages (a reply whose file upload Discord refused) must honour Discord's limits itself: a 429
waits ``retry_after`` and retries, and a bucket left at ``X-RateLimit-Remaining: 0`` waits
``X-RateLimit-Reset-After`` before the next message (#152012). Every standalone POST goes through
here (text, attachment uploads, forum thread posts), so one 429 never drops a payload.

Concurrent senders share the pacing (26 sends to one channel in 0.8 s used to lose 21, t_bce91ec9):

* one lock per URL queues them instead of stampeding the ~5-per-5-s bucket. It is a
  ``threading.Lock`` polled from async code because each standalone send runs ``asyncio.run`` on its
  own thread, so there is no shared event loop.
* ``X-RateLimit-Global`` (or a body ``global: true``) pauses every standalone send in the process.
* at most ``MAX_429_RETRIES`` retries and ``MAX_WAIT_S`` seconds of rate-limit sleep per send; past
  that the 429 is returned as the error. Time queued on the lock is not rate-limit wait: the
  caller's own send timeout bounds it.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import threading
import time
from typing import Any, Callable, Iterator, Optional

from agent.retry_utils import parse_retry_after_seconds
from gateway.platforms import on_behalf
from gateway.platforms._shared import send_error

logger = logging.getLogger(__name__)
MAX_429_RETRIES = 5
MAX_WAIT_S = 30.0
_LOCK_POLL_S = 0.01
ERROR_BODY_LIMIT_BYTES = 8 * 1024  # a refusal (429 included) is read only this far
_STATE_LOCK = threading.Lock()  # guards the three below
_bucket_open_at: dict[str, float] = {}  # url -> monotonic time its bucket refills
_url_locks: dict[str, threading.Lock] = {}
_global_open_at = [0.0]

# Seams for tests (read at call time).
_sleep = asyncio.sleep
_monotonic = time.monotonic


def attachment_warnings(message: dict[str, Any], expected: int) -> list[str]:
    """A caption alone must not suppress the long-reply text fallback."""
    attachments = message.get("attachments")
    if expected and (not isinstance(attachments, list) or len(attachments) < expected
                     or not all(isinstance(item, dict) and item.get("id") for item in attachments)):
        return ["Discord did not confirm all attachments"]
    return []


def forum_result(data: dict[str, Any], chat_id: str, expected: int, warnings: list[str]) -> dict[str, Any]:
    """Discord returns the starter message inside the newly created thread."""
    thread_id = data.get("id")
    starter = data.get("message") or {}
    warnings = warnings + attachment_warnings(starter, expected)
    result = {
        "success": True, "platform": "discord", "chat_id": chat_id,
        "thread_id": thread_id, "message_id": starter.get("id", thread_id),
    }
    if warnings:
        result["warnings"] = warnings
    return result


def api_url(path: str) -> str:
    """``https://discord.com/api/v10/<path>``, from discord.py's ``Route.BASE`` when installed."""
    try:
        from discord.http import Route
        base = Route.BASE
    except ImportError:
        base = "https://discord.com/api/v10"
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def _seconds(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def _url_lock(url: str) -> threading.Lock:
    with _STATE_LOCK:
        return _url_locks.setdefault(url, threading.Lock())


async def _acquire(lock: threading.Lock) -> None:
    while not lock.acquire(blocking=False):
        await asyncio.sleep(_LOCK_POLL_S)


def _open_delay(url: str) -> float:
    with _STATE_LOCK:
        return max(0.0, max(_bucket_open_at.get(url, 0.0), _global_open_at[0]) - _monotonic())


def close_response(resp: Any) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        close()
        return
    release = getattr(resp, "release", None)
    if callable(release):
        release()


async def read_bytes_limited(resp: Any, limit_bytes: int) -> tuple[Optional[bytes], bool]:
    """Read at most *limit_bytes*; returns ``(body, truncated)``. ``(None, False)`` when the object
    has no streaming ``content.read`` coroutine (proxy/test double) — callers use ``json()``/``text()``."""
    content = getattr(resp, "content", None)
    read = getattr(content, "read", None)
    if content is None or not inspect.iscoroutinefunction(read):
        return None, False
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= limit_bytes:
            chunk = await read(limit_bytes + 1 - total)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            total += len(chunk)
            chunks.append(chunk)
            if total > limit_bytes:
                close_response(resp)
                return b"".join(chunks)[:limit_bytes], True
        return b"".join(chunks), False
    except (TypeError, AttributeError):
        # Quacked like a stream but wasn't — caller uses native json()/text().
        return None, False


async def _read_429(resp: Any, headers: Any) -> tuple[float, bool, str]:
    """``(retry_after, is_global, body_text)`` of a 429: its (size-capped) JSON body first, else the
    ``Retry-After`` header, else 1 s."""
    raw, truncated = await read_bytes_limited(resp, ERROR_BODY_LIMIT_BYTES)
    if raw is None:  # no streaming body (proxy/test double)
        raw = await resp.read()
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    body: Any = {}
    try:
        if not truncated:  # an oversized 429 is not parsed; the header still says how long to wait
            body = json.loads(text or "{}")
    except ValueError:  # an unreadable 429 body still waits the header value
        logger.debug("Discord 429 body unreadable; waiting Retry-After %s", headers.get("Retry-After"))
    body = body if isinstance(body, dict) else {}
    delay = _seconds(body.get("retry_after"))
    if delay is None:
        delay = parse_retry_after_seconds(headers)
    is_global = body.get("global") is True or str(headers.get("X-RateLimit-Global", "")).lower() == "true"
    return 1.0 if delay is None else delay, is_global, text


def multipart(aiohttp: Any, payload: Optional[dict], files: list) -> Callable[[], Any]:
    """Factory for ``post_paced(form=...)``: a context manager yielding a fresh ``FormData`` of
    ``payload_json`` (when given) plus ``files`` as ``(field, path, filename)``. Each attempt reopens
    and streams the files and closes them after the request, so a 429 retry re-sends the whole body
    without holding the file in memory."""
    @contextlib.contextmanager
    def build() -> Iterator[Any]:
        with contextlib.ExitStack() as handles:
            form = aiohttp.FormData()
            if payload is not None:
                form.add_field("payload_json", json.dumps(payload), content_type="application/json")
            for field, path, filename in files:
                form.add_field(field, handles.enter_context(open(path, "rb")), filename=filename)
            yield form
    return build


async def post_paced(session: Any, url: str, read: Any, error_prefix: str, *,
                     form: Optional[Callable[[], Any]] = None, **kwargs: Any) -> tuple:
    """``POST url`` once the bucket is open; a 429 sleeps ``retry_after`` and retries (Discord did not
    create the message, so a retry cannot duplicate it). Returns ``read(resp, error_prefix)``
    (``(data, err)``) of the final answer, or the 429 as the error once the retry or wait budget is
    spent. ``form`` (see ``multipart``) builds a fresh multipart body per attempt: an aiohttp
    ``FormData`` is consumed by the request that sends it."""
    if on_behalf.current() and "json" in kwargs:  # a message, or a forum thread with its first message inside
        body = kwargs["json"]
        quiet = {**body.get("message", body), "allowed_mentions": {"parse": []}}
        kwargs["json"] = {**body, "message": quiet} if "message" in body else quiet
    lock = _url_lock(url)
    await _acquire(lock)
    try:
        waited, retries = 0.0, 0
        while True:
            pause = _open_delay(url)
            if pause and waited + pause <= MAX_WAIT_S:
                await _sleep(pause)
                waited += pause
            with form() if form is not None else contextlib.nullcontext() as data:
                body = {"data": data} if form is not None else {}
                async with session.post(url, **kwargs, **body) as resp:
                    headers = getattr(resp, "headers", None) or {}
                    if resp.status != 429:
                        reset_after = _seconds(headers.get("X-RateLimit-Reset-After"))
                        if reset_after and str(headers.get("X-RateLimit-Remaining", "")) == "0":
                            with _STATE_LOCK:
                                _bucket_open_at[url] = _monotonic() + reset_after
                        return await read(resp, error_prefix)
                    delay, is_global, text = await _read_429(resp, headers)
            if is_global:
                with _STATE_LOCK:
                    _global_open_at[0] = max(_global_open_at[0], _monotonic() + delay)
            if retries >= MAX_429_RETRIES or waited + delay > MAX_WAIT_S:
                return None, send_error(f"{error_prefix} (429): {text}", nothing_sent=True)
            retries += 1
            await _sleep(delay)
            waited += delay
    finally:
        lock.release()
