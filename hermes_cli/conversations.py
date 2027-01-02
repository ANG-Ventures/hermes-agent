"""One lasting id per chat, for every profile of an install: ``<root>/gateway/conversations.db``.

A chat's session key is rewritten (profile rename, Discord type merge, Matrix room shape), so a card
or a wake subscription that stores the key loses the chat. Here the key is an attribute of the row and
``conversation_id`` never changes. Design: ``docs/ontology/d3-runs-homes-wakes-delegations.md`` §6, §13.

``None`` and ``False`` mean the store was read and has no such row. A store that cannot be read, a
missing file and one of a newer release included, raises :class:`ConversationStoreUnavailable`: the
caller must keep its wake.

A profile's rows move to another name on a recorded rename only (:func:`record_rename`): that no profile has a name
now, or that two profiles have the same chats, proves none.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import operator
import os
import re
import secrets
import sqlite3
import threading
import time
import zlib
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Literal, Mapping, NamedTuple, Optional, TypeVar, Union

from persistence.core.errors import PersistenceError
from sqlite_support import empty_wal, open_db, read_only_db_uri, secure_db_files
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_cli.sqlite_util import write_txn
from hermes_constants import fleet_home_for, get_process_hermes_home, named_profile_is_live, profile_name_for_home
from hermes_cli import record_switch

if TYPE_CHECKING:
    from gateway.session import SessionEntry, SessionSource
    from persistence import Persistence

_BUSY_TIMEOUT_S = 5.0
# A release that changes these tables raises it; an older one then leaves the file alone. _MERGES does not: an older
# release can ignore those tables, and a merge it makes is then not in them, which proves no receiver.
_USER_VERSION = 1
_log = logging.getLogger(__name__)

# Run inside a write's transaction (:func:`_migrate`), so two first writers cannot race and no reader sees half of it.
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
  current_session_id TEXT NOT NULL,      -- what this chat runs, '' without a route; after /resume two can run one
  state TEXT NOT NULL CHECK (state IN ('live','dead')),
  merged_into TEXT,                      -- the live survivor, never another merged row
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  UNIQUE (profile, session_key))""",
    # Partial: no address in a CLI or TUI conversation, a merged row, and the second of two routes to one chat.
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_address ON conversations
  (profile, platform, scope_id, chat_id, thread_id, participant_id) WHERE chat_id <> ''""",
    """CREATE TABLE IF NOT EXISTS conversation_sessions (
  profile TEXT NOT NULL, session_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  started_at INTEGER NOT NULL, PRIMARY KEY (session_id, profile, conversation_id))""",
    "CREATE INDEX IF NOT EXISTS idx_conversation_sessions_owner ON conversation_sessions (conversation_id)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_current ON conversations (current_session_id)",
    # The recorded renames these rows have followed: a second time would take the rows of a later profile of that name.
    "CREATE TABLE IF NOT EXISTS followed_renames (rename_id TEXT PRIMARY KEY, followed_at INTEGER NOT NULL)",
)
# What a merge takes from the other tables, made by the first merge: a store without one has neither.
_MERGES = (
    # The address a merged row had: its own columns are wiped, so the survivor can take it. *survivor_id* follows the
    # merges of this release only: where it is not the row's *merged_into*, an older one merged the survivor again.
    """CREATE TABLE IF NOT EXISTS merged_addresses (
  conversation_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, chat_id TEXT NOT NULL, thread_id TEXT NOT NULL,
  participant_id TEXT NOT NULL, participant_alt_id TEXT, survivor_id TEXT NOT NULL)""",
    # What each side of a merge ran itself. conversation_sessions gives the survivor the merged one's sessions too.
    """CREATE TABLE IF NOT EXISTS own_sessions (
  conversation_id TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY (conversation_id, session_id))""",
)


class ConversationStoreUnavailable(RuntimeError):
    """The store could not be read or written. Never evidence that a conversation does not exist."""


class ConversationConflict(ValueError):
    """Refused: the key, address or session belongs to another conversation, or to several. Nothing was written."""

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


def same_file(path: Path) -> Optional[tuple[int, int]]:
    """Identity of the file at *path*, None when there is none."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino


def conversations_db_path() -> Path:
    # Not get_default_hermes_root: it sends a scratch home below ~/.hermes to the live store.
    return fleet_home_for(get_process_hermes_home()) / "gateway" / "conversations.db"


@contextlib.contextmanager
def _available(path: Path) -> Iterator[None]:
    try:
        yield
    except (sqlite3.Error, OSError) as exc:
        raise ConversationStoreUnavailable(f"{path}: {exc}") from exc


def _version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > _USER_VERSION:
        raise sqlite3.DatabaseError(f"written by a newer release (user_version {version}), left alone")
    return version


def _migrate(conn: sqlite3.Connection, *, create: bool) -> None:
    """Bring an older store, or an empty one when it may *create*, to this release's schema in the caller's transaction.

    Version 0 listed a session under one chat of a profile. The second one's row was skipped, but its own row in
    ``conversations`` says what it runs, so that one is listed now.
    """
    if _version(conn) == _USER_VERSION:
        return
    old = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversation_sessions'").fetchone()
    if not old and not create:
        raise sqlite3.DatabaseError("an empty file, not a conversation store")
    if old:
        conn.execute("ALTER TABLE conversation_sessions RENAME TO conversation_sessions_0")
        conn.execute("DROP INDEX IF EXISTS idx_conversation_sessions_owner")  # it went along, and keeps its name
    for statement in _SCHEMA:
        conn.execute(statement)
    if old:
        columns = "profile, session_id, conversation_id, started_at"
        conn.execute(f"INSERT INTO conversation_sessions ({columns}) SELECT {columns} FROM conversation_sessions_0")
        conn.execute("DROP TABLE conversation_sessions_0")
        conn.execute(f"INSERT OR IGNORE INTO conversation_sessions ({columns}) SELECT profile, current_session_id, "
                     "conversation_id, updated_at FROM conversations WHERE state = 'live'")
    conn.execute(f"PRAGMA user_version = {_USER_VERSION}")


@contextlib.contextmanager
def _open_read_only(path: Path) -> Iterator[sqlite3.Connection]:
    with contextlib.closing(
        connect_tracked(read_only_db_uri(path), uri=True, timeout=_BUSY_TIMEOUT_S, tracking_path=path)
    ) as conn:
        yield conn


