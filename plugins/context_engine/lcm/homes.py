"""Which homes use an ``lcm.db``: its table ``lcm_homes`` (fork-only; t_ffcb14a9, t_6d18b34f).

A message does not say which home it is of. So a delete asks every other home on the list whether it has a chat of the same
id, and keeps the chat when the answer is yes or when there is none. One rule holds for the list: a home leaves it only when
somebody says so, with ``hermes profile delete`` or ``rename``, or ``hermes lcm homes --remove``. A missing folder, a moved
or copied file or a rename by hand proves nothing, so nothing here draws a conclusion from one.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable

from hermes_constants import get_default_hermes_root

from .sqlite_util import connect_read

logger = logging.getLogger(__name__)

#: (file, home) of the engine starts in this process that looked at the settings of the other profiles: an engine is made for
#: each chat. A delete looks every time.
_LOOKED: set[tuple[str, str]] = set()
#: How long a command waits for another writer of the file.
_WAIT_S = 5.0


def named_store(home: Path) -> str | None:
    """The file that a profile's own settings name for its messages, if they name one."""
    from agent.secret_scope import build_profile_secret_scope
    return build_profile_secret_scope(home).get("LCM_DATABASE_PATH")


def profile_homes() -> list[Path]:
    root = get_default_hermes_root()
    return [root, *(one for one in root.glob("profiles/*") if one.is_dir())]


def _leads_to(at: str | Path, path: str) -> bool:
    try:
        return os.path.samefile(at, path)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _is_set_to(home: Path, path: str) -> bool:
    """Whether the profile's settings, or a link at the usual place, lead to this file. Both count: a process of another
    profile uses the usual place, whatever the settings say (``database_path_for``). Yes also when nobody can tell."""
    try:
        if _leads_to(home / "lcm.db", path):
            return True
        if os.path.lexists(home / ".env") and not os.access(home / ".env", os.R_OK):
            raise PermissionError(f"{home / '.env'} cannot be read")  # ``named_store`` takes it for an empty one
        return bool(named := named_store(home)) and _leads_to(named, path)
    except Exception as exc:  # health: allow BLE001 -- another profile's broken settings do not stop this one's engine
        logger.info("LCM counts %s as a user of %s, because it could not tell: %s", home, path, exc)
        return True


def note(conn: sqlite3.Connection, db_path: str | Path, hermes_home: str) -> None:
    """Put the home, and every profile that is set to the file, on its list. "" stands for no home of its own. It only adds."""
    path, own = os.path.realpath(db_path), os.path.realpath(hermes_home) if hermes_home else ""
    if not os.path.exists(path):  # an in-memory database has no second home
        return
    listed = {home for (home,) in conn.execute("SELECT home FROM lcm_homes WHERE store_path = ?", (path,))}
    if own in listed and (path, own) in _LOOKED:
        return
    found = {os.path.realpath(home) for home in profile_homes() if _is_set_to(home, path)} | ({own} if own else set())
    if new := sorted(found - listed):
        conn.executemany("INSERT OR IGNORE INTO lcm_homes(home, store_path) VALUES(?, ?)", [(home, path) for home in new])
        conn.commit()
    _LOOKED.add((path, own))


def others(conn: sqlite3.Connection, hermes_home: str) -> list[str]:
    """Every other home on the list, under whatever path it had the file."""
    own = os.path.realpath(hermes_home)
    return [home for (home,) in conn.execute("SELECT DISTINCT home FROM lcm_homes ORDER BY home") if home != own]


def refused_while_shared(engine) -> str:
    """The answer of ``/lcm doctor clean apply`` while another home is on the list, else "": it picks sessions by a pattern of
    their id, so one of them can be the other home's."""
    if not (theirs := others(engine._store.connection, engine._hermes_home)):
        return ""
    return "\n".join([
        "LCM doctor clean apply",
        "status: denied",
        f"error: this file is also used by {', '.join(theirs)}",
        "note: `hermes lcm homes --remove HOME` takes a home that no longer uses it off the list",
        "note: no rows were deleted",
    ])


def _take_off(path: str | Path, home: str, now: str = "") -> bool:
    """Take *home* off the list of this file -> whether it was on it. A renamed one goes on it as *now* in the same write."""
    with closing(sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=rw", uri=True, timeout=_WAIT_S)) as conn, conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'lcm_homes'").fetchone() or not conn.execute(
                "SELECT 1 FROM lcm_homes WHERE home = ?", (home,)).fetchone():
            return False
        if now:
            conn.execute("INSERT OR IGNORE INTO lcm_homes(home, store_path) VALUES(?, ?)", (now, os.path.realpath(path)))
        conn.execute("DELETE FROM lcm_homes WHERE home = ?", (home,))
        return True


def _files_of_profiles() -> set[str]:
    found: set[str] = set()
    for home in profile_homes():
        places: list[str | Path] = [home / "lcm.db"]
        try:
            places += [named] if (named := named_store(home)) else []
        except Exception as exc:  # health: allow BLE001 -- the home stays on the list of a file that is not found here
            logger.info("LCM could not tell which file %s uses: %s", home, exc)
        found.update(os.path.realpath(at) for at in places if os.path.isfile(at))
    return found


def leaving(home: str) -> Callable[[str], None]:
    """For ``hermes profile delete`` and ``rename``. Call it before, and what it returns after the folder is gone, with the
    new folder of a renamed profile: then the profile leaves the list of every file that a profile is set to. It stays on
    the list of any other file, and of one that is busy."""
    was, files = os.path.realpath(home), _files_of_profiles()

    def gone(new_home: str = "") -> None:
        now = os.path.realpath(new_home) if new_home else ""
        if now == was:  # the profile folder is a link, and only the link was renamed
            return
        for path in sorted(_files_of_profiles() | {path for path in files if os.path.isfile(path)}):
            try:
                _take_off(path, was, now)
            except sqlite3.Error as exc:
                logger.warning("%s stays on the list of homes that use %s: %s", was, path, exc)
    return gone


def run(hermes_home: Path, store_path: Path, remove: str | None) -> int:
    """``hermes lcm homes``. 0: done. 1: *remove* is not on the list. 2: the file could not be read or written."""
    try:
        if remove is not None:
            if not (_take_off(store_path, remove) or _take_off(store_path, os.path.realpath(remove))):
                print(f"{remove} is not on the list of {store_path}. Nothing was changed.")
                return 1
            print(f"Removed {remove}. The chats it kept in {store_path} go when the gateway next looks, or with the next delete.")
            return 0
        with closing(connect_read(f"{store_path.absolute().as_uri()}?mode=ro", uri=True, timeout=_WAIT_S)) as conn:
            listed = [home for (home,) in conn.execute("SELECT DISTINCT home FROM lcm_homes ORDER BY home")]
    except sqlite3.Error as exc:
        print(f"{store_path}: {exc}")
        return 2
    for home in listed:
        state = "this home" if home == os.path.realpath(hermes_home) else "" if os.path.isdir(home) else "cannot be found"
        print(f"{home}\t{state}".rstrip())
    return 0
