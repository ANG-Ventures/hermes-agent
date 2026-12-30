"""The explicit attachments of a reply that the runner sends itself (``run_notifications``), and their ledger rows."""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, nullcontext
from functools import wraps
from typing import Any, Optional

from gateway.platforms.base import BasePlatformAdapter, _ExtractedResponse
from gateway.platforms.base_attachment_ledger import owing_attachments
from gateway.platforms.docker_media_paths import stage_docker_media
from gateway.run_shutdown import _log_suppressed
from gateway.session_ingress import stoppable_reply


async def explicit_media(response: str, adapter: Any, cleanup: ExitStack | AsyncExitStack) -> _ExtractedResponse:
    """What *response* attaches on purpose: its ``MEDIA:`` directives and markdown/HTML image tags. *cleanup* ends
    the private copies of Docker files."""
    # Do NOT deduplicate explicit MEDIA tags against prior turns here (#73771): a MEDIA: directive in the final
    # reply is the model deliberately attaching a file, including a user-requested resend. Stale auto-appended tags
    # are deduped upstream in _collect_auto_append_media_tags with history_media_paths. No extract_local_files
    # either: a bare local path is text the user has seen (or stale inspected content), not an attachment request.
    # A markdown/HTML image tag IS one: the non-streaming chain turns it into a native attachment, so it has to be
    # delivered here too, not shown as text (#141806).
    media_files, cleaned = await asyncio.to_thread(adapter.extract_media, response)
    media_files = await asyncio.to_thread(BasePlatformAdapter.filter_media_delivery_paths, media_files)
    originals, dropped = [path for path, _ in media_files], set()
    media_files, _ = await stage_docker_media(media_files, [], cleanup, dropped_paths=dropped)
    images, _ = adapter.extract_images(cleaned)
    return _ExtractedResponse(
        text_content="", images=images, media_files=media_files, local_files=[], pre_extract=response,
        # [[as_document]]: extract_media strips it. Images then go via send_document.
        force_document_attachments="[[as_document]]" in response,
        staged_from=dict(zip([path for path, _ in media_files], [p for p in originals if p not in dropped])))


def owing_its_media(deliver: Callable[..., Awaitable[bool]]) -> Callable[..., Awaitable[bool]]:
    """Around ``_deliver_queued_first_response``: read the reply's explicit attachments (``extracted``) before its text
    goes out, and give each a ledger row under the text's conditions. A cut by a restart leaves the unsent ones to the
    next boot; /stop leaves nothing owed, and the reply then counts as delivered."""
    @wraps(deliver)
    async def owing(self, response: str, source: Any, adapter: Any, metadata: Optional[dict[str, Any]] = None, *,
                    deliver_media: bool = True, session_key: Optional[str] = None,
                    inbound_message_id: Optional[str] = None, **rest: Any) -> bool:
        async def send() -> bool:
            with ExitStack() as cleanup:
                extracted = None
                if deliver_media:
                    with _log_suppressed(logging.WARNING, "Queued-lane media extraction failed: %s"):
                        extracted = await explicit_media(response, adapter, cleanup)
                rows = nullcontext()
                if extracted is not None and session_key and isinstance(adapter, BasePlatformAdapter):
                    rows = owing_attachments(
                        adapter, self._queued_ledger_event(source, inbound_message_id, session_key), session_key,
                        extracted, metadata or {}, ephemeral=False)
                async with rows:
                    return await deliver(
                        self, response, source, adapter, metadata, deliver_media=deliver_media,
                        session_key=session_key, inbound_message_id=inbound_message_id, extracted=extracted, **rest)
        return await stoppable_reply(self, session_key, source, send())
    return owing
