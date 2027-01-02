"""The owner's own record of each ``/yolo`` ON: one empty file per ON, named in the routing row that has it.

A row alone cannot say that its ON still holds: the OFF after it may be in a save that failed, in a sessions.json that
was deleted since, or in the newer of two copies. So an ON counts only while its file is there, and every OFF and /new
deletes the file. A delete also works on a full disk and while state.db takes nothing.

A file is called ``<chat>-<record>``: the chat is the route's key now, so that an OFF finds the file also where it does
not know the row; the record is what the row means, so a route that moves only renames its file.

A row that names no record has an older release's ON. The first start that can read state.db gives each one its record
(``settle``); after that such an ON is off, unless its chat has a record: then an older release dropped only the name.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from utils import fsync_directory

if TYPE_CHECKING:
    from gateway.session import SessionEntry

logger = logging.getLogger("gateway.session")

_NAME = re.compile(r"[0-9a-f]{16}-([0-9a-f]{16})")
_OFF = "off"  # in place of the record: an OFF said before the first ``settle``, against an ON that names none


def _chat(session_key: str) -> str:
    return hashlib.sha256(session_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _record(name: object) -> Optional[str]:
    match = _NAME.fullmatch(name) if isinstance(name, str) else None
    return match[1] if match else None


class YoloGrants:
    def __init__(self, sessions_dir: Path) -> None:
        self.folder = Path(sessions_dir) / ".yolo"
        self.settled_mark = Path(sessions_dir) / ".yolo_settled"  # not in the folder: a lost folder is no first start

    def _names(self) -> list[str]:
        try:
            return os.listdir(self.folder)
        except FileNotFoundError:
            return []

    def give(self, session_key: str) -> str:
        """Record an ON of *session_key*; returns its name. Raises OSError when it cannot be recorded."""
        name = f"{_chat(session_key)}-{secrets.token_hex(8)}"
        self._touch(name)
        return name

    def _touch(self, name: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / name).touch(mode=0o600)

    def holds(self, name: object) -> bool:
        """Whether the ON called *name* was not taken back. One that cannot be looked up was."""
        return self._file_of(name) is not None

    def _file_of(self, name: object) -> Optional[str]:
        if (record := _record(name)) is None:
            return None
        try:
            return next((file for file in self._names() if _record(file) == record and (self.folder / file).is_file()), None)
        except OSError:
            return None

    def revoke(self, session_key: str, held: Optional[str] = None, *others: Optional[str], keep: Optional[str] = None) -> bool:
        """Take back every ON of *session_key* but *keep*, with *held*, the one its row names, and *others*. True when
        that alone switches the chat off: *held* was there, and none is left."""
        chat, records = f"{_chat(session_key)}-", {_record(name) for name in (held, *others)} - {None}
        removed, left, found = set(), False, []
        try:
            found = [name for name in self._names()
                     if name != keep and (_record(name) in records or (name.startswith(chat) and _record(name)))]
        except OSError as exc:
            left = True
            logger.warning("gateway.session: could not take back the /yolo of %s: %s", session_key, exc)
        for name in found:
            try:
                (self.folder / name).unlink()
                removed.add(_record(name))
            except FileNotFoundError:
                pass
            except OSError as exc:
                left = True
                logger.warning("gateway.session: could not take back the /yolo of %s: %s", session_key, exc)
        if keep is None and not self.settled_mark.exists():
            try:
                self._touch(chat + _OFF)
            except OSError as exc:
                logger.warning("gateway.session: could not note the /yolo off of %s: %s", session_key, exc)
        if removed:
            fsync_directory(self.folder)  # it may be all that is left of this OFF
        return _record(held) in removed and not left

    def moved(self, old_keys: Iterable[str], key: str) -> None:
        """The chat of *old_keys* is now *key*'s: its files are found under that."""
        chats = {_chat(old) for old in old_keys} - {_chat(key)}
        try:
            for name in self._names():
                chat, _, rest = name.partition("-")
                if chat in chats:
                    (self.folder / name).rename(self.folder / f"{_chat(key)}-{rest}")
        except OSError as exc:
            logger.warning("gateway.session: the /yolo record of %s keeps its old name: %s", key, exc)

    def settle(self, entries: dict[str, SessionEntry], held: dict[str, dict[str, Any]]) -> None:
        """Let each ON of state.db's routes, just read (*held*: rows of a platform not registered yet), stand only with
        its record, filed under the key the route has now. The first time, those of an older release get one."""
        given: Optional[list[str]] = None if self.settled_mark.exists() else []
        for key, entry in entries.items():
            if entry.yolo:
                origin = entry.origin
                name = self._record_for(key, entry.yolo_grant, origin and (origin.platform.value, origin.chat_id), given)
                if name is None:
                    entry.yolo = False
                elif name != entry.yolo_grant:
                    entry.yolo_grant = name
        for key, row in held.items():
            if row.get("yolo_toggle", row.get("yolo")):
                origin = row.get("origin") or {}
                name = self._record_for(key, row.get("yolo_grant"), (origin.get("platform"), origin.get("chat_id")), given)
                row.update({"yolo_grant": name} if name else {"yolo": False, "yolo_toggle": False})
        if given is None:
            return
        if given:
            logger.info("gateway.session: %d /yolo ON from an older release got a record: %s", len(given), ", ".join(given))
        try:
            self.settled_mark.touch(mode=0o600)
            for name in self._names():
                if name.endswith(f"-{_OFF}"):
                    (self.folder / name).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("gateway.session: the next start looks for older /yolo ONs again: %s", exc)

    def _record_for(self, key: str, name: Optional[str], chat: Any, given: Optional[list[str]]) -> Optional[str]:
        """The file of the ON that *key*'s row has with the record *name*; None when it does not stand. *given*: the
        *chat*s whose ON got its record now, None after the first time."""
        try:
            if name is not None:
                if (file := self._file_of(name)) is None or file.startswith(_chat(key)):
                    return file
                renamed = f"{_chat(key)}-{_record(file)}"
                (self.folder / file).rename(self.folder / renamed)
                return renamed
            own = [file for file in self._names() if file.startswith(f"{_chat(key)}-")]
            if own or given is None:
                return next((file for file in own if self.holds(file)), None)
            name = self.give(key)
            given.append(" ".join(map(str, chat)) if chat else key)
            return name
        except OSError as exc:
            logger.warning("gateway.session: /yolo is off for %s, its record could not be written: %s", key, exc)
            return None
