"""Session mirroring for cross-platform message delivery.

When a message is sent to a platform (send_message or cron delivery), append a
"delivery-mirror" record to the target session's transcript so the receiving-side
agent knows what was sent.  Standalone: works from CLI, cron and gateway contexts.
"""

import enum
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from gateway import host_pin
from hermes_cli.config import get_hermes_home

logger = logging.getLogger(__name__)

_SESSIONS_DIR = get_hermes_home() / "sessions"
_SESSIONS_INDEX = _SESSIONS_DIR / "sessions.json"
_SESSIONS_INDEX_AT_IMPORT = _SESSIONS_INDEX


def _resolve_sessions_index() -> Path:
    """Active profile's ``sessions.json`` at call time: the patched ``_SESSIONS_INDEX`` when a test
    changed it, else live profile-scoped HERMES_HOME — under the multiplexed gateway one process
    serves every profile, so the import-time constant would resolve every profile's pre-migration
    session lookup against the launch profile's index."""
    return (_SESSIONS_INDEX if _SESSIONS_INDEX != _SESSIONS_INDEX_AT_IMPORT
            else get_hermes_home() / "sessions" / "sessions.json")


class Mirror(enum.Enum):
    """What ``mirror_to_session`` did with one message. True only for ``MIRRORED``: that is what the sender is
    told. A caller that would write the message again on a false answer asks for ``WRITTEN``."""
    NOT_WRITTEN = "not written"     # the transcript does not hold it
    WRITTEN = "written"             # the transcript holds it, and it is not "mirrored" to the sender: the chat
    #                                 runs on a pool computer, which never sees it, or its marker failed
    MIRRORED = "mirrored"

    def __bool__(self) -> bool:
        return self is Mirror.MIRRORED


def _origin_user_id(entry: dict) -> str:
    return str((entry.get("origin") or {}).get("user_id") or "")


def mirror_to_session(
    platform: str, chat_id: str, message_text: str, source_label: str = "cli", thread_id: Optional[str] = None,
    user_id: Optional[str] = None, role: str = "assistant", session_id: Optional[str] = None,
) -> Mirror:
    """Append a delivery-mirror message to the target session's SQLite transcript; while a turn runs there, the
    message waits in the store and lands behind that turn's rows when it ends.

    Pass ``session_id`` when the caller already holds the exact session (e.g. the
    cron in_channel seed) to skip the origin scan, which drops the mirror when a bare
    target's room can't be told apart (no General/thread-1 and no flat session).
    Text that is NOT the agent speaking (e.g. a cron brief) must pass
    ``role="user"``: ``mirror`` metadata is dropped at the SQLite boundary, so an
    assistant-role mirror replays as a real turn and yields assistant→assistant
    pairs that break strict-alternation providers, while a user-role mirror
    collapses safely via the consecutive-user merge.
    ``Mirror.NOT_WRITTEN`` for no matching session or an error. Never raises. ``Mirror.WRITTEN``, false as
    "mirrored", with the message written and a line owed to the chat, when the chat runs on a pool computer
    (``placement.sessions: fabric``).

    ``role`` defaults to ``"assistant"`` — correct for the interactive ``send_message`` mirror, where the
    mirrored text is the agent's own outgoing reply (a genuine assistant turn). See #2221.
    """
    try:
        if not session_id:
            session_id = _find_session_id(platform, str(chat_id), thread_id=thread_id, user_id=user_id)
        if not session_id:
            logger.warning(
                "Mirror: no session found for %s:%s thread=%s user=%s (explicit_id=none, origin-scan bailed)",
                platform, chat_id, thread_id, user_id,
            )
            return Mirror.NOT_WRITTEN
        # Before the write: a chat pinned before its first message must not be placed without this message. A
        # marker with no message errs safe (the chat is not placed); a message with no marker is the fault, so a
        # marker that cannot be written fails the mirror (the warning below, and False to the sender).
        written = False
        try:
            with host_pin.writing_outside_a_turn(get_hermes_home(), session_id) as outside:
                _append_to_sqlite(session_id, {
                    "role": role, "content": message_text, "timestamp": datetime.now().isoformat(),
                    "mirror": True, "mirror_source": source_label,
                })
                written = True
        except OSError as error:
            if not written:
                logger.warning("Mirror: not written into session %s: its fabric marker could not be written: %s",
                               session_id, error)
                return Mirror.NOT_WRITTEN
            logger.warning("Mirror: written into session %s, and its fabric marker could not be written: %s",
                           session_id, error)
            return Mirror.WRITTEN
        if outside.unseen_on is not None:
            # The chat runs on a pool computer, which reads its own store and the central copy: it never sees
            # this message. Not "mirrored" to the sender, and the chat's next reply says so (``fabric-unseen``).
            logger.warning("Mirror: session %s is on %s, which does not have this message; its next reply says so",
                           session_id, outside.unseen_on or "a pool computer")
            return Mirror.WRITTEN
        logger.debug("Mirror: wrote to session %s (from %s)", session_id, source_label)
        return Mirror.MIRRORED
    except Exception as e:
        # WARNING, not debug: a silent mirror drop is the cron continuation-amnesia bug.
        logger.warning("Mirror failed for %s:%s thread=%s user=%s session=%s: %s", platform, chat_id, thread_id, user_id, session_id, e)
        return Mirror.NOT_WRITTEN