class _IdleConnection:
    """One connection that a process which reads the store again keeps open, so that no read is the last close of the
    file: macOS writes the whole ``-shm`` to the drive at each of those (36 KB a read, 348 GB a day in the gateway).

    It is never read from after its first statement, so it has no read transaction and a checkpoint can finish. A read
    never depends on it: where it cannot be opened, the read says what is wrong.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: Optional[tuple] = None  # the file of the last read
        self._files: Optional[tuple] = None  # what _conn has open
        self._conn: Optional[sqlite3.Connection] = None

    @staticmethod
    def _identity(path: Path) -> Optional[tuple]:
        """The store and its ``-shm``. A copy made over the file in place keeps both inodes, so the time of the last
        change counts too: this connection's ``-shm`` and lock on the file would be those of the old content."""
        try:
            main = same_file(path)
            return main and (path, main, path.stat().st_mtime_ns, same_file(path.with_name(path.name + "-shm")))
        except OSError:
            return None

    def _kept(self, now: Optional[tuple]) -> bool:
        if self._conn is not None and now != self._files:
            self._conn.close()  # the file was removed, replaced, restored or checkpointed
            self._conn = None
        return self._conn is not None

    def before_write(self, path: Path) -> None:
        """A writer shares the ``-shm`` that this process has open: that of a store restored in place is the old one's."""
        with self._lock:
            self._kept(self._identity(path))

    def before_read(self, path: Path) -> None:
        with self._lock:
            now = self._identity(path)
            if self._kept(now):
                return
            again = now is not None and self._seen == now[:2]
            self._seen = now and now[:2]
            if now and again:
                self._open(path, now)

    def _open(self, path: Path, now: tuple) -> None:
        try:
            conn = connect_tracked(read_only_db_uri(path), uri=True, timeout=0, tracking_path=path,
                                   check_same_thread=False)  # whichever thread reads next may close it
        except sqlite3.Error:
            return
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # opens the -shm
        except sqlite3.Error:
            conn.close()
            return
        files = self._identity(path)
        if files is None or files[:3] != now[:3]:  # replaced or written meanwhile
            conn.close()
            return
        self._conn, self._files = conn, files


_idle = _IdleConnection()
_inherited: list[_IdleConnection] = []


def _reset_after_fork() -> None:
    """SQLite forbids a child to use or close its parent's connection, and the lock may be held by a thread that the
    child does not have."""
    global _idle
    _inherited.append(_idle)
    _idle = _IdleConnection()


if hasattr(os, "register_at_fork"):  # POSIX only
    os.register_at_fork(after_in_child=_reset_after_fork)


@contextlib.contextmanager
def _read() -> Iterator[sqlite3.Connection]:
    """Read-only, so a read never creates the file and an absent one is an error, not an empty store."""
    path = conversations_db_path()
    _idle.before_read(path)
    with _available(path), _open_read_only(path) as conn:
        conn.row_factory = sqlite3.Row
        if (version := _version(conn)) < _USER_VERSION:
            raise sqlite3.DatabaseError(f"user_version {version} is not migrated yet: the next write does it")
        yield conn


@contextlib.contextmanager
def _write(*, create: bool = False) -> Iterator[sqlite3.Connection]:
    """One write transaction. Only an upsert may *create*: a rekey or merge of a lost store is an error."""
    path = conversations_db_path()
    with _available(path):
        if not create and not path.exists():
            raise FileNotFoundError("no conversation store")
        _idle.before_write(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        secure_db_files(path, create_main=create)  # before the first row: it holds every profile's chat addresses
        with _open_read_only(path) as conn:  # open_db may already change the file of a newer release
            _version(conn)
        with contextlib.closing(
            open_db(path, db_label="conversations.db", busy_timeout_ms=int(_BUSY_TIMEOUT_S * 1000))
        ) as conn:
            with write_txn(conn):
                _migrate(conn, create=create)
                yield conn
            # What the last close does, and this one is not the last while a process keeps its idle connection: rows
            # left in the -wal would be replayed over a backup that is moved or copied over the store.
            with contextlib.suppress(sqlite3.Error):  # the rows are committed: the next write empties it
                empty_wal(conn, wait_ms=100)  # a lookup is over by then, and a long reader must not hold up a chat


def ensure() -> None:
    """Make the store usable: a crash can leave an empty file, a restore the wrong mode."""
    with _write(create=True):
        pass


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


@dataclass(frozen=True)
class Address:
    platform: str
    scope_id: str
    chat_id: str
    thread_id: str
    participant_id: str


def address_of(source: SessionSource, *, shared: bool) -> Address:
    """A shared lane has no participant, even when the last sender is known."""
    from gateway.session import _canonical_participant, canonical_whatsapp_identifier, receiving_bridge_home

    platform = source.platform.value
    dm = source.chat_type == "dm"
    chat = str(source.chat_id or "")
    if dm and platform == "whatsapp":
        chat = canonical_whatsapp_identifier(chat, receiving_bridge_home(source)) or ""
    thread = str(source.thread_id or (not dm and source.prospective_thread_id) or "")
    if platform == "discord" and thread:
        chat, thread = thread, ""
    participant = "" if shared or dm or source.shared_session else str(_canonical_participant(source) or "")
    return Address(platform, str(source.scope_id or "") if platform == "slack" else "", chat, thread, participant)


def by_address(profile: str, address: Address) -> Optional[Conversation]:
    """Look up an addressed live chat, never a keyless or merged row."""
    with _read() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM conversations c WHERE profile = ? AND platform = ? AND scope_id = ? "
            "AND chat_id = ? AND chat_id <> '' AND thread_id = ? AND participant_id = ? AND state = 'live'",
            (profile, address.platform, address.scope_id, address.chat_id, address.thread_id, address.participant_id),
        ).fetchone()
    return Conversation(**dict(row)) if row else None


def conversation_key(source: SessionSource, legacy: str, profile: Optional[str], *, shared: bool) -> str:
    """Resolve before admission, so the adapter, single-flight and route writer use the same key. In *on*, a chat whose
    key cannot be told raises ``ConversationStoreUnavailable``: the operator is paged here, whoever asked; what becomes
    of the message is the caller's (``gateway/conversation_outage.py``)."""
    try:
        return _conversation_key(source, legacy, profile, shared=shared)
    except ConversationStoreUnavailable as exc:
        from gateway.turn_error_pager import page_store_outage
        page_store_outage(exc)
        raise


def _conversation_key(source: SessionSource, legacy: str, profile: Optional[str], *, shared: bool) -> str:
    mode = record_switch.mode("conversation_address")
    if mode == "off" or not source.chat_id or source.platform.value == "local":
        return legacy
    owner = profile or profile_name_for_home(get_process_hermes_home()) or "default"
    address = address_of(source, shared=shared)
    try:
        row = by_address(owner, address)
    except ConversationStoreUnavailable:
        if mode == "on":
            raise
        _log.warning("conversation_address shadow: store unavailable", exc_info=True)
        return legacy
    if row is None:
        return legacy  # D3-08 records the new route once its save succeeds.
    key = row.session_key
    if mode == "on" and (not key or key.split(":", 3)[:3] != legacy.split(":", 3)[:3]):
        home = get_process_hermes_home().resolve()
        if _sole_server(_homes(home), owner) != home:
            raise ConversationStoreUnavailable(
                f"conversation_address: wrong route namespace or platform ({row.conversation_id})")
        # The gateway that served the profile before left this row. Once the route is saved, the writer moves the row
        # to the key it has here (ConversationWriter._settle_conflict).
        _log.warning("conversation_address: %s was another gateway's; this one serves %s now", row.conversation_id, owner)
        return legacy
    if key != legacy:
        _log.warning("conversation_address %s: %s differs for %s", mode, address.platform, row.conversation_id)
    return key if mode == "on" else legacy


