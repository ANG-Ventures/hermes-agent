"""A session file that a snapshot restore or an import does not put into the home is NAMED, on the terminal, and is
carried or the command is not a success (card t_c5b50d03; the third reader of hermes-agent#2277, extra check b)."""
from __future__ import annotations

import json
import sqlite3
import zipfile
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import backup_session_files
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from persistence.sqlite._schema_ddl import DELETED_ROWS_PREFIX
from persistence.sqlite.admin import session_file, session_move
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.hermes_cli import test_session_files_write_in as shared
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- fixtures, the lab among them
    _archive, _copy, _heated, _import, _listed, _named, _no_real_gateway_service, _old_snapshot, _opened, _place,
    _replaced, _texts, _written, session_files_lab)

home = shared.home  # fixtures: bound here, since an imported name that is also an argument reads as unused


def _rel(home) -> str:
    return _place(home).relative_to(home).as_posix()


def test_a_restore_says_which_listed_session_file_the_snapshot_lacks_and_is_not_a_success(home, capsys):
    """The manifest lists a session's file, ``state.db`` does not name it and the snapshot does not hold it: the
    restore returned True and said nothing; before session files it returned False."""
    folder = home / "state-snapshots" / create_quick_snapshot(hermes_home=home)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][_rel(home)] = 4096
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert restore_quick_snapshot(folder.name, hermes_home=home) is False
    said = capsys.readouterr().out
    assert _rel(home) in said and "is not in the snapshot" in said


def test_a_restore_names_on_the_terminal_the_session_file_it_carries_into_the_trash(home, capsys):
    """It was written to the log alone: the user saw a restore that succeeded, and no word of a file whose turns
    are not in ``state.db``."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "turn only in the file")
    _listed(home / "state-snapshots" / snapshot, _rel(home), _place(home))

    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    said = capsys.readouterr().out
    assert _rel(home) in said and "its state.db does not name" in said and ".replaced" in said


def test_a_restore_whose_state_db_was_refused_while_writing_names_the_session_files_it_left(home, capsys, monkeypatch):
    """``state.db`` passed the checks before any file changed and was then refused (another process holds it)."""
    _heated(home, "in the file")
    snapshot = _old_snapshot(home)
    restore = backup_session_files._restore_snapshot_entry
    monkeypatch.setattr(backup_session_files, "_restore_snapshot_entry",
                        lambda rel, *rest: rel != "state.db" and restore(rel, *rest))

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    said = capsys.readouterr().out
    assert "state.db was NOT restored" in said and f"they belong together: {_rel(home)}" in said


def _second_session(home) -> str:
    """Session ``two``, in a file of its own with one turn; where its file lies, relative to the home."""
    store, door = _opened(home)
    seed_session(store, "two", "telegram")
    seed_messages(store, "two", {"role": "user", "content": "two, before the heat"})
    door.heat_session("two")
    persistence_assembly.close_all_stores()
    return session_file.path_for(home, "two").relative_to(home).as_posix()


def test_an_import_whose_state_db_is_refused_for_one_file_carries_and_names_the_other_files_it_names(
        home, tmp_path, capsys):
    """The archive's ``state.db`` names two files and the archive holds one: ``state.db`` is refused, and the file
    the archive does hold was dropped without a word. Its turns were then in nothing the import left."""
    _heated(home, "in the archive's file")
    _second_session(home)
    archive = _archive(home, tmp_path)  # state.db and the file of session one; not the file of session two
    with closing(sqlite3.connect(_place(home))) as conn:  # the home went on without that turn
        conn.execute("DELETE FROM messages WHERE content = 'in the archive''s file'")
        conn.commit()
    _written(home, "after the archive")

    assert _import(archive) == 1
    said = capsys.readouterr().out
    assert "cannot be brought to hold it" in said and _named(home) == ["one", "two"]
    assert f"{_rel(home)}: the archive's state.db names it and was not imported" in said
    assert "in no state.db" not in said and "that neither state.db nor the session's file holds" in said
    assert ["before the heat", "in the archive's file"] in list(map(_texts, _replaced(home)))
    assert _texts(_place(home)) == ["before the heat", "after the archive"]


def test_an_import_carries_a_named_file_of_a_newer_version_and_writes_it_over_nothing(home, tmp_path, capsys):
    """Prism ea1320a6a1bf as it was written: the archive's ``state.db`` names session one and its file is of a
    newer file version than this release reads; the home has a turn only in its live file. Nothing in the home
    changes, and the archive's file is kept beside it."""
    _heated(home, "in the file")
    staged = tmp_path / "newer.db"
    _copy(_place(home), staged)
    with closing(sqlite3.connect(staged)) as conn:
        conn.execute("UPDATE schema_version SET version = version + 1")
        conn.commit()
    archive = _archive(home, tmp_path, file=False)
    with zipfile.ZipFile(archive, "a") as zf:
        zf.write(staged, _rel(home))
    _written(home, "only in the live file")
    before = (home / "state.db").read_bytes(), _place(home).read_bytes()

    assert _import(archive) == 1
    assert ((home / "state.db").read_bytes(), _place(home).read_bytes()) == before
    assert f"{_rel(home)}: the archive's state.db names it and was not imported" in capsys.readouterr().out
    assert len(_replaced(home)) == 1


