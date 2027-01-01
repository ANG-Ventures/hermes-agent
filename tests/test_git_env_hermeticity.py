"""A test's ``git -C <scratch>`` must not reach the repository an inherited GIT_DIR names.

``-C`` changes the directory, not the repository: run from a git hook, the backup keep-host fixture
committed into the caller's repository and replaced its staged edit.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COMMITTING_TEST = (
    "tests/hermes_cli/backup_keep_host/test_routines.py::"
    "test_an_import_job_whose_definition_is_only_in_git_says_how_to_get_it_back"
)


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("names", [("GIT_DIR",), ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")], ids=["dir", "all"])
def test_a_test_that_commits_leaves_the_callers_repository_alone(tmp_path, names):
    caller = tmp_path / "caller"
    jobs = caller / "cron" / "jobs.json"
    jobs.parent.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(caller), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True)

    git("init", "-q")
    jobs.write_text("committed")
    git("add", "-f", "cron/jobs.json")
    git("commit", "-qm", "first")
    jobs.write_text("staged only")
    git("add", "-f", "cron/jobs.json")
    jobs.write_text("committed")
    before = _files(caller)

    values = {"GIT_DIR": caller / ".git", "GIT_WORK_TREE": caller, "GIT_INDEX_FILE": caller / ".git" / "index"}
    env = {**os.environ, **{name: str(values[name]) for name in names}}
    env.pop("PYTEST_ADDOPTS", None)
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", COMMITTING_TEST],
                          cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=300)

    after = _files(caller)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    assert not changed, f"the caller's repository changed: {changed}"
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