def _describe(source: SessionSource, session_key: Optional[str]) -> dict[str, Optional[str]]:
    """The row's columns that come from *source*. Local and keyless conversations have no address."""
    from gateway.session_identity import transport_profile_of  # here: `kanban show` reads this store and loads no gateway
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
    if record_switch.mode("conversation_address") == "off":
        row.update(scope_id=str(source.scope_id or ""), chat_id=chat, thread_id=thread)
    else:
        # The saved key, not today's isolation settings, decides which member owns this route.
        row.update(asdict(address_of(source, shared=True)))
        if f":{thread}:" not in f"{session_key}:":
            row["thread_id"] = ""  # a DM that all its threads share (session_dm_threads); its source names the last one
        slots = session_key.split(":")
        if source.platform.value == "discord" and slots[5:6] == [chat]:
            participant = ":".join(slots[6:])  # the key may name the thread's parent, and the source the thread itself
    if participant:
        row["participant_id"] = participant
        ids = (str(i) for i in (source.user_id_alt, source.user_id) if i)
        row["participant_alt_id"] = next((i for i in ids if i != participant), None)
    return row


def _serves(home: Path, profile: str) -> bool:
    from gateway.status import live_gateway_pid_for_home, read_runtime_status

    pid = live_gateway_pid_for_home(home)
    status = read_runtime_status(home / "gateway_state.json") or {}
    if not pid or status.get("pid") != pid:
        return False
    roster = status.get("served_profiles")
    if roster == [] and status.get("multiplex_standalone_reason"):
        return profile == profile_name_for_home(home)
    return isinstance(roster, list) and profile in roster


def _homes(home: Path) -> list[Path]:
    root = fleet_home_for(home)
    return [path for path in (root, *sorted((root / "profiles").glob("*"))) if path.is_dir()]


def _sole_server(homes: Iterable[Path], profile: str) -> Optional[Path]:
    """The one of *homes* whose running gateway serves *profile*; None when none or several do."""
    owners = [home for home in homes if _serves(home, profile)]
    return owners[0] if len(owners) == 1 else None


def _peer_claims(home: Path, profiles: set[str]):
    from gateway.config import gateway_sessions_dir
    from gateway.session import SessionSource
    from persistence_assembly import open_persistence_reader, profile_scope, store_exists
    from session_keys import profile_from_session_key

    for peer in _homes(home):
        if peer.resolve() == home.resolve() or not store_exists(profile_scope(home=peer)):
            continue
        with open_persistence_reader(peer) as reader:
            rows = reader.routing.load_routing_entries(routing_scope=str(gateway_sessions_dir(peer).resolve()))
        for key, raw in rows.items():
            profile = profile_from_session_key(key)
            if not profile or profile == "default":
                profile = profile_name_for_home(peer) or "default"
            if profile not in profiles:
                continue
            entry = json.loads(raw)
            origin = entry.get("origin")
            if origin and origin["platform"] != "local":
                yield peer, profile, key, SessionSource.from_dict(origin), entry["session_id"]


def _claim(profile, key, origin):
    row = _describe(origin, key)
    return profile, Address(**{f.name: row[f.name] for f in fields(Address)})


class BackfillPreflight:
    """Which routes a gateway must not write, because another gateway's store claims their address too and this one is
    not the only one that serves the profile. A missing holder in this process proves nothing.

    A route that stays out comes back on every pass. The other stores are read again only for an address they were not
    asked about; who serves the profile is asked on every pass, and a skip is logged once for each answer.
    """

    def __init__(self) -> None:
        self._peers: dict[tuple[str, Address], dict[Path, str]] = {}  # the other claims of each address asked about
        self._logged: dict[tuple[str, Address], str] = {}

    def skips(self, home: Path, candidates) -> set[str]:
        local: dict[tuple[str, Address], dict[str, str]] = {}
        for profile, key, route in candidates:
            if route and route.origin.chat_id and route.origin.platform.value != "local":
                local.setdefault(_claim(profile, key, route.origin), {})[key] = route.session_id
        known = self._peers
        if local.keys() - known.keys():
            known = {}
            for peer, profile, key, origin, sid in _peer_claims(home, {profile for profile, _ in local}):
                known.setdefault(_claim(profile, key, origin), {})[peer] = sid
        self._peers = {claim: known.get(claim, {}) for claim in local}
        skip: set[str] = set()
        for claim, others in self._peers.items():
            if not others or (owner := _sole_server((home, *others), claim[0])) == home:
                continue
            skip.update(local[claim])
            name = owner.name if owner else "unresolved"
            if self._logged.get(claim) != name:
                self._logged[claim] = name
                profile, address = claim
                digest = hashlib.sha256(repr(address).encode()).hexdigest()[:12]
                _log.warning(
                    "conversation_address: skipping profile=%s platform=%s address=%s sessions=%s peers=%s owner=%s",
                    profile, address.platform, digest, list(local[claim].values()), list(others.values()), name)
        return skip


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


def _list_session(conn: sqlite3.Connection, profile: str, session_id: str, conversation_id: str, *,
                  ran: bool = True) -> None:
    """*ran* False: the session only led to the conversation, maybe by a merge, which does not say that it ran it."""
    conn.execute(
        "INSERT OR IGNORE INTO conversation_sessions (profile, session_id, conversation_id, started_at) "
        "VALUES (?, ?, ?, ?)", (profile, session_id, conversation_id, int(time.time())))
    if ran and _merges_kept(conn):
        conn.execute("INSERT OR IGNORE INTO own_sessions SELECT ?1, ?2 WHERE EXISTS "
                     "(SELECT 1 FROM own_sessions WHERE conversation_id = ?1)", (conversation_id, session_id))


def _holders(conn: sqlite3.Connection, profile: str, session_id: str) -> list[str]:
    """Every conversation of *profile* that has run *session_id*: after a /resume elsewhere there are two."""
    return [row[0] for row in conn.execute(
        "SELECT conversation_id FROM conversation_sessions WHERE profile = ? AND session_id = ? "
        "ORDER BY conversation_id", (profile, session_id))]