def _find_session_id(platform: str, chat_id: str, thread_id: Optional[str] = None, user_id: Optional[str] = None) -> Optional[str]:
    """Active session_id for a platform + chat_id pair.

    state.db is primary; sessions.json is the pre-migration fallback.  DM keys
    don't embed the chat_id ("agent:main:telegram:dm"), so match on the persisted
    origin.  With *user_id*, exact sender matches win; several same-chat candidates
    with no user match → None rather than contaminate another participant's session.

    A bare (thread-less) target names the chat itself, never "any room in it": probe the
    General room (thread "1"), the flat session, then a thread keyed on its own id (Discord
    thread channels store ``chat_id == thread_id``); none → None. An unfiltered scan returned
    the newest-started room of a threaded chat instead. Every probe runs against state.db
    before the sessions.json fallback, so a stale JSON entry never beats a live row. A file the gateway has
    replaced with state.db is not read: state.db's "no match" can be a refusal to pick a participant.
    """
    probes = (str(thread_id),) if thread_id is not None else ("1", "", str(chat_id))
    sessions_index = _resolve_sessions_index()
    try:
        from gateway.session_persistence import routing_file_finished
        from persistence_assembly import open_persistence, profile_scope
        with open_persistence(profile_scope()) as store:
            for probe in probes:
                session_id = store.routing.session_for_origin(platform=platform, chat_id=chat_id, thread_id=probe, user_id=user_id)
                if session_id:
                    return str(session_id)
            if routing_file_finished(store, sessions_index):
                return None
    except Exception as e:
        logger.debug("Mirror state.db session lookup failed: %s", e)

    if not sessions_index.exists():
        return None
    try:
        data = json.loads(sessions_index.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    for probe in probes:
        session_id = _find_in_sessions_index(data, platform, chat_id, probe, user_id)
        if session_id:
            return session_id
    return None


def _find_in_sessions_index(data: dict, platform: str, chat_id: str, thread_id: str,
                            user_id: Optional[str]) -> Optional[str]:
    """One exact-thread lookup in the pre-migration ``sessions.json`` index."""
    def _matches(entry: dict) -> bool:
        origin = entry.get("origin") or {}
        return ((origin.get("platform") or entry.get("platform", "")).lower() == platform.lower()
                and str(origin.get("chat_id", "")) == str(chat_id)
                and str(origin.get("thread_id") or "") == thread_id)

    # Keys starting with "_" (e.g. the gateway's "_README") are metadata sentinels.
    candidates = [e for k, e in data.items() if not str(k).startswith("_") and isinstance(e, dict) and _matches(e)]
    if not candidates:
        return None
    if user_id:
        exact_user_matches = [e for e in candidates if _origin_user_id(e) == str(user_id)]
        if exact_user_matches:
            candidates = exact_user_matches
        elif len(candidates) > 1:
            return None
    elif len(candidates) > 1 and len({u.strip() for u in map(_origin_user_id, candidates) if u.strip()}) > 1:
        return None
    return max(candidates, key=lambda entry: entry.get("updated_at", "")).get("session_id")


def _append_to_sqlite(session_id: str, message: dict) -> None:
    """Append a message to the SQLite session database.

    Raises on failure: ``mirror_to_session`` reports ``False`` (and warns) only when the
    exception reaches it — swallowing it here made every failed write look mirrored (#10130).
    """
    from persistence_assembly import open_persistence, profile_scope

    with open_persistence(profile_scope()) as store:
        # Never into a running turn: the agent's own ``hermes send`` commits here while its tool call runs.
        store.messages.append_outside_turn(session_id, message.get("role", "assistant"), message.get("content"))
