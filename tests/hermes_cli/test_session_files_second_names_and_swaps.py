"""What the rerun on a Mac found last (card t_59e7ddf8): an import that reaches a live session file by a second name it
has in the home, a ``prepare`` through a link, and a folder swapped for a link while a verb runs."""
from __future__ import annotations

import os
import shutil
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli.backup import _write_full_zip_backup
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from tests.hermes_cli import test_session_files_final_mac_read as mac
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli import test_sessions_cmd_files as commands
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- fixtures, the lab among them
    _heated, _import, _no_real_gateway_service, _opened, _place, _texts, _written, session_files_lab)

home, command_home = written_in.home, commands.home
pytestmark = pytest.mark.platforms("posix")
CONFIG = "persistence:\n  provider: sqlite-sessions\n"


# 1. an import that reaches a live session file by another name


def _second_name(home: Path, how: str) -> str:
    """Give the live file of ``one`` another name in ``home``; that name, relative to it."""
    place = _place(home)
    if how == "a link to sessions":
        (home / "alias").symlink_to(home / "sessions")
        return f"alias/{place.parent.name}/one.db"
    if how == "a link to the shard":
        (home / "alias").symlink_to(place.parent)
        return "alias/one.db"
    name = {"a link to the file": "alias.db", "a hard link": "alias.db", "a hard link with no .db": "notes.bin",
            "a hard link in a profile": "profiles/other/alias.db"}[how]
    (home / name).parent.mkdir(parents=True, exist_ok=True)
    if how == "a link to the file":
        (home / name).symlink_to(place)
    else:
        os.link(place, home / name)
    return name


def _member(home: Path, tmp_path: Path, what: str) -> Path:
    member = tmp_path / "member"
    if what == "an older copy":
        written_in._copy(_place(home), member)
    else:
        with closing(sqlite3.connect(member)) as conn:
            conn.execute("CREATE TABLE notes (text)")
            conn.commit()
    return member


@pytest.mark.parametrize("what", ["an older copy", "another program's database"])
@pytest.mark.parametrize("how", ["a link to sessions", "a link to the shard", "a link to the file", "a hard link",
                                 "a hard link with no .db", "a hard link in a profile"])
def test_an_import_never_writes_over_a_live_session_file_by_another_name_it_has(how, what, home, tmp_path, capsys):
    _heated(home, "in the archive")
    member = _member(home, tmp_path, what)
    _written(home, "only in the file")
    rel = _second_name(home, how)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, rel)
        zf.writestr("zz-last.txt", "the import goes on")
    assert _import(tmp_path / "a.zip") == 1
    assert _texts(_place(home)) == ["before the heat", "in the archive", "only in the file"]
    said = capsys.readouterr().out
    assert rel in said and str(_place(home)) in said and "another name of a session's file" in said
    assert (home / "zz-last.txt").exists()


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
@pytest.mark.parametrize("unlisted", ["sessions", "the shard"])
def test_a_live_file_in_a_folder_that_may_not_be_listed_is_known_by_its_other_name(unlisted, home, tmp_path):
    _heated(home, "in the archive")
    member = _member(home, tmp_path, "an older copy")
    _written(home, "only in the file")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, _second_name(home, "a hard link"))
    folder = home / "sessions" if unlisted == "sessions" else _place(home).parent
    folder.chmod(0o311)
    try:
        assert _import(tmp_path / "a.zip") == 1
    finally:
        folder.chmod(0o700)
    assert _texts(_place(home)) == ["before the heat", "in the archive", "only in the file"]


def test_hermess_own_backup_of_a_hard_linked_session_file_loses_no_later_turn(home, tmp_path):
    _heated(home, "in the backup")
    _second_name(home, "a hard link")
    persistence_assembly.close_all_stores()
    assert _write_full_zip_backup(tmp_path / "own.zip", home)
    _written(home, "after the backup")
    assert "alias.db" in zipfile.ZipFile(tmp_path / "own.zip").namelist()
    _import(tmp_path / "own.zip")
    (kept,) = written_in._replaced(home)  # state.db was replaced: the file it named is set aside, with its every turn
    assert _texts(kept) == ["before the heat", "in the backup", "after the backup"]


def test_an_import_keeps_a_file_set_aside_that_has_another_name(home, tmp_path):
    kept = home / "sessions" / ".trash" / "one.db.1234567890123456789.replaced"
    _heated(home, "in the archive")
    written_in._copy(_place(home), kept)
    member = _member(home, tmp_path, "another program's database")
    (home / "alias").symlink_to(home / "sessions")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, f"alias/.trash/{kept.name}")
    assert _import(tmp_path / "a.zip") == 1
    assert _texts(kept) == ["before the heat", "in the archive"]


def test_another_programs_database_with_two_names_is_imported_as_before(home, tmp_path):
    notes = home / "sessions" / "ab" / "notes.db"
    shutil.copy(_member(home, tmp_path, "another program's database"), notes)
    os.link(notes, home / "notes.db")
    with closing(sqlite3.connect(tmp_path / "member")) as conn:
        conn.execute("INSERT INTO notes VALUES ('from the archive')")
        conn.commit()
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(tmp_path / "member", "notes.db")
    assert _import(tmp_path / "a.zip") is None
    with closing(sqlite3.connect(home / "notes.db")) as conn:
        assert conn.execute("SELECT text FROM notes").fetchall() == [("from the archive",)]


# 2. a prepare through a link


