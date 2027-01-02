"""Answer buttons that last, the half every chat platform shares (``clarify(wait=false)``).

A platform's ``ask_buttons`` module posts one message per question and reads its own taps; who may tap, the claim on a
question, the delivery of the pick as an ordinary message and the closing by a reply are here. The records are
``gateway/ask_store.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Optional

from agent.i18n import t
from gateway import ask_store, owner_reach
from gateway.session_identity import replace_source
from hermes_cli.conversations import ConversationStoreUnavailable

logger = logging.getLogger(__name__)

IN_FLIGHT: set[tuple[str, int]] = set()  # (ask id, question) whose answer is on its way to the session


def enabled(adapter) -> bool:
    """Kill switch ``<platform>.ask_buttons`` (default on)."""
    return str((adapter.config.extra or {}).get("ask_buttons", True)).strip().lower() not in {"false", "0", "no", "off"}


def configured_owner(adapter) -> str:
    return str((adapter.config.extra or {}).get("ask_owner_id") or "").strip()


def tap_owner(adapter, source) -> Optional[str]:
    """The one user id whose tap counts, or None when this ask must be typed.

    ``<platform>.ask_owner_id`` when set, else the person this turn answers. None when there is no such
    person (cron or another bot started the turn), when somebody other than the configured owner is
    talking, or when the owner's own messages in this chat would open a different session.
    """
    configured = configured_owner(adapter)
    user_id = str(source.user_id or "")
    person = user_id if user_id.isdigit() and not source.is_bot else ""
    owner = configured or person
    if not owner or (person and person != owner):
        return None
    try:
        if owner != user_id and (adapter._source_session_key(replace_source(source, user_id=owner))
                                 != adapter._source_session_key(source)):
            return None
    except ConversationStoreUnavailable:
        return None  # the question goes out all the same, to be answered in words
    return owner


# ── store ───────────────────────────────────────────────────────────────────────────────────────

def record_path(adapter, ask_id: str) -> Path:
    return adapter._asks_dir / f"{ask_id}.json"


def claim(adapter, ask_id: str, user_id: str, q: int) -> tuple[str, Optional[dict]]:
    """Take question ``q`` for this tap: ``("ok" | "refused" | "answered", record)``. A claim lives in
    memory until the answer is delivered (``answer``) or given back (``IN_FLIGHT.discard``)."""
    with ask_store.LOCK:
        record = ask_store.load(record_path(adapter, ask_id))
        if record is None:
            return "answered", None
        if user_id != record["user_id"] or user_id != (configured_owner(adapter) or user_id):
            return "refused", record
        if not ask_store.is_open(record["questions"][q]) or (ask_id, q) in IN_FLIGHT:
            return "answered", record
        IN_FLIGHT.add((ask_id, q))
        return "ok", record


def answer(path: Path, q: int, c: int) -> Optional[dict]:
    """Store a delivered answer and return the record; the file goes with its last open question."""
    with ask_store.LOCK:
        record = ask_store.load(path)
        if record is None:
            return None
        question = record["questions"][q]
        question["answer"] = question["choices"][c]
        ask_store.write_or_drop(path, record)
        IN_FLIGHT.discard((record["id"], q))
    owner_reach.close(record["session_key"], [ask_store.question_ref(record, q)])
    return record


def _close_replied(adapter, message_id: str, user_id: str, chat_id: Optional[str]) -> Optional[dict]:
    """Close the question whose message ``user_id`` replied to, and return its record."""
    with ask_store.LOCK:
        for path, record in ask_store.records(adapter._asks_dir):
            if (record is not None and record.get("message_id") == message_id and record["user_id"] == user_id
                    and chat_id in (None, record["channel_id"])):
                for question in record["questions"]:
                    question["closed_at"] = time.time()
                ask_store.write_or_drop(path, record)
                break
        else:
            return None
    owner_reach.close(record["session_key"], [ask_store.question_ref(record, q) for q in range(len(record["questions"]))])
    return record


def save_message(path: Path, channel_id: str, message_id: str) -> None:
    """Note where the question was posted, so that it can be redrawn without a tap."""
    with ask_store.LOCK:
        record = ask_store.load(path)
        if record is not None:  # None: tapped already
            ask_store.write(path, {**record, "channel_id": channel_id, "message_id": message_id})


def close_replied(adapter, event, *, chat_id: Optional[str] = None) -> None:
    """A turn took the owner's reply to a question, typed or by voice: its buttons are done. ``chat_id``: where the
    reply is, on a platform that numbers the messages of each chat apart."""
    task = asyncio.create_task(
        _settle_reply(adapter, str(event.reply_to_message_id), str(event.sender_id() or ""), chat_id))
    adapter._background_tasks.add(task)
    task.add_done_callback(adapter._background_tasks.discard)


async def _settle_reply(adapter, message_id: str, user_id: str, chat_id: Optional[str]) -> None:
    try:
        record = await asyncio.to_thread(_close_replied, adapter, message_id, user_id, chat_id)
    except OSError:
        logger.exception("[%s] the question in message %s could not be closed by a reply", adapter.name, message_id)
        return
    if record is not None:
        logger.info("[%s] ask %s: closed by a reply", adapter.name, record["id"])
        await adapter.redraw_asks([record])


# ── the tap ─────────────────────────────────────────────────────────────────────────────────────

async def record_tap(asks_dir: Path, tap: ask_store.Tap) -> None:
    """Save who tapped. A failed save does not hold the answer back; it only proves nothing afterwards."""
    try:
        await asyncio.to_thread(ask_store.save_tap, asks_dir, tap)
    except OSError:
        logger.exception("ask %s: who tapped could not be saved", tap.ask_id)
        await void_tap(asks_dir, tap.ref)  # an earlier tap's record must not stand for this one


async def void_tap(asks_dir: Path, ref: str) -> None:
    """Take back ``record_tap``: the answer did not reach the session."""
    try:
        await asyncio.to_thread(ask_store.void_tap, asks_dir, ref)
    except OSError:
        logger.exception("ask %s: the record of an undelivered tap could not be removed", ref)


def _paused_notice(source) -> Optional[str]:
    """The notice the runner would refuse this turn with, read in the home it checks the pause in: the
    routed profile's, for the primary bot and for a secondary bot (``_routed_runtime_home``)."""
    from agent.estop import paused_reply
    from gateway.session_identity import identity_of
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    identity = identity_of(source)
    if identity is None:
        return paused_reply()
    token = set_hermes_home_override(identity.runtime_home)
    try:
        return paused_reply()
    finally:
        reset_hermes_home_override(token)


