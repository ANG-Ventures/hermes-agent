"""One lasting id per chat, for every profile of an install: ``<root>/gateway/conversations.db``.

A chat's session key is rewritten (profile rename, Discord type merge, Matrix room shape), so a card
or a wake subscription that stores the key loses the chat. Here the key is an attribute of the row and
``conversation_id`` never changes. Design: ``docs/ontology/d3-runs-homes-wakes-delegations.md`` §6, §13.

``None`` and ``False`` mean the store was read and has no such row. A store that cannot be read, a
missing file included, raises :class:`ConversationStoreUnavailable`: the caller must keep its wake.
"""

from __future__ import annotations

import contextlib
import secrets
import sqlite3
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal, Optional

from gateway.session_identity import transport_profile_of
from sqlite_support import open_db, read_only_db_uri, secure_db_files
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_cli.sqlite_util import write_txn
from hermes_constants import fleet_home_for, get_process_hermes_home

if TYPE_CHECKING:
    from gateway.session import SessionSource

_BUSY_TIMEOUT_S = 5.0

# Run inside each upsert's transaction, so two first writers cannot race and no reader sees half of it.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS conversations (
  conversation_id TEXT PRIMARY KEY,      -- 'cnv_' + 16 hex, never reused
  profile TEXT NOT NULL,
  session_key TEXT,                      -- NULL for a CLI or TUI conversation
  platform TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  chat_id TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  participant_id TEXT NOT NULL DEFAULT '',
  participant_alt_id TEXT, chat_type TEXT, transport_profile TEXT,
  current_session_id TEXT NOT NULL,      -- what this chat runs; after /resume two chats can run one session
  state TEXT NOT NULL CHECK (state IN ('live','dead')),
  merged_into TEXT,                      -- the live survivor, never another merged row
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  UNIQUE (profile, session_key))""",
    # Partial: a CLI or TUI conversation and a merged row have no address.
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_address ON conversations
  (profile, platform, scope_id, chat_id, thread_id, participant_id) WHERE chat_id <> ''""",
    """CREATE TABLE IF NOT EXISTS conversation_sessions (
  profile TEXT NOT NULL, session_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  started_at INTEGER NOT NULL, PRIMARY KEY (session_id, profile))""",
)


class ConversationStoreUnavailable(RuntimeError):
    """The store could not be read or written. Never evidence that a conversation does not exist."""


class ConversationConflict(ValueError):
    """Refused: the key, address or session belongs to another conversation. Nothing was written."""

    def __init__(self, what: str, conversation_id: Optional[str], holder_id: str) -> None:
        self.conversation_id = conversation_id  # None: the refused row would have been a new one
        self.holder_id = holder_id
        super().__init__(f"{what}: {conversation_id or 'a new conversation'} refused, held by {holder_id}")


@dataclass(frozen=True)
class Conversation:
    conversation_id: str
    profile: str
    session_key: Optional[str]
    platform: str
    scope_id: str
    chat_id: str
    thread_id: str
    participant_id: str
    participant_alt_id: Optional[str]
    chat_type: Optional[str]
    transport_profile: Optional[str]
    current_session_id: str
    state: Literal["live", "dead"]
    created_at: int
    updated_at: int


_COLUMNS = ", ".join(f"c.{field.name}" for field in fields(Conversation))


def conversations_db_path() -> Path:
    # Not get_default_hermes_root: it sends a scratch home below ~/.hermes to the live store.
    return fleet_home_for(get_process_hermes_home()) / "gateway" / "conversations.db"


@contextlib.contextmanager
def _available(path: Path) -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OSError) as exc:
        raise ConversationStoreUnavailable(f"{path}: {exc}") from exc


@contextlib.contextmanager
def _read() -> Iterator[sqlite3.Connection]:
    """Read-only, so a read never creates the file and an absent one is an error, not an empty store."""
    path = conversations_db_path()
    with _available(path), contextlib.closing(
        connect_tracked(read_only_db_uri(path), uri=True, timeout=_BUSY_TIMEOUT_S, tracking_path=path)
    ) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


@contextlib.contextmanager
def _write(*, create: bool = False) -> Iterator[sqlite3.Connection]:
    """One write transaction. Only an upsert may *create*: a rekey or merge of a lost store is an error."""
    path = conversations_db_path()
    with _available(path):
        if not create and not path.exists():
            raise FileNotFoundError("no conversation store")
        path.parent.mkdir(parents=True, exist_ok=True)
        secure_db_files(path, create_main=create)  # before the first row: it holds every profile's chat addresses
        with contextlib.closing(
            open_db(path, db_label="conversations.db", busy_timeout_ms=int(_BUSY_TIMEOUT_S * 1000))
        ) as conn, write_txn(conn):
            for statement in _SCHEMA if create else ():
                conn.execute(statement)
            yield conn