def test_two_files_set_aside_in_the_same_nanosecond_are_both_kept(home, tmp_path, monkeypatch):
    """A clock that repeats gave the second file the first one's name in ``sessions/.trash``, and the rename wrote
    over the first: the only copy of its turns."""
    _heated(home, "in the file")
    first, second = tmp_path / "a" / "one.db", tmp_path / "b" / "one.db"
    _copy(_place(home), first)
    _written(home, "only in the second")
    _copy(_place(home), second)
    monkeypatch.setattr(session_move.time, "time_ns", lambda: 1_700_000_000_000_000_000)

    kept = [session_move.keep_aside(path, home) for path in (first, second)]
    assert len(set(kept)) == 2
    assert list(map(_texts, kept)) == [["before the heat", "in the file"],
                                       ["before the heat", "in the file", "only in the second"]]


@pytest.mark.parametrize("member", ["another program's database", "a session's own file"])
def test_an_import_into_a_home_whose_sessions_is_a_plain_file_names_the_member_and_goes_on(
        home, tmp_path, capsys, member):
    """It raised half way: the members after it were not imported and the import ended in a traceback."""
    _heated(home, "in the file")
    staged = tmp_path / "member.db"
    if member == "a session's own file":
        _copy(_place(home), staged)
    else:
        with closing(sqlite3.connect(staged)) as conn:
            conn.execute("CREATE TABLE notes (text TEXT)")
            conn.commit()
    archive = tmp_path / "stray.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        zf.write(staged, "sessions/ab/stray.db")
        zf.writestr("zz-after.txt", "after the member")
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "sessions").write_text("not a folder", encoding="utf-8")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("HERMES_HOME", str(plain))
    try:
        assert _import(archive) == 1
    finally:
        monkeypatch.undo()
    assert "sessions/ab/stray.db" in capsys.readouterr().out
    assert (plain / "zz-after.txt").read_text(encoding="utf-8") == "after the member"
    assert (plain / "sessions").read_text(encoding="utf-8") == "not a folder"


