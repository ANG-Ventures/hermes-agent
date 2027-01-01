"""What was left before the last read of session files (card t_435487b9): an import over ``sessions/.trash``, a session
file moved by hand during a copy-out, a store an earlier release prepared, and ``hermes doctor`` on a refused store."""
from __future__ import annotations

import shutil
import sqlite3
import zipfile
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import doctor, doctor_state
from hermes_cli.backup_session_files import SessionFiles
from persistence.sqlite.admin import session_file
from tests.hermes_cli import test_backup_session_files as copied_out
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli import test_sessions_cmd_files as commands
from tests.hermes_cli.test_backup_session_file_identity import _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _backup, _copy_texts, _heated, _written, session_files_lab)
from tests.hermes_cli.test_session_files_moved_mid_run import EVERY_COMMAND, NAMED, _folded_and_swept, _out
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- a fixture
    _import, _no_real_gateway_service)

home, root = copied_out.home, copied_out.root  # what a copy-out is run on
import_home = written_in.home  # what an import is run on
command_home = commands.home


def _contents(db) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")]


# import over sessions/.trash


@pytest.mark.parametrize("of_a_profile", [False, True], ids=["root", "profile"])
def test_an_import_keeps_the_live_file_of_the_same_name_in_the_trash(of_a_profile, import_home, tmp_path, capsys):
    _heated(import_home, "in the file")
    _folded_and_swept(import_home)
    persistence_assembly.close_all_stores()
    trash = import_home / "sessions" / ".trash"
    (trash / "not a database").write_text("archived", encoding="utf-8")
    complete, archive = _backup(import_home, tmp_path)
    assert complete is True
    with archive:
        zip_path = archive.filename
        if of_a_profile:  # a backup of this release leaves a profile's sessions/ out; an earlier one's does not
            zip_path = tmp_path / "profile.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("config.yaml", "model: test\n")
                for name in archive.namelist():
                    if name.startswith("sessions/"):
                        zf.writestr(f"profiles/named/{name}", archive.read(name))
            (import_home / "profiles" / "named").mkdir(parents=True)
            trash = shutil.move(import_home / "sessions", import_home / "profiles" / "named" / "sessions") / ".trash"
    (live,) = trash.glob("one.db.*[0-9]")
    odd = trash / "not a database"
    with closing(sqlite3.connect(live)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('one', 'user', 'since the backup', 11.0, 'u3')")
        conn.commit()
    odd.write_text("live", encoding="utf-8")
    capsys.readouterr()

    assert _import(zip_path) is None
    assert _contents(live) == [*ALL, "since the backup"] and odd.read_text(encoding="utf-8") == "live"
    (beside,) = set(trash.glob("one.db.*[0-9]")) - {live}
    (odd_beside,) = trash.glob("not a database.*")
    assert _contents(beside) == ALL and odd_beside.read_text(encoding="utf-8") == "archived"
    said = capsys.readouterr().out
    assert f"the archive's copy goes beside it as {beside.name}" in said and odd_beside.name in said
    assert [place.name for path, place in session_file.aside_since(trash.parents[1], 0) if path == beside] == ["one.db"]


def test_an_import_into_an_empty_trash_keeps_the_archived_name(import_home, tmp_path):
    _heated(import_home, "in the file")
    _folded_and_swept(import_home)
    persistence_assembly.close_all_stores()
    trash = import_home / "sessions" / ".trash"
    (name,) = [path.name for path in trash.glob("one.db.*[0-9]")]
    _complete, archive = _backup(import_home, tmp_path)
    archive.close()
    shutil.rmtree(trash)
    assert _import(archive.filename) is None
    assert [path.name for path in trash.glob("one.db.*")] == [name] and _contents(trash / name) == ALL


# d7cfda9cd098


def _before_the_second_look(monkeypatch, change) -> None:
    """Run ``change`` after the run folded the session's file into its copy and before it looks for moved files. The
    commands that go to the file after the fold do so after ``change``."""
    carry, look, done = SessionFiles.carry, SessionFiles.second_look, []

    def once(self) -> None:
        from hermes_cli.backup_restore import _FOLDED

        if _FOLDED.get() and not done:
            done.append(change())

    monkeypatch.setattr(SessionFiles, "carry", lambda self, path: once(self) or carry(self, path))
    monkeypatch.setattr(SessionFiles, "second_look", lambda self: once(self) or look(self))


@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_folded_file_written_again_and_moved_away_by_hand_is_a_failure_with_its_name(
        command, request, tmp_path, monkeypatch, capsys):
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    place = session_file.path_for(home, "one")

    def by_hand() -> None:
        _written(home, "after the fold")
        place.rename(tmp_path / "gone.db")

    _before_the_second_look(monkeypatch, by_hand)
    NAMED[command](home, tmp_path, place.relative_to(home).as_posix(), capsys)


@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_folded_file_that_was_folded_swept_and_purged_in_the_home_meanwhile_is_no_failure(
        command, request, tmp_path, monkeypatch):
    """The commands' own way to an empty place: ``state.db`` let the session go first."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")

    def by_commands() -> None:
        _folded_and_swept(home)
        for path in (home / "sessions" / ".trash").glob("one.db.*"):
            path.unlink()

    _before_the_second_look(monkeypatch, by_commands)
    assert _copy_texts(_out(command, home, tmp_path) / "state.db") == (ALL, [])


# reader 5 F8


@pytest.mark.parametrize("way_back", ["fold", "release"])
def test_a_store_an_earlier_release_prepared_gets_its_session_back_after_the_provider_was_set_back(
        way_back, command_home, capsys):
    commands._back_to_sqlite(command_home, capsys)
    with closing(sqlite3.connect(command_home / "state.db")) as conn:
        for column in ("settled_version", "settled_mark"):
            conn.execute(f"ALTER TABLE session_id_blocks DROP COLUMN {column}")
        conn.commit()
    if way_back == "fold":
        code, _out_lines = commands._run(capsys, "fold", all=True)
        assert set(commands._states(command_home).values()) == {None}
        with closing(sqlite3.connect(command_home / "state.db")) as conn:
            assert conn.execute("SELECT 1 FROM messages WHERE content = 'only in the file'").fetchone()
    else:
        code, _out_lines = commands._run(capsys, "release", session_id="a", discard_file=True, accept_loss=True)
        assert commands._states(command_home)["a"] is None
    assert code == 0


def test_a_fold_adds_nothing_to_a_store_with_no_session_in_a_file(command_home, capsys):
    (command_home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    with closing(sqlite3.connect(command_home / "state.db")) as conn:
        conn.execute("DROP TABLE session_id_blocks")
        conn.commit()
    code, out = commands._run(capsys, "fold", session_id="a")
    assert code == 1 and "hermes sessions prepare" in out[0]
    with closing(sqlite3.connect(command_home / "state.db")) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'session_id_blocks'").fetchone()


# hermes doctor


@pytest.mark.parametrize("provider, why", [("sqlite-sessions", "lab home only"), ("nope", "unknown persistence provider")])
def test_doctor_names_a_store_that_is_refused_and_goes_on(provider, why, command_home, monkeypatch, capsys):
    (command_home / "config.yaml").write_text(f"persistence:\n  provider: {provider}\n", encoding="utf-8")
    monkeypatch.delenv("HERMES_SESSION_FILES_LAB", raising=False)
    monkeypatch.setattr(doctor, "HERMES_HOME", command_home)
    finding = doctor_state._check_state_db(False)
    assert len(finding.issues) == 1 and why in finding.issues[0]
    assert "state.db cannot be opened" in capsys.readouterr().out
