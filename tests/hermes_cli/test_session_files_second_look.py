"""What the first review round of hermes-agent#2823 found (card t_fb791c68), each by the layout it was reported with."""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from hermes_cli import backup, profile_transfer, profiles
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from hermes_cli.backup_restore import copy_out_run
from hermes_cli.backup_session_files import SessionFiles
from hermes_cli.profiles_export_scrub import stage_export_tree
from persistence.sqlite.admin import session_file
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli import test_sessions_restore_file as restoring
from tests.hermes_cli.test_backup_session_file_identity import _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _manifest, session_files_lab)
from tests.hermes_cli.test_session_files_moved_mid_run import (
    NAMED, _before_the_file_is_read, _out, _swept, _unnamed_in_its_shard)
from tests.hermes_cli.test_sessions_cmd_files import _run

home, root = shared.home, shared.root
restore_home = restoring.home


def _contents(db) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")]


def _wal_only_turn(place, session_id: str) -> None:
    """Leave a turn that only the WAL beside ``place`` holds, as a process that was killed does."""
    wal = Path(f"{place}-wal")
    with closing(sqlite3.connect(place)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES (?, 'user', 'only in the wal', 10.0, 'u2')", (session_id,))
        conn.commit()
        held = place.read_bytes(), wal.read_bytes()
    place.write_bytes(held[0])
    wal.write_bytes(held[1])
    Path(f"{place}-shm").unlink(missing_ok=True)


# 098bbbae6696


def test_a_session_file_the_snapshot_could_not_write_is_named(home, monkeypatch):
    _unnamed_in_its_shard(home)
    name, mkdir = session_file.path_for(home, "one").relative_to(home).as_posix(), Path.mkdir

    def refusing(self, *args, **kwargs):
        if self.name == name.split("/")[1] and ".partial" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", refusing)
    failed: list[str] = []
    snapshot = create_quick_snapshot(hermes_home=home, failed_dbs=failed)
    assert failed == [name] and _manifest(home, snapshot)["failed_dbs"] == [name]


# ffcba230473e, and a file that no listing of the run saw


def _as_its_shard_is_filtered(monkeypatch, home, change) -> None:
    """Run ``change`` once, after the tree copy listed the session's shard and before the rules look at the names."""
    shard, rules, done = session_file.path_for(home, "one").parent, profiles._non_exportable_entries, []

    def looking(directory, contents):
        if Path(directory) == shard and not done:
            done.append(change())
        return rules(directory, contents)

    monkeypatch.setattr(profiles, "_non_exportable_entries", looking)


@pytest.mark.parametrize("command", ["pack", "export"])
def test_a_file_moved_between_the_listing_and_the_rules_is_found_again(command, home, tmp_path, monkeypatch):
    _unnamed_in_its_shard(home)
    _as_its_shard_is_filtered(monkeypatch, home, lambda: _swept(home))
    (found,) = (_out(command, home, tmp_path) / "sessions" / ".trash").glob("one.db.*[0-9]")
    assert _contents(found) == ALL


@pytest.mark.parametrize("command", ["pack", "export"])
def test_a_file_gone_between_the_listing_and_the_rules_is_named(command, home, tmp_path, monkeypatch, capsys):
    _unnamed_in_its_shard(home)
    place = session_file.path_for(home, "one")
    _as_its_shard_is_filtered(monkeypatch, home, lambda: place.rename(tmp_path / "gone.db"))
    NAMED[command](home, tmp_path, place.relative_to(home).as_posix(), capsys)


def test_a_file_moved_before_its_shard_was_listed_is_found(home):
    """``.trash`` was listed before the move and the shard after it: no listing of the run has the file."""
    _unnamed_in_its_shard(home)
    taken: list[Path] = []
    files = SessionFiles(home, lambda path: taken.append(path))
    with copy_out_run():
        _swept(home)
        assert files.second_look() == []
    assert [_contents(path) for path in taken] == [ALL]


@pytest.mark.parametrize("command", ["backup", "automatic backup"])
def test_a_backup_whose_walk_missed_the_file_on_its_way_to_the_trash_holds_it(command, request, tmp_path, monkeypatch):
    home = request.getfixturevalue(_fixture_of(command))
    _unnamed_in_its_shard(home)
    place, walk = session_file.path_for(home, "one"), backup._iter_backup_files

    def walked(*args, **kwargs):
        yield from [found for found in walk(*args, **kwargs) if found[0].parent != place.parent]
        if place.exists():
            _swept(home)

    monkeypatch.setattr(backup, "_iter_backup_files", walked)
    (found,) = (_out(command, home, tmp_path) / "sessions" / ".trash").glob("one.db.*[0-9]")
    assert _contents(found) == ALL


# 319db6ad7844


@pytest.mark.parametrize("command", ["pack", "export", "backup", "automatic backup"])
def test_a_file_copied_out_of_the_trash_before_its_wal_got_there_is_not_kept_without_it(
        command, request, tmp_path, monkeypatch):
    """``to_trash`` renames the file, the run lists and copies ``.trash``, then the WAL is renamed."""
    home = request.getfixturevalue(_fixture_of(command))
    _unnamed_in_its_shard(home)
    place = session_file.path_for(home, "one")
    _wal_only_turn(place, "one")
    aside: list[Path] = []

    def begun() -> None:
        if not aside:
            aside.append(session_file.trash_name(home / "sessions" / ".trash", place.name, ".replaced"))
            place.rename(aside[0])

    rules, walk, look = profiles._non_exportable_entries, backup._iter_backup_files, SessionFiles.second_look

    def walked(*args, **kwargs):
        begun()
        yield from walk(*args, **kwargs)

    def ended(self):
        wal = Path(f"{place}-wal")
        if wal.exists():
            wal.rename(f"{aside[0]}-wal")
        return look(self)

    monkeypatch.setattr(profiles, "_non_exportable_entries", lambda *args: begun() or rules(*args))
    monkeypatch.setattr(backup, "_iter_backup_files", walked)
    monkeypatch.setattr(SessionFiles, "second_look", ended)
    out = _out(command, home, tmp_path)
    (found,) = [path for path in (out / "sessions" / ".trash").glob("one.db.*") if not path.name.endswith(("-wal", "-shm"))]
    assert _contents(found) == [*ALL, "only in the wal"]


def test_a_file_left_to_the_second_look_that_it_does_not_know_is_carried_all_the_same(home):
    taken: list[Path] = []
    files = SessionFiles(home, lambda path: taken.append(path))
    with copy_out_run():
        odd = home / "sessions" / ".trash" / f"no session's name?.db.{time.time_ns()}"
        odd.write_bytes(b"x")
        assert files.left_to_second_look(odd) and files.second_look() == []
        assert taken == [odd]


def test_a_pack_copies_no_wal_beside_the_file_a_heat_is_making(home, tmp_path):
    _unnamed_in_its_shard(home)
    made = session_file.heating_path(session_file.path_for(home, "one"), 7)
    with closing(sqlite3.connect(made, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content)")
        conn.execute("INSERT INTO messages (content) VALUES ('being heated')")
        assert made.with_name(f"{made.name}-wal").stat().st_size
        profile_transfer.stage_profile("snapshots", tmp_path / "out")
    staged = tmp_path / "out" / made.relative_to(home)
    assert [path.name for path in staged.parent.glob(".one.db.*")] == [made.name]
    assert _contents(staged) == ["being heated"]


# e7171a5b6fb0


def test_a_folder_named_like_a_killed_snapshots_that_this_code_did_not_mark_stays(home):
    theirs = home / "state-snapshots" / ".manual.99999999.partial"
    theirs.mkdir(parents=True)
    (theirs / "only copy").write_text("x")
    snapshot = create_quick_snapshot(hermes_home=home)
    assert (theirs / "only copy").read_text() == "x"
    assert not list((home / "state-snapshots" / snapshot).glob(".*"))  # no mark in what is published


# b92cb7d54b29


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("linked", ["sessions", ".trash", "the file"])
def test_a_link_in_the_trash_is_not_followed_for_a_moved_file(linked, tmp_path):
    ours, sibling = tmp_path / "ours", tmp_path / "sibling"
    trash = sibling / "sessions" / ".trash"
    trash.mkdir(parents=True)
    session_file.path_for(sibling, "one").parent.mkdir()
    began = time.time_ns()
    aside = session_file.trash_name(trash, "one.db")
    aside.write_bytes(b"the sibling's transcript")
    ours.mkdir()
    if linked == "sessions":
        (ours / "sessions").symlink_to(sibling / "sessions")
    else:
        (ours / "sessions").mkdir()
        if linked == ".trash":
            (ours / "sessions" / ".trash").symlink_to(trash)
        else:
            (ours / "sessions" / ".trash").mkdir()
            (ours / "sessions" / ".trash" / aside.name).symlink_to(aside)
    assert len(session_file.aside_since(sibling, began)) == 1
    assert session_file.aside_since(ours, began) == []


# 382ad87d4c9c


def test_a_carried_file_whose_wal_was_left_in_its_shard_is_not_restored_without_it(restore_home, capsys):
    kept, held = restoring._carried(restore_home, capsys)
    place = session_file.path_for(restore_home, "a")
    kept.rename(place)
    _wal_only_turn(place, "a")
    place.rename(kept)  # and a kill between the two renames

    code, out = _run(capsys, "restore-file", which="a")
    assert code == 1 and f"{place}-wal" in out[0] and str(kept) in out[0]
    assert restoring._rows(restore_home / "state.db", "SELECT 1 FROM sessions WHERE id = 'a'") == []

    kept.rename(place)  # the file that WAL was written with, back beside it
    assert _run(capsys, "restore-file", which="a")[0] == 0
    assert [row[2] for row in restoring._rows(restore_home / "state.db", restoring.MESSAGES, "a")] == [
        *(row[2] for row in held), "only in the wal"]


# afac8f70ffec

SHOWN = "SELECT content FROM messages WHERE session_id = 'a' ORDER BY display_order, id"


@pytest.mark.parametrize("orders", [(2, 1, None), (900, 700, 800), (2, 2, 1)], ids=["swapped", "no row's id", "one slot"])
def test_messages_that_get_new_ids_keep_the_order_they_were_shown_in(orders, restore_home, capsys):
    kept, held = restoring._carried(restore_home, capsys, also=lambda conn: conn.execute(
        "INSERT INTO messages (id, session_id, role, content, timestamp, message_uid) "
        "VALUES (1, 'b', 'user', 'b has this id', 5.0, 'other')"))
    ids = [row[0] for row in held]
    with closing(sqlite3.connect(kept)) as conn:
        for row_id, order in zip(ids, orders, strict=True):
            order = ids[-1] if order is None else ids[order - 1] if order <= len(ids) else order
            conn.execute("UPDATE messages SET display_order = ? WHERE id = ?", (order, row_id))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shown = restoring._rows(kept, SHOWN)
    for side in ("-wal", "-shm"):
        Path(f"{kept}{side}").unlink(missing_ok=True)
    slots = "SELECT count(DISTINCT display_order), max(display_order) <= max(id) FROM messages WHERE session_id = 'a'"
    code, out = _run(capsys, "restore-file", which="a")
    assert code == 0 and "got new ones" in out[2]
    assert restoring._rows(restore_home / "state.db", SHOWN) == shown
    assert restoring._rows(restore_home / "state.db", slots) == [(len(set(orders)), 1)]


# 382ad87d4c9c again, 8faba983af7e, a5583f7d4f6b and b573e62088fc: the operator's last round


def test_a_carried_file_is_restored_into_a_home_without_its_shard(restore_home, capsys):
    _kept, held = restoring._carried(restore_home, capsys)
    session_file.path_for(restore_home, "a").parent.rmdir()
    assert _run(capsys, "restore-file", which="a")[0] == 0
    assert restoring._rows(restore_home / "state.db", restoring.MESSAGES, "a") == held


@pytest.mark.platforms("posix")
def test_a_carried_file_is_not_restored_while_its_shard_cannot_be_read(restore_home, capsys):
    restoring._carried(restore_home, capsys)
    shard = session_file.path_for(restore_home, "a").parent
    shard.chmod(0)
    try:
        if os.access(shard, os.X_OK):
            pytest.skip("this user reads every folder")
        code, out = _run(capsys, "restore-file", which="a")
    finally:
        shard.chmod(0o700)
    assert code == 1 and "cannot tell whether" in out[0]
    assert restoring._rows(restore_home / "state.db", "SELECT 1 FROM sessions WHERE id = 'a'") == []


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("linked", ["sessions", "shard", "file", ".trash"])
def test_restore_file_refuses_a_link_and_leaves_what_is_behind_it(linked, restore_home, tmp_path, capsys):
    kept, _held = restoring._carried(restore_home, capsys)
    place = session_file.path_for(restore_home, "a")
    if linked != ".trash":
        kept.rename(place)
    at = {"sessions": restore_home / "sessions", "shard": place.parent, "file": place, ".trash": kept.parent}[linked]
    theirs = tmp_path / "theirs"
    shutil.move(at, theirs)
    at.symlink_to(theirs)
    before = {path: path.read_bytes() for path in (theirs, *theirs.rglob("*")) if path.is_file()}
    for which in ("a", None):
        code, out = _run(capsys, "restore-file", which=which)
        assert code == 1 and f"{at} is a symbolic link" in out[0]
    assert before and {path: path.read_bytes() for path in (theirs, *theirs.rglob("*")) if path.is_file()} == before
    assert restoring._rows(restore_home / "state.db", "SELECT 1 FROM sessions WHERE id = 'a'") == []


def test_a_snapshot_restore_keeps_the_live_file_of_the_same_name_in_the_trash(home, monkeypatch, capsys):
    _unnamed_in_its_shard(home)
    _before_the_file_is_read(monkeypatch, home, lambda: _swept(home))
    snapshot = create_quick_snapshot(hermes_home=home)
    trash = home / "sessions" / ".trash"
    (live,) = trash.glob("one.db.*[0-9]")
    assert live.relative_to(home).as_posix() in _manifest(home, snapshot)["files"]
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('one', 'user', 'since the snapshot', 11.0, 'u3')")
        conn.commit()
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert _contents(live) == [*ALL, "since the snapshot"]
    (beside,) = set(trash.glob("one.db.*[0-9]")) - {live}
    assert _contents(beside) == ALL and beside.name in capsys.readouterr().out
    assert [place.name for path, place in session_file.aside_since(home, 0) if path == beside] == ["one.db"]


@pytest.mark.parametrize("excluded", [".trash", "one.db.*", "sessions"])
def test_an_export_leaves_out_a_moved_file_that_its_ignore_names(excluded, home, tmp_path):
    _unnamed_in_its_shard(home)
    rules, swept = shutil.ignore_patterns(excluded), []

    def ignore(directory, contents):
        if not swept:
            swept.append(_swept(home))
        return rules(directory, contents)

    stage_export_tree(home, tmp_path / "out", ignore)
    assert list((home / "sessions" / ".trash").glob("one.db.*"))
    assert not list((tmp_path / "out").rglob("one.db.*"))
