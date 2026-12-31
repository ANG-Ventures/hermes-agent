"""Session files and links do not mix (card t_c5b50d03, the third read of hermes-agent#2486). Three readers each
found another way a copy-out lost or left out turns when ``sessions/``, a shard folder or a session's file was a
symbolic link, so the layouts are refused and not followed: a quick snapshot, a full backup, an automatic backup, a
pack, a profile export and an import say which path is the link and write nothing. A home with no session in a file
is not asked, and a plain ``sessions/`` folder is as before."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tarfile
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli import backup_restore, profile_transfer, profiles
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, run_quick_backup
from persistence.sqlite.admin import session_file
from tests.hermes_cli.test_backup_session_file_identity import _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _backup, _copy_texts, _heated, _plain, home, root, session_files_lab)
from tests.hermes_cli.test_session_files_write_in import _archive, _import, _no_real_gateway_service  # noqa: F401

pytestmark = pytest.mark.platforms("posix")
RULE = "session files must live inside the home; links are not supported"
EVERY_COMMAND = ["snapshot", "backup", "automatic backup", "pack", "export"]
LAYOUTS = ["sessions out", "sessions relative", "sessions inside", "sessions nowhere", "sessions empty",
           "shard out", "shard nowhere", "file out", "file nowhere"]


def _linked(home: Path, tmp_path: Path, layout: str) -> Path:
    """Make ``sessions/`` of ``home``, the shard of session ``one`` or its file a link; the path that is the link."""
    what, where = layout.split()
    file = session_file.path_for(home, "one")
    link = {"sessions": home / "sessions", "shard": file.parent, "file": file}[what]
    moved = (home / "elsewhere" if where == "inside" else tmp_path / "disk2") / link.name
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(link, moved)
    link.symlink_to(os.path.relpath(moved, link.parent) if where == "relative" else moved)
    if where == "nowhere":  # the disk it leads to is not mounted
        moved.rename(moved.with_name("unmounted"))
    elif where == "empty":  # the mount point is there, the disk is not: no shard in it
        moved.rename(moved.with_name("unmounted"))
        moved.mkdir()
    return link


def _everything(*folders: Path) -> dict[str, object]:
    """Every entry under ``folders``, links not followed: its kind, and a file's bytes or a link's target."""
    seen: dict[str, object] = {}
    for folder in folders:
        for path in sorted(folder.rglob("*")):
            if path.name.endswith(("-shm", "-wal")) or "logs" in path.parts:  # a reader's beside the state.db
                continue  # that was asked, and the log line of the refusal
            seen[str(path)] = (os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
    return seen


def _refused(command: str, home: Path, tmp_path: Path, capsys) -> str:
    """Run ``command`` on ``home``, which must refuse; what it said."""
    if command == "snapshot":
        assert create_quick_snapshot(hermes_home=home) is None
        with pytest.raises(SystemExit) as stopped:  # ``hermes backup --quick``
            run_quick_backup(type("Args", (), {"label": None})())
        assert stopped.value.code == 1
    elif command == "backup":
        with pytest.raises(SystemExit) as stopped:
            _backup(home, tmp_path)
        assert stopped.value.code == 1
    elif command == "automatic backup":
        assert _write_full_zip_backup(tmp_path / "auto.zip", home) is None
    else:
        with pytest.raises(ValueError) as refused:
            if command == "pack":
                profile_transfer.stage_profile("snapshots", tmp_path / "out")
            else:
                profiles.export_profile("snapshots", str(tmp_path / "export"))
        return str(refused.value)
    return capsys.readouterr().out


@pytest.mark.parametrize("command", EVERY_COMMAND)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_copy_out_of_a_home_whose_session_files_are_behind_a_link_is_refused_and_writes_nothing(
        command, layout, request, tmp_path, capsys):
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    link = _linked(home, tmp_path, layout)
    persistence_assembly.close_all_stores()
    before = _everything(home, tmp_path)

    said = _refused(command, home, tmp_path, capsys)

    assert f"{link} is a symbolic link to {os.readlink(link)}: {RULE}" in said
    persistence_assembly.close_all_stores()
    assert _everything(home, tmp_path) == before


@pytest.mark.parametrize("layout", ["sessions out", "shard out", "file out", "sessions nowhere"])
def test_an_import_into_a_home_whose_session_files_are_behind_a_link_is_refused_before_it_writes(
        home, tmp_path, capsys, layout):
    _heated(home, "in the file")
    archive = _archive(home, tmp_path)
    link = _linked(home, tmp_path, layout)
    before = _everything(home)

    with pytest.raises(SystemExit) as stopped:
        _import(archive)

    assert stopped.value.code == 1
    assert f"{link} is a symbolic link to {os.readlink(link)}: {RULE}" in capsys.readouterr().out
    persistence_assembly.close_all_stores()
    assert _everything(home) == before


def _archive_of_another_programs_database(tmp_path: Path) -> Path:
    """A backup that holds a database at a session file's place that is no session's file."""
    with closing(sqlite3.connect(tmp_path / "notes.db")) as conn:
        conn.execute("CREATE TABLE notes (x)")
        conn.commit()
    with zipfile.ZipFile(tmp_path / "backup.zip", "w") as archive:
        archive.writestr("config.yaml", "model: {default: x/y}\n")
        archive.write(tmp_path / "notes.db", "sessions/ab/notes.db")
    return tmp_path / "backup.zip"


def test_a_home_with_no_session_in_a_file_is_copied_out_and_imported_into_with_its_linked_sessions_folder_as_before(
        monkeypatch, tmp_path, capsys):
    """Every real agent's home: its ``sessions/`` may be a link to another disk, and no command refuses that."""
    plain = _plain(monkeypatch)
    shutil.rmtree(plain / "sessions", ignore_errors=True)
    (tmp_path / "disk2" / "ab").mkdir(parents=True)
    (tmp_path / "disk2" / "session_1.json").write_text("{}", encoding="utf-8")
    (plain / "sessions").symlink_to(tmp_path / "disk2")

    sides = sorted(path.name for path in plain.glob("state.db*"))
    assert backup_restore.linked_session_files(plain) is None
    assert sorted(path.name for path in plain.glob("state.db*")) == sides  # asked, and nothing left beside it
    assert create_quick_snapshot(hermes_home=plain)
    profile_transfer.stage_profile("plain", tmp_path / "out")
    assert (tmp_path / "out" / "sessions").is_symlink()
    with tarfile.open(profiles.export_profile("plain", str(tmp_path / "export"))) as archive:
        assert archive.getmember("plain/sessions").issym()
    capsys.readouterr()
    _import(_archive_of_another_programs_database(tmp_path))  # goes through its members, as before the rule
    said = capsys.readouterr().out
    assert "Importing 2 files" in said and RULE not in said


def test_an_export_takes_nothing_out_through_a_link_put_there_while_the_tree_was_copied(home, tmp_path, monkeypatch):
    """The look before the copy saw a folder; the tree copy then met a link and staged it. The file a fold would
    take out of the staged tree is then the profile's own: refused, with the profile as it was."""
    _heated(home, "in the file")
    _linked(home, tmp_path, "sessions out")
    monkeypatch.setattr(backup_restore, "linked_session_files", lambda *args, **kwargs: None)
    persistence_assembly.close_all_stores()
    before = _everything(tmp_path / "disk2")

    with pytest.raises(ValueError) as refused:
        profiles.export_profile("snapshots", str(tmp_path / "export"))

    assert f"{home / 'sessions'} is a symbolic link: {RULE}" in str(refused.value)
    assert _everything(tmp_path / "disk2") == before and not list(tmp_path.glob("export*"))


def test_a_plain_sessions_folder_is_exported_with_every_turn(home, tmp_path):
    _heated(home, "in the file")
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extract("snapshots/state.db", tmp_path / "read", filter="tar")
    assert _copy_texts(tmp_path / "read" / "snapshots" / "state.db") == (ALL, [])