def upsert(source: SessionSource, *, profile: str, session_key: Optional[str], session_id: str,
           transport_profile: Optional[str] = None, addressed: bool = True,
           current: Optional[Callable[[], Optional[str]]] = None) -> str:
    """Record that *session_key*'s conversation now runs *session_id*; returns the conversation's id.

    *transport_profile* is the receiving bot a saved route names: its restored *source* no longer does.

    Without a key (CLI, TUI) the session itself finds the row, so repeating the call gives one id, also after
    another chat resumed the session. A session that only one keyed chat has run leads to that chat. A key
    that takes over the session of a keyless conversation of the same platform is that chat, now with a key.
    Raises :class:`ConversationConflict` when another conversation holds the address: that route needs
    :func:`rekey` or :func:`merge`, not a second row. While both routes are live neither is right, and
    *addressed* False gives this one a row without the address.

    With *current* the conversation has run *session_id*, and what it runs now is *current*'s answer (:func:`also_ran`).
    """
    session_key = session_key or None
    with _write(create=True) as conn:
        row = _describe(source, session_key)
        row["transport_profile"] = transport_profile or row["transport_profile"]
        if not addressed:
            row.update(scope_id="", chat_id="", thread_id="", participant_id="", participant_alt_id=None)
        if session_key is None:
            conversation_id = _keyless_id(conn, profile, row["platform"], session_id)
            if conversation_id is None and len(holders := _holders(conn, profile, session_id)) == 1:
                conversation_id = holders[0]
        else:
            conversation_id = _keyed_id(conn, profile, session_key, row["platform"], session_id)
        if conversation_id is not None:
            if session_key is not None:
                _update(conn, conversation_id, session_key=session_key, current_session_id=session_id, **row)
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
        _list_session(conn, profile, session_id, conversation_id, ran=session_key is not None)
        if current is not None and session_key is not None:
            _run_current(conn, conversation_id, current)
        return conversation_id


def _run_current(conn: sqlite3.Connection, conversation_id: str, current: Callable[[], Optional[str]]) -> None:
    """Record that the keyed conversation runs *current* now ('': no route, None: not known, left as it is). A keyless
    one of its platform that runs that session is the same chat, as in :func:`upsert`.

    *current* is asked in the transaction. A gateway saves a route before it writes the row, so an answer read earlier
    could replace what that gateway wrote in between.
    """
    runs = current()
    if runs is None:
        return
    if runs:
        profile, key, platform = conn.execute("SELECT profile, session_key, platform FROM conversations "
                                              "WHERE conversation_id = ?", (conversation_id,)).fetchone()
        _keyed_id(conn, profile, key, platform, runs)
        _list_session(conn, profile, runs, conversation_id)
    conn.execute("UPDATE conversations SET current_session_id = ?, updated_at = ? "
                 "WHERE conversation_id = ? AND current_session_id <> ?", (runs, int(time.time()), conversation_id, runs))


def _keyed_id(conn: sqlite3.Connection, profile: str, session_key: str, platform: Optional[str],
              session_id: str) -> Optional[str]:
    """The conversation of *session_key*, after it took in the keyless one of its platform that runs *session_id*."""
    keyed = conn.execute("SELECT conversation_id FROM conversations WHERE profile = ? AND session_key = ?",
                         (profile, session_key)).fetchone()
    keyless = conn.execute(
        "SELECT conversation_id FROM conversations WHERE profile = ? AND session_key IS NULL AND state = 'live' "
        "AND platform = ? AND current_session_id = ?", (profile, platform, session_id)).fetchone()
    if keyed and keyless:
        _merge(conn, keyless[0], keyed[0])
    found = keyed or keyless
    return found[0] if found else None


