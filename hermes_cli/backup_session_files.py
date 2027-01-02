"""Carry the session files of a home that ``state.db``'s copy does not hold, while folds, heats and sweeps go on.

A run that copies a home out lists the files under ``sessions/`` and copies them later. Meanwhile a sweep, a delete or a
release may move one into ``sessions/.trash``: a new name in the same home. Such a file is found again there
(``SessionFiles.second_look``) and carried from there, or it is named as one the run failed to copy. It is never left out
without a word. Files are looked for by what the storage layer moved since the run began, never by age.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import time
import zipfile
from functools import cached_property
from pathlib import Path
from typing import IO, Callable, Iterator, NamedTuple, Optional

from persistence.core.errors import PersistenceError
from hermes_cli.sqlite_safe_read import SQLITE_SIDECARS, is_database_file, same_content
from hermes_cli.archive_safe import archive_parts_or_empty
from hermes_cli.backup_atomic import _ZIP_MEMBER_READ_ERRORS
from hermes_cli.backup_links import _entries
from hermes_cli.backup_restore import (
    _FOLDED, _file_door, _restore_snapshot_entry, folded_into_copy, replaced_registry, restorable_store_copy, run_started_ns,
    session_file_place)

logger = logging.getLogger(__name__)

_LOOKS = 3  # at sessions/.trash: a file may be moved while the last look copies another
_ASIDE = re.compile(r".+\.(?P<stamp>\d{15,})(?:\.[a-z]+)*(?P<side>-wal|-shm|-journal)?", re.DOTALL)  # in sessions/.trash
_HEATING = re.compile(r"\..+\.db\.\d+\.heating", re.DOTALL)
NO_COPY = "SQLite safe copy failed"
MOVED = "it was moved while the run copied it, and was not found again"


class Fault(NamedTuple):
    """A session file the run did not copy: where it was, and why."""

    path: Path
    why: str


def is_heating(parts: tuple[str, ...]) -> bool:
    """Whether a path under an install root is what a heat makes its file under, beside the session's place."""
    return bool(parts) and bool(_HEATING.fullmatch(parts[-1])) and session_file_place((*parts[:-1], "x.db"))


def whose_side(path: Path, parts: tuple[str, ...]) -> Optional[Path]:
    """The session's file, or the one a heat is making, that ``path`` (``parts`` under an install root) is SQLite's
    ``-wal``, ``-shm`` or ``-journal`` of. A walk that lists one alone met the file being moved."""
    for side in SQLITE_SIDECARS:
        if parts and parts[-1].endswith(side) and in_a_shard((*parts[:-1], parts[-1].removesuffix(side))):
            return path.with_name(path.name.removesuffix(side))
    return None


def in_a_shard(parts: tuple[str, ...]) -> bool:
    """Whether a path under an install root is a session's file, at its place or still being made by a heat."""
    return session_file_place(parts) or is_heating(parts)


def _which(path: Path) -> Optional[tuple[int, int]]:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _in_trash(parts: tuple[str, ...]) -> bool:
    """Whether a path under an install root is a file of a home's ``sessions/.trash``. The folders' names are matched in
    any case, as a Mac's disk opens them: ``sessions/.TRASH`` is ``.trash`` there."""
    parts = tuple(part.casefold() for part in parts)
    return parts[-3:-1] == ("sessions", ".trash") and (len(parts) == 3 or (len(parts) == 5 and parts[0] == "profiles"))


def _taken_in_trash(rel: str, dst: Path) -> bool:
    """Whether ``rel`` (under the install root) is a file of a home's ``sessions/.trash`` whose name ``dst`` is taken."""
    return _in_trash(Path(rel).parts) and os.path.lexists(dst)