def test_an_import_writes_another_programs_database_in_a_shard_that_is_not_the_named_sessions(home, tmp_path):
    """It was refused as a file the home's ``state.db`` names, by the session's name alone: that file lies in
    another shard, and nothing is at this place."""
    _heated(home, "in the file")
    notes = tmp_path / "notes.db"
    with closing(sqlite3.connect(notes)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    other = "sessions/ff/one.db"
    assert other != _rel(home)
    archive = tmp_path / "notes.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        zf.write(notes, other)

    assert _import(archive) is None
    with closing(sqlite3.connect(home / other)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [("notes",)]
    assert _texts(_place(home)) == ["before the heat", "in the file"] and _named(home) == ["one"]


def test_an_import_whose_state_db_was_put_in_does_not_say_its_turns_are_in_no_state_db(home, tmp_path, capsys):
    """Reader finding 4: the archive's ``state.db`` replaced the home's, with the file it names folded in; the file
    the OLD registry named could not be set aside, which is an error of its own. The import then also said the
    archive's ``state.db`` "was not imported, so its turns are in no state.db", and kept a second copy of them."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    place = _place(home)
    with closing(sqlite3.connect(place, isolation_level=None)) as reader, \
            closing(sqlite3.connect(place, isolation_level=None)) as writer:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM messages").fetchone()
        writer.execute("UPDATE messages SET content = content WHERE id = (SELECT max(id) FROM messages)")
        _import(archive)
    said = capsys.readouterr().out
    assert "its file was not set aside and is still at its place" in said
    assert _texts(home / "state.db") == ["before the heat", "in the archive's file"]
    assert "in no state.db" not in said and "was not imported" not in said
    assert _replaced(home) == []


def test_an_import_run_again_while_state_db_is_locked_keeps_no_second_copy_and_does_not_say_no_state_db(
        home, tmp_path, capsys):
    """The home holds every turn of the archive already. A lock refuses the second import of ``state.db``; the
    files it names were then said to be "in no state.db" and copied to the trash, each time the import was run."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    assert _import(archive) is None
    kept = _replaced(home)
    capsys.readouterr()
    with closing(sqlite3.connect(home / "state.db", isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert _import(archive) == 1
        writer.execute("ROLLBACK")
    said = capsys.readouterr().out
    assert "state.db" in said and "in no state.db" not in said and "names it and was not imported" not in said
    assert _replaced(home) == kept


def _without_the_first_runs(home) -> int:
    """Take away the files the first import set aside and say how many: with one of them there the same file is not put
    beside it a second time, and the next import has to show that it keeps the file."""
    first = _replaced(home)
    for path in first:
        path.unlink()
    return len(first)


def test_an_import_run_again_keeps_the_file_of_a_session_whose_delete_is_under_way(home, tmp_path, capsys):
    """Prism b7e1cf5e43eb: the home's rows of a deleted session match the archive's file until they are drained.
    They are leaving, so they do not make the file a second copy: it is kept, as ``purge`` keeps it."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    assert _import(archive) is None
    kept = _without_the_first_runs(home)
    capsys.readouterr()
    with closing(sqlite3.connect(home / "state.db", isolation_level=None)) as writer:
        writer.execute("INSERT INTO state_meta (key, value) VALUES (?, '1')", (DELETED_ROWS_PREFIX + _place(home).stem,))
        writer.execute("BEGIN IMMEDIATE")
        assert _import(archive) == 1
        writer.execute("ROLLBACK")
    assert "was deleted" in capsys.readouterr().out
    assert len(_replaced(home)) == kept == 1


def test_an_import_that_cannot_read_the_homes_state_db_keeps_the_file_and_says_it_could_not_tell(
        home, tmp_path, capsys, monkeypatch):
    """Whether the home holds a file's turns could not be told: the file is kept, and the line says that."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    assert _import(archive) is None
    kept = _without_the_first_runs(home)

    def locked(*_args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(session_move, "_why_kept", locked)
    with closing(sqlite3.connect(home / "state.db", isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert _import(archive) == 1
        writer.execute("ROLLBACK")
    said = capsys.readouterr().out
    assert "could not be told (database is locked)" in said and "in no state.db" not in said
    assert len(_replaced(home)) == kept == 1


def test_an_import_that_cannot_ask_the_homes_state_db_waits_for_it_once_and_keeps_every_file(
        home, tmp_path, capsys, monkeypatch):
    """The third reader: each file the archive's ``state.db`` names waited out the lock on the home's ``state.db``
    by itself, 73 s for 12 files. The answer for the first is the answer for the others of that home."""
    _heated(home, "in the archive's file")
    rel_two, staged = _second_session(home), tmp_path / "staged-two"
    _copy(home / rel_two, staged / rel_two)
    archive = _archive(home, tmp_path, extra={rel_two: (staged / rel_two).read_bytes()})
    assert _import(archive) is None
    kept, asked = _without_the_first_runs(home), []

    def locked(*_args):
        asked.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(session_move, "_why_kept", locked)
    with closing(sqlite3.connect(home / "state.db", isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert _import(archive) == 1
        writer.execute("ROLLBACK")
    said = capsys.readouterr().out
    assert len(asked) == 1 and said.count("could not be told (database is locked)") == 2
    assert len(_replaced(home)) == kept == 2