def rekey(conversation_id: str, new_key: Optional[str], *, profile: Optional[str] = None) -> bool:
    """Give the conversation a new session key; False when there is no such conversation.

    A profile move also passes the new *profile*, which moves the row and its sessions. A key, address or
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
        _rekey(conn, live, new_key, profile)
        return True


@dataclass(frozen=True)
class Rename:
    """One rename of a profile, as the code that made it recorded it. *moved*: the profile's routes have the new name.
    *only*: a repair, which moves these conversations and no other (:func:`conversations_of`)."""
    rename_id: str
    old: str
    new: str
    moved: bool = False
    at: float = field(default=0.0, compare=False)  # when the record was written
    only: Optional[tuple[str, ...]] = None


def new_rename(old: str, new: str, only: Optional[tuple[str, ...]] = None) -> Rename:
    return Rename(f"rnm_{secrets.token_hex(8)}", old, new, only=only)


def conversations_of(old: str, home: Path) -> Optional[tuple[str, ...]]:
    """The conversations that still have the name *old* and are of the renamed profile at *home*: its own store has a
    session of them, or state.db a route that the repair moves. A deleted profile that had the name in between leaves
    its conversations under it, but neither of these. None with the switch off. Raises ``OSError`` when that cannot be
    read.
    """
    from gateway.session import named_profile_key_prefix
    from persistence_assembly import open_persistence_reader, profile_scope, store_exists
    if _off():
        return None
    if not conversations_db_path().exists():
        return ()
    found: set[str] = set()
    try:
        with _read() as conn:
            rows = conn.execute(
                "SELECT c.conversation_id, c.session_key, s.session_id FROM conversations c "
                "LEFT JOIN conversation_sessions s USING (conversation_id) WHERE c.profile = ? AND c.state = 'live'",
                (old,)).fetchall()
        for store in (home, fleet_home_for(home)):
            if not store_exists(profile_scope(home=store)):
                continue
            with open_persistence_reader(store) as reader:
                for conversation_id, key, session in rows:
                    if conversation_id not in found and (
                            store == home and session and reader.sessions.get(session)
                            or key and key.startswith(named_profile_key_prefix(old)) and reader.routing.routes_of_key(key)):
                        found.add(conversation_id)
    except (ConversationStoreUnavailable, PersistenceError) as exc:
        raise OSError(f"the conversations of {old}: {exc}") from exc
    return tuple(sorted(found))


def last_rename(old: str, new: str) -> Optional[Rename]:
    """The latest record of *old* -> *new*. It is made before anything moves, so the gateway finds the rename that the
    CLI asks it for; None with the switch off. Raises ``OSError`` when the records cannot be read."""
    return None if _off() else next((r for r in reversed(_renames()[0]) if (r.old, r.new) == (old, new)), None)


def rename_to_repeat(old: str, new: str, home: Path) -> Optional[Rename]:
    """The recorded rename *old* -> *new* that a repeated migration repeats: one that moved the profile now at *home*.
    None when no record can be tied to it (an older rename of the same two names may have one), and with the switch
    off. Raises ``OSError`` when a record that may be of these two names cannot be read, and when none that is finished
    can be tied while a profile has the name *old* again: a migration would take that one's routes. A finished one is
    not tied when the profile went back to *old* after it (:func:`_went_back`).
    """
    if _off():
        return None
    renames, damaged = _renames()
    others = {(r.rename_id, r.old, r.new) for r in renames if (r.old, r.new) != (old, new)}
    for number, line in damaged:
        said = _SAYS.search(line.decode("utf-8", "replace"))
        if said is None or said.groups() not in others:  # one of two names can be what is damaged
            raise OSError(f"{renames_path()}: line {number} is damaged and may be of this rename. If the rename was "
                          "finished, nothing is left to do; if not, delete that line and run this again")
    known, found, name = {rename.rename_id: rename for rename in renames}, None, None
    for rename_id in _renames_of(home):
        rename = known.get(rename_id)
        if rename and (rename.old, rename.new) == (old, new):
            found = rename
        elif rename is None or rename.old != name:
            found = None
        name = rename and rename.new
    if name != new:  # a later rename gave the profile its name, and was not recorded
        found = None
    if named_profile_is_live(home.with_name(old)):
        why = (f"{renames_path()} and {home / _HOME_RENAMES} do not say that this rename was finished"
               if not (found and found.moved) else _went_back(old, new, home, known))
        if why:
            raise OSError(f"{why}, and there is a profile {old} again, whose routes would move too")
    return found


def _went_back(old: str, new: str, home: Path, known: Mapping[str, Rename]) -> str:
    """What says that the profile at *home* had the name *old* once more after its last recorded rename to *new*, or
    may have had it; '' when it did not. With the switch off a rename leaves no record, but it does list the name it
    took away in ``profile.yaml``, once however often, and it does rename the profile's own sessions. So where a
    recorded rename explains that line, only a session of before the last record tells."""
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_persistence_reader, open_profile_repair, profile_scope
    from hermes_cli.profiles import read_profile_meta  # here: it needs yaml, as in record_rename
    been = [known[rename_id] for rename_id in _renames_of(home) if rename_id in known]
    left = {rename.old for rename in been} | {rename.new for rename in been[:-1]}
    listed = new in read_profile_meta(home)["previous_names"]
    if listed and new not in left:
        return f"{home / 'profile.yaml'} lists {new} as a former name, and no record says when the profile left it"
    try:
        repair = open_profile_repair(profile_scope(home=home), read_only=True)
        keyed = [] if isinstance(repair, AdminUnsupported) else repair.find_crossed_profile_sessions("")["foreign"]
        if any(row["key_profile"] == old for row in keyed):
            return f"sessions of {new} still have the name {old}"
        if not listed:
            return ""
        with open_persistence_reader(home) as reader:  # the first is the oldest
            oldest = next((reader.sessions.get(row["id"]) for row in keyed if row["key_profile"] == new), None)
    except PersistenceError as exc:
        raise OSError(f"the sessions of {new}: {exc}") from exc
    if oldest is not None and oldest.started_at <= been[-1].at:
        return ""
    return f"{new} had the name {old} more than once, and no session of then is left to tell whether it had it again"


def _off() -> bool:
    return record_switch.mode("conversations", fresh=True) == "off"


def _renames_of(home: Path) -> list[str]:
    """The ids of the recorded renames that this very directory went through; none for a copy of it, or when the file
    is damaged."""
    try:
        kept = json.loads((home / _HOME_RENAMES).read_bytes())
        return list(kept["renames"]) if kept["directory"] == home.stat().st_ino else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


# In the renamed profile. A profile that is deleted takes it along, and a copy has another inode.
_HOME_RENAMES = ".conversation-renames.json"
_SAYS = re.compile(r'"rename_id": "([^"]*)", "old": "([^"]*)", "new": "([^"]*)"')


def renames_path() -> Path:
    # Beside the store and not in it: a rename is recorded while the store is locked too.
    return conversations_db_path().with_name("conversations-renames.jsonl")


def record_rename(rename: Rename, home: Optional[Path] = None) -> None:
    """Record *rename*, first when it is made and again once it has *moved*: then the gateways move the rows
    (:func:`rename_profile`). Before that a gateway would give the routes under the old name a second id.
    The first time, *home* is the renamed profile, which keeps the id (:func:`rename_to_repeat`).

    Called where the rename is made, and nowhere else. With the switch off nothing is written, whatever is on disk.
    Raises ``OSError`` when the record cannot be written.
    """
    if _off():
        return
    if home is not None:
        from utils import atomic_json_write  # here: it needs yaml, and `kanban` reads this store without it
        atomic_json_write(home / _HOME_RENAMES, {"directory": home.stat().st_ino,
                                                 "renames": [*_renames_of(home), rename.rename_id]}, mode=0o600)
    renames_path().parent.mkdir(exist_ok=True)  # the first pass of a gateway may still make the store
    fd = os.open(renames_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with open(fd, "a", encoding="utf-8") as file:
        row = {**asdict(rename), "at": time.time()}
        file.write(json.dumps({**row, "crc": _crc(row)}) + "\n")
        file.flush()
        os.fsync(file.fileno())


def _crc(row: dict) -> int:
    return zlib.crc32(json.dumps(row).encode())


def recorded_renames() -> list[Rename]:
    """Every rename whose routes have moved, the oldest first."""
    return [rename for rename in _renames()[0] if rename.moved]


def _renames() -> tuple[list[Rename], list[tuple[int, bytes]]]:
    """One per rename, in the order they were made, and the lines that cannot be read, with their numbers."""
    found: dict[str, Rename] = {}
    damaged = []
    try:
        lines = renames_path().read_bytes().splitlines()
    except FileNotFoundError:
        return [], []
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line.decode("utf-8"))  # strict: a replaced byte in an id would make it another rename
            if not isinstance(row, dict):
                raise ValueError("not an object")
            # A line without one is of the release before: nothing says that its id is not damaged, and a rename with
            # a new id moves every row that a later profile of the old name has by now.
            if row.pop("crc") != _crc(row):
                raise ValueError("crc")
            rename = Rename(str(row["rename_id"]), str(row["old"]), str(row["new"]), row["moved"] is True, float(row["at"]),
                            None if row.get("only") is None else tuple(map(str, row["only"])))
        except (ValueError, KeyError, TypeError):
            _log.warning("%s: line %d is not a rename: %r", renames_path(), number, line)
            damaged.append((number, line))
        else:
            found[rename.rename_id] = rename
    return list(found.values()), damaged


def rename_profile(rename: Rename, old_prefix: str, new_prefix: str,
                   late: Mapping[str, str] = MappingProxyType({})) -> list[tuple[str, str]]:
    """Move every conversation of the old name to the new one, all or none; returns ``(loser, survivor)`` of each merge.

    Once per *rename*: a profile that takes the old name later has rows of its own there. *late* names the rows that
    the caller itself wrote under the old name, by key with the session it wrote: when another process followed the
    rename before that write, such a row is the conversation that moved. The key alone does not say so, since a new
    profile can have it by now. A repair (*rename.only*) moves the rows it names and those.

    No live profile had the new name, so a conversation that has the key or the address of a moving one there is
    from a deleted profile that did: it is merged into the one that moves. A session in common merges nothing.
    """
    with _write() as conn:
        first = conn.execute("INSERT OR IGNORE INTO followed_renames VALUES (?, ?)",
                             (rename.rename_id, int(time.time()))).rowcount
        moving = conn.execute(
            "SELECT conversation_id, session_key, current_session_id FROM conversations "
            "WHERE profile = ? AND state = 'live' ORDER BY session_key IS NOT NULL, conversation_id", (rename.old,)).fetchall()
        if not first or rename.only is not None:
            named = rename.only or () if first else ()
            moving = [row for row in moving if row[0] in named or row[1] in late and late[row[1]] == row[2]]
        together, merged = frozenset(row[0] for row in moving), []
        for conversation_id, key, _ in moving:
            if key and key.startswith(old_prefix):
                key = new_prefix + key[len(old_prefix):]
            while True:
                try:
                    _rekey(conn, conversation_id, key, rename.new, together)
                    break
                except ConversationConflict as exc:
                    if not first:
                        _merge(conn, conversation_id, exc.holder_id)
                        _move_sessions(conn, exc.holder_id, rename.old, rename.new)
                        merged.append((conversation_id, exc.holder_id))
                        break
                    _merge(conn, exc.holder_id, conversation_id)
                    merged.append((exc.holder_id, conversation_id))
        return merged


def _rekey(conn: sqlite3.Connection, live: str, new_key: Optional[str], profile: Optional[str],
           together: Optional[frozenset[str]] = None) -> None:
    """:func:`rekey` of the live row *live*, or its part of a rename that moves all of *together*: two chats may have
    run one session, so there only a key, an address or another chat without a key and with this session is in the
    way. Every refusal comes before the first write."""
    old_profile, old_key, platform, session_id = conn.execute(
        "SELECT profile, session_key, platform, current_session_id FROM conversations "
        "WHERE conversation_id = ?", (live,)).fetchone()
    profile = profile or old_profile
    allowed = (together or frozenset()) | {live}
    sessions = [row[0] for row in conn.execute(
        "SELECT session_id FROM conversation_sessions WHERE conversation_id = ? AND profile = ?",
        (live, old_profile))] if profile != old_profile and together is None else []
    if new_key is None:
        if old_key is not None:
            raise ValueError(f"{live} has a session key: its move needs the new one")
        # No index guards a row without a key.
        holder = _keyless_id(conn, profile, platform, session_id)
        if holder is not None and holder not in allowed:
            raise ConversationConflict(f"session {session_id}", live, holder)
        if profile != old_profile and together is None:
            sessions.append(session_id)  # a chat with a key may hold it there: the next lookup would lead to that
    for session in sessions:
        for holder in _holders(conn, profile, session):
            if holder not in allowed:
                raise ConversationConflict(f"session {session}", live, holder)
    _update(conn, live, session_key=new_key, profile=profile)
    if profile != old_profile:
        _move_sessions(conn, live, old_profile, profile)


def _move_sessions(conn: sqlite3.Connection, live: str, old: str, new: str) -> None:
    # REPLACE only meets this conversation's own rows, brought into *new* by a merge.
    conn.execute("UPDATE OR REPLACE conversation_sessions SET profile = ? WHERE conversation_id = ? AND profile = ?",
                 (new, live, old))
    # The rows merged into it still answer for their sessions (_keyless_id), so they move too.
    conn.execute("UPDATE conversations SET profile = ? WHERE merged_into = ? AND profile = ?", (new, live, old))


def release(session_key: str, *, profile: str, session_id: str) -> None:
    """The route *session_key* is gone: its conversation no longer runs *session_id*. It keeps its id, key and history."""
    with _write() as conn:
        conn.execute("UPDATE conversations SET current_session_id = '', updated_at = ? "
                     "WHERE profile = ? AND session_key = ? AND current_session_id = ?",
                     (int(time.time()), profile, session_key, session_id))


def give_up_address(conversation_id: str) -> None:
    """Its route is gone, and another conversation's route has the address now. It keeps its id, key and history."""
    with _write() as conn:
        _update(conn, conversation_id, scope_id="", chat_id="", thread_id="", participant_id="",
                participant_alt_id=None)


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
        _merge(conn, loser, survivor)
        return True


