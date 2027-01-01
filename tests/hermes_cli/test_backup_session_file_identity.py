"""Copy-out (card t_c5b50d03): a run leaves a session's file out of what it writes only when its copy of
``state.db`` is shown to hold that very file: the file at the place it fetched from, of the same block and heat, at a
version the folded file went through. Not by the session's name: a file of that name that a restore or a heat put at
the place meanwhile, a later version of the folded one, and a file of that name in another shard are carried. A copy
that is not kept after all leaves nothing out."""
from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli import backup, backup_restore, profile_transfer, profiles
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, restore_quick_snapshot
from persistence.sqlite.admin import session_file
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, INSERT, _backup, _copy_texts, _file_texts, _heated, _manifest, _plain, _rel, _written, session_files_lab)

home, root = shared.home, shared.root  # fixtures: bound here, since an imported name that is also an argument reads as unused

REPO = Path(__file__).parents[2]
ACKED = "acknowledged after the snapshot"
# It stops itself once it is loaded: the other process then lets it run in slices, from the export's first step.
EXPORT = """
import os, signal, sys
from hermes_cli import backup_restore, profiles
os.kill(os.getpid(), signal.SIGSTOP)
profiles.export_profile('snapshots', sys.argv[1])
"""


def _child_env() -> dict[str, str]:
    """This process's environment for a second interpreter, with the checkout first on its path. What was there stays:
    a runner may give the packages themselves by ``PYTHONPATH`` (a pool host's does), and the child then dies at import."""
    return {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(REPO), os.environ.get("PYTHONPATH"))))}


def _another_heat(home, snapshot) -> None:
    """A restore of a snapshot from before the heat, then a new heat: another heat's file is at the session's
    place, and it holds what the snapshot held."""
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    _heated(home)


def _unlocked(file: Path) -> bool:
    """Whether the stopped export holds no lock on ``file``: a stop can land inside its own read of the staged copy.
    SQLite says so in two ways: "database is locked", and "locking protocol" when it was setting up the WAL's index."""
    with closing(sqlite3.connect(file, timeout=0)) as conn:
        try:
            conn.execute("SELECT count(*) FROM messages").fetchone()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_PROTOCOL):
                raise
            return False
    return True


def _stopped_between(child: subprocess.Popen, staged: Path, whole: int, own: str) -> Path:
    """Stop ``child``, an export, after it copied the session's file into its staging tree and before it copies
    ``state.db`` anew; where the staged file is. The child runs in slices too short to get from the one to the
    other, and is looked at while stopped."""
    deadline = time.monotonic() + 120
    os.kill(child.pid, signal.SIGCONT)
    while not list(staged.glob("*/snapshots")) and child.poll() is None and time.monotonic() < deadline:
        pass  # no sleep: the export is stopped within one look of the first folder it stages
    while time.monotonic() < deadline:
        os.kill(child.pid, signal.SIGSTOP)
        _pid, status = os.waitpid(child.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status), f"the export ended before it was stopped: {status}"
        assert not list(staged.glob(f"*/{own}")), "the export copied state.db anew before it was stopped"
        found = list(staged.glob(f"*/snapshots/{_rel(Path())}"))
        if found and found[0].stat().st_size == whole and (found[0].parents[2] / "state.db").is_file() \
                and _unlocked(found[0]):
            return found[0]
        os.kill(child.pid, signal.SIGCONT)
        time.sleep(0.0005)  # without it a slow Mac stopped the child before it ran: no progress in 120 s
    raise AssertionError("the export never staged the session's file")


