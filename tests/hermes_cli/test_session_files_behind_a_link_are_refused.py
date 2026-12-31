"""Session files and links do not mix (card t_c5b50d03, the third read of hermes-agent#2486). Three readers each
found another way a copy-out lost or left out turns when ``sessions/``, a shard folder or a session's file was a
symbolic link, so the layouts are refused and not followed: a quick snapshot, a full backup, an automatic backup, a
pack, a profile export and an import say which path is the link and write nothing. That goes for a home set to
``persistence.provider: sqlite-sessions`` whatever its ``state.db`` names, for a link at ``sessions/.trash``, and for
one put there while a copy-out runs (the fourth read). A home that keeps no session in a file goes on as before."""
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
from hermes_cli import backup_links, backup_restore, profile_transfer, profiles, profiles_export_scrub
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, run_quick_backup
from persistence.sqlite.admin import session_file
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli.test_backup_session_file_identity import _after_the_copy_of_state_db, _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _backup, _copy_texts, _heated, _plain, session_files_lab)
from tests.hermes_cli.test_session_files_write_in import _archive, _import, _no_real_gateway_service  # noqa: F401

home, root = shared.home, shared.root  # fixtures: bound here, since an imported name that is also an argument reads as unused

pytestmark = pytest.mark.platforms("posix")
RULE = "session files must live inside the home; links are not supported"
EVERY_COMMAND = ["snapshot", "backup", "automatic backup", "pack", "export"]
LAYOUTS = ["sessions out", "sessions relative", "sessions inside", "sessions nowhere", "sessions empty",
           "shard out", "shard nowhere", "file out", "file nowhere", "trash out"]


def _linked(home: Path, tmp_path: Path, layout: str) -> Path:
    """Make ``sessions/`` of ``home``, the shard of session ``one`` or its file a link; the path that is the link."""
    what, where = layout.split()
    file = session_file.path_for(home, "one")
    link = {"sessions": home / "sessions", "shard": file.parent, "file": file,
            "trash": home / "sessions" / ".trash"}[what]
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
    said = capsys.readouterr().out
    assert f"{link} is a symbolic link to {os.readlink(link)}: {RULE}" in said
    assert "Nothing was restored" in said and "Nothing was written" not in said  # ``hermes import`` logs the attempt
    persistence_assembly.close_all_stores()
    assert _everything(home) == before


