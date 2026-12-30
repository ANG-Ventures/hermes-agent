"""The delivery ledger's rows for a reply's attachments, and the send of each file.

A reply's text has its own row (``base_delivery_ledger``). Each attachment gets one beside it, saved before the text
goes out: a restart that cuts the reply between its text and its last file leaves the unsent ones owed to the next
boot, which sends each once (``attachment_resend``). A row whose send had begun is resent with the
may-be-a-duplicate marker, as a cut text is. Only a cut leaves a row owed: a send that was refused has already told
the chat so. The row pins the file's size and hash: a file that changed at its path since is not sent.
"""
import asyncio
import contextlib
import hashlib
import logging
import os
import sys
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, unquote

from gateway.obligation_resend import TEARDOWN
from gateway.platforms.base_delivery_ledger import USER_STOP, run_to_end
from gateway.platforms.docker_media_paths import send_pinned_media

logger = logging.getLogger("gateway.platforms.base")

_owed: ContextVar[Optional["_OwedAttachments"]] = ContextVar("owed_attachments", default=None)


def _split(media_files: Iterable, local_files: Iterable, force_document: bool) -> tuple[list[str], list[tuple]]:
    """``(images, others)``: the paths sent as a photo batch, and ``(path, is_voice, media_tag)`` of the rest."""
    from gateway.platforms.base import _IMAGE_EXTS

    def as_image(path: str) -> bool:
        return Path(path).suffix.lower() in _IMAGE_EXTS and not force_document
    images = [p for p, is_voice in media_files if not is_voice and as_image(p)]
    images += [p for p in local_files if as_image(p)]
    others = [(p, v, True) for p, v in media_files if v or not as_image(p)]
    others += [(p, False, False) for p in local_files if not as_image(p)]
    return images, others


def _file_url(path: str) -> str:
    return f"file://{quote(path)}"


def _pin(file: Any) -> dict:
    """What a row keeps to know its file again."""
    return {"size": os.fstat(file.fileno()).st_size, "sha256": hashlib.file_digest(file, "sha256").hexdigest()}


def _pin_of_sent(path: str) -> Optional[dict]:
    """The pin of the file being sent; None (it cannot be read here, or was not yet) never matches at a resend."""
    try:
        with open(path, "rb") as file:
            return _pin(file)
    except OSError:
        return None


def _still_pinned(path: str, pin: Optional[dict]) -> bool:
    """Whether *path* holds the pinned file. A sandbox file is opened as its send opens it (``_stage_file``)."""
    if pin is None:
        return False
    from gateway.platforms.base import _docker_env_active
    from terminal_backends.docker import find_docker
    from terminal_backends.docker_ownership import open_sandbox_media
    try:
        sandboxed = _docker_env_active() and sys.platform == "linux"
        file = open_sandbox_media(path, find_docker) if sandboxed else open(path, "rb")
        if file is None:
            return False
        with file:
            return os.fstat(file.fileno()).st_size == pin["size"] and _pin(file) == pin
    except OSError:
        return False


class _OwedAttachments:
    """One reply's rows, keyed by what the adapter is handed: an image's URL or a file's path."""

    def __init__(self, adapter: Any, event: Any, session_key: str, extracted: Any, metadata: dict, ephemeral: bool):
        self._adapter, self._event, self._session_key = adapter, event, session_key
        self._metadata, self._ephemeral = metadata, ephemeral
        self._ids: Optional[dict[str, str]] = None  # still owed; None until saved
        # A Docker file is sent from a private copy that ends with this process: the row names the original.
        origins = extracted.staged_from
        images, others = _split(extracted.media_files, extracted.local_files, extracted.force_document_attachments)
        self.items: dict[str, dict] = {}
        self._local: dict[str, str] = {}  # key -> the file that is sent
        for url, alt in [*extracted.images, *((_file_url(p), "") for p in images)]:
            path = unquote(url.removeprefix("file://")) if url.startswith("file://") else None
            source = url if path is None else _file_url(origins.get(path, path))
            self.items[url] = {"image": source, "alt": str(alt or "")}
            if path is not None:
                self._local[url] = path
        for path, is_voice, media_tag in others:
            self.items[path] = {"path": origins.get(path, path), "voice": bool(is_voice), "media_tag": media_tag}
            self._local[path] = path

    async def save(self) -> None:
        if self._ids is not None:
            return
        ids: dict[str, str] = {}
        self._ids = ids
        from gateway.platforms.base import _media_failure_text
        source = self._event.source
        live = self._adapter._final_delivery_adapter(source)
        routing = live._final_delivery_metadata(source, self._metadata or {})

        async def write(key: str, item: dict) -> None:
            # The content is what a build that does not know attachment rows posts: never the path.
            oid = await self._adapter._record_delivery_obligation(
                self._event, self._session_key, _media_failure_text("file", attachment_name(item)), live,
                self._ephemeral, routing_metadata={**routing, "attachment": item})
            if oid is not None:
                ids[key] = oid

        async def record(key: str, item: dict) -> None:
            # A cancel does not end the thread that writes: let it land first, or the row it writes outlives a /stop's
            # settle and is owed to the next boot.
            writing = asyncio.ensure_future(write(key, item))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                await run_to_end(writing)
                raise
        for key, item in self.items.items():
            if key in self._local:
                item["pin"] = None
            await record(key, item)
        # Reading a large file takes seconds, so every row is saved before the first read: a cut in between leaves
        # rows without a pin, and the next boot names those files instead of losing them. No row, no read.
        for key in ids:
            if (path := self._local.get(key)) is not None:
                self.items[key]["pin"] = await asyncio.to_thread(_pin_of_sent, path)
                await record(key, self.items[key])

    async def begin(self, keys: Iterable[str]) -> None:
        from gateway.delivery_ledger import mark_attempting
        await self._mark(mark_attempting, [oid for key in keys if (oid := (self._ids or {}).get(key))])

    async def settle(self, keys: Optional[Iterable[str]] = None) -> None:
        """Nothing is owed for *keys* (default: all) any more."""
        from gateway.delivery_ledger import mark_delivered
        owed = self._ids or {}
        await self._mark(mark_delivered, [oid for key in list(owed if keys is None else keys)
                                          if (oid := owed.pop(key, None))])

    @staticmethod
    async def _mark(mark: Callable[[str], None], ids: list[str]) -> None:
        if not ids:
            return
        try:
            await asyncio.to_thread(lambda: [mark(oid) for oid in ids])
        except Exception:
            logger.debug("delivery ledger update failed", exc_info=True)