@pytest.mark.platforms("posix")
@pytest.mark.slow_test(240, reason="a second interpreter loads the CLI, and its export runs in slices")
def test_an_export_carries_the_staged_file_when_another_process_restores_and_heats_before_its_copy_of_state_db(
        home, tmp_path):
    """Reader L1, two processes and nothing patched. The export had staged the session's file with the turn; a
    restore and a new heat then left another heat's file at the place; the export folded THAT file into its fresh
    copy of ``state.db``, deleted the staged one by the session's name and reported success: an archive without
    the turn. The staged file is not the one that was folded, so it stays in the archive."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, ACKED)
    staging = tmp_path / "staging"
    staging.mkdir()
    child = subprocess.Popen([sys.executable, "-c", EXPORT, str(tmp_path / "export")], cwd=REPO,
                             env={**_child_env(), "TMPDIR": str(staging)})
    try:
        assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1]), "the export ended before it began"
        staged = _stopped_between(child, staging, session_file.path_for(home, "one").stat().st_size, ".snapshots.state")
        assert _file_texts(staged.parents[2]) == ["before the heat", ACKED]
        _another_heat(home, snapshot)
        persistence_assembly.close_all_stores()
    finally:
        os.kill(child.pid, signal.SIGCONT)
        assert child.wait(timeout=300) == 0
    with tarfile.open(tmp_path / "export.tar.gz") as archive:
        archive.extractall(tmp_path / "read", filter="data")
    assert _copy_texts(tmp_path / "read" / "snapshots" / "state.db") == (["before the heat"], [])
    assert _file_texts(tmp_path / "read" / "snapshots") == ["before the heat", ACKED]


def _after_the_copy_of_state_db(monkeypatch, change) -> None:
    """Run ``change`` once, right after the run copied ``state.db`` and folded the session's file into the copy."""
    copy, done = backup._snapshot_db, []

    def copy_then_change(src, dst):
        copied = copy(src, dst)
        if src.name == "state.db" and not done:
            done.append(change())
        return copied

    monkeypatch.setattr(backup, "_snapshot_db", copy_then_change)


COMMANDS = ["snapshot", "backup", "automatic backup", "pack"]


def _carried(command: str, home, tmp_path) -> Path:
    """Run ``command`` on ``home``; the folder its output's files of ``home`` lie in, as files."""
    out = tmp_path / "out"
    if command == "snapshot":
        snapshot = create_quick_snapshot(hermes_home=home)
        assert _rel(home) in _manifest(home, snapshot)["files"]
        return home / "state-snapshots" / snapshot
    if command == "pack":
        profile_transfer.stage_profile("snapshots", out)
        return out
    if command == "backup":
        _complete, archive = _backup(home, tmp_path)
    else:
        archive = zipfile.ZipFile(_write_full_zip_backup(tmp_path / "auto.zip", home))
    with archive:
        archive.extractall(out)
    return out


def _fixture_of(command: str) -> str:
    return "root" if "backup" in command else "home"


@pytest.mark.parametrize("command", COMMANDS)
def test_a_file_written_after_it_was_folded_into_the_copy_is_carried(command, request, tmp_path, monkeypatch):
    """Reader L1 with forced timing: the copy of ``state.db`` holds the file as it was fetched. The turn written to
    it since is in no copy when the file is left out by the session's name."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    _after_the_copy_of_state_db(monkeypatch, lambda: _written(home, "written since"))
    out = _carried(command, home, tmp_path)
    assert _copy_texts(out / "state.db") == (ALL, [])
    assert _file_texts(out) == [*ALL, "written since"]


@pytest.mark.parametrize("command", COMMANDS)
def test_another_heats_file_at_the_place_of_the_folded_one_is_carried(command, request, tmp_path, monkeypatch):
    """Reader L1 with forced timing: a restore and a new heat between the copy of ``state.db`` and the walk of
    ``sessions/`` leave another heat's file at the place. The copy does not hold THAT file."""
    home = request.getfixturevalue(_fixture_of(command))
    before = create_quick_snapshot(hermes_home=home)
    _heated(home, "in the file")
    _after_the_copy_of_state_db(monkeypatch, lambda: _another_heat(home, before))
    out = _carried(command, home, tmp_path)
    assert _copy_texts(out / "state.db") == (ALL, [])
    assert _file_texts(out) == ["before the heat"]


