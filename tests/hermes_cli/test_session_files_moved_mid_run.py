"""A home that folds and sweeps while it is copied out (card t_fb791c68): the run finishes whole by itself, a file moved
meanwhile is found again or named, and what a killed run staged is gone after the next one."""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import backup, backup_restore, backup_sqlite, profile_transfer, profiles
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli.test_backup_session_file_identity import REPO, _child_env, _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _backup, _copy_texts, _heated, _manifest, _plain, session_files_lab)

home, root = shared.home, shared.root

EVERY_COMMAND = ["snapshot", "backup", "automatic backup", "pack", "export"]


def _door(home):
    return persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)


def _swept(home) -> None:
    """What the maintenance pass does eleven minutes after a fold."""
    assert session_move.sweep(AdminFile(home / "state.db", read_only=False),
                              now=time.time() + session_file.TRASH_KEEP_S + 60)["trashed"] == 1


def _folded_and_swept(home) -> None:
    assert _door(home).fold_session("one").status == "folded"
    _swept(home)


def _out(command: str, home, tmp_path):
    """Run ``command``; the folder its copy of ``home`` lies in. Fails unless the command reports success."""
    out = tmp_path / "out"
    if command == "snapshot":
        failed: list[str] = []
        snapshot = create_quick_snapshot(hermes_home=home, failed_dbs=failed)
        assert failed == [] and _manifest(home, snapshot)["failed_dbs"] == []
        return home / "state-snapshots" / snapshot
    if command == "pack":
        profile_transfer.stage_profile("snapshots", out)
        return out
    if command == "export":
        with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
            archive.extractall(out, filter="data")
        return out / "snapshots"
    if command == "backup":
        complete, archive = _backup(home, tmp_path)
        assert complete is True
    else:
        written = _write_full_zip_backup(tmp_path / "auto.zip", home)
        assert written is not None
        archive = zipfile.ZipFile(written)
    with archive:
        archive.extractall(out)
    return out


def _once(change):
    done = []
    return lambda: done or done.append(change())


@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_session_folded_and_swept_after_every_copy_of_state_db_is_still_whole_in_the_first(
        command, request, tmp_path, monkeypatch):
    """The copy names the file, and the file is in ``sessions/.trash`` when it is fetched. Heated and folded again
    before each new copy, a run that only starts again never gets there."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    whole, rounds = backup_restore.whole_store_copy, []

    def folding(copy_to, src, dst):
        def copied(to):
            if rounds:
                _door(home).heat_session("one")
            done = copy_to(to)
            _folded_and_swept(home)
            rounds.append(1)
            return done

        return whole(copied, src, dst)

    monkeypatch.setattr(backup_restore, "whole_store_copy", folding)
    monkeypatch.setattr(backup, "whole_store_copy", folding)
    out = _out(command, home, tmp_path)
    assert rounds == [1] and _copy_texts(out / "state.db") == (ALL, [])


def _unnamed_in_its_shard(home) -> None:
    """A fold's leftover: no row names it, and the next sweep moves it."""
    _heated(home, "in the file")
    assert _door(home).fold_session("one").status == "folded"


def _before_the_file_is_read(monkeypatch, home, change) -> None:
    """Run ``change`` once, after the run listed the session's file and just before SQLite opens it to copy it."""
    from persistence.sqlite.admin import _backup

    place, first = session_file.path_for(home, "one"), _once(change)
    for module in (backup, backup_sqlite, _backup):  # every copy the commands make goes through one of these
        def copying(src, dst, *args, _copy=module._safe_copy_db, **kwargs):
            if src == place:
                first()
            return _copy(src, dst, *args, **kwargs)

        monkeypatch.setattr(module, "_safe_copy_db", copying)


