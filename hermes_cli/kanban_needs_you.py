"""The dashboard's read-only "Needs you" list: open saved questions plus cards in the owner's lane.

Questions come from every profile's ``gateway/ask_store`` directory, cards from every live board. Nothing
here writes. What cannot be read is named in ``unread`` instead of being left out silently.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import HTTPException

from gateway import ask_store
from persistence.core.errors import STORE_FAILURES
from persistence_assembly import open_persistence_reader
from hermes_cli import kanban_db
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.config import cfg_get
from hermes_cli.config_effective import load_root_config
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

#: ``scheduled`` is parked until later and ``triage`` is not agreed work: neither needs the owner now.
_CARD_STATUSES = ("todo", "ready", "running", "review", "blocked")
_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_CHAT_HOSTS = ("discord.com", "discord.gg", "t.me")
_IMAGE = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_SAY_WORDS = 5


def _link(url: Any) -> Optional[dict]:
    """``{"url", "image"}`` for an http(s) address, else None (the page puts it in ``href`` / ``src``)."""
    parts = urlsplit(str(url or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return {"url": parts.geturl(), "image": parts.path.lower().endswith(_IMAGE)}


def spoken(choices: list[str]) -> list[str]:
    """A short answer per option that tells them apart: its first clause (``"A: only if …"`` -> ``"A"``),
    cut to a few words; ``option N`` where that would be ambiguous."""
    says = []
    for choice in choices:
        clause = re.split(r"[,;:.(]\s|\s[-–—]\s", f"{choice} ", maxsplit=1)[0]
        says.append(" ".join(clause.split()[:_SAY_WORDS]).rstrip(",;:."))
    folded = [say.casefold() for say in says]
    return [say if say and folded.count(say.casefold()) == 1 else f"option {i}" for i, say in enumerate(says, start=1)]


def _options(choices: list[str], recommend: bool) -> list[dict]:
    return [{"text": text, "say": say, "recommended": recommend and i == 0}
            for i, (text, say) in enumerate(zip(choices, spoken(choices)))]


def _homes() -> list[Path]:
    root = get_default_hermes_root()
    return [root, *sorted(p for p in (root / "profiles").glob("*") if p.is_dir())]


def _questions(homes: list[Path], unread: list[str]) -> list[dict]:
    owner = str(cfg_get(load_root_config(), "discord", "ask_owner_id") or "").strip()
    rows = []
    for home in homes:
        for path, record in ask_store.records(ask_store.asks_dir(home)):
            if record is None:
                unread.append(f"saved question {path.stem[:8]}")
                continue
            asked_of = str(record.get("user_id") or "")
            if owner and asked_of.isdigit() and asked_of != owner:
                continue  # somebody else's question
            rows += [{
                "id": f"{record['id']}:{i}", "question": q["question"],
                "options": _options(q["choices"], recommend=not q.get("hands_on")),
                "irreversible": bool(q["irreversible"]), "blocks": q.get("blocks") or None, "link": _link(q.get("link")),
                "asked_at": record.get("asked_at") or path.stat().st_mtime, "card": None,
                "session": {"key": record["session_key"]},
            } for i, q in enumerate(record["questions"]) if ask_store.is_open(q)]
    return rows


def _board_cards(slug: str, lane: str) -> list[dict]:
    marks = ",".join("?" * len(_CARD_STATUSES))
    with closing(kbc.connect(board=slug, readonly=True)) as conn:
        cards = conn.execute(
            f"SELECT id, title, body, session_id, created_at FROM tasks WHERE lower(assignee) = ? AND status IN ({marks})",
            (lane, *_CARD_STATUSES)).fetchall()
        rows = []
        for card in cards:
            if not kanban_db._parents_satisfied(conn, card["id"]):
                continue  # waits on another card, not on the owner
            waiting = [r["title"] for r in conn.execute(
                "SELECT c.title FROM task_links l JOIN tasks c ON c.id = l.child_id WHERE l.parent_id = ? "
                "AND l.kind IN (?, ?) AND c.status NOT IN ('done', 'archived') ORDER BY c.created_at",
                (card["id"], *kanban_db.GATING_LINK_KINDS))]
            links = [link for url in _URL.findall(card["body"] or "") if (link := _link(url.rstrip(".,;:")))
                     and urlsplit(link["url"]).hostname not in _CHAT_HOSTS]
            rows.append({
                "id": f"{slug}:{card['id']}", "question": card["title"],
                "options": _options(["Done", "Not today"], recommend=False), "irreversible": False,
                "blocks": "; ".join(waiting) or None, "link": links[0] if links else None,
                "asked_at": card["created_at"], "card": {"id": card["id"], "board": slug},
                "session": {"id": card["session_id"]},
            })
    return rows


def _cards(lane: str, unread: list[str]) -> list[dict]:
    rows = []
    for board in kanban_db.enumerating_each(kanban_db.list_boards(include_archived=False)):
        slug = board["slug"]
        try:
            if kanban_db.kanban_db_path(board=slug).exists():
                rows += _board_cards(slug, lane)
        except (sqlite3.Error, OSError):
            logger.warning("needs-you: board %s cannot be read", slug, exc_info=True)
            unread.append(f"board {slug}")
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
    """Replace each row's ``session`` with the ``chat`` it was asked in, looked up once per session."""
    wanted = {next(iter(row["session"].items())) for row in rows}
    chats: dict[tuple, Optional[dict]] = {}
    for home in homes:
        missing = [key for key in wanted if key[1] and key not in chats]
        if not missing or not (home / "state.db").is_file():
            continue
        try:
            with open_persistence_reader(home) as store:
                for kind, value in missing:
                    ref = store.sessions.title_by_id_or_key(session_key=value) if kind == "key" else None
                    record = store.sessions.get(ref.session_id if ref else value) if ref or kind == "id" else None
                    if record is not None:
                        chats[kind, value] = _chat(dict(record.origin) if record.origin else None)
        except (OSError, *STORE_FAILURES):
            logger.warning("needs-you: sessions of %s cannot be read", home, exc_info=True)
            unread.append(f"chats of {home.name}")
    for row in rows:
        row["chat"] = chats.get(next(iter(row.pop("session").items())))


def collect(lane: str) -> dict:
    """``{"rows": newest first, "unread": [what could not be read]}``."""
    homes, unread = _homes(), []
    rows = _questions(homes, unread) + _cards(lane, unread)
    _attach_chats(rows, homes, unread)
    rows.sort(key=lambda row: row["asked_at"], reverse=True)
    return {"rows": rows, "unread": unread}


def enabled() -> bool:
    return bool(ask_store.owner_lane())


def endpoint() -> dict:
    """``GET /api/plugins/kanban/needs-you``."""
    lane = ask_store.owner_lane()
    if not lane:
        raise HTTPException(status_code=404, detail="dashboard.kanban.needs_you is off")
    return collect(lane)