class HeldSessionFiles:
    """The session files the homes of the install at ``root`` hold when an import begins, each known by what it is
    (device and inode): at a session's place or set aside in ``sessions/.trash``, of the root home and every profile."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._unlisted = False  # a folder could not be listed, so ``_by_identity`` may lack files

    @cached_property
    def _by_identity(self) -> dict[tuple[int, int], Path]:
        found: dict[tuple[int, int], Path] = {}
        for home in (self.root, *_entries(self.root / "profiles")):
            for path in self._files_of(home):
                parts = path.relative_to(self.root).parts
                which = _which(Path(os.path.realpath(path)))  # a place that is a link: the file it leads to
                if (session_file_place(parts) or _in_trash(parts)) and which is not None:
                    found[which] = path
        return found

    def _files_of(self, home: Path) -> Iterator[Path]:
        """What lies in ``home``'s shards and ``.trash``. Those are gone through by their names too: a ``sessions/`` that
        may not be listed can still be entered. When one of them may not be listed, each file ``state.db`` names."""
        sessions, unlisted = home / "sessions", False
        known = [sessions / name for name in (".trash", *(f"{byte:02x}" for byte in range(256)))]
        for folder in dict.fromkeys((*known, *_entries(sessions))) if sessions.is_dir() else ():
            try:
                yield from [folder / name for name in os.listdir(folder)]
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                unlisted = True
        if unlisted:
            self._unlisted = True
            yield from map(_file_door(home / "state.db").session_place, replaced_registry(home / "state.db"))

    def _second_name_of(self, target: Path) -> Optional[Path]:
        """The session's file that ``target`` is another name of: through a folder that is a link (then also a place
        with no file yet), a link to the file, or a hard link. None for a session file's own place, which the import
        knows by its name, and for a name of another program's database."""
        def own(parts: tuple[str, ...]) -> bool:
            return session_file_place(parts) or _in_trash(parts)

        held = self._by_identity
        if own(target.relative_to(self.root).parts):
            return None
        real, root = Path(os.path.realpath(target)), Path(os.path.realpath(self.root))
        place = real if real.is_relative_to(root) and own(real.relative_to(root).parts) else held.get(_which(real) or (0, 0))
        if place is None and self._unlisted and real.exists() and os.stat(real).st_nlink > 1 and is_database_file(real):
            place = real  # its other name may be in the folder that could not be listed
        return None if place is None or _file_door(place).is_other_programs_database() else place

    def make_way(self, target: Path) -> None:
        """Make the folder of ``target``, where an import is about to write a member. ``OSError``, with nothing made,
        when that is a second name of a session's file: written there, the archive's older copy would replace its turns."""
        if (place := self._second_name_of(target)) is not None:
            raise OSError(f"this is another name of a session's file ({place}), through a link or a hard link. It was not "
                          "written over, and the file is as it was")
        target.parent.mkdir(parents=True, exist_ok=True)


def _same_bytes(path: Path, size: int, opened: Callable[[], IO[bytes]]) -> bool:
    """Whether the file at ``path`` holds what the file of ``size`` bytes that ``opened`` opens holds (``same_content``).
    Not one with a WAL or a journal that holds bytes: what it holds is not in the file alone. False when either cannot be
    read."""
    try:
        if not stat.S_ISREG((found := os.lstat(path)).st_mode) or found.st_size != size or _written_beside(path):
            return False
        with open(path, "rb") as live, opened() as other:
            return same_content(live, other)
    except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
        logger.debug("%s was not compared with the copy: %s", path, exc)
    return False


def _written_beside(path: Path) -> bool:
    return any(os.path.lexists(side := f"{path}{end}") and os.lstat(side).st_size for end in ("-wal", "-journal"))


#: The files of each ``sessions/.trash`` one import or restore looked in, by what is around the time in their names. Read
#: once: what the run itself puts there is not looked for again, and every file is looked at when it is compared.
Listed = dict[Path, dict[tuple[str, str], list[Path]]]


def _around_the_time(name: str) -> tuple[str, str]:
    """What ``name`` shares with each copy of it that ``beside_live`` names: what is before the time in it and after."""
    named = _ASIDE.fullmatch(name)
    return (name[:named.start("stamp")], name[named.end("stamp"):]) if named else (f"{name}.", "")


