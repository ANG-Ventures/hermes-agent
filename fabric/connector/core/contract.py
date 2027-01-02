"""The relay contract as this connector implements it: version, frames, the inbound event.

Contract: ``apps/docs/content/en/developer-guide/relay-connector-contract.md``. The gateway side in
``gateway/relay/`` is the oracle for every shape here. Within a version, only add optional fields.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Mapping

from gateway.inbound_record import KEY, Sent, one_message, sent
from gateway.platforms.event import MessageEvent, clean_attachment_filename
from gateway.relay.link_seal import SEAL_BYTES
from gateway.relay.media import file_sha256

#: The version this connector speaks. A gateway that moves past it needs this package reviewed first.
CONTRACT_VERSION = 1
#: The commit of the contract file this was written against (contract section 9).
CONTRACT_COMMIT = "1082f34cf4b603fd22a8a6f9dacbee88f4c2cd6e"

#: The session host's websocket client closes the link (1009) on a message over 1 MiB, the link's seal included.
MAX_FRAME_BYTES = 1024 * 1024 - SEAL_BYTES

# The host adds this heading itself when it renders ``context``.
_CONTEXT_HEADING = "[Recent channel messages]\n"
# Cached files are named ``<kind>_<hex>_<original name>`` (gateway.platforms.base).
_CACHE_PREFIX = re.compile(r"^[a-z]+_[0-9a-f]{12}_(?=.)")


class FrameTooLarge(ValueError):
    """The frame would make the session host drop its link."""


def encode_frame(frame: Mapping[str, Any]) -> str:
    """One frame as a newline-ended JSON line. Raises :class:`FrameTooLarge` past ``MAX_FRAME_BYTES``."""
    line = json.dumps(frame) + "\n"  # ASCII, so characters are bytes
    if len(line) > MAX_FRAME_BYTES:
        raise FrameTooLarge(f"{frame.get('type')} frame is {len(line)} bytes, over {MAX_FRAME_BYTES}")
    return line


def _media_entry(url: str, ref: str, mime: str, name: str) -> dict[str, Any]:
    major = mime.split("/", 1)[0]
    entry = {"url": url, "kind": major if major in {"image", "audio", "video"} else "document", "mime": mime}
    if url != ref:
        name = name or _CACHE_PREFIX.sub("", os.path.basename(ref))
        if sha256 := file_sha256(ref):  # the file travels beside the link, and this line is sealed
            entry["sha256"] = sha256
    if name := clean_attachment_filename(name):
        entry["filename"] = name
    return entry


def _made_of(event: MessageEvent) -> list[dict[str, Any]]:
    """The platform messages *event* is made of (``inbound_record.Sent``), each with the places of its files among the
    event's; empty where the event's own fields say the same. A connector can give a joined event or an edit an id of
    its own: the host names each message by this when it comes again, alone or in other company."""
    messages, urls = sent(event), list(event.media_urls)
    whole = Sent(str(event.message_id) if event.message_id else None, words=event.text or "", files=tuple(urls))
    if messages == (whole,):
        return []
    return [{**{name: value for name, value in zip(Sent._fields, one[:-1]) if value},
             **({"files": files} if (files := [urls.index(path) for path in one.files if path in urls]) else {})}
            for one in messages]


def event_to_wire(event: MessageEvent, share_file: Callable[[str], str]) -> dict[str, Any]:
    """*event* as an ``inbound`` frame's ``event`` (contract section 3).

    *share_file* turns a local path into a URL the session host can fetch; public URLs pass as they are.
    The contract has no field for ``media_text_inlined``, ``channel_prompt``, ``auto_skill``,
    ``reply_to_author_id``, the ``record_said`` note or the timestamp, so a session host does not see them. Of the
    event's ``metadata`` only the adapter's ``inbound_record`` crosses.
    """
    wire: dict[str, Any] = {
        "text": event.text,
        "message_type": event.message_type.value,
        "source": event.source.to_dict(),
        "message_id": event.message_id,
    }
    if one_message(event):
        wire["one_message"] = True
    if made_of := _made_of(event):
        wire["made_of"] = made_of
    if record := event.metadata.get(KEY):
        wire[KEY] = record
    if event.reply_to_message_id:
        wire["reply_to_message_id"] = event.reply_to_message_id
        quoted = {"text": event.reply_to_text, "author": event.reply_to_author_name,
                  "is_own": event.reply_to_is_own_message}
        if quoted := {name: value for name, value in quoted.items() if value}:
            wire["reply_to"] = quoted
    if event.media_urls:
        media = []
        for i, ref in enumerate(event.media_urls):
            url = ref if ref.startswith(("https://", "http://")) else share_file(ref)
            mime = event.media_types[i] if i < len(event.media_types) else ""
            name = event.media_filenames[i] if i < len(event.media_filenames) else ""
            media.append(_media_entry(url, ref, mime, name))
        wire["media"] = media
        wire["media_urls"] = [entry["url"] for entry in media]
    if event.channel_context:
        wire["context"] = [{"text": event.channel_context.removeprefix(_CONTEXT_HEADING)}]
    if event.prompt_response:
        wire["prompt_response"] = dict(event.prompt_response)
    return wire
