"""Inbound events the holder has taken from the platform and no session host has acknowledged yet.

An event is kept by chat, not by host: when a chat moves to another computer, what the old one never acknowledged
goes to the new one. Every delivery carries the entry's ``bufferId`` and the host answers ``inbound_ack`` once it
has taken the event (contract section 3.2), so a host that reconnects gets exactly the unacknowledged tail, in the
order the platform gave it, and an acknowledged entry is never sent again.

With a *path* the tail outlives the holder's process, and so do the ids of the platform messages taken: after a
restart the platform's history says what was missed only beside what was not (``has_taken``). Without one, in memory.
So does which session held which chat, and which one let go of it at which epoch (``held``): the next holder must
not give a held chat to anyone else, nor hear a session it had stopped hearing.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Collection, Iterable, Iterator, Mapping, Optional

from pm.filesystem import lock_fd, unlock_fd

logger = logging.getLogger(__name__)

#: A chat: platform, session key, chat id (``fabric.connector.ownership``).
Chat = tuple[str, str, str]
#: Entries kept for chats nobody acknowledges for. Past it the oldest is dropped, and logged.
MAX_ENTRIES = 10_000
#: How long the id of a taken message, and the place of its files, are remembered. A file longer, while its event waits.
KEEP_S = 7 * 24 * 3600.0
#: sqlite's own wait for a locked file, which every write but a bounded ``add`` has.
_BUSY_MS = 5000
#: The file for the notes a locked file or a full disk refuses is written in advance, this long, and then overwritten in
#: place: a new file cannot be written on a full disk. Room for about 3,000 message ids.
_ASIDE_BYTES = 64 * 1024
#: The wait of a file's note, which is made on the event loop before its event is written.
_NOTE_BUSY_MS = 200


@dataclass(eq=False)
class Entry:
    buffer_id: str
    chat: Chat
    event: Mapping[str, Any]
    #: The link this entry was last written to. A new link (a reconnect, or another host) gets it again.
    sent_on: Optional[object] = None
    #: ``{"at", "error"}`` of the offers the chat's host said it could not take: the first, and the latest ones
    #: (``Buffer.note_failed``).
    tries: tuple[Mapping[str, Any], ...] = ()
    #: The link whose offer of this entry was said to have failed: one offer is one failure, however often said.
    failed_on: Optional[object] = None
    #: Failed offers this process counted, for the wait before the next one on the same link.
    failed: int = 0


def _chats_of(event: Mapping[str, Any]) -> list[str]:
    """The chat and the thread *event* came from."""
    source = event.get("source") or {}
    return [str(source[name]) for name in ("chat_id", "thread_id") if source.get(name)]


class Buffer:
    def __init__(self, max_entries: int = MAX_ENTRIES, path: Optional[Path] = None) -> None:
        self._max = max_entries
        self.path = path
        self._entries: dict[str, Entry] = {}  # in arrival order
        #: media id -> path of the file notes a locked file refused, until the next ``add`` writes them.
        self._files_owed: dict[str, str] = {}
        #: Message ids ``note_taken`` could not write to the locked file: they are in ``_aside`` until the next start.
        self._taken_aside: set[str] = set()
        #: Entries the bound dropped, for whoever tells their chats; the teller empties it.
        self.dropped: list[Entry] = []
        #: What whoever opened the file says was lost with the file before it; "" for nothing.
        self.lost = ""
        if path is not None:  # the file holds messages of the chats: its owner reads it, nobody else
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(path, 0o600)  # one that was there already, from a backup say, has the mode it came with
        self._db = sqlite3.connect(path or ":memory:")
        with self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS entry (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                             "chat TEXT NOT NULL, event TEXT NOT NULL, tries TEXT)")
            if "tries" not in [column[1] for column in self._db.execute("PRAGMA table_info(entry)")]:
                self._db.execute("ALTER TABLE entry ADD COLUMN tries TEXT")  # a file from before the column
            self._db.execute("CREATE TABLE IF NOT EXISTS taken (message_id TEXT PRIMARY KEY, at REAL NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS file (media_id TEXT PRIMARY KEY, path TEXT NOT NULL, "
                             "at REAL NOT NULL)")
            # The chats (and threads) a message was taken from: the only ones, beside what the config names, the
            # holder sends to. Kept for good: a chat that was quiet for a month is still one of the bot's.
            self._db.execute("CREATE TABLE IF NOT EXISTS chat (chat_id TEXT PRIMARY KEY, at REAL NOT NULL)")
            # A file from before the table: the chats of the messages it still holds, whose answers are to come.
            self._db.executemany("INSERT OR IGNORE INTO chat VALUES (?, ?)", [
                (chat_id, time.time()) for (event,) in self._db.execute("SELECT event FROM entry")
                for chat_id in _chats_of(json.loads(event))])
            self._db.execute("CREATE TABLE IF NOT EXISTS born (one INTEGER PRIMARY KEY CHECK (one = 1), at REAL NOT NULL)")
            # host NULL: the session was released at that epoch. A file from before this table has no row.
            self._db.execute("CREATE TABLE IF NOT EXISTS held (session_id TEXT PRIMARY KEY, host TEXT, "
                             "epoch INTEGER NOT NULL, chat TEXT, lost_chat INTEGER NOT NULL, grant_shown TEXT)")
            if "grant_shown" not in [column[1] for column in self._db.execute("PRAGMA table_info(held)")]:
                self._db.execute("ALTER TABLE held ADD COLUMN grant_shown TEXT")  # a file from before the column
            self._db.execute("INSERT OR IGNORE INTO born VALUES (1, ?)", (time.time(),))
            # What the holder keeps for its next start: its id, and who the gateway said may talk.
            self._db.execute("CREATE TABLE IF NOT EXISTS note (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._db.execute("INSERT OR IGNORE INTO note VALUES ('holder_id', ?)", (secrets.token_hex(8),))
        try:
            with self._db:
                self._forget_old()
        except sqlite3.OperationalError as refused:  # a full disk takes no delete either; the next ``add`` does it
            logger.warning("connector: what is past its time stays in %s: %s", path, refused)
        self._take_aside()
        #: In memory, and not asked of the file: this is asked before every action, and a file another process has
        #: locked gave no answer to it (a long reply was then cut to one plain-text message).
        self._known_chats = {chat_id for (chat_id,) in self._db.execute("SELECT chat_id FROM chat")}
        #: When this buffer first existed. It cannot say of an earlier message whether it was handled.
        self.since: float = self._db.execute("SELECT at FROM born").fetchone()[0]
        for number, chat, event, tries in self._db.execute("SELECT id, chat, event, tries FROM entry ORDER BY id"):
            platform, scope_id, chat_id = json.loads(chat)
            self._entries[str(number)] = Entry(str(number), (platform, scope_id, chat_id), json.loads(event),
                                               tries=tuple(json.loads(tries or "[]")))

    def add(self, chat: Chat, event: Mapping[str, Any], message_ids: Iterable[str] = (),
            busy_s: Optional[float] = None) -> Entry:
        """Keep *event*. *message_ids* are the platform messages in it: several when the adapter joined them.
        With *busy_s*, a file another process has locked is waited for that long and no longer (sqlite's own
        5 s otherwise); it then raises ``sqlite3.OperationalError`` and nothing is kept."""
        if busy_s is not None:
            self._db.execute(f"PRAGMA busy_timeout = {int(busy_s * 1000)}")
        try:
            with self._db:
                number = self._db.execute("INSERT INTO entry (chat, event) VALUES (?, ?)",
                                          (json.dumps(chat), json.dumps(event))).lastrowid
                self._db.executemany("INSERT OR REPLACE INTO taken VALUES (?, ?)",
                                     [(message_id, time.time()) for message_id in message_ids])
                self._db.executemany("INSERT OR REPLACE INTO chat VALUES (?, ?)",
                                     [(chat_id, time.time()) for chat_id in _chats_of(event)])
                self._db.executemany("INSERT OR REPLACE INTO file VALUES (?, ?, ?)",
                                     [(media_id, path, time.time()) for media_id, path in self._files_owed.items()])
                self._forget_old()
                # In the write of the new one: deleted after it, a file locked in between kept both, and the
                # caller, told that nothing was kept, wrote the new one a second time.
                dropped = next(iter(self._entries.values())) if len(self._entries) >= self._max else None
                if dropped is not None:
                    self._db.execute("DELETE FROM entry WHERE id = ?", (int(dropped.buffer_id),))
        finally:
            if busy_s is not None:
                self._db.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
        self._files_owed.clear()
        self._known_chats.update(_chats_of(event))
        entry = self._entries[str(number)] = Entry(str(number), chat, event)
        if dropped is not None:
            del self._entries[dropped.buffer_id]
            logger.error("connector: buffer full (%d); the oldest unacknowledged event, %s of chat %s, is dropped",
                         self._max, dropped.buffer_id, dropped.chat)
            self.dropped.append(dropped)
        return entry

    def note_taken(self, message_ids: Iterable[str]) -> None:
        """Remember platform messages that are settled and kept as no entry: one no link can carry, one whose
        sender was told to send it again. The ids a locked file refuses are written beside it, so the next start
        does not read those messages from the history and run them."""
        ids = [str(message_id) for message_id in message_ids]
        self._db.execute(f"PRAGMA busy_timeout = {_NOTE_BUSY_MS}")
        try:
            with self._db:
                self._db.executemany("INSERT OR REPLACE INTO taken VALUES (?, ?)", [(one, time.time()) for one in ids])
            return
        except sqlite3.OperationalError:
            self._taken_aside.update(ids)
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
        if self._aside is None:
            return
        try:
            with self._notes_aside() as notes:
                notes.seek(len(notes.read().rstrip(b" ")))
                notes.write("".join(f"{one}\n" for one in ids).encode())
        except OSError:
            logger.error("connector: not written that messages %s are settled: a restart of this holder may run them",
                         ids, exc_info=True)

    def forget_taken(self, message_id: str) -> None:
        """Take a note of ``note_taken`` back. A locked file keeps it."""
        self._taken_aside.discard(message_id)
        self._db.execute(f"PRAGMA busy_timeout = {_NOTE_BUSY_MS}")
        try:
            with self._db:
                self._db.execute("DELETE FROM taken WHERE message_id = ?", (message_id,))
        except sqlite3.OperationalError as refused:
            logger.warning("connector: the note of %s stays in %s: %s", message_id, self.path, refused)
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")

    @contextmanager
    def _notes_aside(self) -> Iterator[BinaryIO]:
        """The notes file, for one reader or writer at a time: a holder that starts while another still runs has the
        same file, and each would write over the other's notes."""
        with os.fdopen(os.open(str(self._aside), os.O_CREAT | os.O_RDWR, 0o600), "r+b") as notes:
            lock_fd(notes.fileno(), wait=True)
            try:
                yield notes
                notes.flush()
                os.fsync(notes.fileno())
            finally:
                unlock_fd(notes.fileno())

    def _take_aside(self) -> None:
        """Put the notes an earlier holder wrote aside in the file, and blank theirs in place, to its full length. A
        disk that is still full refuses the first: they then stay where they are, and the holder starts all the same."""
        if self._aside is None:
            return
        try:
            with self._notes_aside() as notes:
                noted = notes.read()
                ids = noted.decode().split()
                self._taken_aside.update(ids)
                with self._db:
                    self._db.executemany("INSERT OR IGNORE INTO taken VALUES (?, ?)",
                                         [(one, time.time()) for one in ids])
                notes.seek(0)
                notes.write(b" " * max(len(noted), _ASIDE_BYTES))
        except (OSError, sqlite3.OperationalError) as refused:
            logger.warning("connector: the notes of settled messages in %s are not taken over, or no room is reserved "
                           "for the next ones: %s", self._aside, refused)

    @property
    def _aside(self) -> Optional[Path]:
        return self.path.with_name(f"{self.path.name}.settled") if self.path is not None else None

    def _forget_old(self) -> None:
        """Drop what is past ``KEEP_S``, but not a file that an unacknowledged event names."""
        before = (time.time() - KEEP_S,)
        self._db.execute("DELETE FROM taken WHERE at < ?", before)
        self._db.execute("DELETE FROM file WHERE at < ? AND NOT EXISTS "
                         "(SELECT 1 FROM entry WHERE instr(entry.event, file.media_id))", before)

    def get(self, buffer_id: str) -> Optional[Entry]:
        return self._entries.get(buffer_id)

    def rewrite(self, entry: Entry, event: Mapping[str, Any]) -> None:
        """Keep *event* in place of what *entry* held. A file that refuses the write has the old one still, for the
        next start; this process has the new one."""
        entry.event = event
        try:
            with self._db:
                self._db.execute("UPDATE entry SET event = ? WHERE id = ?", (json.dumps(event), int(entry.buffer_id)))
        except sqlite3.OperationalError as refused:
            logger.warning("connector: event %s stays as it was in %s: %s", entry.buffer_id, self.path, refused)

    def ack(self, buffer_id: str) -> bool:
        """Forget an entry its chat's host has taken. False for an id that is not held (a repeated ack)."""
        if self._entries.pop(buffer_id, None) is None:
            return False
        with self._db:
            self._db.execute("DELETE FROM entry WHERE id = ?", (int(buffer_id),))
        return True

    def note_failed(self, buffer_id: str, error: str, at: float, keep: int) -> tuple[Mapping[str, Any], ...]:
        """Keep that an offer of the entry failed with *error* at *at* (seconds, wall clock), in the file: the
        count outlives a restart of the holder and of the host. Returns the failed offers kept, oldest first: the
        first one and the latest ``keep - 1``, so a message that fails for days does not grow its row."""
        entry = self._entries[buffer_id]
        tries = (*entry.tries, {"at": at, "error": error})
        if len(tries) > keep:
            tries = (tries[0], *tries[1 - keep:])
        with self._db:
            self._db.execute("UPDATE entry SET tries = ? WHERE id = ?", (json.dumps(tries), int(buffer_id)))
        entry.tries = tries
        return tries

    def chats(self) -> set[Chat]:
        """The chats something is still owed to."""
        return {entry.chat for entry in self._entries.values()}

    def unacked(self, chats: Collection[Chat]) -> list[Entry]:
        """What is still owed to *chats*, oldest first."""
        return [entry for entry in self._entries.values() if entry.chat in chats]

    def note(self, name: str, value: str) -> None:
        """Keep *value* under *name*. A file that refuses the write has the old one still, for the next start."""
        self._db.execute(f"PRAGMA busy_timeout = {_NOTE_BUSY_MS}")
        try:
            with self._db:
                self._db.execute("INSERT OR REPLACE INTO note VALUES (?, ?)", (name, value))
        except sqlite3.OperationalError as refused:
            logger.warning("connector: %s stays as it was in %s: %s", name, self.path, refused)
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")

    def noted(self, name: str) -> Optional[str]:
        row = self._db.execute("SELECT value FROM note WHERE name = ?", (name,)).fetchone()
        return row[0] if row is not None else None

    def knows_chat(self, chat_id: str) -> bool:
        """Whether a message was ever taken from the chat or thread *chat_id*."""
        return str(chat_id) in self._known_chats

    def has_taken(self, message_id: str) -> bool:
        return message_id in self._taken_aside or self._db.execute(
            "SELECT 1 FROM taken WHERE message_id = ?", (message_id,)).fetchone() is not None

    # -- who held what (``fabric.connector.ownership``) ---------------------------------------------------------------
    def note_held(self, *rows: tuple[str, Optional[str], int, Optional[Chat], bool, Any]) -> None:
        """Keep each ``(session_id, host, epoch, chat, lost_chat, grant)``, in place of what was kept for that
        session: all of them, or on an error none. *host* is None for a session released at *epoch*."""
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO held (session_id, host, epoch, chat, lost_chat, grant_shown) "
                "VALUES (?, ?, ?, ?, ?, ?)", [
                    (session_id, host, epoch, json.dumps(chat) if chat is not None else None, lost_chat,
                     json.dumps(grant) if grant is not None else None)
                    for session_id, host, epoch, chat, lost_chat, grant in rows])

    def held(self) -> list[tuple[str, Optional[str], int, Optional[Chat], bool, Any]]:
        """``(session_id, host, epoch, chat, lost_chat, grant)`` of every session noted; the grant is the one
        the session showed for this row, None for a released session and in a row from before grants were kept."""
        return [(session_id, host, epoch, tuple(json.loads(chat)) if chat is not None else None, bool(lost_chat),
                 json.loads(grant) if grant is not None else None)
                for session_id, host, epoch, chat, lost_chat, grant in self._db.execute(
                    "SELECT session_id, host, epoch, chat, lost_chat, grant_shown FROM held")]

    # -- the files the events name ------------------------------------------------------------------------------------
    def note_file(self, media_id: str, path: str) -> None:
        """A file that another process has locked does not cost the message its file: the note is written
        with the event that names it (``add``, which waits for the file as long as it says)."""
        self._db.execute(f"PRAGMA busy_timeout = {_NOTE_BUSY_MS}")
        try:
            with self._db:
                self._db.execute("INSERT OR REPLACE INTO file VALUES (?, ?, ?)", (media_id, path, time.time()))
            self._files_owed.pop(media_id, None)  # an earlier note of it the file refused: this one is the later
        except sqlite3.OperationalError:
            self._files_owed[media_id] = path
        finally:
            self._db.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")

    def file(self, media_id: str) -> Optional[str]:
        if media_id in self._files_owed:
            return self._files_owed[media_id]
        row = self._db.execute("SELECT path FROM file WHERE media_id = ?", (media_id,)).fetchone()
        return row[0] if row is not None else None
