"""The owner's own record of each ``/yolo`` ON: one empty file per ON, named in the routing row that has it.

A row alone cannot say that its ON still holds: the OFF after it may be in a save that failed, in a sessions.json that
was deleted since, or in the newer of two copies. So an ON counts only while its file is there, and every OFF and /new
deletes the file. A delete also works on a full disk and while state.db takes nothing.

A file is called ``<chat>-<record>``: the chat is the route's key now, so that an OFF finds the file also where it does
not know the row; the record is what the row means, so a route that moves only renames its file.

A row that names no record has an older release's ON. The first start that can read state.db gives each one its record
(``settle``); after that such an ON is off, unless its chat has a record: then an older release dropped only the name.

An OFF or /new that cannot know which record it takes back (state.db is unread, the chat has no route yet, the delete
failed) leaves a note, ``<chat>-off``: no ON of that chat stands, whatever state.db has. An ON said after it makes that
``<chat>-off-<record>``: only this one does. A note is a file name too, so a full disk takes it. It is also left beside
the folder, ``.yolo-<chat>-off``, and only that one is counted on: the folder may be broken, or another one than the next
start finds there.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import time
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from utils import fsync_directory

if TYPE_CHECKING:
    from gateway.session import SessionEntry

logger = logging.getLogger("gateway.session")

_NAME = re.compile(r"[0-9a-f]{16}-([0-9a-f]{16})")
_NOTE = re.compile(r"[0-9a-f]{16}-off(?:-([0-9a-f]{16}))?")


def _chat(session_key: str) -> str:
    return hashlib.sha256(session_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _record(name: object) -> Optional[str]:
    match = _NAME.fullmatch(name) if isinstance(name, str) else None
    return match[1] if match else None


class YoloGrants:
    def __init__(self, sessions_dir: Path) -> None:
        self.folder = Path(sessions_dir) / ".yolo"
        self._sessions_dir = Path(sessions_dir)
        self.settled_mark = Path(sessions_dir) / ".yolo_settled"  # not in the folder: a lost folder is no first start
        # The records given here that state.db has not taken -> when that was given up, inf while the command still runs
        self._unsaved: dict[Optional[str], float] = {}
        self._doubted = False
        # The folder was missing at a look-up after the first start made it: what comes back in its place may be the old
        # one, with the record of an ON taken back since, so what is written here meanwhile proves nothing.
        self._lost = False
        self._missed = False  # an ON was read as off for want of a record while the folder was lost
        self.notes_needed = False  # state.db, as this process read it, lacks an OFF or may: a note must stay until it has it
        self._said_on: list[str] = []

    def _names(self) -> list[str]:
        try:
            return os.listdir(self.folder)
        except FileNotFoundError:
            self._lost = self._lost or self._settled()
            return []
        except OSError:
            self._doubted = True
            raise

    def _settled(self) -> bool:
        """Whether a start gave the ONs of an older release their records. One that cannot tell gives none."""
        try:
            os.stat(self.settled_mark)
        except FileNotFoundError:
            return False
        except OSError:
            self._doubted = True
        return True

    def doubted(self) -> bool:
        """Whether an ON may read as off here only because its record could not be looked up or written, now or at any
        time since the start: state.db still has it."""
        if not (self._doubted or self._lost):
            try:
                self._names()
            except OSError:
                pass
        return self._doubted or self._lost

    def noted(self, session_key: str) -> bool:
        """Whether an OFF of the chat is noted that no later ON goes over: nothing stored can bring it back."""
        try:
            return self._noted_beside(session_key)
        except OSError:
            return False

    def _beside(self, chat: str) -> Path:
        return self._sessions_dir / f".yolo-{chat}-off"

    def _noted_beside(self, session_key: str) -> bool:
        try:
            os.stat(self._beside(_chat(session_key)))
            return True
        except FileNotFoundError:
            return False

    def _notes(self, session_key: str) -> dict[str, Optional[str]]:
        """The notes in the folder of an OFF in *session_key*'s chat: file -> the one record given after it, if any."""
        chat = f"{_chat(session_key)}-"
        return {name: note[1] for name in self._names() if name.startswith(chat) and (note := _NOTE.fullmatch(name))}

    def allows(self, session_key: str, name: Optional[str]) -> bool:
        """Whether no OFF noted for *session_key*'s chat is newer than its ON *name*. May raise OSError."""
        return not self._noted_beside(session_key) and all(
            record is not None and record == _record(name) for record in self._notes(session_key).values())

    def give(self, session_key: str, *, note: bool = False) -> str:
        """Record an ON of *session_key*; returns its name. *note*: an older ON of the chat may be stored that is not
        known here; it stays off. Raises OSError when it cannot be recorded."""
        chat, record = _chat(session_key), secrets.token_hex(8)
        if (notes := self._notes(session_key)) or note or self._noted_beside(session_key):
            self._touch(f"{chat}-off-{record}")
        name = f"{chat}-{record}"
        self._touch(name)
        for old in notes:
            (self.folder / old).unlink(missing_ok=True)
        self._beside(chat).unlink(missing_ok=True)
        self._unsaved[record] = float("inf")
        return name

    def _touch(self, name: str | Path) -> None:
        path = self.folder / name  # a whole path stays what it is
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)

    def holds(self, name: object) -> bool:
        """Whether the ON called *name* was not taken back. One that cannot be looked up was."""
        found = self._file_of(name) is not None
        self._missed = self._missed or (self._lost and not found)
        return found

    def _file_of(self, name: object) -> Optional[str]:
        if (record := _record(name)) is None:
            return None
        try:
            for file in self._names():
                if _record(file) == record:
                    try:
                        os.stat(self.folder / file)  # not ``is_file``, which reads every error as "not there"
                    except FileNotFoundError:
                        continue
                    return file
        except OSError:
            self._doubted = True
        return None

    def said_at(self, name: Optional[str]) -> Optional[float]:
        """When the ON *name* was said here, if state.db has not taken it since."""
        return self._unsaved.get(_record(name))

    def taken(self, name: Optional[str]) -> None:
        self._unsaved.pop(_record(name), None)

    def not_taken(self, name: Optional[str]) -> None:
        """The command that gave *name* is over: from now on an OFF that gets into state.db is newer."""
        if _record(name) in self._unsaved:
            self._unsaved[_record(name)] = time.time()

    def drop(self, name: Optional[str]) -> bool:
        """Delete the record *name*; False when that failed."""
        if name is None or _record(name) is None:
            return True
        self.taken(name)
        try:
            (self.folder / (self._file_of(name) or name)).unlink(missing_ok=True)  # a route that moved renamed it
            return True
        except OSError as exc:
            logger.warning("gateway.session: could not take back the /yolo record %s: %s", name, exc)
            return False

    def revoke(self, session_key: str, held: Optional[str] = None, *others: Optional[str], keep: Optional[str] = None,
               note: bool = False) -> bool:
        """Take back every ON of *session_key* but *keep*, with *held*, the one its row names, and *others*. *note*: one
        may be stored that is not known here. True when this alone keeps the chat off after a restart: *held* was there
        and none is left, in the folder the next start will read, or the OFF is noted beside that."""
        chat, records = f"{_chat(session_key)}-", {_record(name) for name in (held, *others)} - {None}
        try:
            found = [name for name in self._names()
                     if name != keep and (_record(name) in records or (name.startswith(chat) and _record(name)))]
            left = False
        except OSError as exc:
            found, left = [], True
            logger.warning("gateway.session: could not take back the /yolo of %s: %s", session_key, exc)
        removed = {_record(name) for name in found if self.drop(name)}
        left = left or len(removed) < len(found)
        noted = False
        if keep is None and (note or left or not self._settled()):
            beside = self._beside(chat[:-1])
            for path in (beside, f"{chat}off"):
                try:
                    self._touch(path)
                    noted = noted or path is beside
                except OSError as exc:
                    logger.warning("gateway.session: could not note the /yolo off of %s in %s: %s", session_key, path, exc)
        if noted:
            fsync_directory(self._sessions_dir)  # it may be all that is left of this OFF
        if removed:
            fsync_directory(self.folder)
        return noted or (not self._lost and _record(held) in removed and not left)

    def forget_notes(self, session_key: str) -> None:
        """state.db has the chat as never switched: a note would turn a ``--yolo`` launch off at the next start."""
        try:
            for path in (self._beside(_chat(session_key)), *(self.folder / name for name in self._notes(session_key))):
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("gateway.session: the /yolo off noted of %s stays: %s", session_key, exc)

    def moved(self, old_keys: Iterable[str], key: str) -> None:
        """The chat of *old_keys* is now *key*'s: its files are found under that."""
        chats = {_chat(old) for old in old_keys} - {_chat(key)}
        try:
            for chat in chats:
                with suppress(FileNotFoundError):
                    self._beside(chat).rename(self._beside(_chat(key)))
            for name in self._names():
                chat, _, rest = name.partition("-")
                if chat in chats:
                    (self.folder / name).rename(self.folder / f"{_chat(key)}-{rest}")
        except OSError as exc:
            logger.warning("gateway.session: the /yolo record of %s keeps its old name: %s", key, exc)

    def profile_renamed(self, keys: Iterable[str], old_prefix: str, new_prefix: str) -> None:
        """A profile was renamed while no gateway ran: *keys* are the routes of the store now."""
        for key in keys:
            if key.startswith(new_prefix):
                self.moved([old_prefix + key[len(new_prefix):]], key)

    def settle(self, entries: dict[str, SessionEntry], held: dict[str, dict[str, Any]]) -> bool:
        """Let each ON of state.db's routes, just read (*held*: rows of a platform not registered yet), stand only with
        its record, filed under the key the route has now, and against no noted OFF. That holds also against the
        ``--yolo`` a local session was launched with. The first time, those of an older release get one. A chat whose row
        is off keeps no record: an older gateway beside this one may have said it.
        Names the chats that are ON in the log: a store put back from a copy may bring back an ON. True when it
        switched one off."""
        given: Optional[list[str]] = None if self._settled() else []
        standing, off = set(), set()
        on: list[str] = []
        launch_off = False
        for key, entry in entries.items():
            if entry.yolo:
                origin = entry.origin
                name = self._record_for(key, entry.yolo_grant, origin and (origin.platform.value, origin.chat_id), given)
                if name is None:
                    entry.yolo = False
                elif name != entry.yolo_grant:
                    entry.yolo_grant = name
                standing.add(name)
            elif entry.yolo is None and self.revoked_launch(key):
                entry.yolo = False
                launch_off = self.notes_needed = True
            if not entry.yolo:
                off.add(key)
            else:
                on.append(f"{entry.origin.platform.value} {entry.origin.chat_id}" if entry.origin else key)
        for key, row in held.items():
            if row.get("yolo_toggle", row.get("yolo")):
                origin = row.get("origin") or {}
                name = self._record_for(key, row.get("yolo_grant"), (origin.get("platform"), origin.get("chat_id")), given)
                row.update({"yolo_grant": name} if name else {"yolo": False, "yolo_toggle": False})
                standing.add(name)
            if not row.get("yolo_toggle", row.get("yolo")):
                off.add(key)
            else:
                on.append(key)
        if on != self._said_on:  # a load may settle twice
            self._said_on = on
            logger.info("gateway.session: %d chat(s) have /yolo ON as stored: %s", len(on), ", ".join(on) or "none")
        if given:
            logger.info("gateway.session: %d /yolo ON from an older release got a record: %s", len(given), ", ".join(given))
        switched = None in standing
        lost = self.doubted() and self._lost  # looked up now: with no ON nothing was so far
        self._missed = self._missed or (lost and switched)
        try:
            if given is not None or (lost and not self._missed):
                # There from the first start on, so that a missing one is a lost one; lost with no ON, it is made anew.
                self.folder.mkdir(parents=True, exist_ok=True)
                self._lost = False
            if given is not None:
                self.settled_mark.touch(mode=0o600)
            self._tidy(off, {_record(name) for name in standing} - {None})
        except OSError as exc:
            logger.warning("gateway.session: the /yolo records are looked through again at the next start: %s", exc)
        return switched or launch_off

    def revoked_launch(self, session_key: str) -> bool:
        """Whether the route, which no row has a choice of, is a local session's whose OFF is noted: without that the
        ``--yolo`` it was launched with decides."""
        return session_key.split(":")[2:3] == ["local"] and self.noted(session_key)

    def _tidy(self, off: set[str], standing: set[Optional[str]]) -> None:
        """Delete the records of the chats that are *off*, and, once state.db had no ON that one could be for, the notes:
        beside the folder only of those chats, as a route that is lost may be found again."""
        names = self._names()
        chats = {_chat(key) for key in off}
        dropped = [self.drop(name) for name in names
                   if (record := _record(name)) and name[:16] in chats and record not in standing and record not in self._unsaved]
        if not standing and all(dropped) and not self._unsaved and not self.notes_needed and not self.doubted():
            for name in names:
                if _NOTE.fullmatch(name):
                    (self.folder / name).unlink(missing_ok=True)
            for name in os.listdir(self._sessions_dir):
                if name.startswith(".yolo-") and name.endswith("-off") and name[6:22] in chats:
                    (self._sessions_dir / name).unlink(missing_ok=True)

    def _record_for(self, key: str, name: Optional[str], chat: Any, given: Optional[list[str]]) -> Optional[str]:
        """The file of the ON that *key*'s row has with the record *name*; None when it does not stand. *given*: the
        *chat*s whose ON got its record now, None after the first time."""
        try:
            if name is not None:
                if (file := self._file_of(name)) is None:
                    return None
                if not self.allows(key, file):
                    self.drop(file)
                    return None
                if file.startswith(_chat(key)):
                    return file
                renamed = f"{_chat(key)}-{_record(file)}"
                (self.folder / file).rename(self.folder / renamed)
                return renamed
            own = [file for file in self._names() if file.startswith(f"{_chat(key)}-")]
            if own or given is None:
                return next((file for file in own if self.holds(file) and self.allows(key, file)), None)
            name = self.give(key)
            self.taken(name)  # it is no ON said here: one that state.db has as off by now stays off
            given.append(" ".join(map(str, chat)) if chat else key)
            return name
        except OSError as exc:
            self._doubted = True
            logger.warning("gateway.session: /yolo is off for %s, its record could not be written: %s", key, exc)
            return None