def _merges_kept(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'own_sessions'").fetchone() is not None


def _keep_merge(conn: sqlite3.Connection, loser: str, survivor: str) -> None:
    """Keep what :func:`_merge` is about to wipe or mix: the address of *loser*, and what each of the two ran itself."""
    for statement in _MERGES:
        conn.execute(statement)
    conn.execute("INSERT OR REPLACE INTO merged_addresses SELECT conversation_id, scope_id, chat_id, thread_id, "
                 "participant_id, participant_alt_id, ? FROM conversations WHERE conversation_id = ?", (survivor, loser))
    conn.execute("UPDATE merged_addresses SET survivor_id = ? WHERE survivor_id = ?", (survivor, loser))
    for side in (loser, survivor):
        if conn.execute("SELECT 1 FROM own_sessions WHERE conversation_id = ?", (side,)).fetchone():
            continue  # since an earlier merge, :func:`_list_session` keeps them
        # An older release merged another one into it: its sessions are mixed, and only the current one is surely its own.
        mixed = conn.execute("SELECT 1 FROM conversations WHERE merged_into = ?", (side,)).fetchone()
        conn.execute("INSERT OR IGNORE INTO own_sessions " + (
            "SELECT conversation_id, current_session_id FROM conversations WHERE conversation_id = ?" if mixed else
            "SELECT conversation_id, session_id FROM conversation_sessions WHERE conversation_id = ?"), (side,))


def _merge(conn: sqlite3.Connection, loser: str, survivor: str) -> None:
    _keep_merge(conn, loser, survivor)
    _update(conn, loser, state="dead", merged_into=survivor, session_key=None,
            scope_id="", chat_id="", thread_id="", participant_id="", participant_alt_id=None)
    conn.execute("UPDATE conversations SET merged_into = ? WHERE merged_into = ?", (survivor, loser))
    # REPLACE: the survivor may have run the same session.
    conn.execute("UPDATE OR REPLACE conversation_sessions SET conversation_id = ? WHERE conversation_id = ?",
                 (survivor, loser))


def ids_for(conversation_id: str) -> frozenset[str]:
    """The survivor and all its former ids. _merge flattens earlier merges."""
    with _read() as conn:
        live = _live_id(conn, conversation_id)
        return frozenset(row[0] for row in conn.execute(
            "SELECT conversation_id FROM conversations WHERE conversation_id = ? OR merged_into = ?",
            (live, live)))


def _ids(participant_id: str, participant_alt_id: Optional[str]) -> set[str]:
    return {i for i in (participant_id, participant_alt_id) if i}


def _is_of(ids: set[str], asked: Address, member: set[str]) -> bool:
    """Whether a conversation with *ids*, in the *asked* chat, is *member*'s (the one or two ids the address names)."""
    # Two Slack workspaces can share a channel id and a user id: without the workspace, equal ids prove nothing.
    # A Signal number can move to another account: when both sides name two ids, both must match.
    return bool((asked.scope_id or asked.platform != "slack") and member & ids and (member <= ids or ids <= member))


def _ran_itself(conn: sqlite3.Connection, conversation_id: str, session_id: str) -> bool:
    """Whether the conversation, live or merged, ran *session_id* itself: a merge also lists the sessions of the merged
    one under the survivor, and those are no proof."""
    if conn.execute("SELECT 1 FROM conversations WHERE conversation_id = ? AND current_session_id = ?",
                    (conversation_id, session_id)).fetchone():
        return True
    if _merges_kept(conn) and conn.execute("SELECT 1 FROM own_sessions WHERE conversation_id = ?",
                                           (conversation_id,)).fetchone():
        table = "own_sessions"
    elif conn.execute("SELECT 1 FROM conversations WHERE merged_into = ?", (conversation_id,)).fetchone():
        return False  # merged by an older release, which did not keep whose sessions they were
    else:
        table = "conversation_sessions"
    return conn.execute(f"SELECT 1 FROM {table} WHERE conversation_id = ? AND session_id = ?",
                        (conversation_id, session_id)).fetchone() is not None


def _merged_from(conn: sqlite3.Connection, session_id: str, asked: Address, member: set[str], profile: str) -> set[str]:
    """The conversations that took in one of *member* in the *asked* chat which ran *session_id* itself. An address
    without a member (a DM, a shared group) is proven only by a merged conversation that had none either."""
    if not _merges_kept(conn):
        return set()
    rows = conn.execute(
        "SELECT m.conversation_id, m.merged_into, a.participant_id, a.participant_alt_id "
        "FROM merged_addresses a JOIN conversations m USING (conversation_id) "
        "WHERE a.survivor_id = m.merged_into AND m.profile = ? AND m.platform = ? "
        "AND a.chat_id = ? AND a.chat_id <> '' AND a.thread_id = ? AND (? = '' OR a.scope_id = ?)",
        (profile, asked.platform, asked.chat_id, asked.thread_id, asked.scope_id, asked.scope_id)).fetchall()
    everyone = bool(asked.scope_id or asked.platform != "slack")
    return {survivor for merged, survivor, *pair in rows
            if (_is_of(_ids(*pair), asked, member) if asked.participant_id else everyone and not _ids(*pair))
            and _ran_itself(conn, merged, session_id)}


def successor(session_id: Optional[str], asked: Address, member: set[str], *, profile: str) -> Optional[Conversation]:
    """The conversation in the *asked* chat that answers for a route of *member* (their ids) that ran *session_id* and
    has no conversation now. A conversation that carries their id is looked at first. It answers only when it is the
    one match and is proven theirs: it, or a conversation of theirs merged into it, ran the session, or it carries both
    ids. An id alone is no proof: a number or a mailbox can have moved, or be shared. Nor is the session alone: another
    member can have resumed it. Without a match, only the conversation that theirs was merged into answers."""
    with _read() as conn:
        conn.execute("BEGIN")  # one snapshot: a merge between two reads would mix its two sides
        here = [Conversation(**dict(row)) for row in conn.execute(
            f"SELECT {_COLUMNS} FROM conversations c WHERE c.profile = ? AND c.platform = ? AND c.chat_id = ? "
            "AND c.chat_id <> '' AND c.thread_id = ? AND (? = '' OR c.scope_id = ?) AND c.state = 'live' "
            "AND c.current_session_id <> ''",
            (profile, asked.platform, asked.chat_id, asked.thread_id, asked.scope_id, asked.scope_id))]
        took_in = _merged_from(conn, session_id, asked, member, profile) if session_id else set()
        own = [chat for chat in here if _is_of(_ids(chat.participant_id, chat.participant_alt_id), asked, member)]
        if own:
            chat = own[0]
            linked = session_id and (took_in == {chat.conversation_id}
                                     or _ran_itself(conn, chat.conversation_id, session_id))
            both = len(member) == 2 and member == _ids(chat.participant_id, chat.participant_alt_id)
            return chat if len(own) == 1 and (linked or both) else None
    return next((chat for chat in here if took_in == {chat.conversation_id}), None)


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


def has_run(session_key: str, session_id: str, *, profile: str) -> bool:
    """Whether the conversation that holds *session_key* in *profile* has ever run *session_id*."""
    with _read() as conn:
        return conn.execute(
            "SELECT 1 FROM conversations c JOIN conversation_sessions s USING (conversation_id) "
            "WHERE c.profile = ? AND c.session_key = ? AND s.session_id = ?",
            (profile, session_key, session_id)).fetchone() is not None


def also_ran(session_key: str, session_id: str, *, profile: str, current: Callable[[], Optional[str]]) -> bool:
    """Record that the conversation of *session_key* has run *session_id*, and runs *current* now
    (:func:`_run_current`); False without such a conversation."""
    with _write() as conn:
        row = conn.execute("SELECT conversation_id FROM conversations WHERE profile = ? AND session_key = ?",
                           (profile, session_key)).fetchone()
        if row is None:
            return False
        _list_session(conn, profile, session_id, row[0])
        _run_current(conn, row[0], current)
        return True


def live(profile: Optional[str] = None) -> list[Conversation]:
    """Every live conversation, of *profile* when it is given."""
    with _read() as conn:
        return [Conversation(**dict(row)) for row in conn.execute(
            f"SELECT {_COLUMNS} FROM conversations c WHERE c.state = 'live' AND (? IS NULL OR c.profile = ?)",
            (profile, profile))]


def of_session(session_id: str, *, profile: Optional[str] = None,
               session_key: Optional[str] = None) -> Optional[str]:
    """The id of the conversation *session_id* belongs to, or None.

    After a /resume elsewhere two chats have run one session: the one that still runs it is the answer. When
    that does not tell, or the session is in two profiles (a cloned one holds copies of another's), this
    raises :class:`ConversationConflict` instead of picking a chat. Without *profile* every profile is searched.
    """
    with _read() as conn:
        rows = conn.execute(
            "SELECT s.profile, c.conversation_id, c.current_session_id = s.session_id AS runs "
            "FROM conversation_sessions s JOIN conversations c USING (conversation_id) "
            "WHERE s.session_id = ? AND (? IS NULL OR s.profile = ?) "
            "AND (? IS NULL OR c.session_key = ?) ORDER BY c.conversation_id",
            (session_id, profile, profile, session_key, session_key)).fetchall()
    found = list(dict.fromkeys(row["conversation_id"] for row in rows))  # after a merge one can be listed twice
    if len({row["profile"] for row in rows}) == 1:
        found = [row["conversation_id"] for row in rows if row["runs"]] or found
    if len(found) > 1:
        raise ConversationConflict(f"session {session_id} is in {len(found)} conversations", found[0], found[1])
    return found[0] if found else None


# --- what the gateway's writer (``gateway/session_persistence.py``) lists of its routes ----------------------------

# What :func:`_describe` reads of a source.
_address_of = operator.attrgetter("platform", "chat_type", "scope_id", "chat_id", "thread_id",
                                  "prospective_thread_id", "user_id", "user_id_alt")


class Route(NamedTuple):
    session_id: str
    origin: SessionSource
    transport_profile: Optional[str]
    used_at: float

    @classmethod
    def of(cls, entry: SessionEntry) -> Optional["Route"]:
        """None for an entry without an origin: it gets one at its next message."""
        if entry.origin is None:
            return None
        return cls(entry.session_id, entry.origin, entry.transport_profile, entry.updated_at.timestamp())

    def row(self) -> tuple:
        """What the conversation row of this route says, as far as the route decides it."""
        return self.session_id, self.transport_profile, _address_of(self.origin)


# One transition each, compared by identity: the writer's list can hold two that say the same.
@dataclass(frozen=True, eq=False)
class Installed:
    """*route* was in the save numbered *generation*."""
    key: str
    route: Route
    generation: int


@dataclass(frozen=True, eq=False)
class Moved:
    """The routes *old*, the newest first, became the one route *new_key*. Each is kept with what it ran: a fold at
    load comes before the first save, so this may be all the list hears of it."""
    new_key: str
    old: list[tuple[str, Optional[Route]]]


@dataclass(frozen=True, eq=False)
class Renamed:
    rename: Rename


Transition = Union[Installed, Moved, Renamed]
_T = TypeVar("_T")


def under_new_name(item: Transition, old_prefix: str, new_prefix: str) -> Transition:
    """*item* as it reads once the profile's rows have moved; the same object when it is not about that profile."""
    def renamed(key: str) -> str:
        return new_prefix + key[len(old_prefix):] if key.startswith(old_prefix) else key
    if isinstance(item, Installed) and item.key.startswith(old_prefix):
        return replace(item, key=renamed(item.key))
    if isinstance(item, Moved) and any(key.startswith(old_prefix) for key in (item.new_key, *dict(item.old))):
        return Moved(renamed(item.new_key), [(renamed(key), route) for key, route in item.old])
    return item


def keys_of(item: Transition) -> list[str]:
    if isinstance(item, Moved):
        return [item.new_key, *dict(item.old)]
    return [item.key] if isinstance(item, Installed) else []


def told_now(item: Transition, now: Mapping[str, str]) -> Transition:
    """*item* with the keys that :func:`renamed_keys` found; the same object when it has none of them."""
    for key in keys_of(item):
        if key in now:
            old, new = (":".join(name.split(":", 2)[:2]) + ":" for name in (key, now[key]))  # agent:<profile>:
            return under_new_name(item, old, new)
    return item


def rekeyed(keyed: Mapping[str, _T], now: Mapping[str, str]) -> dict[str, _T]:
    """*keyed* by the keys *now* gives. Where it has a chat under its new key too, that value stays."""
    return {**{now[key]: value for key, value in keyed.items() if key in now},
            **{key: value for key, value in keyed.items() if key not in now}}


def _session_in(raw: str) -> Optional[str]:
    """The session a saved route names; None when it cannot be read."""
    try:
        return json.loads(raw)["session_id"]
    except (ValueError, KeyError, TypeError):
        return None


def saved_session(persistence: Optional[Persistence], scope: str, key: str, was: str) -> Optional[str]:
    """What state.db says that the chat *key* runs, for a gateway of *scope* that missed the rename of *was* to it: the
    route there, of whichever gateway, else the one that gateway saved under *was*. '' when it has neither, None when
    that is not known: gateways with another sessions directory each have a route, and the routes disagree."""
    if persistence is None:
        return None
    try:
        routes, before = (persistence.routing.routes_of_key(name) for name in (key, was))
    except PersistenceError as exc:
        raise ConversationStoreUnavailable(f"the saved routes: {exc}") from exc
    if told := {_session_in(raw) for where, raw in routes.items() if where}:  # '' is no gateway's (has_route)
        return told.pop() if len(told) == 1 else None
    return _session_in(before[scope]) if scope in before else ""


def has_route(persistence: Persistence, key: str, session_id: str) -> bool:
    """Whether a gateway of any scope has the route *key*, whatever it runs. The scope '' is no gateway's: it has the
    local chats and keeps them after their route has gone, so there the session must be *session_id*."""
    return any(scope or _session_in(raw) == session_id for scope, raw in persistence.routing.routes_of_key(key).items())


def renamed_keys(renames: Iterable[Rename], first: Mapping[str, tuple[str, float]], routes: Iterable[str],
                 asked: dict[tuple[str, str], bool]) -> dict[str, str]:
    """The keys of an index that another process's *renames* have passed by, each with the key of its conversation now.

    *first* has the first session the index had for each key, and since when. A later profile of the old name has the
    same keys: its routes are younger than the rename, and none began with a session of the renamed chat. Where the
    index (*routes*) has the chat under both keys, a session in common does not tell, and an existing profile of the
    old name keeps its own. A profile that has its first name back keeps the key, which is given too: its route is as
    old as the rename. The time of a repair tells nothing: a profile deleted before it may have left the route. When
    none of the renames can be told so, and no profile has the old name, a route there without a row is the chat of the
    last one: a gateway that had not heard of the rename saved it, and ended before it wrote the row. *asked* keeps the
    store's answers.
    """
    from gateway.session import named_profile_key_prefix
    profiles = conversations_db_path().parent.parent / "profiles"
    steps = [(r.at if r.only is None else 0.0, r.old, r.new, named_profile_key_prefix(r.old),
              named_profile_key_prefix(r.new)) for r in renames]
    found: dict[str, str] = {}
    unwritten: dict[str, str] = {}
    back: set[str] = set()
    for start, (at, former, _, lost, _) in enumerate(steps):
        for key, (session, since) in first.items():
            if not key.startswith(lost) or key in found or key in back:
                continue
            now, owner = key, ""
            for _, _, name, old, new in steps[start:]:
                if now.startswith(old):
                    now, owner = new + now[len(old):], name
            if now == key:  # it came back: no later rename of that name is this chat's
                if since < at:
                    found[key] = key
                elif has_run(key, session, profile=former):
                    back.add(key)
                continue
            reused = named_profile_is_live(profiles / former)  # a gateway can leave an empty folder of the old name
            if since >= at and now in routes and reused:
                continue
            if since >= at and (now, session) not in asked:
                asked[now, session] = has_run(now, session, profile=owner)
            if since < at or asked[now, session]:
                found[key] = now
            elif not (reused or of_key(key, profile=former)):
                unwritten[key] = now
    return {**unwritten, **found}