def _live_id(conn: sqlite3.Connection, conversation_id: str) -> Optional[str]:
    row = conn.execute(
        "SELECT COALESCE(merged_into, conversation_id) FROM conversations WHERE conversation_id = ?",
        (conversation_id,)).fetchone()
    return row[0] if row else None


def _keyless_id(conn: sqlite3.Connection, profile: str, platform: Optional[str], session_id: str) -> Optional[str]:
    """The conversation of the CLI or TUI chat that runs *session_id*, or the survivor it was merged into.

    Its own row says so. The session index cannot: it follows a /resume of the session into another chat.
    A survivor in another profile is not an answer: that profile's copy of the session is another chat.
    """
    row = conn.execute(
        "SELECT c.conversation_id FROM conversations own JOIN conversations c "
        "ON c.conversation_id = COALESCE(own.merged_into, own.conversation_id) AND c.profile = own.profile "
        "WHERE own.profile = ? AND own.session_key IS NULL AND own.platform = ? AND own.current_session_id = ? "
        "ORDER BY own.state = 'live' DESC", (profile, platform, session_id)).fetchone()
    return row[0] if row else None


def _key_participant(session_key: str, chat_id: str, thread_id: str) -> str:
    """The member a per-member route is isolated to: what its key holds after the chat and thread.

    Read from the key and not from the source, whose sender is just the last one to speak when a group
    shares one conversation.
    """
    parts = session_key.split(":", 4)  # agent:<ns>:<platform>:<chat_type>:<rest>
    lane = ":".join(part for part in (chat_id, thread_id) if part)
    return f":{parts[4]}".partition(f":{lane}:")[2] if len(parts) == 5 and lane else ""


def _describe(source: SessionSource, session_key: Optional[str]) -> dict[str, Optional[str]]:
    """The row's columns that come from *source*. Local and keyless conversations have no address."""
    row: dict[str, Optional[str]] = {
        "platform": source.platform.value, "chat_type": source.chat_type,
        "transport_profile": transport_profile_of(source),
        "scope_id": "", "chat_id": "", "thread_id": "", "participant_id": "", "participant_alt_id": None,
    }
    if session_key is None or source.platform.value == "local":
        return row
    chat = str(source.chat_id or "")
    # The slot build_session_key uses: a channel message is keyed on the thread it will open.
    prospective = None if source.chat_type == "dm" else source.prospective_thread_id
    thread = str(source.thread_id or prospective or "")
    participant = _key_participant(session_key, chat, thread)
    if source.platform.value == "discord" and thread:
        chat, thread = thread, ""  # a thread is a channel, named with or without its parent (routing_owner_identity)
    row.update(scope_id=str(source.scope_id or ""), chat_id=chat, thread_id=thread)
    if participant:
        row["participant_id"] = participant
        ids = (str(i) for i in (source.user_id_alt, source.user_id) if i)
        row["participant_alt_id"] = next((i for i in ids if i != participant), None)
    return row