def _listing(folder: Path) -> dict[tuple[str, str], list[Path]]:
    found: dict[tuple[str, str], list[Path]] = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError as exc:
        print(f"  ⚠ {folder} cannot be listed ({exc.strerror}): a file that is in it under another name is written again")
        return found
    for name in names:
        if _ASIDE.fullmatch(name):
            found.setdefault(_around_the_time(name), []).append(folder / name)
    return found


def _held(dst: Path, listed: Listed, size: int, opened: Callable[[], IO[bytes]]) -> Optional[Path]:
    """The file of ``sessions/.trash`` that holds what ``opened`` opens, when the name ``dst`` is taken there: ``dst``
    itself, or the copy an earlier run put beside it (``beside_live``). Without this each import of one archive and each
    restore of one snapshot would add a copy of its every ``.trash`` file."""
    if _same_bytes(dst, size, opened):
        return dst
    if dst.parent not in listed:
        listed[dst.parent] = _listing(dst.parent)
    return next((path for path in listed[dst.parent].get(_around_the_time(dst.name), ())
                 if path != dst and _same_bytes(path, size, opened)), None)


def held_in_trash(rel: str, dst: Path, zf: zipfile.ZipFile, member: str, listed: Optional[Listed] = None) -> Optional[Path]:
    """The file of a home's ``sessions/.trash`` that already is the archive's ``member`` (``_held``)."""
    if not _taken_in_trash(rel, dst):
        return None
    return _held(dst, {} if listed is None else listed, zf.getinfo(member).file_size, lambda: zf.open(member))


def not_in_trash_yet(zf: zipfile.ZipFile, members: list[str], prefix: str, root: Path) -> Iterator[str]:
    """The ``members`` an import into ``root`` has to write, each looked at when its turn comes: all but those a home's
    ``sessions/.trash`` holds already (``held_in_trash``). How many were left out is printed after the last. Nothing is
    read in a folder that a link leads to out of ``root``: the import says of such a member that it is blocked."""
    held, listed, inside = 0, {}, root.resolve()
    for member in members:
        parts = archive_parts_or_empty(member.removeprefix(prefix))  # none: the import says what is wrong with it
        rel, dst = "/".join(parts), root.joinpath(*parts)
        if (parts and _taken_in_trash(rel, dst) and dst.parent.resolve().is_relative_to(inside)
                and held_in_trash(rel, dst, zf, member, listed) is not None):
            held += 1
        else:
            yield member
    if held:
        print(f"  {held} file(s) of sessions/.trash are in the home already and were not written again")


def restore_beside(rel: str, entry: tuple[Path, Path], state, snap_dir: Path) -> bool:
    """Restore the file ``rel`` of a snapshot (``entry``: where it lies there, its place in the home) from the source
    ``state`` (``restored_snapshot_state``) names; whether the home has it. One of ``sessions/.trash`` never goes over a
    file there (``beside_live``), and not beside it a second time."""
    src, dst = state.source(rel, entry[0]), entry[1]
    if _taken_in_trash(rel, dst) and src.is_file() and not _written_beside(src) and _held(
            dst, state.listed, src.stat().st_size, lambda: open(src, "rb")):
        logger.info("Restore: the snapshot's %s is in the home already", rel)
        return True
    return _restore_snapshot_entry(rel, src, beside_live(rel, dst), snap_dir)


def beside_live(rel: str, dst: Path, whose: str = "snapshot") -> Path:
    """Where a snapshot restore or an import writes its file ``rel`` (under the install root): ``dst``, but for a file
    of a home's ``sessions/.trash`` whose name is taken there a new name beside it, of the same session by its name.
    Either may hold the only copy of a turn."""
    if not _taken_in_trash(rel, dst):
        return dst
    named, stamp, new = _ASIDE.fullmatch(dst.name), time.time_ns(), dst
    while os.path.lexists(new):
        new = dst.with_name(f"{dst.name[:named.start('stamp')]}{stamp}{dst.name[named.end('stamp'):]}" if named
                            else f"{dst.name}.{stamp}")
        stamp += 1
    print(f"  {rel} is in the home already and stays as it is; the {whose}'s copy goes beside it as {new.name}")
    return new


