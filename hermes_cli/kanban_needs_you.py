"""The dashboard's read-only "Needs you" list: open saved questions put to the owner plus cards in their lane.

Questions come from every profile's ``gateway/ask_store`` directory, cards from every live board. Nothing
here writes. What cannot be read is named in ``unread``, and questions not shown to be the
owner's are counted in ``left_out``, instead of being dropped silently.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException

from approval.clarify_gateway import option_mark
from gateway import ask_store
from gateway.session import parse_session_key
from persistence.core.errors import STORE_FAILURES
from persistence_assembly import open_persistence_reader
from hermes_cli import kanban_db
from hermes_cli.config import cfg_get
from hermes_cli.config_effective import load_root_config
from hermes_cli.kanban_board_ref import BoardRef, swept
from hermes_cli.kanban_db_graph import lane_cards
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_CHAT_HOSTS = ("discord.com", "discord.gg", "t.me")
_IMAGE = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_SAY_WORDS = 5


def _link(url: Any) -> Optional[dict]:
    """``{"url", "image"}`` for an http(s) address, else None (the page puts it in ``href`` / ``src``)."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:  # e.g. an unclosed ``[``
        return None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return {"url": parts.geturl(), "image": parts.path.lower().endswith(_IMAGE)}


def spoken(choices: list[str]) -> list[str]:
    """A short answer per option that tells them apart: its first clause (``"A: only if …"`` -> ``"A"``),
    cut to a few words; ``option A`` where that would be ambiguous."""
    says = []
    for choice in choices:
        clause = re.split(r"[,;:.(]\s|\s[-–—]\s", f"{choice} ", maxsplit=1)[0]
        says.append(" ".join(clause.split()[:_SAY_WORDS]).rstrip(",;:."))
    folded = [say.casefold() for say in says]
    return [say if say and folded.count(say.casefold()) == 1 else f"option {option_mark(i)}" for i, say in enumerate(says)]


def _options(choices: list[str], recommend: bool) -> list[dict]:
    return [{"text": text, "say": say, "recommended": recommend and i == 0}
            for i, (text, say) in enumerate(zip(choices, spoken(choices)))]


def _homes() -> list[Path]:
    root = get_default_hermes_root()
    return [root, *sorted(p for p in (root / "profiles").glob("*") if p.is_dir())]


def _questions(homes: list[Path], unread: list[str]) -> tuple[list[dict], list[str]]:
    """The open questions put to the owner, and how many others were left out, by reason.

    A record names the person asked by that platform's user id, so only ``<platform>.ask_owner_id`` can say
    it is the owner. Whatever cannot be shown to be theirs is counted, never listed.
    """
    config = load_root_config()
    rows, others, unparsed = [], 0, 0
    no_owner: Counter[str] = Counter()
    for home in homes:
        for path, record in ask_store.records(ask_store.asks_dir(home)):
            if record is None:
                unread.append(f"saved question {path.stem[:8]}")
                continue
            still_open = [(i, q) for i, q in enumerate(record["questions"]) if ask_store.is_open(q)]
            chat = parse_session_key(record["session_key"])
            if chat is None:
                unparsed += len(still_open)
                continue
            owner = str(cfg_get(config, chat["platform"], "ask_owner_id") or "").strip()
            if not owner:
                no_owner[chat["platform"]] += len(still_open)
                continue
            if str(record.get("user_id") or "") != owner:
                others += len(still_open)
                continue
            rows += [{
                "id": f"{record['id']}:{i}", "question": q["question"],
                "options": _options(q["choices"], recommend=not q.get("hands_on")),
                "irreversible": q["irreversible"], "blocks": q.get("blocks") or None, "link": _link(q.get("link")),
                "asked_at": record.get("asked_at") or path.stat().st_mtime, "card": None,
                "session": (home, "key", record["session_key"]),
            } for i, q in still_open]
    reasons = [(others, "not put to you (to somebody else, or in a turn no person started)"),
               *((n, f"from {platform}, where your user id is not set ({platform}.ask_owner_id)")
                 for platform, n in sorted(no_owner.items())),
               (unparsed, "whose chat could not be told from its record")]
    return rows, [f"{n} {why}" for n, why in reasons if n]