@contextlib.asynccontextmanager
async def owing_attachments(adapter: Any, event: Any, session_key: str, extracted: Any, metadata: dict,
                            *, ephemeral: bool):
    """Around a reply's text and attachment sends. A cut by the user owes nothing; any other cut leaves the unsent
    attachments to the next boot."""
    owed = _OwedAttachments(adapter, event, session_key, extracted, metadata, ephemeral)
    if not owed.items:
        yield
        return
    token = _owed.set(owed)
    try:
        yield
        await owed.settle()
    except asyncio.CancelledError as cut:
        if USER_STOP in cut.args:
            await run_to_end(owed.settle())
        raise
    finally:
        _owed.reset(token)


class ReplySend(asyncio.Task):
    """The send of a reply whose turn, once cut, leaves the next boot nothing else to go by: it goes on and counts the
    reply as delivered, or it ends and clears its crash marker. An adapter teardown therefore cuts it only once its
    rows are saved."""
    _rows_saved = False
    _teardown_waits = False

    def cancel(self, msg: Optional[Any] = None) -> bool:
        if msg == TEARDOWN and not self._rows_saved and not self.done():
            self._teardown_waits = True
            return True
        return super().cancel(msg)

    def outlived_teardown(self) -> bool:
        """It ended by itself after a teardown had asked for its cut."""
        return self._teardown_waits and self.done() and not self.cancelled()

    async def rows_saved(self) -> None:
        self._rows_saved = True
        if self._teardown_waits:
            self.cancel(TEARDOWN)
            await asyncio.sleep(0)  # the cut lands here, before anything is sent


async def save_owed_attachments() -> None:
    """Once per reply: after its text's own row is saved (a boot resends in that order), before anything is sent."""
    if (owed := _owed.get()) is not None:
        await owed.save()
    if isinstance(send := asyncio.current_task(), ReplySend):
        await send.rows_saved()


@contextlib.asynccontextmanager
async def sending_attachments(*keys: str):
    """Around the platform call that sends *keys*."""
    owed = _owed.get()
    if owed is None:
        yield
        return
    await owed.begin(keys)
    yield
    await owed.settle(keys)


def sending_image_batch(adapter: Any, images: list):
    """Around ``send_multiple_images``: the base loop marks each image as it goes, an adapter that bundles them sends
    all at once."""
    from gateway.platforms.base import BasePlatformAdapter
    send = getattr(type(adapter), "send_multiple_images", None)
    bundled = send is not BasePlatformAdapter.send_multiple_images
    return sending_attachments(*(url for url, _alt in images if bundled))


def _file_send(adapter: Any, path: str, is_voice: bool, media_tag: bool) -> tuple[Callable, str, dict]:
    """``(method, its path keyword, extra keywords)``. MEDIA tags may route to send_voice, bare files never."""
    from gateway.platforms.base import _VIDEO_EXTS, should_send_media_as_audio
    ext = Path(path).suffix.lower()
    if media_tag and should_send_media_as_audio(adapter.platform, ext, is_voice=is_voice):
        return adapter.send_voice, "audio_path", {"is_voice": is_voice}
    if ext in _VIDEO_EXTS:
        return adapter.send_video, "video_path", {}
    return adapter.send_document, "file_path", {}