def folded_and_lost(home: Path) -> list[Path]:
    """The places in ``home`` this run folded a file from where none is any more while the home's ``state.db`` still says
    a session's file is there. No command leaves a home so: a fold lets the session go before the file is moved, and a
    heat puts the file there before it names it. Somebody moved the file by hand, and what was written to it after the
    run's fold is in nothing the run writes. Each place that is empty when ``state.db`` cannot say."""
    gone = [place for place in _FOLDED.get() or {} if place.parents[2] == home and not os.path.lexists(place)]
    if not gone:
        return []
    door = _file_door(home / "state.db")
    try:
        named = set(map(door.session_place, door.sessions_named_in_files(live=True)))
    except (PersistenceError, OSError):
        return gone
    return [place for place in gone if place in named and not os.path.lexists(place)]


class SessionFiles:
    """The session files of one ``home`` in one run (``backup_restore.copy_out_run``). ``take(path)`` copies one out and
    returns None, or why it could not; ``there(path)`` says whether the run has a file of ``sessions/.trash`` already."""

    def __init__(self, home: Path, take: Callable[[Path], Optional[str]],
                 there: Callable[[Path], bool] = lambda path: False) -> None:
        self.home, self.take, self.there = home, take, there
        self.moved: list[Path] = []
        self.listed: set[Path] = set()
        self.left: set[Path] = set()

    def carry(self, path: Path) -> Optional[str]:
        """Copy the file listed at ``path``, unless the run's copy of ``state.db`` is shown to hold it; why it could not
        be copied, for one that is still there. The copy counts only when the same file was at ``path`` before and after
        it: SQLite opens a WAL by name, so a file moved meanwhile may have been read without its last turns. One that
        was moved is left to ``second_look``. A second call for one ``path`` (``whose_side`` found it too) does nothing."""
        if path in self.listed:
            return None
        self.listed.add(path)
        if folded_into_copy(path):
            return None
        before = _which(path)
        try:
            why = self.take(path) if before is not None else None
        except (OSError, ValueError):
            if _which(path) == before:
                raise
            why = None  # it was moved under the read
        if before is not None and _which(path) == before:
            return why
        self.moved.append(path)
        return None

    def left_to_second_look(self, path: Path) -> bool:
        """Whether ``path`` is a file (or its sidecar) moved into ``sessions/.trash`` since the run began: a walk does not
        copy it. Its WAL is renamed after it, so a copy made now may lack turns; ``second_look`` waits for the WAL."""
        named = _ASIDE.fullmatch(path.name)
        if (path.parent != self.home / "sessions" / ".trash" or named is None or path.is_symlink()
                or not 0 < run_started_ns() <= int(named["stamp"])):
            return False
        if not named["side"]:
            self.left.add(path)
        return True

    def _taken(self, path: Path) -> list[Fault]:
        try:
            why = self.take(path)
        except (OSError, ValueError) as exc:
            why = str(exc)
        return [] if why is None else [Fault(path, why)]

    def second_look(self) -> list[Fault]:
        """After the last file: carry what was moved into ``sessions/.trash`` since the run began, and answer with every
        moved file the run could not copy. A file the run never listed is looked for too: ``.trash`` may have been listed
        before the move and the shard after it. Nothing is read for a home that lists none and has no ``.trash``. A file
        the run folded into its copy of ``state.db`` and that the home lost since is a fault too: it may have been
        written after the fold, and no later version of it was carried. That is asked before the files of ``.trash``
        are copied and again after the last one: the copies take time, and a file may be lost meanwhile."""
        faults = [Fault(path, MOVED) for path in folded_and_lost(self.home) if path not in self.moved]
        if not self.listed and not os.path.lexists(self.home / "sessions" / ".trash"):
            return faults
        found: set[str] = set()
        done: set[Path] = set()
        for _look in range(_LOOKS):
            try:
                aside = _file_door(self.home / "state.db").session_files_set_aside(run_started_ns())
            except (PersistenceError, OSError) as exc:
                faults.append(Fault(self.home / "sessions" / ".trash", str(exc)))
                break
            new = [(path, place) for path, place in aside if path not in done]
            if not new:
                break
            for path, place in new:
                done.add(path)
                found.add(place.name)
                if self.there(path) or folded_into_copy(path, place=place, live=True):
                    continue
                faults += self._taken(path)
        for path in sorted(self.left - done):  # not a name the storage layer gives a session's file, or one it could not judge
            if not self.there(path):
                faults += self._taken(path)
        for path in self.moved:
            if path.name in found:
                continue
            if is_heating(path.parts[-3:]):  # published under the session's name, or it held no message
                logger.info("%s, which a heat was making, is there no more", path)
                continue
            faults.append(Fault(path, MOVED))
        named = {fault.path for fault in faults}
        return faults + [Fault(path, MOVED) for path in folded_and_lost(self.home)
                         if path not in named and path not in self.moved]


