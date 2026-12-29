"""``hermes sessions settle``: the one way out of a home a restore left half-changed.

``backup_restore.change_unit`` finishes or undoes a restore that stopped only when nothing was written since. In
every other case the home keeps its record (``UNIT_RECORD``) and every restore, import and update guard refuses
with one message that names this command.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from hermes_cli.backup_restore import (UNIT_RECORD, _end_unit, _file_word, _move_back, _open_in, _safe_restore_db,
                                       _session_door, _state_hash, _unit_staged, unfinished_unit)


def settle_unit(home: Path, *, take_archive: bool) -> list[str]:
    """``hermes sessions settle``: the one way out of a half-changed home; what was done, line by line. With
    ``take_archive`` False the ``state.db`` that is there now stays and each session of the plan gets the file
    that ``state.db`` names; with True ``state.db`` becomes the one the restore was bringing (from where it was
    staged, checked by its content digest) and each session gets the file that one names. Among several files
    of the named heat the latest version is taken: it holds what the others hold. Every other file goes to
    ``sessions/.trash`` as ``*.replaced``; nothing is deleted. Then the record is removed. ``OSError`` with
    nothing changed when a file that has to move is open in a process, or the side asked for cannot be read."""
    from persistence.core.errors import PersistenceError

    record = unfinished_unit(home)
    if record is None:
        return [f"{home} is not half-changed: there is nothing to settle"]
    door, state, what = _session_door(home), home / "state.db", record.get("what", "restore")
    plans = [plan for plan in record.get("files") or [] if isinstance(plan, dict)]
    incoming = record.get("hash_incoming")
    publish = None
    try:
        if take_archive and (incoming is None or _state_hash(state) != incoming):
            source = Path(record["state"]) if record.get("state") else None
            if source is None or incoming is None or _state_hash(source) != incoming:
                raise OSError(f"the state.db the {what} was bringing is no longer where it was staged ({source}), so "
                              f"it cannot be finished from here. Nothing was changed: run `hermes sessions settle "
                              f"--keep-current`, then the {what} again")
            want = {plan["session_id"]: plan["heat"][:2] for plan in plans}
            publish = source
        else:
            names = {named.session_id: [named.generation, named.heat] for named in door.session_file_registry()}
            want = {plan["session_id"]: names.get(plan["session_id"]) for plan in plans}
        moves = [_settle_choice(home, door, plan, want[plan["session_id"]], take_archive) for plan in plans]
    except (PersistenceError, KeyError, TypeError, IndexError) as exc:
        raise OSError(f"state.db or the record of the {what} cannot be read ({exc}). Nothing was changed"
                      + ("" if take_archive else ": `hermes sessions settle --take-archive` takes the other side")) from exc
    for plan, (best, _) in zip(plans, moves):
        place = home / plan["rel"]
        if best is not None and best != place and os.path.lexists(place) and (held := _open_in(place)):
            raise OSError(f"{plan['rel']} is open in {held}, which would go on writing it where it is moved to. "
                          "Nothing was changed: stop that process and run this again")
    said = []
    for plan, (best, line) in zip(plans, moves):
        place = home / plan["rel"]
        if best is not None and best != place:
            if (kept := door.set_session_file_aside(plan["session_id"])) is not None:
                said.append(f"{plan['rel']}: the file that was there is set aside as {kept}")
            if best == home / str(plan.get("aside")):
                _move_back(home, plan)
            else:
                os.link(best, place)
        said.append(line)
    if publish is not None:
        if not _safe_restore_db(publish, state):
            raise OSError(f"state.db could not be replaced from {publish} (see the log). The session files are in "
                          "place and the record stays: run this again")
        said.append(f"state.db is the one the {what} was bringing")
    trash = home / "sessions" / ".trash"
    for staged in _unit_staged(home, record):
        if os.stat(staged).st_nlink == 1:  # never given a place: the only name of a copy of the archive's file
            trash.mkdir(mode=0o700, exist_ok=True)
            kept = trash / f"{staged.name}.{time.time_ns()}.replaced"
            os.rename(staged, kept)
            said.append(f"the copy the {what} had staged as {staged.name} is set aside as {kept}")
    _end_unit(home, record)
    said.append(f"{UNIT_RECORD} is removed: the home is no longer half-changed. `hermes sessions purge --dry-run` "
                "lists what is set aside")
    return said


def _settle_choice(home: Path, door, plan: dict, want: Optional[list], take_archive: bool) -> tuple[Optional[Path], str]:
    """``(the file to give the session of plan its place, what to say)``: among the file at the place, the one
    the restore moved aside and the copy it staged, the one of the heat ``want`` names that holds what the others
    of that heat hold (a later version of them, ``session_file_continues``). When two of them each hold turns of
    their own, the side asked for is taken: the file from before the restore, or with ``take_archive`` the one
    it brought, and that is said. None when ``state.db`` names no file for the session, or none of them is that
    heat's (nothing is moved then)."""
    place, session_id = home / plan["rel"], plan["session_id"]
    if want is None:
        return None, f"{plan['rel']}: state.db holds session {session_id} itself; what is at its place was left"
    aside, found = home / str(plan.get("aside")), []
    for path in (aside, place, home / plan["staged"]):
        word = _file_word(door, path, session_id)
        if word is not None and word[:2] == want and not any(os.path.samefile(path, other) for other in found):
            found.append(path)
    if not found:
        return None, (f"{plan['rel']}: none of the files here is the one state.db names for session {session_id}; "
                      f"nothing was moved. `hermes sessions release {session_id} --discard-file` prints what each "
                      "side holds")
    whole = [path for path in found
             if all(path == other or door.session_file_continues(path, other, session_id) for other in found)]
    best = whole[0] if whole else next((path for path in found if (path == aside) != take_archive), found[0])
    return best, f"{plan['rel']}: session {session_id} has the file state.db names" + (
        "" if best == place else f" (it was {best.relative_to(home)})") + (
        "" if whole else "; another copy of that file holds turns of its own and is set aside in sessions/.trash")
