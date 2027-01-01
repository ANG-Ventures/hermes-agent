"""Saved questions nobody waits for (``clarify(wait=false)``): the record every surface shares.

One JSON file per question message under ``<HERMES_HOME>/gateway/asks``. The lasting buttons
(``gateway/ask_taps.py``; Discord and Telegram) look a tap up here, the asking agent closes a question
here, and the dashboard's "Needs you" list (``hermes_cli/kanban_needs_you.py``) reads it. A question is
open until it is answered or closed; the file goes with its last open question.

``dashboard.kanban.needs_you`` in the root config is the one switch for the list and for what feeds it:
empty (default) = off; the owner's card lane (``human:<name>``) = on. Off, only the buttons' own record is
written, and only a question with buttons carries a ``ref`` (the id its agent closes it by).

Who tapped a button is a second record, ``Tap``, in a folder of its own beside the questions
(``<HERMES_HOME>/gateway/ask-answers/<ref>.json``): it outlives the question, so a gate can prove afterwards that a
person chose something. Both folders are in the home of the bot that posted the question, also when the chat is routed
to another profile.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

from agent.i18n import t
from approval.clarify_gateway import option_mark
from utils import atomic_json_write
from hermes_cli.config import cfg_get
from hermes_cli.config_effective import RootConfigUnavailable, load_root_config
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

LOCK = threading.Lock()  # read-modify-write of a record; taps and closes can race
TAP_KEEP_S = 48 * 3600  # a gate may ask about a tap for a day; the first tap after this drops the record


def owner_lane() -> str:
    """The owner's card lane when the "Needs you" list is on, else ``""``."""
    try:
        value = cfg_get(load_root_config(), "dashboard", "kanban", "needs_you")
    except RootConfigUnavailable:
        return ""
    lane = str(value or "").strip().lower()
    return lane if lane == "human" or (lane.startswith("human:") and lane != "human:") else ""


def asks_dir(home: Optional[Path] = None) -> Path:
    return (home or get_hermes_home()) / "gateway" / "asks"


def load(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None


def is_open(question: dict) -> bool:
    return question["answer"] is None and not question.get("closed_at")


def new_record(questions: list[dict], *, user_id: Any, session_key: str) -> dict:
    return {"id": uuid.uuid4().hex, "user_id": str(user_id or ""), "session_key": session_key,
            "asked_at": time.time(), "questions": [{**q, "answer": None} for q in questions]}


def write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(path, record)


def write_or_drop(path: Path, record: dict) -> None:
    """Store a changed record; caller holds ``LOCK``."""
    if any(is_open(q) for q in record["questions"]):
        atomic_json_write(path, record)
    else:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Tap:
    """One button answer as the platform reported it. ``tapped_by`` is the platform's own user id, never the asker's
    or an agent's word. Platform ids are strings: they do not fit a JSON number."""

    platform: str
    ref: str  # the id the asking agent got for the question; a question it waits for has only its ``ask_id``
    ask_id: str
    question_number: int  # from 1, within the ask
    question: str
    choice: str
    choice_index: int  # from 0
    tapped_by: str
    tapped_at: float  # the platform's time, Unix seconds; ours on Telegram, which gives none
    interaction_id: str
    channel_id: str
    message_id: str
    session_key: str  # the chat that asked


def question_ref(record: dict, q: int) -> str:
    """The id question ``q`` is known by. One saved while the list was off may have no ``ref``: its place names it."""
    return record["questions"][q].get("ref") or f"{record['id'][:8]}-{q}"


def _tap_path(directory: Path, ref: str) -> Path:
    return directory.parent / "ask-answers" / f"{ref}.json"


def save_tap(directory: Path, tap: Tap) -> None:
    """Keep ``tap`` beside the questions in ``directory``. One file per question: a later tap replaces it."""
    path = _tap_path(directory, tap.ref)
    with LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, asdict(tap), mode=0o600)
        for old in path.parent.glob("*.json"):
            with suppress(OSError):  # an old file that will not go is no reason to lose this tap
                if old.stat().st_mtime < time.time() - TAP_KEEP_S:
                    old.unlink()


def void_tap(directory: Path, ref: str) -> None:
    """The tap did not count: its answer was not delivered, so the question is open again."""
    with LOCK:
        _tap_path(directory, ref).unlink(missing_ok=True)


