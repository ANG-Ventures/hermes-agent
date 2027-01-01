"""The messages of one turn as the gateway sends them to the session process (``gateway.fabric_turn._loaded``).

Each is ``{"id", "message", "parts", "media"}``. ``parts``: what is in it, each ``{"id", "what"}``: the text of each
platform message, and each of its files. The ids are what this computer keeps of a turn that began
(``host.note_ran``), so it can tell a message that comes again from one that comes again with something new.
``media``: the pictures and clips the model is given themselves, each ``{"kind", "name", "data"}``; the gateway's
paths mean nothing here, so they become files of this computer.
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


def left_to_run(named: Collection[dict], began: Collection[str]) -> tuple[list[dict], list[str]]:
    """The messages of *named* that hold something whose turn did not begin here before (*began*: the ids whose turn
    did), and the ids that are new. One that also holds something that began before keeps it, as the new part can be
    about it (a second picture of one message), and says so to the model: it must not be done twice."""
    known, run, new = set(began), [], []
    for delivery in named:
        parts = _parts(delivery)
        fresh = [part for part in parts if part["id"] not in known]
        if not fresh:
            continue
        before = [part["what"] for part in parts if part["id"] in known]
        if before:
            note = (f"[Sent again. You were given this part of the message before: {'; '.join(before)}. Do not do again "
                    f"what it asks. New is: {'; '.join(part['what'] for part in fresh)}.]")
            delivery = {**delivery, "message": "\n\n".join(filter(None, [note, delivery["message"]]))}
        run.append(delivery)
        ids = list(dict.fromkeys(part["id"] for part in fresh))
        known.update(ids)
        new += ids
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


def user_message(home: Path, run: Collection[Mapping[str, Any]]) -> Any:
    """What the agent is asked: the text of *run*, and with media the content parts a turn in the gateway is given
    (``TurnRunner._native_image_run_message``). A picture or clip that cannot be used is said in the text."""
    from agent.media_input import build_native_media_parts
    from hermes_constants import get_hermes_dir
    text = "\n\n".join(delivery["message"] for delivery in run if delivery["message"])
    media = [item for delivery in run for item in delivery.get("media") or ()]
    if not media:
        return text
    root = get_hermes_dir("cache/documents", "document_cache", home=home) / "native-inputs"
    _forget_old(root)
    files = [(item, str(_keep(root, item["name"], base64.b64decode(item["data"])))) for item in media]

    def of(kind: str) -> list[str]:
        return [path for item, path in files if item["kind"] == kind]
    parts, skipped = build_native_media_parts(
        text, of("image"), audio_paths=of("audio"), video_paths=of("video"),
        video_audio=all(item.get("with_audio", True) for item in media))
    if not skipped:
        return parts
    logger.warning("fabric: %d attachment(s) of a turn could not be given to the model", len(skipped))
    note = "\n".join(f"[Not attached: {path}: {why}]" for path, why in skipped)
    if not parts:
        return "\n\n".join(filter(None, [note, text]))
    return [{**parts[0], "text": f"{note}\n\n{parts[0]['text']}"}, *parts[1:]]
