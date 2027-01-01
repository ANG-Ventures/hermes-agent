"""The review findings carried from hermes-agent#2486 (card t_fb791c68), each by the layout it was reported with."""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import zipfile
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import backup, profile_transfer, profiles
from hermes_cli.backup import create_quick_snapshot
from persistence.sqlite.admin import session_file
from tests.hermes_cli import test_backup_session_files as copied_out
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli.test_backup_session_file_identity import (
    _after_the_copy_of_state_db, _carried, _fixture_of)
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    _backup, _copy_texts, _file_texts, _heated, _manifest, _rel, _written, session_files_lab)
from tests.hermes_cli.test_session_files_left_out_named import _second_session
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- a fixture
    _archive, _import, _no_real_gateway_service, _opened, _place, _replaced, _texts)

home, root = copied_out.home, copied_out.root  # what a copy-out is run on
import_home = written_in.home  # what an import is run on

ALL = ["before the heat", "in the file"]
MODES = pytest.mark.platforms("posix")


def _damage(db) -> None:
    """Zero the root page of a table no fold and no copy reads: only the integrity check sees it."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (page,) = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'compression_locks'").fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    with open(db, "r+b") as handle:
        handle.seek((page - 1) * size)
        handle.write(b"\xff" * size)


# 8b5e593726e2


def test_a_backup_whose_copy_of_state_db_is_damaged_carries_the_session_file(root, tmp_path):
    """The damaged copy is kept for salvage and an import refuses it: it stands for no session file."""
    _heated(root, "in the file")
    _damage(root / "state.db")
    complete, archive = _backup(root, tmp_path)
    archive.extractall(tmp_path / "out")
    assert complete is False and "state.db" in archive.namelist()
    assert _file_texts(tmp_path / "out") == ALL


def test_a_snapshot_whose_copy_of_state_db_is_damaged_carries_the_session_file(home):
    _heated(home, "in the file")
    _damage(home / "state.db")
    snapshot = create_quick_snapshot(hermes_home=home)
    assert _manifest(home, snapshot)["failed_dbs"] == ["state.db"]
    assert _file_texts(home / "state-snapshots" / snapshot) == ALL


@pytest.mark.parametrize("command", ["pack", "export"])
def test_a_pack_and_an_export_with_a_damaged_copy_of_state_db_are_refused(command, home, tmp_path, monkeypatch):
    """Neither has a way to say that what it wrote is incomplete."""
    _heated(home, "in the file")
    if command == "export":  # damaged after the export's first copy of state.db, which it checks
        from hermes_cli import backup_restore

        whole = backup_restore.whole_store_copy
        monkeypatch.setattr(backup_restore, "whole_store_copy",
                            lambda copy_to, src, dst: whole(copy_to, src, dst) and (_damage(dst) or True))
        with pytest.raises(ValueError, match="integrity"):
            profiles.export_profile("snapshots", str(tmp_path / "export"))
        assert not list(tmp_path.glob("export*"))
    else:
        _damage(home / "state.db")
        with pytest.raises(OSError, match="integrity"):
            profile_transfer.pack_profiles(["snapshots"], tmp_path / "pack.tar")
        assert not (tmp_path / "pack.tar").exists()


# b1808a0e0e17


@MODES
def test_an_import_keeps_no_session_file_behind_a_trash_folder_that_is_a_link(import_home, tmp_path, capsys):
    """A home on the default provider is not refused for its links, and ``sessions/.trash`` led out of it: the
    transcript was moved there, readable by everyone."""
    _heated(import_home, "in the file")
    _second_session(import_home)
    archive = _archive(import_home, tmp_path)  # state.db names two files and the archive holds one
    shutil.rmtree(import_home)
    import_home.mkdir()
    (import_home / "sessions").mkdir()
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    (import_home / "sessions" / ".trash").symlink_to(shared)

    assert _import(archive) == 1
    assert list(shared.iterdir()) == []
    said = capsys.readouterr().out
    assert f"{_rel(import_home)}: the archive's state.db names it and was not imported" in said and "a link" in said


@MODES
def test_a_session_file_an_import_keeps_is_its_owners_alone(import_home, tmp_path):
    _heated(import_home, "in the file")
    _second_session(import_home)
    archive = _archive(import_home, tmp_path)
    shutil.rmtree(import_home)
    import_home.mkdir()
    before = os.umask(0o022)
    try:
        assert _import(archive) == 1
    finally:
        os.umask(before)
    (kept,) = _replaced(import_home)
    assert _texts(kept) == ALL and stat.S_IMODE(kept.stat().st_mode) == 0o600


# b7e1cf5e43eb


def _rewritten(home) -> None:
    with closing(sqlite3.connect(_place(home))) as conn:
        conn.execute("UPDATE messages SET content = 'rewritten' WHERE content = 'before the heat'")
        conn.commit()


def test_an_import_keeps_a_file_whose_turn_only_the_stale_rows_of_state_db_hold(import_home, tmp_path):
    """While a session is in a file its rows in ``state.db`` are from before the heat, and the next fold writes over
    them: a turn they alone hold makes the archive's file no second copy."""
    _opened(import_home)[1].heat_session("one")
    persistence_assembly.close_all_stores()
    _second_session(import_home)
    archive = _archive(import_home, tmp_path)
    _rewritten(import_home)

    assert _import(archive) == 1
    assert [_texts(kept) for kept in _replaced(import_home)] == [["before the heat"]]


