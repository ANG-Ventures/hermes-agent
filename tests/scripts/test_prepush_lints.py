"""The pool's push hook entry (scripts/prepush-lints.py) with the real scripts/check on small repositories."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.scripts.test_code_health_cli import REPO, _add_engine, _commit, _env, _git, _init, _load_checker, _write

_TMP = tempfile.gettempdir()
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


def _push(repo: Path, sha: str, target: str = "refs/heads/work", then: str = "", **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in _env().items() if not k.startswith(("HERMES_", "PREPUSH_"))}
    return subprocess.run(
        [sys.executable, str(repo / "scripts/prepush-lints.py"), "origin", "https://example.invalid/r.git"], cwd=repo,
        input=f"refs/heads/work {sha} {target} {'0' * 40}\n{then}", capture_output=True, text=True, encoding="utf-8",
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


@pytest.mark.parametrize("stale", ["raise SystemExit('unrecognized arguments: --blocking')\n", "raise SystemExit(0)\n"])
def test_the_pushed_commits_own_checker_judges_it_whatever_the_work_tree_holds(repo, stale):
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    _write(repo, {"scripts/check": stale, "scripts/code_health/gitio.py": "raise RuntimeError('work tree engine')\n"})
    done = _push(repo, sha)
    assert done.returncode == 1 and "hermes_cli/kanban_new.py:2" in done.stderr, done.stderr
    assert _git(repo, "status", "--porcelain", "--", "hermes_cli") == ""


def test_a_finding_in_another_numbered_file_is_not_the_inherited_one(repo):
    _git(repo, "mv", "old.sh", "case1.sh")
    _git(repo, "commit", "-q", "-m", "main has case1.sh")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    done = _push(repo, _commit(repo, {"case1.sh": "[[ a ]]\n", "case2.sh": _BAD_SHEBANG + "[[ a ]]\n"}))
    assert done.returncode == 1 and "case2.sh" in done.stderr, done.stderr


@pytest.mark.parametrize(("head", "base", "new"), [
    ("tests/test_case2.py:27:5: E402 late", "tests/test_case1.py:12:5: E402 late", True),
    ("a.py:27: E402 late", "a.py:27: E401 late", True),
    ("FAIL a.py:3 literal ('10.0.0.5:8080')", "FAIL a.py:3 literal ('10.0.0.6:8080')", True),
    ("a.py:27:5: E402 late", "a.py:9:12: E402 late", False),
    ("check: 1 violation(s)", "check: 12 violation(s)", False),
    ("27 | import os", "9 | import os", False),
    ("x (bound at line 27 to a value)", "x (bound at line 9 to a value)", False),
    # one line per file: what counts is how far it is over its allowance
    ("FAIL a.py: 11 slots token(s), baseline 9: a", "FAIL a.py: 10 slots token(s), baseline 9: a", True),
    ("FAIL a.py: 10 slots token(s), baseline 9: a", "FAIL a.py: 12 slots token(s), baseline 9: a", False),
    ("FAIL a.py: 10 slots token(s), baseline 8: a", "FAIL a.py: 10 slots token(s), baseline 9: a", True),
    ("FAIL baseline a.py: 6 > base 3: b", "FAIL baseline a.py: 5 > base 3: b", True),
    ("core: a.py (3, baseline 1)", "core: a.py (2, baseline 1)", True),
    ("board: a.py::f: write x5 > allowed 3 (w)", "board: a.py::f: write x4 > allowed 3 (w)", True),
    ("board: a.py::f: write x4 > allowed 3 (w)", "board: a.py::f: write x5 > allowed 3 (w)", False),
    ("a.py: 4 hit(s), baseline allows 2: new", "a.py: 3 hit(s), baseline allows 2: new", True),
    ("a.py:3,9: f: 3 ungated ssh spawns > allowlisted 1 (a NEW site)", "a.py:3: f: 2 ungated ssh spawns > allowlisted 1 (a NEW site)", True),
    ("a.py:3: f: 2 ungated ssh spawns > allowlisted 1 (a NEW site)", "a.py:3,9: f: 3 ungated ssh spawns > allowlisted 1 (a NEW site)", False),
    ("a.py:3,9: f: ungated ssh spawn (2x) not via x", "a.py:3: f: ungated ssh spawn (1x) not via x", True),
    ("a.py:3: f: ungated ssh spawn (1x) not via x", "a.py:4,9: f: ungated ssh spawn (2x) not via x", False),
    ("  a.py: 3 new host-load comparison(s), not in the baseline", "  a.py: 2 new host-load comparison(s), not in the baseline", True),
    # a row above what its file has: further off is new, nearer is not
    ("  a.py: 1 host-load comparisons, baseline 3 (lower it)", "  a.py: 2 host-load comparisons, baseline 3 (lower it)", True),
    ("  a.py: 2 host-load comparisons, baseline 3 (lower it)", "  a.py: 1 host-load comparisons, baseline 3 (lower it)", False),
    ("a.py: f ssh: row is stale (count 3, 1 ungated now): x", "a.py: f ssh: row is stale (count 3, 2 ungated now): x", True),
    ("a.py: f ssh: row is stale (count 3, 2 ungated now): x", "a.py: f ssh: row is stale (count 3, 1 ungated now): x", False),
    # the random names a self-test makes are not the finding
    (f"FAIL {_TMP}/lint-ab12cd34/x.sh: denied", f"FAIL {_TMP}/lint-zz98yy76/x.sh: denied", False),
    (f"FAIL {_TMP}/hermes-check-slice-ab12/a.py: x", f"FAIL {_TMP}/hermes-check-slice-zz98/b.py: x", True),
    (f"FAIL '/private{_TMP}/lint-ab12cd34/x.sh': denied", f"FAIL '/private{_TMP}/lint-zz98yy76/x.sh': denied", False),
    # a directory of the repository with the temp directory's name is not the temp directory
    (f"  scripts{_TMP}/new.py: 1 new host-load comparison(s)", f"  scripts{_TMP}/old.py: 1 new host-load comparison(s)", True),
    ("  scripts/tmp/new.py: 1 new host-load comparison(s)", "  scripts/tmp/old.py: 1 new host-load comparison(s)", True),
    # advice a cleanup sets off is not a finding
    ("FAIL b.py: x\nnote: a.py: 2 < baseline 3; lower the row", "FAIL b.py: x", False),
    ("b.py:1: x\nadvisory: a.py: baseline says 3, now 2: shrink", "b.py:1: x", False),
    ("advisory \u2014 _BASELINE is stale:\n  a.py: 1 path(s) left, _BASELINE says 2\nb.py:1: x", "b.py:9: x", False),
    ("advisory \u2014 _BASELINE is stale:\n  a.py: 1 path(s) left, _BASELINE says 2\nc.py:1: x", "b.py:9: x", True),
    ("FAIL a.yml: listens to 5 upstream workflows (max 3)", "FAIL a.yml: listens to 4 upstream workflows (max 3)", True),
    ("FAIL a.yml: listens to 4 upstream workflows (max 3)", "FAIL a.yml: listens to 5 upstream workflows (max 3)", False),
])
def test_only_positions_and_counts_are_ignored_against_the_merge_base(head, base, new):
    spec = importlib.util.spec_from_file_location("_prepush_lints", REPO / "scripts/prepush-lints.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.added({"guard": head.splitlines()}, {"guard": base.splitlines()}) == (["guard"] if new else [])


def test_an_inherited_ruff_finding_does_not_refuse_when_the_push_changes_the_line_beside_it(repo):
    """The pushed commit's run reads the changed files, the merge-base's the whole tree: one error against two."""
    bad = "X = 1\nopen('x')\n"
    _commit(repo, {"one.py": bad, "two.py": bad})
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    done = _push(repo, _commit(repo, {"one.py": bad.replace("1", "2")}))
    assert done.returncode == 0 and "red before this push too" in done.stderr and "ruff" in done.stderr, done.stderr
    done = _push(repo, _commit(repo, {"three.py": bad}))
    assert done.returncode == 1 and "three.py:2" in done.stderr, done.stderr


def test_a_push_nothing_can_judge_goes_on(repo):
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    assert _push(repo, sha, target="refs/heads/main").returncode == 0
    assert _push(repo, "0" * 40).returncode == 0
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    done = _push(repo, sha)
    assert done.returncode == 0 and "not judged" in done.stderr, done.stderr


_STUB = '# "--blocking"\n'  # the flag the hook looks for in the pushed scripts/check


@pytest.mark.parametrize(("files", "env", "why"), [
    ({"scripts/check": _STUB + "raise RuntimeError('boom')\n"}, {}, "scripts/check exited 1 (RuntimeError: boom)"),
    ({"scripts/check": _STUB + "import time\ntime.sleep(60)\n"}, {}, "over the 2 s limit"),
    ({"scripts/check_identifier_key_compare.py": "raise RuntimeError('boom')\n"}, {}, "itself crashed: identifier-key"),
    ({"scripts/check": _STUB + "import sys\nif '--full' in sys.argv:\n    raise RuntimeError('boom')\n"
                               "raise SystemExit('=== ruff (failed) ===\\na.py:1: x')\n"}, {}, "exited 1 at the merge-base"),
    ({}, {"PATH": "/nonexistent"}, "the push not judged (FileNotFoundError"),
    ({}, {"main": "gone"}, "no merge-base with origin/main"),
], ids=["check-crashes", "check-times-out", "a-guard-crashes", "check-crashes-at-the-merge-base",
        "the-hook-crashes", "no-merge-base"])
def test_a_check_that_cannot_run_lets_the_push_go_with_one_line(repo, files, env, why):
    hook = repo / "scripts/prepush-lints.py"
    if "over the 2 s" in why:
        hook.write_text(hook.read_text(encoding="utf-8").replace("TIME_LIMIT_S = 240", "TIME_LIMIT_S = 2"), encoding="utf-8")
    sha = _commit(repo, {"hermes_cli/kanban_new.py": _KEY, **files})
    if env.get("main") == "gone":
        _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    done = _push(repo, sha, **{key: value for key, value in env.items() if key != "main"})
    assert done.returncode == 0 and why in done.stderr, done.stderr
    assert len(done.stderr.splitlines()) == 1 and "CI judges it" in done.stderr, done.stderr


def test_a_refused_branch_stays_refused_when_the_next_one_cannot_be_judged(repo):
    bad = _commit(repo, {"hermes_cli/kanban_new.py": _KEY})
    broken = _commit(repo, {"scripts/check": _STUB + "raise RuntimeError('boom')\n"})
    done = _push(repo, bad, then=f"refs/heads/next {broken} refs/heads/next {'0' * 40}\n")
    assert done.returncode == 1 and "refs/heads/next not judged" in done.stderr, done.stderr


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