def _update(conn: sqlite3.Connection, conversation_id: str, **columns: object) -> None:
    """Update one row; a key or address that another row holds raises :class:`ConversationConflict`."""
    columns["updated_at"] = int(time.time())
    try:
        conn.execute(
            f"UPDATE conversations SET {', '.join(f'{name} = ?' for name in columns)} WHERE conversation_id = ?",
            (*columns.values(), conversation_id))
    except sqlite3.IntegrityError as exc:
        wanted = {**dict(conn.execute(
            "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()), **columns}
        _refuse(conn, wanted, conversation_id, exc)


def _refuse(conn: sqlite3.Connection, wanted: dict, conversation_id: Optional[str],
            exc: sqlite3.IntegrityError) -> None:
    """Turn a unique-index refusal of the row *wanted* into an error that names the holder."""
    holder = conn.execute(
        "SELECT conversation_id, session_key FROM conversations WHERE conversation_id IS NOT :own "
        "AND profile = :profile AND (session_key = :session_key OR (chat_id <> '' AND platform = :platform "
        "AND scope_id = :scope_id AND chat_id = :chat_id AND thread_id = :thread_id "
        "AND participant_id = :participant_id)) ORDER BY session_key IS :session_key DESC",
        {**wanted, "own": conversation_id}).fetchone()
    if holder is None:
        raise exc
    same_key = holder["session_key"] is not None and holder["session_key"] == wanted["session_key"]
    raise ConversationConflict("session key" if same_key else "address", conversation_id,
                               holder["conversation_id"]) from exc


def _list_session(conn: sqlite3.Connection, profile: str, session_id: str, conversation_id: str) -> None:
    """A session leads to one conversation, the last chat to run it. After a /resume elsewhere the first
    chat still runs it too (SessionStore.switch_session moves one route), so its row keeps the session."""
    conn.execute(
        "INSERT INTO conversation_sessions (profile, session_id, conversation_id, started_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT (session_id, profile) DO UPDATE SET conversation_id = excluded.conversation_id",
        (profile, session_id, conversation_id, int(time.time())))


def upsert(source: SessionSource, *, profile: str, session_key: Optional[str], session_id: str,
           transport_profile: Optional[str] = None) -> str:
    """Record that *session_key*'s conversation now runs *session_id*; returns the conversation's id.

    *transport_profile* is the receiving bot a saved route names: its restored *source* no longer does.

    Without a key (CLI, TUI) the session itself finds the row, so repeating the call gives one id, also after
    another chat resumed the session. A session that only a keyed chat has run leads to that chat.
    Raises :class:`ConversationConflict` when another conversation holds the address: that route needs
    :func:`rekey` or :func:`merge`, not a second row.
    """
    session_key = session_key or None
    with _write(create=True) as conn:
        row = _describe(source, session_key)
        row["transport_profile"] = transport_profile or row["transport_profile"]
        if session_key is None:
            conversation_id = _keyless_id(conn, profile, row["platform"], session_id)
            known = (conversation_id,) if conversation_id else conn.execute(
                "SELECT conversation_id FROM conversation_sessions WHERE profile = ? AND session_id = ?",
                (profile, session_id)).fetchone()
        else:
            known = conn.execute(
                "SELECT conversation_id FROM conversations WHERE profile = ? AND session_key = ?",
                (profile, session_key)).fetchone()
        if known:
            conversation_id = known[0]
            if session_key is not None:
                _update(conn, conversation_id, current_session_id=session_id, **row)
        else:
            conversation_id, now = f"cnv_{secrets.token_hex(8)}", int(time.time())
            wanted = {"conversation_id": conversation_id, "profile": profile, "session_key": session_key, **row,
                      "current_session_id": session_id, "state": "live", "created_at": now, "updated_at": now}
            try:
                conn.execute(
                    f"INSERT INTO conversations ({', '.join(wanted)}) VALUES ({', '.join('?' * len(wanted))})",
                    tuple(wanted.values()))
            except sqlite3.IntegrityError as exc:
                _refuse(conn, wanted, None, exc)
        _list_session(conn, profile, session_id, conversation_id)
        return conversation_id


def list_session(conversation_id: str, session_id: str, *, profile: str, current: bool = False) -> bool:
    """Lead *session_id* to a conversation whose address another route wants; False when there is no such
    conversation. *current*: it also runs that session now. Its key and address stay as they are."""
    with _write() as conn:
        live = _live_id(conn, conversation_id)
        if live is not None:
            _list_session(conn, profile, session_id, live)
            if current:
                _update(conn, live, current_session_id=session_id)
        return live is not None


def rekey(conversation_id: str, new_key: Optional[str], *, profile: Optional[str] = None) -> bool:
    """Give the conversation a new session key; False when there is no such conversation.

    A profile rename also passes the new *profile*, which moves the row and its sessions. A key, address or
    session that another conversation holds there raises :class:`ConversationConflict`; this never merges.
    A conversation without a key moves with *new_key* None and stays without one.
    """
    new_key = new_key or None
    if new_key is None and not profile:
        raise ValueError("rekey needs a session key or a profile")
    with _write() as conn:
        live = _live_id(conn, conversation_id)
        if live is None:
            return False
        old_profile, old_key, platform, session_id = conn.execute(
            "SELECT profile, session_key, platform, current_session_id FROM conversations "
            "WHERE conversation_id = ?", (live,)).fetchone()
        if new_key is None:
            if old_key is not None:
                raise ValueError(f"{live} has a session key: its move needs the new one")
            # No index guards a row without a key, and the session index may name another chat.
            holder = _keyless_id(conn, profile or old_profile, platform, session_id)
            if holder in (None, live) and profile not in (None, old_profile):
                # A chat with a key may hold the session there: the next lookup there would lead to it.
                held = conn.execute("SELECT conversation_id FROM conversation_sessions WHERE profile = ? "
                                    "AND session_id = ?", (profile, session_id)).fetchone()
                holder = held[0] if held else None
            if holder not in (None, live):
                raise ConversationConflict(f"session {session_id}", live, holder)
        _update(conn, live, session_key=new_key, profile=profile or old_profile)
        if profile and profile != old_profile:
            taken = conn.execute(
                "SELECT held.session_id, held.conversation_id FROM conversation_sessions held "
                "JOIN conversation_sessions mine ON mine.session_id = held.session_id "
                "WHERE mine.conversation_id = ? AND mine.profile = ? AND held.profile = ? "
                "AND held.conversation_id <> mine.conversation_id", (live, old_profile, profile)).fetchone()
            if taken:
                raise ConversationConflict(f"session {taken[0]}", live, taken[1])
            # REPLACE only meets this conversation's own rows, brought into *profile* by a merge.
            conn.execute(
                "UPDATE OR REPLACE conversation_sessions SET profile = ? WHERE conversation_id = ? AND profile = ?",
                (profile, live, old_profile))
            # The rows merged into it still answer for their sessions (_keyless_id), so they move too.
            conn.execute("UPDATE conversations SET profile = ? WHERE merged_into = ? AND profile = ?",
                         (profile, live, old_profile))
        return True


def merge(loser_id: str, survivor_id: str) -> bool:
    """Fold *loser_id* into *survivor_id*: from now on both ids lead to the survivor.

    The loser gives up its key and address, so the survivor can take them next. False when either id is
    unknown; True without a change when both already lead to one conversation. A loser that was merged
    into a third conversation is refused: the caller did not name that one.
    """
    with _write() as conn:
        loser, survivor = _live_id(conn, loser_id), _live_id(conn, survivor_id)
        if loser is None or survivor is None:
            return False
        if loser == survivor:
            return True
        if loser != loser_id:
            raise ConversationConflict("already merged", loser_id, loser)
        _update(conn, loser, state="dead", merged_into=survivor, session_key=None,
                scope_id="", chat_id="", thread_id="", participant_id="", participant_alt_id=None)
        conn.execute("UPDATE conversations SET merged_into = ? WHERE merged_into = ?", (survivor, loser))
        conn.execute("UPDATE conversation_sessions SET conversation_id = ? WHERE conversation_id = ?",
                     (survivor, loser))
        return True


def get(conversation_id: str) -> Optional[Conversation]:
    """The conversation *conversation_id* leads to: the survivor for a merged id."""
    with _read() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM conversations asked JOIN conversations c "
            "ON c.conversation_id = COALESCE(asked.merged_into, asked.conversation_id) "
            "WHERE asked.conversation_id = ?", (conversation_id,)).fetchone()
    return Conversation(**dict(row)) if row else None


def of_key(session_key: str, *, profile: str) -> Optional[str]:
    """The id of the conversation that holds *session_key* in *profile*, or None."""
    with _read() as conn:
        row = conn.execute("SELECT conversation_id FROM conversations WHERE profile = ? AND session_key = ?",
                           (profile, session_key)).fetchone()
    return row[0] if row else None


def of_profile(profile: str) -> list[tuple[str, Optional[str]]]:
    """``(id, session key)`` of every live conversation in *profile*, those without a key first."""
    with _read() as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT conversation_id, session_key FROM conversations WHERE profile = ? AND state = 'live' "
            "ORDER BY session_key IS NOT NULL, conversation_id", (profile,))]


def of_session(session_id: str, *, profile: Optional[str] = None) -> Optional[str]:
    """The id of the conversation *session_id* belongs to, or None.

    Without *profile* every profile is searched. A cloned profile holds copies of another's sessions, so
    an id found in two conversations raises :class:`ConversationConflict` instead of picking a chat.
    """
    with _read() as conn:
        found = [row[0] for row in conn.execute(
            "SELECT DISTINCT conversation_id FROM conversation_sessions "
            "WHERE session_id = ? AND (? IS NULL OR profile = ?) ORDER BY conversation_id",
            (session_id, profile, profile))]
    if len(found) > 1:
        raise ConversationConflict(f"session {session_id} is in two profiles", found[0], found[1])
    return found[0] if found else None
