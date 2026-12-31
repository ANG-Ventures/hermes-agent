"""The clone of the pre-push lint walk, and that the walk's files cover every check (tests/scripts/prepush_walk.py)."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.scripts import prepush_walk
from tests.scripts.prepush_walk import _Clone, _git_env


def test_every_blocking_check_is_walked_by_one_file():
    walked = {path.stem: importlib.import_module(f"tests.scripts.{path.stem}").PART
              for path in Path(__file__).parent.glob("test_prepush_lints_walk_*.py")}
    assert walked == {f"test_prepush_lints_walk_{part}": part for part in range(prepush_walk.PARTS)}
    dealt = [name for part in walked.values() for name in prepush_walk.part_checks(part)]
    assert sorted(dealt) == sorted(prepush_walk.BLOCKING)


@pytest.mark.parametrize("flag", [None, "--assume-unchanged", "--skip-worktree"])
def test_the_clone_holds_what_add_u_takes_from_the_checkout(flag, tmp_path):
    """The shortcut through the checkout's index against `add -u` on HEAD alone, which reads every file."""
    source = tmp_path / "source"
    odd = os.fsdecode(b"odd-\xff.txt") if sys.platform == "linux" else "odd.txt"  # macOS takes UTF-8 names only
    names = (" first.txt", "HEAD", "gone.txt", "gone-staged.txt", "kept.txt", odd, "racy.txt", "staged.txt", "twice.txt")
    (source / "dir").mkdir(parents=True)
    for name in (*names, "dir/x.txt"):
        (source / name).write_bytes(b"old\n")
    os.utime(source / "racy.txt", (1_700_000_000, 1_700_000_000))

    def git(*args, **env):
        return subprocess.run(["git", *args], cwd=source, env={**_git_env(), **env}, capture_output=True, timeout=60,
                              check=True).stdout

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    for name in ("staged.txt", "twice.txt", "new.txt"):
        (source / name).write_bytes(b"staged\n")
    git("add", "staged.txt", "twice.txt", "new.txt")
    git("rm", "-q", "gone-staged.txt")
    if flag:
        git("update-index", flag, " first.txt", "gone.txt")
    for name in (" first.txt", "HEAD", odd, "twice.txt"):
        (source / name).write_bytes(b"edited\n")
    (source / "gone.txt").unlink()
    (source / "dir").rename(source / "real")
    (source / "dir").symlink_to("real")
    # Same size, same mtime, and an index no newer than the file: only its content tells.
    (source / "racy.txt").write_bytes(b"new\n")
    for path in (source / "racy.txt", source / ".git/index"):
        os.utime(path, (1_700_000_000, 1_700_000_000))
    index = (source / ".git/index").read_bytes()

    built = _Clone(tmp_path / "clone", source)

    oracle = {"GIT_INDEX_FILE": str(tmp_path / "oracle-index")}
    git("read-tree", "HEAD", **oracle)
    git("add", "-u", **oracle)
    want = git("write-tree", **oracle).decode().strip()
    held, taken = (built.git("ls-tree", "-r", "-z", tree, raw=True).split(b"\0") for tree in (built.tree, want))
    assert held == taken
    assert (source / ".git/index").read_bytes() == index
