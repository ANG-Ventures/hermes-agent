"""The messages of one turn as the gateway sends them to the session process (``gateway.fabric_turn._loaded``).

Each is ``{"id", "message", "parts", "media"}``. ``parts``: what is in it, each ``{"id", "what"}``: the text of each
platform message, and each of its files. The ids are what this computer keeps of a turn that began
(``host.note_ran``), so it can tell a message that comes again from one that comes again with something new.
A file the model was not given (``not_given``: the gateway could not send it, or it cannot be used here) is kept under
another name, so it runs when it can be given.
``media``: its files, each ``{"kind", "name", "data", "part"}`` (``part``: the id of its part); the gateway's paths mean
nothing here, so they become files of this computer. The model is given a picture or a clip itself. One of the kind
``file`` is named in the message's text, where ``stands`` stands for its path until it has one here.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import shutil
import time
import uuid
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _parts(delivery: Mapping[str, Any]) -> list[dict]:
    return delivery.get("parts") or [{"id": delivery["id"], "what": "this message"}]


def _named(part: Mapping[str, Any], known: Collection[str]) -> tuple[str, str]:
    """The id *part* is kept under, and its words for the model. One that was given before is known by its own id,
    also when it cannot be given now."""
    if part.get("not_given") and part["id"] not in known:
        return f"{part['id']} not given", f"that {part['what']} could not be given to you"
    return part["id"], part["what"]


def left_to_run(named: Collection[dict], began: Collection[str]) -> tuple[list[dict], list[str]]:
    """The messages of *named* that hold something whose turn did not begin here before (*began*: the ids whose turn
    did), and the ids that are new. One that also holds something that began before keeps it, as the new part can be
    about it (a second picture of one message), and says so to the model: it must not be done twice."""
    known, run, new = set(began), [], []
    for delivery in named:
        parts = [_named(part, known) for part in _parts(delivery)]
        fresh = {name: what for name, what in parts if name not in known}
        if not fresh:
            continue
        before = [what for name, what in parts if name in known]
        if before:
            note = (f"[Sent again. You were given this part of the message before: {'; '.join(before)}. Do not do again "
                    f"what it asks. New is: {'; '.join(fresh.values())}.]")
            delivery = {**delivery, "message": "\n\n".join(filter(None, [note, delivery["message"]]))}
        run.append(delivery)
        known.update(fresh)
        new += fresh
    return run, new


def _keep(root: Path, name: str, data: bytes) -> Path:
    """*data* as a file of this home: where the agent looks for the pictures of earlier turns (``agent.image_replay``:
    by digest), so a later turn still sees it."""
    from gateway.platforms.event import clean_attachment_filename
    path = root / hashlib.sha256(data).hexdigest() / (clean_attachment_filename(name) or "file")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fresh = path.with_name(f".{uuid.uuid4().hex}")
    fresh.write_bytes(data)
    os.replace(fresh, path)
    os.utime(path.parent)
    return path


def _forget_old(root: Path) -> None:
    """The files of turns older than a gateway keeps its own. No gateway sweeps this home."""
    from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
    before = time.time() - MEDIA_CACHE_MAX_AGE_HOURS * 3600
    for held in root.iterdir() if root.is_dir() else ():
        if held.stat().st_mtime < before:
            shutil.rmtree(held, ignore_errors=True)


def to_ask(home: Path, named: Collection[dict], began: Collection[str]) -> tuple[list[dict], list[str], Any]:
    """``left_to_run``, and what the agent is asked (``user_message``). A picture or clip that cannot be used here is
    said in its message's text and was not given. That is known only once it was tried, so what is left to run is then
    looked at again without it: each time has fewer files than the one before."""
    while True:
        run, new = left_to_run(named, began)
        asked, unusable = user_message(home, run)
        if not unusable:
            return run, new, asked
        logger.warning("fabric: %d attachment(s) of a turn could not be given to the model", len(unusable))
        named = [_without(delivery, unusable) for delivery in named]


def _without(delivery: dict, unusable: Mapping[int, str]) -> dict:
    media = delivery.get("media") or ()
    gone = [item for item in media if id(item) in unusable]
    if not gone:
        return delivery
    lost = {item.get("part") for item in gone}
    return {**delivery, "media": [item for item in media if id(item) not in unusable],
            "message": "\n\n".join(filter(None, ["\n".join(unusable[id(item)] for item in gone), delivery["message"]])),
            "parts": [{**part, "not_given": True} if part["id"] in lost else part for part in _parts(delivery)]}


def user_message(home: Path, run: Collection[Mapping[str, Any]]) -> tuple[Any, dict[int, str]]:
    """The text of *run*, and with media the content parts a turn in the gateway is given
    (``TurnRunner._native_image_run_message``); and for each of the media that cannot be used (by ``id()``) the line
    that says so."""
    from agent.media_input import build_native_media_parts
    from hermes_constants import get_hermes_dir
    text = "\n\n".join(delivery["message"] for delivery in run if delivery["message"])
    media = [item for delivery in run for item in delivery.get("media") or ()]
    if not media:
        return text, {}
    root = get_hermes_dir("cache/documents", "document_cache", home=home) / "native-inputs"
    _forget_old(root)
    files = [(item, str(_keep(root, item["name"], base64.b64decode(item["data"])))) for item in media]

    for item, path in files:
        if item["kind"] == "file":
            text = text.replace(item["stands"], path)
    if all(item["kind"] == "file" for item in media):
        return text, {}

    def of(kind: str) -> list[str]:
        return [path for item, path in files if item["kind"] == kind]
    parts, skipped = build_native_media_parts(
        text, of("image"), audio_paths=of("audio"), video_paths=of("video"),
        video_audio=all(item.get("with_audio", True) for item in media))
    why = dict(skipped)
    return parts, {id(item): f"[Not attached: {path}: {why[path]}]" for item, path in files if path in why}
