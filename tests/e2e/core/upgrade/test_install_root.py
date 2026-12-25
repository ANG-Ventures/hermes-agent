"""``_install_helpers.install_root``: where an install goes, and whose leftovers it removes.

No install and no sandbox here: a small temp dir and the disk are played by two directories."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
from collections import namedtuple
from pathlib import Path

import pytest

from tests.e2e.core.upgrade import _install_helpers as I

pytestmark = pytest.mark.platforms("linux")

GB = 1024 ** 3
_Usage = namedtuple("_Usage", "total used free")
_HOLD_A_ROOT = """
import sys, types
from tests.e2e.core.upgrade import _install_helpers as I
I.shutil.disk_usage = lambda path: types.SimpleNamespace(free=99 << 30)
with I.install_root("xx") as root:
    print(root, flush=True)
    sys.stdin.read()
"""


@pytest.fixture()
def disk(tmp_path, monkeypatch):
    """The disk directory, next to a ``TMPDIR`` with 7 GB free; ``free`` sets what each has."""
    free = {"ram": 7 * GB, "disk": 100 * GB}
    for name in free:
        (tmp_path / name).mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "ram"))
    monkeypatch.setattr(I, "DISK_TMP", str(tmp_path / "disk"), raising=False)
    monkeypatch.setattr(I.shutil, "disk_usage", lambda path: _Usage(0, 0, free[Path(path).name]))
    monkeypatch.delenv("HERMES_E2E_KEEP_ROOT", raising=False)
    return tmp_path / "disk", free


@contextlib.contextmanager
def _other_run(where: Path):
    """Another pytest process inside ``install_root``, its root under ``where``: (process, root)."""
    env = {**os.environ, "TMPDIR": str(where), "PYTHONPATH": str(I.H.WORKTREE)}
    with subprocess.Popen([sys.executable, "-c", _HOLD_A_ROOT], env=env, cwd=I.H.WORKTREE, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            yield proc, Path(proc.stdout.readline().strip())
        finally:
            proc.kill()


@pytest.mark.parametrize("disk_gb, where", [(1, "ram"), (100, "disk")])
def test_the_disk_is_used_only_when_it_has_more_room(disk, disk_gb, where):
    disk[1]["disk"] = disk_gb * GB
    with I.install_root("xx") as root:
        assert root.parent.name == where
    assert not root.exists()


def test_a_killed_runs_root_goes_at_once_and_a_running_ones_stays(disk):
    with _other_run(disk[0]) as (dead, dead_root), _other_run(disk[0]) as (_live, live_root):
        assert dead_root.parent == live_root.parent == disk[0]
        dead.kill()
        dead.wait()
        assert dead_root.is_dir()
        with I.install_root("xx"):
            assert not dead_root.exists(), "a killed run's install waits for nobody"
            assert live_root.is_dir(), "the sweep took the root of a run that is still going"


def test_a_kept_root_and_a_strangers_directory_are_never_swept(disk, monkeypatch):
    monkeypatch.setenv("HERMES_E2E_KEEP_ROOT", "1")
    with I.install_root("xx") as kept:
        pass
    monkeypatch.delenv("HERMES_E2E_KEEP_ROOT")
    stranger = disk[0] / "ve-something-else"
    stranger.mkdir()
    for old in (kept, stranger):
        os.utime(old, (0, 0))
    with I.install_root("xx"):
        assert kept.is_dir() and stranger.is_dir()
