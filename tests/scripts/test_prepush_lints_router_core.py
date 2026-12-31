"""The push hook runs the Router Core lints (.github/router-core/) on a copy of the changed files, in seconds."""

from __future__ import annotations

import json
import shutil
import sys

import pytest

from tests.scripts.test_code_health_cli import REPO, _add_engine, _commit, _git, _init, _load_checker, _sh, _write
from tests.scripts.test_prepush_lints import _push

_CORE = ".github/router-core"
_SPAWN = "import subprocess\n\n\ndef {}(host):\n    subprocess.run(['ssh', host, 'make'])\n"
_DISPATCH = "hermes_cli/kanban_db_dispatch.py"
_ROUTES = """def _dispatch_once_locked(conn, ready_rows):
    row_route = {r["id"]: _route_row(conn, r) for r in ready_rows}
    for row_index, row in enumerate(ready_rows):
        print(row_index, row_route[row["id"]])
"""
_DECIDER = "def f(load1, ncpu):\n    return load1 > 0.9 * ncpu\n"


def _allowlist(*paths: str) -> str:
    rows = [{"path": path, "scope": "go", "kind": "ssh", "count": 1, "reason": "test", "expires": "2099-01-01"} for path in paths]
    return json.dumps({"schema": 1, "sites": rows}, indent=2) + "\n"


def _main_is_here(repo):
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """A branch on a main with one allowlisted spawn (named.py), and one no row covers (red.py)."""
    path = _init(tmp_path / "repo")
    staged = _add_engine(path)
    shutil.copy2(REPO / "scripts/prepush-lints.py", path / "scripts/prepush-lints.py")
    shutil.copytree(REPO / _CORE, path / _CORE, ignore=shutil.ignore_patterns("__pycache__"))
    _write(path, {"fleet/spawn-allowlist.json": _allowlist("agent/named.py"), "agent/named.py": _SPAWN.format("go"),
                  "agent/red.py": _SPAWN.format("old"), _DISPATCH: _ROUTES,
                  "fleet/admission-decider-baseline.json": '{"scan": ["."], "library": [], "files": {}}\n'})
    _git(path, "add", "--all", "-f", "--", ".gitignore", "pyproject.toml", "ruff.toml", "hermes_cli", "fleet", _CORE, *staged)
    _git(path, "commit", "-q", "-m", "main")
    _main_is_here(path)
    _git(path, "checkout", "-q", "-b", "work")
    return path


@pytest.mark.parametrize(("files", "check", "said"), [
    ({"agent/new.py": _SPAWN.format("go")}, "spawn-site", "agent/new.py:5: go: ungated ssh spawn (1x)"),
    # the pull request that deletes a row, and does not touch the file it covered
    ({"fleet/spawn-allowlist.json": _allowlist()}, "spawn-site", "agent/named.py:5: go: ungated ssh spawn (1x)"),
    # a row whose site is gone
    ({"agent/named.py": "X = 1\n"}, "spawn-site", "agent/named.py: go ssh: allowlist row is stale"),
    # a second spawn beside the one main already has
    ({"agent/red.py": _SPAWN.format("old") + "    subprocess.run(['ssh', host, 'x'])\n"}, "spawn-site", "ungated ssh spawn (2x)"),
    ({_DISPATCH: _ROUTES.replace("    row_route =", "    if conn:\n        row_route =")}, "queue-loops", f"{_DISPATCH}:3: "),
    ({"scripts/decider.py": _DECIDER}, "admission-decider", "scripts/decider.py: 1 new host-load comparison(s)"),
    ({"scripts/decider.py": _DECIDER, "fleet/admission-decider-baseline.json":
      '{"scan": ["."], "library": [], "files": {"scripts/decider.py": 1}}\n'}, "admission-decider", "baseline row added (1)"),
    ({f"{_CORE}/lint-registry-parity.py": "X = 1\n"}, "router-core-pin", "FAIL lint-registry-parity.py"),
])
def test_a_push_that_adds_a_router_core_finding_is_refused(repo, files, check, said):
    done = _push(repo, _commit(repo, files))
    assert done.returncode == 1, done.stderr
    assert f"=== {check} ===" in done.stderr and said in done.stderr, done.stderr


