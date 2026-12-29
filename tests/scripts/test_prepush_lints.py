"""The pool's push hook entry (scripts/prepush-lints.py) with the real scripts/check on small repositories."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.scripts.test_code_health_cli import REPO, _add_engine, _commit, _env, _git, _init, _load_checker, _write

_KEY = "def same(task_id, other):\n    return task_id.lower() == other\n"
_BAD_SHEBANG = "#!/bin/" + "bash\n"  # split: the shebang guard reads this file too
_EXTRA = ("scripts/prepush-lints.py", "scripts/check_identifier_key_compare.py")


@pytest.fixture
def repo(tmp_path):
    """A branch checked out on a main that already carries one Bash-shebang finding (old.sh)."""
    path = _init(tmp_path / "repo")
    staged = _add_engine(path)
    for rel in _EXTRA:
        shutil.copy2(REPO / rel, path / rel)
    _write(path, {"scripts/identifier_key_compare_ledger.json": '{"sites": {}}\n', "old.sh": _BAD_SHEBANG + "[[ a ]]\n",
                  "hermes_cli/kanban_db.py": "X = 1\n"})
    _git(path, "add", "--all", "--", ".gitignore", "pyproject.toml", "ruff.toml", "old.sh", "hermes_cli", *staged)
    _git(path, "commit", "-q", "-m", "main")
    _git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(path, "checkout", "-q", "-b", "work")
    return path


def _push(repo: Path, sha: str, target: str = "refs/heads/work", **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in _env().items() if not k.startswith(("HERMES_", "PREPUSH_"))}
    return subprocess.run(
        [sys.executable, str(repo / "scripts/prepush-lints.py"), "origin", "https://example.invalid/r.git"], cwd=repo,
        input=f"refs/heads/work {sha} {target} {'0' * 40}\n", capture_output=True, text=True, encoding="utf-8",
        env={**base, "GIT_DIR": str(repo / ".git"), **env}, timeout=300, check=False)


def test_a_push_that_adds_a_finding_is_refused_with_the_guards_own_output(repo):
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    _write(repo, {"hermes_cli/kanban_new.py": "fixed in the work tree only\n"})
    done = _push(repo, sha)
    assert done.returncode == 1, done.stderr
    assert "hermes_cli/kanban_new.py:2" in done.stderr and "REFUSED refs/heads/work" in done.stderr


def test_a_finding_main_already_has_does_not_refuse_but_a_second_one_does(repo):
    sha = _commit(repo, {"old.sh": _BAD_SHEBANG + "# moved down\n[[ a ]]\n"})
    done = _push(repo, sha)
    assert done.returncode == 0, done.stderr
    assert "red before this push too" in done.stderr and "shebangs" in done.stderr
    done = _push(repo, _commit(repo, {"new.sh": _BAD_SHEBANG + "[[ a ]]\n"}))
    assert done.returncode == 1 and "new.sh" in done.stderr, done.stderr


def test_a_push_nothing_can_judge_goes_on(repo):
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    assert _push(repo, sha, target="refs/heads/main").returncode == 0
    assert _push(repo, "0" * 40).returncode == 0
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    done = _push(repo, sha)
    assert done.returncode == 0 and "not judged" in done.stderr, done.stderr


def test_the_off_switch_needs_a_reason_from_a_worker_and_records_it(repo):
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    assert _push(repo, sha, PREPUSH_LINTS="0").returncode == 0
    worker = {"PREPUSH_LINTS": "0", "HERMES_KANBAN_TASK": "t_0123abcd"}
    done = _push(repo, sha, **worker)
    assert done.returncode == 1 and "PREPUSH_LINTS_WHY" in done.stderr
    done = _push(repo, sha, PREPUSH_LINTS_WHY="the guard itself is broken on this host", **worker)
    ledger = (repo / ".git/prepush-lints-bypass.jsonl").read_text(encoding="utf-8")
    assert done.returncode == 0 and sha in ledger and "t_0123abcd" in ledger


def test_a_snapshot_answers_git_without_the_git_env():
    """slots-vocabulary-lint drops GIT_DIR and asks git about its root; it could not read any snapshot."""
    check = _load_checker()
    with check._tree_snapshot("HEAD") as (root, _):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        done = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=60, check=False)
        assert done.returncode == 0 and done.stdout == "", done.stdout[:500] + done.stderr