def _put_back_from_before_the_heat(home: Path) -> None:
    """``state.db`` as a snapshot restore leaves it: it names no session, and the file at the session's place holds
    the only copy of the turn written since."""
    persistence_assembly.close_all_stores()
    old = home / "state.old"
    with closing(sqlite3.connect(home / "state.db")) as source, closing(sqlite3.connect(old)) as target:
        source.backup(target)
    _heated(home, "in the file")
    for side in ("-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)
    old.replace(home / "state.db")
    assert backup_restore.sessions_named_by(home / "state.db") == []


@pytest.mark.parametrize("layout", ["sessions out", "shard out", "file out"])
@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_home_set_to_session_files_is_refused_when_its_state_db_names_none(command, layout, request, tmp_path, capsys):
    """N1: the backup said complete, exit 0, and the turn only the session's file holds was in no member."""
    home = request.getfixturevalue(_fixture_of(command))
    _put_back_from_before_the_heat(home)
    link = _linked(home, tmp_path, layout)

    assert f"{link} is a symbolic link to {os.readlink(link)}: {RULE}" in _refused(command, home, tmp_path, capsys)


def _with_a_linked_sessions_folder(home: Path, tmp_path: Path, config: str | bytes) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_bytes(config if isinstance(config, bytes) else config.encode())
    (tmp_path / f"disk-{home.name}").mkdir()
    (home / "sessions").symlink_to(tmp_path / f"disk-{home.name}")
    return home


LAB, ORDINARY = "persistence: {provider: sqlite-sessions}\n", "model: {default: x/y}\n"


def test_whether_a_home_keeps_session_files_is_read_from_its_own_config_and_not_from_the_running_ones(
        root, tmp_path, monkeypatch):
    """The home the process runs in is set to session files (``root``); another profile is not, and the other way
    round."""
    ordinary = _with_a_linked_sessions_folder(root / "profiles" / "ordinary", tmp_path, ORDINARY)
    assert backup_links.linked_session_files(ordinary) is None
    assert backup_links.linked_session_files(root, profiles=True) is None

    monkeypatch.setenv("HERMES_HOME", str(ordinary))
    lab = _with_a_linked_sessions_folder(root / "profiles" / "lab", tmp_path, LAB)
    assert RULE in (backup_links.linked_session_files(lab) or "")
    assert str(lab / "sessions") in (backup_links.linked_session_files(root, profiles=True) or "")


@pytest.mark.parametrize("config", ["persistence: {provider: [\n", "- a list\n", b"\xff\xfe\x00", None])
def test_a_home_whose_config_cannot_be_read_is_refused_when_its_sessions_folder_is_a_link(config, tmp_path):
    home = _with_a_linked_sessions_folder(tmp_path / "home", tmp_path, config or "")
    if config is None:
        (home / "config.yaml").unlink()
        (home / "config.yaml").symlink_to(tmp_path / "gone.yaml")
    said = backup_links.linked_session_files(home) or ""
    assert RULE in said and "config.yaml cannot be read" in said

    (home / "config.yaml").unlink()  # no configuration at all is the default one
    assert backup_links.linked_session_files(home) is None


@pytest.mark.parametrize("name", ["E8", "e8/S1.DB", "E8/s1.Db", ".Trash", ".trash/s1.db.1.replaced"])
def test_a_link_is_seen_by_its_name_in_any_case(name, tmp_path):
    """A disk that ignores case (a Mac's) opens a shard ``E8`` as ``e8`` and a file ``S1.DB`` as ``s1.db``."""
    (tmp_path / "home" / "sessions").mkdir(parents=True)
    (tmp_path / "home" / "config.yaml").write_text(LAB, encoding="utf-8")
    link = tmp_path / "home" / "sessions" / name
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(tmp_path)
    assert (backup_links.linked_session_files(tmp_path / "home") or "").startswith(f"{link} is a symbolic link")


@pytest.mark.parametrize("layout", ["sessions out", "shard out", "file out"])
@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_link_put_there_while_a_copy_out_runs_makes_it_incomplete(command, layout, request, tmp_path, monkeypatch, capsys):
    """N2: the look before the run saw plain folders; the walk then met a link, skipped it, and the run said
    complete. The one after the last file names the link."""
    home = request.getfixturevalue(_fixture_of(command))
    _put_back_from_before_the_heat(home)
    links: list[Path] = []

    def swap():
        links.append(_linked(home, tmp_path, layout))

    if command == "export":
        stage = profiles_export_scrub._snapshot_database
        monkeypatch.setattr(profiles_export_scrub, "_snapshot_database",
                            lambda source, target: (stage(source, target), links or swap())[0])
    else:
        _after_the_copy_of_state_db(monkeypatch, swap)

    if command == "backup":
        complete, archive = _backup(home, tmp_path)
        archive.close()
        said = capsys.readouterr().out
        assert not complete and "Backup incomplete" in said
    elif command == "automatic backup":
        assert _write_full_zip_backup(tmp_path / "auto.zip", home) is None
        assert not (tmp_path / "auto.zip").exists()  # kept under the name of an incomplete one
        said = capsys.readouterr().out
    elif command == "snapshot":
        with pytest.raises(SystemExit) as stopped:
            run_quick_backup(type("Args", (), {"label": None})())
        assert stopped.value.code == 1
        assert not list((home / "state-snapshots").iterdir())
        said = capsys.readouterr().out
    else:
        with pytest.raises(ValueError) as refused:
            if command == "pack":
                profile_transfer.stage_profile("snapshots", tmp_path / "out")
            else:
                profiles.export_profile("snapshots", str(tmp_path / "export"))
        said = str(refused.value)
        assert not list(tmp_path.glob("export*"))
    assert f"{links[0]} is a symbolic link" in said and RULE in said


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
    assert backup_links.linked_session_files(plain) is None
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
    monkeypatch.setattr(backup_links, "linked_session_files", lambda *args, **kwargs: None)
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