@pytest.mark.parametrize("there", [True, False], ids=["to a folder", "to nothing"])
@pytest.mark.parametrize("where", ["sessions", "sessions/ab", "sessions/.trash"])
def test_prepare_makes_nothing_in_a_home_with_a_link(where, there, command_home, tmp_path, capsys):
    outside, link = tmp_path / "outside", command_home / where
    if there:
        outside.mkdir()
        (outside / "theirs.txt").write_text("x", encoding="utf-8")
    shutil.rmtree(command_home / "sessions", ignore_errors=True)
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside)
    code, out = commands._run(capsys, "prepare")
    assert code == 1 and f"{link} is a symbolic link" in out[-1]
    assert (os.listdir(outside) == ["theirs.txt"]) if there else not outside.exists()
    assert where == "sessions" or os.listdir(command_home / "sessions") == [link.name]  # nothing beside it either


# 3. a folder swapped for a link while a verb runs


def _everything(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def _swapped(place: Path, tmp_path: Path, *, same: bool) -> None:
    """What somebody does meanwhile: ``place`` is moved away and a link to ``outside`` is put there, which holds
    nothing, or (``same``) files of the same names."""
    if same:  # no file SQLite keeps beside a database: one that is there after was made through the link
        shutil.copytree(place, tmp_path / "outside", ignore=shutil.ignore_patterns("*-wal", "*-shm"))
    else:
        (tmp_path / "outside").mkdir()
    (tmp_path / "before").mkdir()
    shutil.copytree(tmp_path / "outside", tmp_path / "before", dirs_exist_ok=True)
    place.rename(tmp_path / "parked")
    place.symlink_to(tmp_path / "outside")


def _after(monkeypatch, name: str, nth: int, then) -> None:
    """Have ``then`` run right after the ``nth`` call of ``session_file.<name>``."""
    real, calls = getattr(session_file, name), []

    def watched(*args, **kwargs):
        done = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == nth:
            then()
        return done

    monkeypatch.setattr(session_file, name, watched)


@pytest.mark.parametrize("same", [False, True], ids=["an empty folder", "a folder with the same files"])
@pytest.mark.parametrize("verb, where, step, nth", [
    ("heat", "shard", "refuse_links", 1), ("heat", "shard", "refuse_link_at", 1), ("heat", "shard", "full_flush", 1),
    ("heat", "sessions", "refuse_links", 1), ("release", "sessions/.trash", "refuse_links", 2),
    ("release", "sessions/.trash", "refuse_link_at", 5), ("release", "shard", "refuse_links", 1), ("release", "shard", "refuse_links", 2),
    ("purge", "sessions/.trash", "refuse_links", 2), ("purge", "sessions/.trash", "refuse_link_at", 1),
    ("sweep", "sessions/.trash", "refuse_links", 1), ("sweep", "shard", "refuse_links", 1),
    ("sweep", "sessions", "refuse_link_at", 2)])
def test_a_verb_changes_nothing_through_a_link_made_while_it_runs(verb, where, step, nth, same, command_home, tmp_path,
                                                                  monkeypatch, capsys):
    home = command_home
    commands._run(capsys, "prepare")
    for session_id in ("a", "b"):
        assert commands._run(capsys, "heat", session_id=session_id)[0] == 0
    assert commands._run(capsys, "fold", session_id="b")[0] == 0
    if verb == "purge":
        mac._sweep(home)
    persistence_assembly.close_all_stores()
    about = {"heat": "c", "release": "a"}.get(verb, "b")
    place = session_file.path_for(home, about).parent if where == "shard" else home / where
    held, states = _everything(place), commands._states(home)
    _after(monkeypatch, step, nth, lambda: _swapped(place, tmp_path, same=same))
    if verb == "sweep":
        assert session_move.sweep(AdminFile(home / "state.db", read_only=False), now=2e10)["trashed"] == 0
    else:
        how = {"heat": {"session_id": "c"}, "purge": {"dry_run": False},
               "release": {"session_id": "a", "discard_file": True, "accept_loss": True}}[verb]
        code, out = commands._run(capsys, verb, **how)
        assert code == 1 and "is a symbolic link" in out[-1]
    persistence_assembly.close_all_stores()
    assert place.is_symlink()  # the swap did happen
    outside = _everything(tmp_path / "outside")
    if step == "refuse_link_at":  # between the last look and the read: SQLite opens by path, and a read makes these two
        outside = {name: data for name, data in outside.items()
                   if not (name.endswith("-shm") or (name.endswith("-wal") and not data))}
    assert outside == _everything(tmp_path / "before")
    assert commands._states(home) == states
    parked = _everything(tmp_path / "parked")
    assert {name: parked.get(name) for name in held if name.endswith(".db")} == {
        name: data for name, data in held.items() if name.endswith(".db")}


def test_a_damaged_file_behind_a_link_is_still_given_up_by_the_fold(command_home, tmp_path, capsys):
    """A fold works in a linked home, and its way of keeping a damaged file goes on working there."""
    home = command_home
    commands._run(capsys, "prepare")
    assert commands._run(capsys, "heat", session_id="a")[0] == 0
    place = session_file.path_for(home, "a")
    os.truncate(place, place.stat().st_size // 2)
    mac._linked(home / "sessions", tmp_path / "outside")
    code, out = commands._run(capsys, "fold", session_id="a")
    assert code == 1 and "damaged" in out[-1] and commands._states(home)["a"] is None
    assert [path.name.endswith(".damaged") for path in (tmp_path / "outside" / ".trash").iterdir()] == [True]