def _refusal(adapter, event) -> Optional[str]:
    """Why the runner would drop this tap, else None. It decides only after the adapter accepted the event, too late
    to keep the question open, so ask first. A drain or a full gateway refuses only a new turn: behind a running one
    the tap waits like any message."""
    notice = _paused_notice(event.source)
    runner = adapter.gateway_runner
    if notice is not None or runner is None:
        return notice
    key = adapter._event_session_key(event)
    draining = (runner._draining or runner._external_drain_active) and not runner._is_session_running(key)
    if runner._mute_drops(event) or draining or runner._active_session_limit_message(key) is not None:
        return t("platform.discord.prompt.clarify_not_delivered")
    return None


def tap_text(question: dict, c: int) -> str:
    """The message a tap stands for. The leading quote also keeps a pick such as "/stop" from being read as a command."""
    return f"> {' '.join(question['question'].split())}\n\n{question['choices'][c]}"


async def deliver(adapter, event, record: dict, q: int, tap: ask_store.Tap) -> Optional[str]:
    """Hand the claimed tap to the session as the owner's message ``event``. None when it was taken, else the notice for
    who tapped: the claim is given back then, so the question can be tapped again."""
    # This answers its own question only, never a newer prompt the session is waiting on.
    event.allow_gateway_control = False
    # Intake refuses it when this chat's messages now open another session, e.g. after ``group_sessions_per_user`` changed.
    event.metadata = {**(event.metadata or {}), "gateway_session_key": record["session_key"]}
    ask_id = record["id"]
    try:
        key = adapter._event_session_key(event)
    except ConversationStoreUnavailable:
        key = None  # told below, to who tapped: the question stays open, there is nothing to send again
    logger.info("[%s] ask %s: question %d answered, asked in %s, answer goes to %s",
                adapter.name, ask_id, q + 1, record["session_key"], key)
    undelivered = (t("platform.discord.prompt.clarify_not_delivered") if key is None
                   else _refusal(adapter, event))  # the key above pinned its identity
    if undelivered is None:
        await record_tap(adapter._asks_dir, tap)
        try:
            await adapter.handle_message(event)
            delivered = event._gateway_accepted  # False when refused without raising, e.g. a full queue
        except Exception:
            logger.exception("[%s] ask %s: tap could not be delivered", adapter.name, ask_id)
            delivered = False
        if not delivered:
            await void_tap(adapter._asks_dir, tap.ref)  # before the question can be tapped again
            undelivered = t("platform.discord.prompt.clarify_not_delivered")
    if undelivered is not None:
        logger.info("[%s] ask %s: question %d reopened, answer not delivered", adapter.name, ask_id, q + 1)
        IN_FLIGHT.discard((ask_id, q))
    return undelivered
