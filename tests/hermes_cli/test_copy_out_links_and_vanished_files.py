"""Copy-out, the second reader of hermes-agent#2486 (card t_c5b50d03): an export of a home with no session in a
file reads nothing behind a linked ``sessions/``; a session's file that is gone after it was folded is not a fault.
A home that keeps sessions in files behind a link is refused: ``test_session_files_behind_a_link_are_refused.py``."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tarfile
import time
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import profiles
from hermes_cli.backup import create_quick_snapshot
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli.test_backup_session_file_identity import COMMANDS, _after_the_copy_of_state_db, _carried, _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _backup, _copy_texts, _heated, _plain, session_files_lab)

home, root = shared.home, shared.root  # fixtures: bound here, since an imported name that is also an argument reads as unused


@pytest.mark.platforms("posix")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a file of mode 0")
def test_an_export_of_a_home_with_no_session_file_reads_nothing_behind_a_linked_sessions_folder(monkeypatch, tmp_path):
    """Reader finding 2, a default home: the question "is a session's file staged" went through the link and
    copied every database in the folder it leads to; one it could not read ended an export that main writes."""
    plain = _plain(monkeypatch)
    other = tmp_path / "disk2" / "b1" / "other.db"
    other.parent.mkdir(parents=True)
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE notes (x)")
        conn.commit()
    other.chmod(0)
    shutil.rmtree(plain / "sessions", ignore_errors=True)
    (plain / "sessions").symlink_to(tmp_path / "disk2")
    try:
        with tarfile.open(profiles.export_profile("plain", str(tmp_path / "export"))) as archive:
            assert archive.getmember("plain/sessions").issym() and "plain/state.db" in archive.getnames()
    finally:
        other.chmod(0o600)


def _folded_and_swept(home) -> None:
    """What a second process does: fold the session back, and sweep its file once the grace is over."""
    persistence_assembly.close_all_stores()
    admin = AdminFile(home / "state.db", read_only=False)
    session_move.fold(admin, "one")
    session_move.sweep(admin, now=time.time() + 700)
    persistence_assembly.close_all_stores()
    assert not session_file.path_for(home, "one").exists()


@pytest.mark.parametrize("command", COMMANDS)
def test_a_file_that_is_gone_after_it_was_folded_into_the_copy_is_no_fault(command, request, tmp_path, monkeypatch):
    """Reader finding 3: the run folded the file into its copy of ``state.db``; the session was then folded in the
    home and its file swept. Nothing is left to carry, and the copy holds it: a pack and a full backup failed, and
    an automatic backup wrote nothing, where main succeeds."""
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    _after_the_copy_of_state_db(monkeypatch, lambda: _folded_and_swept(home))
    if command == "snapshot":
        out = home / "state-snapshots" / create_quick_snapshot(hermes_home=home)
    elif command == "backup":
        complete, archive = _backup(home, tmp_path)
        assert complete is True
        archive.extractall(out := tmp_path / "out")
    else:
        out = _carried(command, home, tmp_path)
    assert _copy_texts(out / "state.db") == (ALL, [])
    assert not list(out.glob("sessions/??/*.db"))