class ZippedSessionFiles(SessionFiles):
    """Those of a home whose files go into the archive ``zf`` under ``prefix`` (``backup._write_zip_entries``)."""

    def __init__(self, zf: zipfile.ZipFile, home: Path, prefix: Path, out_path: Path, on_error) -> None:
        super().__init__(home, self._zipped, lambda path: self._rel(path).as_posix() in zf.NameToInfo)
        self.zf, self.prefix, self.out_path, self.on_error, self.size = zf, prefix, out_path, on_error, 0

    def _rel(self, path: Path) -> Path:
        return self.prefix / path.relative_to(self.home)

    def _zipped(self, path: Path) -> Optional[str]:
        from hermes_cli import backup

        failed: list[Path] = []
        if backup.is_database_file(path):
            size = backup._zip_sqlite_snapshot(self.zf, path, self._rel(path), self.out_path, failed.append, self.on_error)
        else:
            try:
                backup._write_zip_file(self.zf, path, str(self._rel(path)))
                size = path.stat().st_size
            except FileNotFoundError as exc:  # moved
                return str(exc)
        self.size += size or 0
        return NO_COPY if failed else None

    def finish(self) -> int:
        """The second look, each fault to ``on_error``; the bytes archived."""
        for fault in self.second_look():
            self.on_error(self._rel(fault.path), fault.why)
        return self.size


class SnapshotSessionFiles(SessionFiles):
    """Those of a home whose files go into the quick snapshot being made in ``staging``, each into its ``manifest``."""

    def __init__(self, home: Path, staging: Path, manifest: dict, failed_dbs: list[str], left_out: list[str],
                 oversized: list[str], too_large: Callable[[Path, str], bool]) -> None:
        super().__init__(home, self._copied)
        self.staging, self.manifest, self.failed_dbs, self.left_out = staging, manifest, failed_dbs, left_out
        self.oversized, self.too_large = oversized, too_large

    def _copied(self, path: Path) -> Optional[str]:
        from hermes_cli import backup

        name = path.relative_to(self.home).as_posix()
        if self.too_large(path, name):
            self.oversized.append(name)
            return None
        copy, failed = self.staging / name, []
        try:
            copy.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix == ".db":
                backup._snapshot_named(path, copy, name, failed, self.left_out)
            elif not (backup._snapshot_db(path, copy) and restorable_store_copy(path, copy)):  # ``.db.<when>.<why>``
                failed.append(name)
            if copy.exists():
                self.manifest[name] = copy.stat().st_size
        except OSError as exc:
            logger.warning("Could not snapshot %s: %s", name, exc)
            return str(exc)
        return NO_COPY if failed else None

    def copy_all(self, names: list[str]) -> None:
        """Copy the files at ``names``, then take the second look; what has no good copy goes to ``failed_dbs``."""
        for name in names:
            place = self.home / name
            if (place.is_file() or not os.path.lexists(place)) and self.carry(place) is not None:
                self.failed_dbs.append(name)
        for fault in self.second_look():
            name = fault.path.relative_to(self.home).as_posix()
            self.failed_dbs.append(name)
            print(f"  ⚠ Snapshot: session file NOT captured: {name}: {fault.why}")