@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_listed_file_that_is_swept_before_it_is_copied_is_found_again(command, request, tmp_path, monkeypatch):
    home = request.getfixturevalue(_fixture_of(command))
    _unnamed_in_its_shard(home)
    _before_the_file_is_read(monkeypatch, home, lambda: _swept(home))
    out = _out(command, home, tmp_path)
    (found,) = (out / "sessions" / ".trash").glob("one.db.*[0-9]")
    with closing(sqlite3.connect(found)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")] == ALL


def _snapshot_names(home, tmp_path, name, capsys) -> None:
    assert _manifest(home, create_quick_snapshot(hermes_home=home))["failed_dbs"] == [name]
    assert name in capsys.readouterr().out


def _backup_names(home, tmp_path, name, capsys) -> None:
    assert _backup(home, tmp_path)[0] is False
    assert f"{name}: it was moved while the run copied it" in capsys.readouterr().out


def _automatic_backup_fails(home, tmp_path, name, capsys) -> None:
    assert _write_full_zip_backup(tmp_path / "auto.zip", home) is None and not (tmp_path / "auto.zip").exists()


def _pack_names(home, tmp_path, name, capsys) -> None:
    with pytest.raises(OSError, match="one.db: it was moved"):
        profile_transfer.stage_profile("snapshots", tmp_path / "out")


def _export_names(home, tmp_path, name, capsys) -> None:
    with pytest.raises(ValueError, match="one.db: it was moved"):
        profiles.export_profile("snapshots", str(tmp_path / "export"))
    assert not list(tmp_path.glob("export*"))


NAMED = {"snapshot": _snapshot_names, "backup": _backup_names, "automatic backup": _automatic_backup_fails,
         "pack": _pack_names, "export": _export_names}


@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_listed_file_that_is_nowhere_any_more_is_a_failure_with_its_name(
        command, request, tmp_path, monkeypatch, capsys):
    home = request.getfixturevalue(_fixture_of(command))
    _unnamed_in_its_shard(home)
    place = session_file.path_for(home, "one")
    _before_the_file_is_read(monkeypatch, home, lambda: place.rename(tmp_path / "gone.db"))
    name = place.relative_to(home).as_posix()
    NAMED[command](home, tmp_path, name, capsys)


@pytest.mark.parametrize("command", ["backup", "automatic backup"])
def test_the_wal_of_a_heat_that_ended_after_the_walk_is_no_failure(command, request, tmp_path, monkeypatch):
    """The walk listed only SQLite's file beside the one a heat was making: the heat had just published it."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    place, walk = session_file.path_for(home, "one"), backup._iter_backup_files
    wal = place.with_name(f"{session_file.heating_path(place, 7).name}-wal")

    def walked(*args, **kwargs):
        yield from walk(*args, **kwargs)
        yield wal, wal.relative_to(home)

    monkeypatch.setattr(backup, "_iter_backup_files", walked)
    assert _copy_texts(_out(command, home, tmp_path) / "state.db") == (ALL, [])


def test_a_file_whose_wal_was_left_at_its_place_is_named_and_not_taken_without_it(home):
    """``to_trash`` renames the file, then its WAL. Read in between, the file lacks what only the WAL holds."""
    _unnamed_in_its_shard(home)
    began, place = time.time_ns(), session_file.path_for(home, "one")
    place.rename(session_file.trash_name(home / "sessions" / ".trash", place.name))
    place.with_name("one.db-wal").write_bytes(b"turns")
    with pytest.raises(session_file.SessionFileRefused, match="did not end"):
        session_file.aside_since(home, began)


# Staging folders a killed run left.

KILLED = """
import os, signal, sys
from pathlib import Path
from persistence.sqlite.admin import session_whole
from hermes_cli import backup, profile_transfer, profiles
session_whole._fold_each = lambda admin, named: os.kill(os.getpid(), signal.SIGKILL)
command, home, out = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
if command == "snapshot":
    backup.create_quick_snapshot(hermes_home=home)
elif command == "pack":
    profile_transfer.pack_profiles(["snapshots"], out / "pack.tar")
elif command == "export":
    profiles.export_profile("snapshots", str(out / "export"))
else:
    backup._write_full_zip_backup(out / "auto.zip", home)
"""


def _staged(home, out) -> list[str]:
    return sorted(path.name for folder in (out, home / "state-snapshots") if folder.is_dir() for path in folder.iterdir()
                  if path.name.startswith((".hermes-backup-stage-", ".transfer-pack-", "hermes-export-"))
                  or path.name.endswith(".partial"))


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("command", ["snapshot", "automatic backup", "pack", "export"])
def test_the_next_run_removes_what_a_killed_run_staged_and_nothing_else(command, request, tmp_path, monkeypatch):
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    out = tmp_path / "run"
    out.mkdir()
    theirs_home = tmp_path / "user"  # a pack lists the command wrappers in the user's ``~/.local/bin``
    theirs_home.mkdir()
    killed = subprocess.run([sys.executable, "-c", KILLED, command, str(home), str(out)], cwd=REPO,
                            env={**_child_env(), "TMPDIR": str(out), "HOME": str(theirs_home)}, timeout=300)
    assert killed.returncode == -signal.SIGKILL and _staged(home, out)
    theirs = [out / "hermes-export-notours", out / ".transfer-pack-abcdefgh"]
    for folder in theirs:
        folder.mkdir()
        (folder / "only copy").write_text("x")

    monkeypatch.setattr(tempfile, "tempdir", str(out))
    if command == "snapshot":
        assert create_quick_snapshot(hermes_home=home)
    elif command == "pack":
        profile_transfer.pack_profiles(["snapshots"], out / "pack.tar")
    elif command == "export":
        profiles.export_profile("snapshots", str(out / "export"))
    else:
        assert _write_full_zip_backup(out / "auto.zip", home)
    assert _staged(home, out) == sorted(folder.name for folder in theirs)


@pytest.mark.platforms("posix")
def test_a_staging_folder_of_a_run_that_is_alive_stays(tmp_path):
    from hermes_cli import backup_leased_staging

    with backup_leased_staging.leased_staging(tmp_path, backup_leased_staging.PACK_PREFIX) as work:
        os.utime(work, (1, 1))
        backup_leased_staging.sweep_staging(tmp_path)
        assert work.is_dir()
