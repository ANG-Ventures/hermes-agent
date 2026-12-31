"""The rule, in one place (card t_c5b50d03, the second read of hermes-agent#2486): no command that copies a home out
(a quick snapshot, a full backup, an automatic backup, a pack, a profile export) makes, changes or removes anything
under the home's ``sessions/`` folder. They read it. The folder is made read-only here, so a write would fail the run,
and what it holds is compared name by name afterwards. A home whose session files lie behind a link is refused before
anything is read through it: ``test_session_files_behind_a_link_are_refused.py``."""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import tarfile
from contextlib import closing, nullcontext

import pytest

import persistence_assembly
from hermes_cli import profile_transfer, profiles
from hermes_cli.backup import create_quick_snapshot
from persistence.core.errors import CopyNotWhole
from persistence.sqlite.admin import session_file, session_whole
from tests.hermes_cli import test_backup_session_files as shared
from tests.hermes_cli.test_backup_session_file_identity import _carried, _fixture_of
from tests.hermes_cli.test_backup_session_files import (  # noqa: F401 -- fixtures, the lab among them
    ALL, _copy_texts, _file_texts, _heated, _home_as_it_is, session_files_lab)

home, root = shared.home, shared.root  # fixtures: bound here, since an imported name that is also an argument reads as unused

pytestmark = pytest.mark.platforms("posix")
EVERY_COMMAND = ["snapshot", "backup", "automatic backup", "pack", "export"]


def _listing(folder) -> dict[str, tuple]:
    """Every entry under the folder the home's ``sessions`` is or leads to: what it is, and a file's bytes."""
    real, seen = folder.resolve(), {}
    for parent, folders, files in os.walk(real):
        for name in (*folders, *files):
            path = os.path.join(parent, name)
            info = os.lstat(path)
            seen[os.path.relpath(path, real)] = (stat.S_IFMT(info.st_mode), info.st_ino, open(path, "rb").read()
                                                 if stat.S_ISREG(info.st_mode) else b"")
    return seen


class _ReadOnly:
    """The folder and every folder under it, without the write bit: nothing can be made, renamed or removed there."""

    def __init__(self, folder) -> None:
        self.folders = [folder.resolve(), *(path for path in folder.resolve().rglob("*") if path.is_dir())]

    def __enter__(self) -> None:
        for path in self.folders:
            path.chmod(0o500)

    def __exit__(self, *exc) -> None:
        for path in self.folders:
            path.chmod(0o700)


def _run(command: str, home, tmp_path):
    """Run ``command`` on ``home``; the folder its copy of ``home`` lies in."""
    if command == "snapshot":
        return home / "state-snapshots" / create_quick_snapshot(hermes_home=home)
    if command != "export":
        return _carried(command, home, tmp_path)
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extractall(tmp_path / "read", filter="tar")
    return tmp_path / "read" / "snapshots"


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes a folder of mode 0500")
@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_no_copy_out_writes_or_deletes_under_the_homes_sessions_folder(command, request, tmp_path):
    home = request.getfixturevalue(_fixture_of(command))
    _heated(home, "in the file")
    # The session's file keeps a reader's lock file beside it, as under a running gateway: a read needs to make none.
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as gateway:
        gateway.execute("SELECT count(*) FROM messages").fetchone()
        before = _listing(home / "sessions")
        # The tree copy of an export or a pack takes a folder's mode with it, and they then fold in (a pack) or take
        # a file out of (an export) their own staged shard: of those only the listing is compared.
        try:
            with _ReadOnly(home / "sessions") if command not in ("export", "pack") else nullcontext():
                out = _run(command, home, tmp_path)
        finally:  # a copy of a folder takes its mode: pytest must be able to remove what the run wrote
            for parent, folders, _files in os.walk(tmp_path):
                for name in folders:
                    if not os.path.islink(path := os.path.join(parent, name)):
                        os.chmod(path, 0o700)
        assert _listing(home / "sessions") == before
    assert _copy_texts(out / "state.db") == (ALL, [])


def test_a_copy_is_not_made_whole_through_a_link_in_its_folder(home, tmp_path):
    """The fold itself: a ``sessions/`` or a shard beside the copy that is a link is not the copy's own folder."""
    _heated(home, "in the file")
    persistence_assembly.close_all_stores()
    for kind in ("sessions", "shard"):
        copy_dir, elsewhere = tmp_path / kind / "copy", tmp_path / kind / "elsewhere"
        copy_dir.mkdir(parents=True)
        elsewhere.mkdir()
        shutil.copyfile(home / "state.db", copy_dir / "state.db")
        shard = session_file.path_for(copy_dir, "one").parent
        if kind == "sessions":
            shard.parent.symlink_to(elsewhere)
        else:
            shard.parent.mkdir()
            shard.symlink_to(elsewhere)
        with pytest.raises(CopyNotWhole) as refused:
            session_whole.make_whole(copy_dir, session_whole.fetch_from(home))
        assert refused.value.reason == "staging" and list(elsewhere.iterdir()) == []