def test_the_whole_tree_run_on_a_commit_reaches_the_scan(repo):
    """The self-test commits to a repo of its own; the snapshot's GIT_DIR must not answer for it."""
    sha = _commit(repo, {"agent/new.py": _SPAWN.format("go")})
    done = _sh(repo, sys.executable, "scripts/check", "--only", "spawn-site", "--commit", sha)
    assert done.returncode == 1 and "agent/new.py:5: go: ungated ssh spawn (1x)" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize(("name", "said"), [("lint-registry-parity.py", "FAIL lint-registry-parity.py"), ("PIN.json", "FAIL PIN.json")])
def test_a_push_that_deletes_a_pinned_file_is_refused(repo, name, said):
    _git(repo, "rm", "-q", f"{_CORE}/{name}")
    _git(repo, "commit", "-q", "-m", "delete")
    done = _push(repo, _git(repo, "rev-parse", "HEAD").strip())
    assert done.returncode == 1 and said in done.stderr, done.stderr


def test_mains_own_finding_does_not_refuse_a_push_that_moves_or_shrinks_it(repo):
    two = _SPAWN.format("old") + "    subprocess.run(['ssh', host, 'x'])\n"
    _commit(repo, {"agent/red.py": two})
    _main_is_here(repo)
    for text in ("# moved\n" + two, _SPAWN.format("old")):
        done = _push(repo, _commit(repo, {"agent/red.py": text}))
        assert done.returncode == 0 and "red before this push too" in done.stderr and "spawn-site" in done.stderr, done.stderr


def test_a_finding_in_a_file_the_push_does_not_touch_is_not_read(repo):
    done = _push(repo, _commit(repo, {"agent/clean.py": "X = 1\n"}))
    assert done.returncode == 0 and "nothing new red" in done.stderr and "red before" not in done.stderr, done.stderr


_WORKFLOW = "on: push\njobs:\n  box:\n    runs-on: ubuntu-latest\n    steps:\n      - run: bash {}\n"
_NO_CALLER = "no workflow or action under .github/ runs scripts/box/{}"


@pytest.fixture
def ci_repo(repo):
    """The same, plus two ci-job rows: run.sh, which a workflow runs, and inner.sh, which run.sh runs."""
    rows = json.loads(_allowlist("agent/named.py"))
    rows["sites"] += [{"path": f"scripts/box/{name}", "scope": "<top>", "kind": "docker-run", "count": 1, "class": "ci-job",
                       "reason": "a container of the box job"} for name in ("run.sh", "inner.sh")]
    _commit(repo, {"fleet/spawn-allowlist.json": json.dumps(rows, indent=2) + "\n",
                   "scripts/box/run.sh": "#!/usr/bin/env bash\ndocker run img\nbash scripts/box/inner.sh\n",
                   "scripts/box/inner.sh": "#!/usr/bin/env bash\ndocker run img\n",
                   ".github/workflows/box.yml": _WORKFLOW.format("scripts/box/run.sh")})
    _git(repo, "rm", "-q", "--cached", "agent/red.py")
    (repo / "agent/red.py").unlink()
    _git(repo, "commit", "-q", "-m", "clean")
    _main_is_here(repo)
    return repo


def test_an_unrelated_change_gets_the_whole_trees_verdict_on_ci_job_rows(ci_repo):
    _write(ci_repo, {"tests/test_other.py": "X = 1\n"})
    for scope in ("--changed", "--full"):
        done = _sh(ci_repo, sys.executable, "scripts/check", "--only", "spawn-site", scope)
        assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(("files", "orphans"), [
    ({".github/workflows/box.yml": _WORKFLOW.format("scripts/other.sh")}, ("run.sh", "inner.sh")),
    ({"scripts/box/run.sh": "#!/usr/bin/env bash\ndocker run img\n"}, ("inner.sh",)),
])
def test_a_push_that_removes_the_caller_of_a_ci_job_row_is_refused(ci_repo, files, orphans):
    done = _push(ci_repo, _commit(ci_repo, files))
    assert done.returncode == 1, done.stderr
    assert [name for name in ("run.sh", "inner.sh") if _NO_CALLER.format(name) in done.stderr] == list(orphans), done.stderr