def card_text(q: dict) -> str:
    """One question as a 1-3-1: the problem, its lettered options, the recommendation (always the first option)."""
    why = f". {q['why']}" if q.get("why") else ""
    return "\n".join([
        t("gateway.clarify.problem", number=q["prefix"], question=q["question"]),
        *(t("gateway.clarify.option_line", index=option_mark(i), choice=choice) for i, choice in enumerate(q["choices"])),
        t("gateway.clarify.rec", choice=f"{option_mark(0)}{why}")])


def settled_text(q: dict) -> str:
    """``card_text`` with the answer, or that the question was closed, under it."""
    if q["answer"] is not None:
        return f"{card_text(q)}\n{t('gateway.clarify.answered', response=q['answer'])}"
    return f"{card_text(q)}\n{t('gateway.clarify.closed')}" if q.get("closed_at") else card_text(q)


def typed_text(questions: list[dict]) -> str:
    """Questions as text, for a chat without buttons. Questions are numbered and options lettered, so one reply can
    answer several ("1A, 2B")."""
    lines = [line for q in questions for line in (card_text(q), "")]
    several = any(q["prefix"] for q in questions)
    return "\n".join([*lines, t("gateway.clarify.hint_several" if several else "gateway.clarify.hint_single")])


def save_typed(directory: Path, questions: list[dict], *, user_id: Any, session_key: str) -> None:
    """Keep questions posted without buttons; only the "Needs you" list needs them.

    They are in the chat already, so a failed save is logged, not raised: the caller still has to start the
    timer that reaches the owner.
    """
    if owner_lane():
        record = new_record(questions, user_id=user_id, session_key=session_key)
        try:
            write(directory / f"{record['id']}.json", record)
        except OSError:
            logger.exception("posted question could not be saved, so it is not listed: session=%s", session_key)


def _well_formed(record: Any) -> bool:
    """Whether a saved file has the shape ``new_record`` writes (``asked_at`` came later, so it may be absent)."""
    if not isinstance(record, dict) or not isinstance(record.get("questions"), list) or not record["questions"]:
        return False
    try:
        json.dumps(record, ensure_ascii=False).encode()
    except UnicodeEncodeError:  # half an emoji (a lone surrogate): no page can be sent with it
        return False
    asked_at = record.get("asked_at", 0)
    return (isinstance(record.get("id"), str) and isinstance(record.get("session_key"), str)
            and isinstance(asked_at, (int, float)) and 0 <= asked_at < 1e12  # also refuses NaN
            and all(_well_formed_question(q) for q in record["questions"]))


def _well_formed_question(q: Any) -> bool:
    return (isinstance(q, dict) and "answer" in q and isinstance(q.get("question"), str)
            and isinstance(q.get("irreversible"), bool) and isinstance(q.get("blocks") or "", str)
            and isinstance(q.get("why") or "", str)
            and isinstance(q.get("choices"), list) and bool(q["choices"])
            and all(isinstance(choice, str) for choice in q["choices"]))


def records(directory: Path) -> Iterator[tuple[Path, Optional[dict]]]:
    """Every saved record; ``None`` for a file that cannot be read or is not a question record."""
    for path in sorted(directory.glob("*.json")):
        try:
            record = load(path)
            well_formed = _well_formed(record)
        except (OSError, ValueError, RecursionError):  # RecursionError: nested too deep
            logger.warning("saved question %s cannot be read", path, exc_info=True)
            yield path, None
            continue
        if record is None:  # answered or closed meanwhile (or a bare ``null``)
            if path.exists():
                yield path, None
        elif well_formed:
            yield path, record
        else:
            logger.warning("saved question %s has the wrong shape", path)
            yield path, None


def close(directory: Path, refs: list[str], *, session_key: str) -> tuple[dict, list[dict]]:
    """Close the questions ``refs`` names, for the chat that asked them only. Also returns the records it changed.

    ``{"closed": [ref], "open": [{"id", "question"}]}``: ``open`` is what this chat still has waiting, so
    an agent that lost an id finds it again.
    """
    closed, still_open, changed = [], [], []
    with LOCK:
        for path, record in records(directory):
            if record is None or record["session_key"] != session_key:
                continue
            mine = [(question_ref(record, i), q) for i, q in enumerate(record["questions"]) if is_open(q)]
            hit = [(ref, q) for ref, q in mine if ref in refs]
            for ref, question in hit:
                question["closed_at"] = time.time()
                closed.append(ref)
            if hit:
                write_or_drop(path, record)
                changed.append(record)
            still_open += [{"id": ref, "question": q["question"]} for ref, q in mine if is_open(q)]
    if closed:
        logger.info("questions closed by the asking agent: %s session=%s", ", ".join(closed), session_key)
    return {"closed": closed, "open": still_open}, changed
