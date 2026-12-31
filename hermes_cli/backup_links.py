"""Symbolic links a command that copies a home out does not follow, and what it says of them: the home's own stores
behind a link, and session files behind one, which are refused."""

from __future__ import annotations

import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Optional

from hermes_cli.backup_restore import _STORE_FILE_NAMES, _file_door
from persistence.core.errors import PersistenceError


def linked_store_errors(hermes_root: Path) -> list[str]:
    """One line for each of the home's own stores (``state.db``, ``shared-state.db``) that is a symbolic link. A
    full backup follows no link (it would copy data from outside the home), so that store is not in the archive:
    said as an error, the archive is reported incomplete and not as a backup of the conversations."""
    return [f"{name}: is a symbolic link to {os.readlink(hermes_root / name)}; a link is not followed, so this "
            "store is NOT in the archive (back up the file it leads to, or put the file in its place)"
            for name in sorted(_STORE_FILE_NAMES) if (hermes_root / name).is_symlink()]


def _entries(folder: Path) -> list[Path]:
    """What is in ``folder``, in order; nothing when it is no folder or may not be listed."""
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _linked_place(home: Path) -> Optional[Path]:
    """What of ``home``'s session files is a symbolic link: ``sessions/``, a shard folder of it, a database in a
    shard, ``sessions/.trash`` (a file set aside there may hold the only copy of its turns) or a file in it. None for
    none, which is one listing of ``sessions/`` in a home that has no shard. Names are matched in any case: on a disk
    that ignores case (a Mac's) a shard ``E8`` and a file ``S1.DB`` are opened as ``e8`` and ``s1.db``."""
    sessions = home / "sessions"
    if sessions.is_symlink():
        return sessions
    for folder in _entries(sessions):
        trash = folder.name.lower() == ".trash"
        if not trash and not re.fullmatch("[0-9a-f]{2}", folder.name.lower()):
            continue
        if folder.is_symlink():
            return folder
        if link := next((path for path in _entries(folder)
                         if path.is_symlink() and (trash or path.name.lower().endswith(".db"))), None):
            return link
    return None


def _keeps_session_files(home: Path) -> Optional[str]:
    """Whether ``home`` keeps sessions in files of their own: None when it does not; else what to add to a refusal,
    which is empty unless that could not be told. It does when its OWN ``config.yaml`` (or the machine's managed one)
    sets another ``persistence.provider`` than ``sqlite``, whatever ``state.db`` names: one put back from before a heat
    names no session, and the file beside it holds the only copy of the turns since. It does too when ``state.db``
    names a session in a file. The configuration of the running process is never asked, and one that cannot be read
    counts as a yes. A ``state.db`` that cannot be asked names none (its copy is then refused as before)."""
    from hermes_cli import managed_scope
    from hermes_cli.config_backend import read_config_doc

    config = home / "config.yaml"
    try:
        own = read_config_doc(config)
        if own is not None and not isinstance(own, dict):
            raise TypeError("its root is not a mapping")
    except Exception as exc:  # health: allow BLE001 -- whatever keeps it from being read, the answer is the same
        if not isinstance(exc, FileNotFoundError) or os.path.islink(config):
            return f"; this home may keep session files, its {config.name} cannot be read: {exc}"
        own = None
    for doc in (own, managed_scope.load_managed_config()):
        section = (doc or {}).get("persistence")
        if isinstance(section, dict) and str(section.get("provider") or "sqlite") != "sqlite":
            return ""
    state = home / "state.db"
    if state.is_file():
        with suppress(PersistenceError, OSError, ValueError):
            if _file_door(state).sessions_named_in_files(live=True, alone=True):
                return ""
    return None


def linked_session_files(root: Path, *, profiles: bool = False) -> Optional[str]:
    """Why a command that copies ``root`` out, or imports into it, refuses before it writes anything: a home that
    keeps sessions in files of their own (:func:`_keeps_session_files`) has ``sessions/``, a shard folder, a database
    in a shard or ``sessions/.trash`` that is a symbolic link (:func:`_linked_place`). Session files and links do not
    mix: a file behind a link is not staged, folded or set aside as one in the home is, and each way of following the
    link lost or left out turns somewhere. A command that copies out looks once more after its last file: a link put
    there meanwhile makes the run an incomplete one. None for every other home; one with no such link (every plain
    ``sessions/`` folder) is not read at all, and the read leaves nothing beside a ``state.db`` nobody has open. With
    ``profiles`` the named profiles under ``root`` too."""
    named = sorted(path for path in (root / "profiles").glob("*") if path.is_dir()) if profiles else []
    for home in (root, *named):
        link = _linked_place(home)
        if link is not None and (unsure := _keeps_session_files(home)) is not None:
            return (f"{link} is a symbolic link to {os.readlink(link)}: session files must live inside the home; "
                    f"links are not supported (put the folder or file itself there{unsure})")
    return None


def linked_while_copied(root: Path, **scope) -> list[str]:
    """The second look of a backup, after its last file (:func:`linked_session_files`): the error that makes the
    archive an incomplete one, or none."""
    refusal = linked_session_files(root, **scope)
    return [f"{refusal}. It was put there while the backup ran: what it leads to may not be in the archive"] if refusal else []


def refuse_linked_session_files(root: Path, outcome: str = "Nothing was written", **scope) -> None:
    """Exit 1, with the one line that names it, before a command writes anything for a home whose session files
    lie behind a link (:func:`linked_session_files`)."""
    if refusal := linked_session_files(root, **scope):
        print(f"Error: {refusal}. {outcome}.")
        raise SystemExit(1)


def drop_when_linked(home: Path, manifest: dict, failed_dbs: list[str]) -> None:
    """The second look of a quick snapshot, after its last file: with a link there, what it leads to was not copied.
    The snapshot is not kept (``manifest`` is emptied) and ``failed_dbs`` says of what there is no copy."""
    if refusal := linked_session_files(home):
        print(f"  ✗ Snapshot: {refusal}. It was put there while the snapshot was taken; the snapshot is not kept.")
        manifest.clear()
        failed_dbs.append("sessions/")