def _in_another_shard(home) -> str:
    """A copy of an earlier heat's file, with a turn of its own, hand-placed under the session's name in a shard
    that is not the session's (Prism 07be3c9ff224). Where, relative to the home."""
    place = session_file.path_for(home, "one")
    shard = next(name for name in ("00", "01") if name != place.parent.name)
    kept = home / "sessions" / shard / place.name
    kept.parent.mkdir(exist_ok=True)
    shutil.copyfile(place, kept)
    with closing(sqlite3.connect(kept)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('one', 'user', 'only in the other shard', 9.0, 'other')")
        conn.commit()
    return kept.relative_to(home).as_posix()


@pytest.mark.parametrize("command", [*COMMANDS, "export"])
def test_a_file_of_the_sessions_name_in_another_shard_is_carried(command, request, tmp_path):
    """Reader L2: only the file at the place the fold fetched from was folded. One of the same name in another
    shard was dropped by all five commands."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    rel = _in_another_shard(home)
    if command == "export":
        with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
            archive.extractall(tmp_path / "out", filter="data")
        out = tmp_path / "out" / "snapshots"
    else:
        monkey = pytest.MonkeyPatch()
        monkey.setattr(sys.modules[__name__], "_rel", lambda home: rel)  # the snapshot's manifest lists THIS file
        try:
            out = _carried(command, home, tmp_path)
        finally:
            monkey.undo()
    assert _copy_texts(out / "state.db") == (ALL, [])
    assert not (out / _rel(home)).exists()  # the file that was folded is left out
    with closing(sqlite3.connect(out / rel)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")][-1] == "only in the other shard"


def test_a_backup_that_could_not_write_its_copy_of_state_db_carries_the_session_file(root, tmp_path, monkeypatch, capsys):
    """Reader L3: the copy the file was folded into did not reach the archive, and the archive that was kept,
    said to be incomplete, lacked the file as well: the session's turns were in nothing that was written."""
    _heated(root, "in the file")
    write = backup._write_zip_file

    def refuse_state_db(zf, path, arcname):
        if arcname == "state.db":
            raise OSError(28, "No space left on device")
        write(zf, path, arcname)

    monkeypatch.setattr(backup, "_write_zip_file", refuse_state_db)
    complete, archive = _backup(root, tmp_path)
    assert complete is False and "state.db" not in archive.namelist()
    assert "Backup incomplete" in capsys.readouterr().out
    archive.extractall(tmp_path / "out")
    assert _file_texts(tmp_path / "out") == ALL


KILLED_IN_THE_FOLD = """
import os, signal, sys
from argparse import Namespace
from persistence.sqlite.admin import session_whole
from hermes_cli.backup import run_backup

session_whole._fold_each = lambda admin, named: os.kill(os.getpid(), signal.SIGKILL)
run_backup(Namespace(output=sys.argv[1], quick=False, label=None, keep=0))
"""


@pytest.mark.platforms("posix")
def test_the_staging_folder_of_a_backup_killed_during_the_fold_is_removed_by_the_next_backup(root, tmp_path):
    """Reader L4: the fold fetches the session files into the staging folder of the copy. A kill left them there,
    the next backup took the folder for somebody else's (it held more than a staged database) and it stayed for
    good, with a full copy of ``state.db``."""
    _heated(root, "in the file")
    out = tmp_path / "backups"
    out.mkdir()
    killed = subprocess.run([sys.executable, "-c", KILLED_IN_THE_FOLD, str(out / "first.zip")], cwd=REPO,
                            env=_child_env(), timeout=300)
    assert killed.returncode == -signal.SIGKILL
    (stage,) = (path.parent for path in out.glob(".hermes-backup-stage-*/snapshot.db"))
    assert (stage / _rel(Path())).is_file()
    assert _backup(root, out)[0] is True
    assert not list(out.glob(".hermes-backup-stage-*"))


def _export_read(home, tmp_path) -> Path:
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extractall(tmp_path / "read", filter="data")
    return tmp_path / "read" / "snapshots"


def test_an_export_carries_the_file_when_a_restore_from_before_the_heat_lands_before_its_fresh_copy(
        home, tmp_path, monkeypatch):
    """Prism 6e85d86f77a3: the staged ``state.db`` names the file, and the fresh copy, taken after a snapshot from
    before the heat was restored, names none. Nothing was folded, so the staged file stays in the archive."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "in the file")
    whole_store_copy, done = backup_restore.whole_store_copy, []

    def restore_first(*args):
        if not done:
            done.append(restore_quick_snapshot(snapshot, hermes_home=home))
            persistence_assembly.close_all_stores()
        return whole_store_copy(*args)

    monkeypatch.setattr(backup_restore, "whole_store_copy", restore_first)
    read = _export_read(home, tmp_path)
    assert done == [True] and _copy_texts(read / "state.db") == (["before the heat"], [])
    assert _file_texts(read) == ALL


@pytest.mark.platforms("posix")
def test_an_export_refuses_a_state_db_that_is_a_link_out_of_the_profile(home, tmp_path):
    """Prism 2632c3eee9c9: the archive would hold the link and the session files, and not the store."""
    _heated(home, "in the file")
    (home / "state.db").rename(home.parent / "chat-store.db")
    for side in ("-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)
    (home / "state.db").symlink_to(Path("..") / "chat-store.db")

    with pytest.raises(ValueError, match="is a symbolic link"):
        profiles.export_profile("snapshots", str(tmp_path / "export"))
    assert not list(tmp_path.glob("export*"))