def _board_cards(ref: BoardRef, lane: str) -> list[dict]:
    rows, slug = [], ref.slug
    for card in lane_cards(ref, lane):
        links = [link for url in _URL.findall(card["body"] or "") if (link := _link(url.rstrip(".,;:")))
                 and urlsplit(link["url"]).hostname not in _CHAT_HOSTS]
        rows.append({
            "id": f"{slug}:{card['id']}", "question": card["title"],
            "options": _options(["Done", "Not today"], recommend=False), "irreversible": False,
            "blocks": "; ".join(card["waiting"]) or None, "link": links[0] if links else None,
            "asked_at": card["created_at"], "card": {"id": card["id"], "board": slug},
            "session": (None, "id", card["session_id"]),
        })
    return rows


def _cards(lane: str, unread: list[str]) -> list[dict]:
    rows = []
    for ref in swept(kanban_db.list_boards(include_archived=False)):
        try:
            if ref.db_path.exists():
                rows += _board_cards(ref, lane)
        except (sqlite3.Error, OSError):
            logger.warning("needs-you: board %s cannot be read", ref.slug, exc_info=True)
            unread.append(f"board {ref.slug}")
    return rows


def _chat(origin: Any) -> Optional[dict]:
    if not isinstance(origin, dict) or not origin.get("chat_id"):
        return None
    platform, chat_id = str(origin.get("platform") or ""), str(origin.get("thread_id") or origin["chat_id"])
    url = None
    if platform == "discord" and chat_id.isdigit():
        scope = str(origin.get("scope_id") or origin.get("guild_id") or "@me")
        url = f"https://discord.com/channels/{scope}/{chat_id}"
    return {"name": str(origin.get("chat_name") or platform), "url": url}


def _attach_chats(rows: list[dict], homes: list[Path], unread: list[str]) -> None:
    """Replace each row's ``session`` (``(home, kind, value)``) with the ``chat`` it was asked in.

    Profiles can share a session key, so a question's is looked up only in the profile that saved it. A card
    names a session id, which is unique, without its profile (``home`` None): every profile is tried.
    """
    wanted = {row["session"] for row in rows}
    chats: dict[tuple, Optional[dict]] = {}
    for home in homes:
        missing = [want for want in wanted if want[2] and want not in chats and want[0] in (None, home)]
        if not missing or not (home / "state.db").is_file():
            continue
        try:
            with open_persistence_reader(home) as store:
                for want in missing:
                    _, kind, value = want
                    ref = store.sessions.title_by_id_or_key(session_key=value) if kind == "key" else None
                    record = store.sessions.get(ref.session_id if ref else value) if ref or kind == "id" else None
                    if record is not None:
                        chats[want] = _chat(dict(record.origin) if record.origin else None)
        except (OSError, *STORE_FAILURES):
            logger.warning("needs-you: sessions of %s cannot be read", home, exc_info=True)
            unread.append(f"chats of {home.name}")
    for row in rows:
        row["chat"] = chats.get(row.pop("session"))


def collect(lane: str) -> dict:
    """``{"rows": newest first, "unread": [what could not be read], "left_out": [how many questions, why]}``."""
    homes, unread = _homes(), []
    questions, left_out = _questions(homes, unread)
    rows = questions + _cards(lane, unread)
    _attach_chats(rows, homes, unread)
    rows.sort(key=lambda row: row["asked_at"], reverse=True)
    return {"rows": rows, "unread": unread, "left_out": left_out}


def enabled() -> bool:
    return bool(ask_store.owner_lane())


def endpoint() -> dict:
    """``GET /api/plugins/kanban/needs-you``."""
    lane = ask_store.owner_lane()
    if not lane:
        raise HTTPException(status_code=404, detail="dashboard.kanban.needs_you is off")
    return collect(lane)
