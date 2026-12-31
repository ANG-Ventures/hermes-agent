"""Which homes use an ``lcm.db``: its table ``lcm_homes`` (fork-only; t_ffcb14a9, t_6d18b34f).

A message does not say which home it is of. So a delete asks every other home that uses the file whether it has a chat of
the same id, and this module says which homes those are. A row is a home, the path it had the file under, and an id that
goes with the home's ``state.db``: by it a home that was renamed is told from one whose disk is not mounted.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

#: ``state_meta`` key of that id. The host gives it to a new store; one from before that gets it here.
_HOME_ID = "store_instance_id"
#: In place of the id: the home has a ``state.db``, and its id is not known yet.
_SEEN = "-"

#: (file, its inode, home): noted by this process, with the profiles whose settings name the file. That look reads every
#: profile's settings, and an engine is made for each chat.
_NOTED: set[tuple[str, int, str]] = set()


def named_store(home: Path) -> str | None:
    """The file that a profile's own settings name for its messages, if they name one."""
    from agent.secret_scope import build_profile_secret_scope
    return build_profile_secret_scope(home).get("LCM_DATABASE_PATH")


def profile_homes() -> list[Path]:
    from hermes_constants import get_default_hermes_root
    root = get_default_hermes_root()
    return [root, *(one for one in root.glob("profiles/*") if one.is_dir())]


def _named_by_settings(path: str) -> list[str]:
    """The profiles whose settings, or a link at the usual place, lead to this file, whether or not they ever ran."""
    found = []
    for home in profile_homes():
        try:
            if os.path.samefile(named_store(home) or home / "lcm.db", path):
                found.append(os.path.realpath(home))
        except FileNotFoundError:
            continue
        except Exception as exc:  # health: allow BLE001 -- another profile's broken settings do not stop this one's engine
            logger.info("LCM could not tell which file %s uses: %s", home, exc)
    return found


def _home_id(home: str, *, own: bool) -> str:
    """"" for a home without a ``state.db``. Only the *own* store is written to, when it has no id yet."""
    from persistence_assembly import open_persistence, open_persistence_reader, profile_scope, store_location
    scope = profile_scope(home=Path(home))
    if (path := store_location(scope)) is None or not path.exists():
        return ""

    def give(meta) -> str:
        if not (known := meta.get(_HOME_ID)):
            meta.set(_HOME_ID, known := str(uuid.uuid4()))
        return known
    try:
        if own:
            with open_persistence(scope) as store:
                return store.state_meta.get(_HOME_ID) or store.state_meta.transact(give)
        with open_persistence_reader(Path(home), patience_s=1.0, record_init_error=False) as store:
            return store.state_meta.get(_HOME_ID) or _SEEN
    except Exception as exc:  # health: allow BLE001 -- the next start asks again; an engine starts without it
        logger.info("LCM could not read the id of %s: %s", home, exc)
        return _SEEN


def _is_this_file(at: str, path: str) -> bool:
    """Whether the file that was at *at* is the one at *path*: moved, or under two names. When both are there and differ,
    one is a copy."""
    try:
        return os.path.samefile(at, path)
    except OSError:
        return True


def _rows(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return conn.execute("SELECT home, store_path, home_id FROM lcm_homes").fetchall()


def _alone_at(rows: list[tuple[str, str, str]]) -> dict[str, str]:
    """``{path: home}`` of the paths under which one home alone used the file."""
    homes_at: dict[str, list[str]] = {}
    for home, at, _ in rows:
        homes_at.setdefault(at, []).append(home)
    return {at: homes[0] for at, homes in homes_at.items() if len(homes) == 1}


def note(conn: sqlite3.Connection, db_path: str | Path, hermes_home: str) -> None:
    """Put the home, and every profile whose settings name the file, on its list. "" stands for no home of its own."""
    path, own = os.path.realpath(db_path), os.path.realpath(hermes_home) if hermes_home else ""
    if not os.path.exists(path):  # an in-memory database has no second home
        return
    rows, looked = _rows(conn), (path, os.stat(path).st_ino, own)
    noted = {home: home_id for home, at, home_id in rows if at == path}
    if looked in _NOTED and (not own or own in noted):
        return
    ids = {home: noted.get(home) or _home_id(home, own=False) for home in _named_by_settings(path)}
    if own:
        ids[own] = _home_id(own, own=True)
    new = {home: home_id for home, home_id in ids.items()
           if home not in noted or home_id not in ("", noted[home]) and (home_id != _SEEN or not noted[home])}
    if new:
        before = {home for home, _, _ in rows}
        for home, at, home_id in rows:  # what a renamed home was called; a copied one is a second home, and both are there
            if home_id not in ("", _SEEN) and not os.path.isdir(home) \
                    and any(home_id == new_id for new_home, new_id in new.items() if new_home not in before):
                conn.execute("DELETE FROM lcm_homes WHERE home = ? AND store_path = ?", (home, at))
        for at, home in _alone_at(_rows(conn)).items():
            if at == path:
                continue
            if _is_this_file(at, path):  # said here too, because that home can start a new file at the old path
                conn.execute("INSERT OR IGNORE INTO lcm_homes(home, store_path, home_id) "
                             "SELECT home, ?, home_id FROM lcm_homes WHERE home = ? AND store_path = ?", (path, home, at))
            else:  # this file is the copy, and that home goes on with its own
                conn.execute("DELETE FROM lcm_homes WHERE home = ? AND store_path = ?", (home, at))
        conn.executemany("INSERT INTO lcm_homes(home, store_path, home_id) VALUES(?, ?, ?) "
                         "ON CONFLICT(home, store_path) DO UPDATE SET home_id = excluded.home_id",
                         [(home, path, home_id) for home, home_id in new.items()])
        conn.commit()
    if ids.get(own) not in ("", _SEEN):
        _NOTED.add(looked)


def others(conn: sqlite3.Connection, db_path: str | Path, hermes_home: str) -> list[str]:
    """The other homes that use the file, also those that had it under the path it was moved from. One that two homes used
    is still theirs where it was copied to; of one that a single home used, the copy is not. A home that is not at its
    place any more is among them, unless it never had a ``state.db`` there or is this one under its old name."""
    path, own = os.path.realpath(db_path), os.path.realpath(hermes_home)
    rows = _rows(conn)
    copied = {at for at in _alone_at(rows) if at != path and not _is_this_file(at, path)}
    ids = {home: home_id for home, at, home_id in rows if at not in copied and home != own}
    if missing := {home for home in ids if not os.path.isdir(home)}:
        renamed_to = "" if own in {home for home, _, _ in rows} else _home_id(own, own=True)
        for home in missing:
            if not ids[home] or ids[home] == renamed_to != _SEEN:
                del ids[home]
    return sorted(ids)