def test_a_purge_keeps_a_file_whose_turn_only_the_stale_rows_of_state_db_hold(import_home):
    """The same compare is what ``purge`` deletes on."""
    _opened(import_home)[1].heat_session("one")
    aside = session_file.trash_name(import_home / "sessions" / ".trash", "one.db", ".replaced")
    shutil.copyfile(_place(import_home), aside)
    _rewritten(import_home)
    (listed,) = _opened(import_home)[1].purge_session_files()
    assert listed["deleted"] is False and aside.exists()


# 94313da8a920


@pytest.mark.parametrize("change", ["DELETE FROM messages WHERE content = 'in the file'",
                                    "UPDATE messages SET content = 'rewritten' WHERE content = 'in the file'"])
@pytest.mark.parametrize("command", ["snapshot", "backup", "automatic backup", "pack"])
def test_an_earlier_version_with_a_turn_the_folded_one_dropped_is_carried(
        command, change, request, tmp_path, monkeypatch):
    """A version mark shows that the folded file went through this version, not that it still holds its turns."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    place, saved = session_file.path_for(home, "one"), tmp_path / "saved.db"
    shutil.copyfile(place, saved)
    with closing(sqlite3.connect(place)) as conn:
        conn.execute(change)
        conn.commit()
    _after_the_copy_of_state_db(monkeypatch, lambda: shutil.copyfile(saved, place))
    out = _carried(command, home, tmp_path)
    assert "in the file" not in _copy_texts(out / "state.db")[0]
    assert _file_texts(out) == ALL


# 6759e589b6fd


@pytest.mark.parametrize("target", ["a newer version", "damaged"])
def test_an_import_does_not_write_over_a_session_file_it_cannot_read_in_another_shard(target, import_home, tmp_path):
    _heated(import_home, "in the file")
    other = import_home / "sessions" / ("ff" if _place(import_home).parent.name != "ff" else "fe") / "one.db"
    shutil.copyfile(_place(import_home), other)
    if target == "damaged":
        with open(other, "r+b") as handle:
            handle.write(b"\0" * 4096)
    else:
        with closing(sqlite3.connect(other)) as conn:
            conn.execute("UPDATE schema_version SET version = version + 1")
            conn.commit()
    before = other.read_bytes()
    notes = tmp_path / "notes.db"
    with closing(sqlite3.connect(notes)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    archive = tmp_path / "notes.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        zf.write(notes, other.relative_to(import_home).as_posix())

    assert _import(archive) == 1
    assert other.read_bytes() == before


# 75ed91b85e4f


@MODES
def test_an_export_behind_a_linked_shard_is_refused_and_leaves_the_lone_wal(home, tmp_path):
    """Answered false on #2486: this layout is refused before anything is staged or probed."""
    _heated(home, "in the file")
    shard, disk = session_file.path_for(home, "one").parent, tmp_path / "disk"
    shutil.move(shard, disk)
    shard.symlink_to(disk)
    (disk / "one.db").rename(tmp_path / "aside.db")
    (disk / "one.db-wal").write_bytes(b"what the main file lacks")
    with pytest.raises(ValueError, match="symbolic link"):
        profiles.export_profile("snapshots", str(tmp_path / "export"))
    assert (disk / "one.db-wal").read_bytes() == b"what the main file lacks"
