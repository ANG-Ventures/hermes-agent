"""scripts/persist_git_alternates.sh: borrowed objects stay readable under ``env -i``.

Main CI 47004351074 / 46476654249: the self-hosted checkout borrowed a squash
commit's tree from the host mirror through GIT_ALTERNATE_OBJECT_DIRECTORIES,
run_tests.sh dropped that variable with ``env -i``, and
test_kanban_lineage_reap's ``git archive HEAD`` failed "not a tree object".
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "persist_git_alternates.sh"
RUN_TESTS = REPO / "scripts" / "run_tests.sh"


def _git(env, *args, cwd=None):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          cwd=cwd, env=env, capture_output=True, text=True)


def _ok(env, *args, cwd=None):
    r = _git(env, *args, cwd=cwd)
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout.strip()


def _borrowed_checkout(tmp_path):
    """A shallow checkout whose HEAD tree exists only in a mirror alternate."""
    bare = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
            "GIT_CONFIG_NOSYSTEM": "1"}
    origin, mirror, work = tmp_path / "origin", tmp_path / "mirror", tmp_path / "work"
    _ok(bare, "init", "-q", "-b", "main", str(origin))
    (origin / "f").write_text("base\n")
    _ok(bare, "add", "f", cwd=origin)
    _ok(bare, "commit", "-qm", "base", cwd=origin)
    _ok(bare, "checkout", "-qb", "pr", cwd=origin)
    (origin / "g").write_text("pr\n")
    _ok(bare, "add", "g", cwd=origin)
    _ok(bare, "commit", "-qm", "pr", cwd=origin)
    # The mirror holds the PR head (and so its tree) but not the squash commit.
    _ok(bare, "clone", "-q", "--mirror", str(origin), str(mirror))
    _ok(bare, "checkout", "-q", "main", cwd=origin)
    _ok(bare, "merge", "-q", "--squash", "pr", cwd=origin)
    _ok(bare, "commit", "-qm", "squash", cwd=origin)
    squash = _ok(bare, "rev-parse", "main", cwd=origin)
    _ok(bare, "config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    _ok(bare, "init", "-q", str(work))
    _ok(bare, "remote", "add", "origin", f"file://{origin}", cwd=work)
    runner = {**bare, "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(mirror / "objects")}
    _ok(runner, "-c", f"core.alternateRefsCommand=git --git-dir={mirror} for-each-ref "
        "--format=%(objectname)", "fetch", "-q", "--depth=1", "origin",
        f"+{squash}:refs/remotes/origin/main", cwd=work)
    _ok(runner, "checkout", "-q", "-B", "main", "origin/main", cwd=work)
    return bare, runner, work, squash


def test_borrowed_tree_is_readable_after_persist(tmp_path):
    bare, runner, work, squash = _borrowed_checkout(tmp_path)
    # The failure path: commit local, tree only behind the dropped env var.
    assert _ok(bare, "merge-base", "HEAD", "origin/main", cwd=work) == squash
    before = _git(bare, "archive", "--format=tar", squash, cwd=work)
    assert before.returncode == 128 and "not a tree object" in before.stderr

    for _ in range(2):  # idempotent: a second run adds nothing
        r = subprocess.run(["bash", str(SCRIPT), str(work)], env=runner,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    alternates = (work / ".git" / "objects" / "info" / "alternates").read_text().splitlines()
    assert alternates == [runner["GIT_ALTERNATE_OBJECT_DIRECTORIES"]]

    after = _git(bare, "archive", "--format=tar", squash, cwd=work)
    assert after.returncode == 0, after.stderr


def test_noop_without_the_variable(tmp_path):
    bare = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    _ok(bare, "init", "-q", str(tmp_path / "r"))
    r = subprocess.run(["bash", str(SCRIPT), str(tmp_path / "r")], env=bare,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "r" / ".git" / "objects" / "info" / "alternates").exists()


def test_run_tests_persists_before_env_i():
    text = RUN_TESTS.read_text()
    call = text.index('persist_git_alternates.sh" "$REPO_ROOT"')
    assert call < text.index("exec env -i")