async def deliver_media_attachments(adapter: Any, event: Any, media_files: list, local_files: list, *,
                                    force_document_attachments: bool, human_delay: float, metadata: dict[str, Any],
                                    record_delivery: Callable) -> None:
    """Deliver MEDIA-tag files and detected local files by type: images batched via
    ``send_multiple_images`` unless ``[[as_document]]``; otherwise audio → send_voice (MEDIA
    tags only, never bare local files), video → send_video, else send_document. Every failure is
    reported. Each send feeds ``record_delivery`` so media-only turns report SUCCESS."""
    from gateway.platforms.base import SendResult
    images, others = _split(media_files, local_files, force_document_attachments)
    if images:
        await adapter._send_image_batch(event, [(_file_url(p), "") for p in images], metadata, human_delay,
                                        record_delivery)
    chat_id = event.source.chat_id

    async def send_one(path: str, is_voice: bool, media_tag: bool) -> Any:
        """An adapter's own failure notice is not repeated."""
        method, path_kw, extra = _file_send(adapter, path, is_voice, media_tag)
        async with sending_attachments(path):
            result = await method(chat_id=chat_id, **{path_kw: path}, metadata=metadata, **extra)
        if not result.success:
            logger.warning("[%s] Failed to send %s (%s): %s", adapter.name,
                           "media" if media_tag else "local file", Path(path).suffix.lower(), result.error)
            if not (isinstance(result.raw_response, dict) and result.raw_response.get("failure_notice_sent")):
                await adapter._notify_media_delivery_failure(chat_id, path, is_voice=is_voice, metadata=metadata)
        return result
    if others:
        logger.info("[%s] Delivering %d non-image attachment(s)", adapter.name, len(others))
    for path, is_voice, media_tag in others:
        if human_delay > 0:
            await asyncio.sleep(human_delay)
        try:
            record_delivery(await send_one(path, is_voice, media_tag))
        except Exception as err:
            record_delivery(SendResult(success=False, error=str(err)))
            logger.error("[%s] Error sending %s: %s", adapter.name, "media" if media_tag else "local file", err,
                         exc_info=True)


def _local_path(item: dict) -> Optional[str]:
    image = item.get("image")
    if not image:
        return item["path"]
    return unquote(image.removeprefix("file://")) if image.startswith("file://") else None


def attachment_ref(item: dict) -> str:
    """Which attachment of its reply a row is for: two files can share a name."""
    return "MEDIA:" + (item.get("path") or item["image"])


def attachment_name(item: dict) -> str:
    """The file name to show in the chat, never its path."""
    return Path(_local_path(item) or "image").name


async def attachment_resend(runner: Any, adapter: Any, row: dict, item: dict, marker: str) -> Optional[Callable]:
    """``send(metadata)`` for the owed attachment of a claimed row, *marker* as its caption, or None when its file can
    no longer be sent (the path is judged again, and must hold the same file: a restart lies between)."""
    chat_id, session_key, path = row["chat_id"], row.get("session_key") or "", _local_path(item)
    caption = "\n".join(part for part in (marker.strip().removesuffix(":"), item.get("alt")) if part) or None
    if path is None:
        return lambda metadata: adapter.send_multiple_images(
            chat_id=chat_id, images=[(item["image"], caption or "")], metadata=metadata)
    entry = await asyncio.to_thread(runner.session_store.lookup_by_session_key, session_key)
    origin = getattr(entry, "origin", None)
    with adapter._media_delivery_scope(origin):
        safe = await asyncio.to_thread(
            adapter.filter_media_delivery_paths, [(path, bool(item.get("voice")))], session_key=session_key)
        # A row of a build before the pin has no key: sent as that build sent it.
        same = bool(safe) and ("pin" not in item or await asyncio.to_thread(_still_pinned, safe[0][0], item["pin"]))
    if not safe:
        return None
    if not same:
        logger.warning("obligation %s: its file changed since the reply; not sent", row["obligation_id"])
        return None
    method, path_kw, extra = ((adapter.send_image_file, "image_path", {}) if item.get("image") else
                              _file_send(adapter, *safe[0], bool(item.get("media_tag"))))

    async def send(metadata: Optional[dict[str, Any]]) -> Any:
        with adapter._media_delivery_scope(origin):
            result = await send_pinned_media(
                method, safe[0], path_kw, chat_id=chat_id, caption=caption, metadata=metadata, **extra)
        if not result.success and isinstance(raw := result.raw_response, dict) and raw.get("failure_notice_sent"):
            return replace(result, success=True)  # the chat was told: nothing is owed
        return result
    return send
