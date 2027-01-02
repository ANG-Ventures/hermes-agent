"""Localize Relay attachments while preserving their parallel metadata."""
import logging
import time
from typing import Any, Callable, Optional

from gateway import inbound_record
from gateway.platforms.base_media_flags import pad_inline_flags
from gateway.relay.media import FILE_WAIT_S
from gateway.relay.transport import RedeliveryNeeded

logger = logging.getLogger(__name__)


async def localize_inbound_media(event, get_media_client, link_up: Optional[Callable[[], bool]] = None) -> int:
    """Download connector re-hosted attachments to local temp paths — every NATIVE
    adapter presents inbound media as LOCAL FILE PATHS (vision/file tools consume
    paths). Best-effort per entry: a failed download drops that entry (leaving a
    content-free note in the text), never the message; with no client only re-host
    URLs are dropped (they'd 401 downstream). Returns how many were lost.

    *link_up*, behind a Discord holder: whether the link the event came on is still there. A file is then tried again
    while the holder has it; with the link gone, ``RedeliveryNeeded`` is raised: the event comes again, whole."""
    try:
        urls = list(getattr(event, "media_urls", None) or [])
        if not urls:
            return 0
        # Filter all per-attachment fields together so survivors keep their own semantics.
        types = list(getattr(event, "media_types", None) or []) + [""] * len(urls)
        names = list(getattr(event, "media_filenames", None) or []) + [""] * len(urls)
        flags = pad_inline_flags(event)
        # From a sealed link (a Discord holder): each file's SHA-256, "" for one it did not name. None: another relay.
        sealed = getattr(event, "_relay_media_sha256", None)
        client = get_media_client()
        until = time.monotonic() + FILE_WAIT_S
        localized: list[tuple[str, str, str, Optional[bool]]] = []
        here: dict[str, str] = {}   # a file's address -> where it is now; one that is lost is in neither
        for url, mime, name, inlined, sha256 in zip(urls, types, names, flags, sealed or [""] * len(urls)):
            if not isinstance(url, str) or not url:
                continue
            if client is None:
                # No connector origin to classify against: drop anything that could be
                # a re-host (it would 401 downstream) rather than guess.
                if "/relay/media/" not in url:
                    localized.append((url, mime, name, inlined))
                    here[url] = url
                continue
            if sealed is not None and not sha256 and "/relay/media/" in url:
                logger.error("relay media: the holder named no SHA-256 for a file, which is not taken. It is of an "
                             "older version: update the gateway and the holder together")
                continue
            # The path is a random temp name; the original name rides beside it.
            got: Any
            if sha256 and link_up is not None:
                got = await client.download_from_holder(url, suggested_name=name or None, sha256=sha256, mime=mime,
                                                        link_up=link_up, until=until)
            else:
                got = await client.download_with_name(url, suggested_name=name or None,
                                                      **({"sha256": sha256, "mime": mime} if sha256 else {}))
            if got:
                localized.append((got[0], mime, got[1], inlined))
                here[url] = got[0]
            elif not sha256 and not client.is_relay_media_url(url):
                # A public URL still has value as a URL; a dead re-host does not.
                localized.append((url, mime, name, inlined))
                here[url] = url
        if event._made_of:
            event._made_of = tuple(one._replace(files=tuple(here[url] for url in one.files if url in here))
                                   for one in inbound_record.sent(event))
        legacy_unflagged = not getattr(event, "media_text_inlined", None)
        event.media_urls, event.media_types, event.media_filenames, event.media_text_inlined = (
            [entry[i] for entry in localized] for i in range(4))
        if legacy_unflagged:
            # [] and [None, ...] mean the same, but the admission payload stores the list verbatim:
            # keep [] so a retry of a delivery committed before per-file flags still matches.
            event.media_text_inlined = []
        if missing := len(urls) - len(localized):
            # Same wording as native admission; no untrusted URL/name/MIME/error text.
            note = "[The user sent an attachment (file) that could not be retrieved.]"
            event.text = "\n".join(filter(None, [event.text, *([note] * missing)]))
        return missing
    except ConnectionError as gone:
        if link_up is not None:
            raise RedeliveryNeeded(str(gone), getattr(event, "_relay_link", None)) from gone
        logger.debug("relay inbound media localization failed", exc_info=True)
    except Exception:
        logger.debug("relay inbound media localization failed", exc_info=True)
    return 0