@pytest.mark.parametrize(("check", "text"), [("admission-decider", _DECIDER), ("spawn-site", _SPAWN.format("old"))])
def test_a_ci_job_moved_beside_mains_own_finding_is_not_refused_for_it(ci_repo, check, text):
    _commit(ci_repo, {"scripts/ops/monitor.py": text})
    _main_is_here(ci_repo)
    moved = {name: (ci_repo / f"scripts/box/{name}").read_text(encoding="utf-8").replace("scripts/box", "scripts/ops")
             for name in ("run.sh", "inner.sh")}
    rows = (ci_repo / "fleet/spawn-allowlist.json").read_text(encoding="utf-8").replace("scripts/box", "scripts/ops")
    _git(ci_repo, "rm", "-q", "-r", "scripts/box")
    files = {**{f"scripts/ops/{name}": body for name, body in moved.items()}, "fleet/spawn-allowlist.json": rows,
             ".github/workflows/box.yml": _WORKFLOW.format("scripts/ops/run.sh")}
    done = _push(ci_repo, _commit(ci_repo, files))
    assert done.returncode == 0, done.stderr
    if check == "admission-decider":  # it reads no caller, so the monitor is not in its copy at all
        assert "red before" not in done.stderr, done.stderr
    done = _push(ci_repo, _commit(ci_repo, {"scripts/ops/new.py": text}))
    assert done.returncode == 1 and f"=== {check} ===" in done.stderr and "scripts/ops/new.py" in done.stderr, done.stderr


@pytest.mark.parametrize(("ignored", "code"), [(True, 0), (False, 1)])
def test_a_scratch_file_beside_a_ci_job_is_judged_only_when_git_would_add_it(ci_repo, ignored, code):
    (ci_repo / ".git/info").mkdir(exist_ok=True)
    (ci_repo / ".git/info/exclude").write_text("scratch.sh\n" if ignored else "", encoding="utf-8")
    _write(ci_repo, {"scripts/box/scratch.sh": "#!/usr/bin/env bash\nssh pool-x9 make\n", "tests/test_other.py": "X = 1\n"})
    done = _sh(ci_repo, sys.executable, "scripts/check", "--only", "spawn-site", "--changed")
    assert done.returncode == code and ("scripts/box/scratch.sh:2" in done.stdout) == (not ignored), done.stdout + done.stderr


def _baseline(files: dict[str, int]) -> str:
    return json.dumps({"scan": ["."], "library": [], "files": files}) + "\n"


def test_a_baseline_cleanup_is_not_refused_for_mains_own_finding(repo):
    ledger = "fleet/admission-decider-baseline.json"
    _commit(repo, {"scripts/a.py": _DECIDER, "scripts/old.py": _DECIDER, ledger: _baseline({"scripts/a.py": 1})})
    _main_is_here(repo)
    clean = {"scripts/a.py": "X = 1\n", ledger: _baseline({})}
    done = _push(repo, _commit(repo, clean))
    assert done.returncode == 0 and "red before this push too" in done.stderr and "admission-decider" in done.stderr, done.stderr
    done = _push(repo, _commit(repo, {**clean, "scripts/new.py": _DECIDER}))
    assert done.returncode == 1 and "scripts/new.py: 1 new" in done.stderr, done.stderr


def test_a_deleted_row_whose_path_is_escaped_in_the_ledger_is_judged(repo):
    _commit(repo, {"fleet/spawn-allowlist.json": _allowlist("agent/named.py", "agent/caf\u00e9.py"),
                   "agent/caf\u00e9.py": _SPAWN.format("go")})
    assert "\\u00e9" in (repo / "fleet/spawn-allowlist.json").read_text(encoding="utf-8")
    _main_is_here(repo)
    done = _push(repo, _commit(repo, {"fleet/spawn-allowlist.json": _allowlist("agent/named.py")}))
    assert done.returncode == 1 and "agent/caf\u00e9.py:5: go: ungated ssh spawn (1x)" in done.stderr, done.stderr


@pytest.mark.platforms("posix")
def test_a_backslash_in_a_file_name_does_not_climb_out_of_the_slice(repo):
    check = _load_checker()
    (repo.parent / "sentinel.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "..\\sentinel.py").write_text("X = 2\n", encoding="utf-8")
    changed = check._changed_paths("HEAD", None, repo, None)
    assert changed == ["..\\sentinel.py"]
    cut = check._slice([*changed, "../sentinel.py", str(repo.parent / "sentinel.py")], "HEAD", repo)
    assert "..\\sentinel.py" in cut and not [rel for rel in cut if "sentinel" in rel and rel != "..\\sentinel.py"]


def test_the_hook_judges_the_merge_base_on_a_slice_for_exactly_the_checks_that_are_sliced():
    from tests.scripts.prepush_walk import _hook
    rows = _load_checker()._CI_ELSEWHERE
    assert _hook()._SLICED == {name: step.sliced_unless for name, step in rows.items() if step.sliced_unless is not None}
