"""canary-lane + parity-pr-check contracts (t_f34a6e21).

The lane's job is that a registered fork-feature nodeid which is skipped, renamed, deleted or
red turns the lane RED, while one that runs and holds keeps it green. The parity-pr-check's job is
that a repair commit on a sync branch cannot land without a registry entry naming its test.
Both are driven against a throwaway repo so nothing depends on the live registry's contents.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.hermes_parity import canary_lane, cli, parity_pr_check
from tests.ci import _gha_expr as gha

REPO_ROOT = Path(__file__).resolve().parents[2]

CANARY_SRC = '''
import sys
import pytest

def test_holds():
    assert True

@pytest.mark.skipif(sys.platform != "nonexistent-os", reason="only on nonexistent-os")
def test_skipped_here():
    assert True

def test_red():
    assert False, "the fork behavior is gone"

@pytest.mark.xfail(strict=True, reason="FINDING: declared")
def test_declared_xfail():
    assert False

@pytest.mark.parametrize("n", [1, 2])
def test_param(n):
    assert n
'''


LANE_01 = "docs/sync/review/canary-lanes-20261222/lane-01.json"
REGISTRY = "docs/sync/fork-features.json"
DIR_TEST = "tests/fork_canaries/test_dir.py::test_d"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _lane_repo(tmp_path: Path, tests: list[str]) -> Path:
    repo = tmp_path / "lane"
    (repo / "tests").mkdir(parents=True)
    (repo / "docs/sync").mkdir(parents=True)
    (repo / "tests/test_canary_x.py").write_text(CANARY_SRC, encoding="utf-8")
    # the plugin is loaded by module path from the repo under test; reuse this tree's copy
    (repo / "scripts").symlink_to(REPO_ROOT / "scripts", target_is_directory=True)
    (repo / "docs/sync/fork-features.json").write_text(json.dumps([{
        "feature": "x", "tests": tests, "paths": ["tests/test_canary_x.py"], "why": "", "lifecycle": "fork-permanent",
    }]), encoding="utf-8")
    _allow(repo, "")
    (repo / "tests/fork_canaries").mkdir()
    (repo / "tests/fork_canaries/test_dir.py").write_text("def test_d():\n    assert True\n", encoding="utf-8")
    _lane(repo, ["tests/fork_canaries/test_dir.py::test_d"])
    return repo


def _allow(repo: Path, text: str) -> None:
    (repo / canary_lane.SKIP_ALLOW).write_text(text, encoding="utf-8")


def _lane(repo: Path, nodeids: list) -> None:
    path = repo / "docs/sync/review/canary-lanes-20261222/lane-01.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"id": "A", "feature": "a", "nodeids": nodeids}]), encoding="utf-8")
    (repo / canary_lane.MANIFEST_LIST).write_text(f"# why\n{LANE_01}\n", encoding="utf-8")


def _run(repo: Path) -> canary_lane.LaneResult:
    return canary_lane.run_lane(repo, python=sys.executable, ptb_python=None, jobs=1, timeout_s=120)


def test_passing_and_strict_xfail_nodeids_are_covered(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds", f"{f}::test_declared_xfail", f"{f}::test_param"])
    result = _run(repo)
    assert result.ok, result.failures
    assert result.executed[f"{f}::test_holds"] == "passed"
    assert result.executed[f"{f}::test_declared_xfail"] == "xfailed"
    # a parametrized base nodeid expands to every case, each counted as executed
    assert {f"{f}::test_param[1]", f"{f}::test_param[2]"} <= set(result.executed)


def test_skip_on_this_platform_is_red_not_covered(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds", f"{f}::test_skipped_here"])
    result = _run(repo)
    assert not result.ok
    assert any(line.startswith(f"SKIPPED {f}::test_skipped_here") and canary_lane.SKIP_ALLOW in line for line in result.failures)
    assert f"{f}::test_skipped_here" not in result.executed


def test_skipped_member_of_a_running_file_registration_is_red_until_the_allow_list_names_it(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f])
    (repo / f).write_text(CANARY_SRC.replace("def test_red():\n    assert False", "def test_red():\n    assert True"),
                          encoding="utf-8")
    result = _run(repo)
    assert result.failed_ids == {f"{f}::test_skipped_here"}
    _allow(repo, f"# why\n{f}::test_skipped_here | fleet-host | only runs there\n")
    result = _run(repo)
    assert result.ok, result.failures
    assert result.skipped_allowed == {f"{f}::test_skipped_here": "only runs there"}


def test_allow_entry_does_not_excuse_a_skip_on_the_platform_it_names(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_skipped_here"])
    here = {v: k for k, v in canary_lane._OS_NAMES.items()}[sys.platform]
    _allow(repo, f"{f}::test_skipped_here | {here} | wrong\n")
    assert _run(repo).failed_ids == {f"{f}::test_skipped_here"}


HERE = {v: k for k, v in canary_lane._OS_NAMES.items()}.get(sys.platform, "linux")


def test_only_platform_runs_exactly_that_platforms_entries_and_a_skip_is_red(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f])
    _allow(repo, f"{f}::test_param[1] | {HERE} | a\n{f}::test_holds | fleet-host | b\n{f}::test_red | sqlite-wal | x | c\n")
    result = canary_lane.run_platforms(repo, [HERE], python=sys.executable)
    assert result.ok and set(result.executed) == {f"{f}::test_param[1]"}, result.failures
    result = canary_lane.run_platforms(repo, [HERE, "fleet-host"], python=sys.executable)
    assert result.ok and set(result.executed) == {f"{f}::test_param[1]", f"{f}::test_holds"}, result.failures
    assert list(result.executed) == [f"{f}::test_holds", f"{f}::test_param[1]"]   # the file's order, not the list's
    _allow(repo, f"{f}::test_skipped_here | fleet-host | b\n")
    result = canary_lane.run_platforms(repo, ["fleet-host"], python=sys.executable)
    assert result.failed_ids == {f"{f}::test_skipped_here"} and not result.skipped_allowed


def test_only_platform_is_red_on_another_system_and_without_an_entry(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    other = "windows" if HERE != "windows" else "linux"
    _allow(repo, f"tests/test_canary_x.py::test_holds | {other} | a\n")
    assert canary_lane.run_platforms(repo, [other], python=sys.executable).failed_ids == {other}
    assert canary_lane.run_platforms(repo, ["fleet-host"], python=sys.executable).failed_ids == {"fleet-host"}


def test_home_checkout_gives_committed_files_the_pinned_vendored_ones_and_a_throwaway_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    lib = home / "scripts/lib"
    lib.mkdir(parents=True)
    _git(home, "init", "-q")
    names = ["operator_ci_wait.py", "pr_intent.py", *canary_lane.PINNED_HOME_VARS.values()]
    for text in ("pinned", "head"):
        for name in names:
            (lib / name).write_text(text, encoding="utf-8")
        _git(home, "add", ".")
        _git(home, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", text)
    (lib / "pr_intent.py").write_text("uncommitted", encoding="utf-8")
    pin = _git(home, "rev-parse", "HEAD~1")
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py"])
    vendored = repo / canary_lane.VENDORED
    vendored.parent.mkdir(parents=True)
    vendored.write_text(json.dumps({"files": {
        name: {"source_ref": pin, "source_path": f"scripts/lib/{name}"} for name in canary_lane.PINNED_HOME_VARS.values()}}),
        encoding="utf-8")
    (repo / "tests/test_canary_x.py").write_text(f"""
import os
from pathlib import Path

def test_env():
    read = lambda var, *sub: Path(os.environ[var], *sub).read_text()
    assert [read(v) for v in {list(canary_lane.PINNED_HOME_VARS)}] == ["pinned"] * 3
    assert read("PR_INTENT_LIB") == read("OPERATOR_CI_WAIT_PY") == "head"
    assert read("FAILURE_HOME_REPO", "scripts/lib/pr_intent.py") == read("BOOMERANG_HOME_CHECKOUT", "scripts/lib/pr_intent.py") == "head"
    assert Path.home() != Path({str(tmp_path / "me")!r}) and not list(Path.home().iterdir())
""", encoding="utf-8")
    _allow(repo, "tests/test_canary_x.py::test_env | fleet-host | a\n")
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "lane")
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    argv = ["canary-lane", "--worktree", str(repo), "--python", sys.executable, "--only-platform", "fleet-host"]
    assert cli.main([*argv, "--home-checkout", str(home)]) == 0
    assert cli.main(argv) == 1                                            # no checkout: the test cannot pass
    assert cli.main([*argv, "--home-checkout", str(tmp_path / "no")]) == 1


def test_load_dependent_entry_excuses_a_skip_and_no_failure(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_skipped_here", f"{f}::test_red"])
    _allow(repo, f"{f}::test_skipped_here | load-dependent | busy\n{f}::test_red | load-dependent | busy\n")
    result = _run(repo)
    assert result.failed_ids == {f"{f}::test_red"} and set(result.skipped_allowed) == {f"{f}::test_skipped_here"}


def test_allowed_module_level_skip_is_green_and_an_unlisted_one_is_red(tmp_path):
    # Prism dfa607475e20: pytest exits 4 when the skip leaves the id nowhere to be found
    node = "tests/test_mod.py::test_a"
    repo = _lane_repo(tmp_path, [node])
    (repo / "tests/test_mod.py").write_text(
        "import pytest\npytest.skip('x', allow_module_level=True)\ndef test_a():\n    pass\n", encoding="utf-8")
    assert node in _run(repo).failed_ids
    _allow(repo, f"{node} | fleet-host | y\n")
    result = _run(repo)
    assert result.ok, result.failures
    assert node in result.skipped_allowed
    # a whole-file registration hides which tests the skip took away, so no entry can excuse it
    _registry(repo, [{"feature": "x", "tests": ["tests/test_mod.py"]}])
    assert "tests/test_mod.py" in _run(repo).failed_ids


def test_a_usage_error_beside_an_allowed_module_level_skip_is_red(tmp_path):
    # Prism dfa607475e20 (Masked Exit): a hook that refuses the run exits 4 like the skipped module's id does
    node = "tests/test_mod.py::test_a"
    repo = _lane_repo(tmp_path, [node])
    (repo / "tests/test_mod.py").write_text("import pytest\npytest.skip('x', allow_module_level=True)\n", encoding="utf-8")
    (repo / "tests/conftest.py").write_text(
        "import pytest, sys\n\n@pytest.hookimpl(wrapper=True)\ndef pytest_collection(session):\n    try:\n        yield\n"
        "    except pytest.UsageError:\n        raise pytest.UsageError('boom')\n", encoding="utf-8")
    _allow(repo, f"{node} | fleet-host | y\n")
    result = _run(repo)
    assert [line.split(" with ")[0] for line in result.failures] == ["PYTEST EXIT tests/test_mod.py: rc 4"]


@pytest.mark.parametrize("entry", [
    "tests | fleet-host | y", "* | fleet-host | y", "tests/* | fleet-host | y", "tests/test_canary_x.py | fleet-host | y",
    "tests/test_canary_x.py::TestAll | fleet-host | y", "tests/test_canary_x.py::test_* | fleet-host | y",
    "tests/test_canary_x.py::test_skipped_here | sqlite-wal | no error text", "tests/test_canary_x.py::test_skipped_here | any | y", "tests/test_canary_x.py::test_skipped_here | fleet-host",
])
def test_an_allow_entry_that_is_not_one_test_on_a_known_platform_is_refused(tmp_path, entry):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_skipped_here"])
    _allow(repo, entry + "\n")
    result = canary_lane.LaneResult()
    assert canary_lane.load_skip_allow(repo / canary_lane.SKIP_ALLOW, result) == {}
    assert len(result.failures) == 1 and entry.split(" | ")[0] in result.failures[0]


def test_allow_entry_for_one_parametrized_case_is_an_exact_id(tmp_path):
    repo = _lane_repo(tmp_path, [])
    _allow(repo, "tests/test_x.py::TestA::test_p[a/* b] | Windows | y\n")
    result = canary_lane.LaneResult()
    allow = canary_lane.load_skip_allow(repo / canary_lane.SKIP_ALLOW, result)
    assert result.ok and allow == {"tests/test_x.py::TestA::test_p[a/* b]": ("windows", "y", "")}


@pytest.mark.parametrize("registered", ["tests/test_canary_x.py::test_holds", "tests/test_canary_x.py"])
def test_an_allow_entry_that_matches_no_test_is_red(tmp_path, registered):
    repo = _lane_repo(tmp_path, [registered])
    stale = "tests/test_canary_x.py::test_long_gone"
    _allow(repo, f"{stale} | windows | y\n")
    assert any("matches no registered test" in line and stale in line for line in _run(repo).failures)


def test_an_allow_entry_for_the_function_of_a_registered_case_is_not_stale(tmp_path):
    # Prism b18eab1c4618
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_param[1]"])
    _allow(repo, "tests/test_canary_x.py::test_param | windows | y\n")
    result = _run(repo)
    assert result.ok, result.failures


def test_sqlite_wal_entry_excuses_only_its_known_failure_and_only_where_sqlite_is_not_safe_for_wal():
    # Prism b5608939e927 / ea74fd2d2966: a lost marker must stay red on the pool hosts
    node = "tests/test_db.py::test_a"
    reports = [{"nodeid": node, "when": "call", "outcome": "failed", "reason": ">  assert wait_s\nE  assert 0.0 >= 2.0"}]
    for version, platform, error, green in (
            ((3, 46, 1), "sqlite-wal", "0.0 >= 2.0", True), ((3, 46, 1), "sqlite-wal", "wait_s", False),
            ((3, 53, 1), "sqlite-wal", "0.0 >= 2.0", False), (None, "sqlite-wal", "0.0 >= 2.0", False),
            ((3, 46, 1), "fleet-host", "", False)):
        result = canary_lane.LaneResult(allow={node: (platform, "why", error)})
        canary_lane._classify_checked(node, [node], {"rc": 1, "collected": [node], "reports": reports, "sqlite": version}, result)
        assert result.ok is green, (version, platform, error)
        assert result.failed_allowed == ({node: "why"} if green else {})


def test_allow_entry_without_a_reason_is_refused(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    _allow(repo, "tests/test_canary_x.py::test_a | windows\n")
    assert "tests/test_canary_x.py::test_a" in _run(repo).failed_ids


def test_lane_manifest_ids_run_beside_the_registry_in_all_three_spellings(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds"])
    _lane(repo, [f"{f}::test_holds", {"id": f"{f}::test_red", "existing": True}, {"nodeid": f"{f}::test_gone"}])
    result = _run(repo)
    assert result.failed_ids == {f"{f}::test_red"}
    assert result.not_collected == {f"{f}::test_gone"}
    assert f"{f}::test_holds" in result.executed


def _registry(repo: Path, rows: list) -> None:
    (repo / REGISTRY).write_text(json.dumps(rows), encoding="utf-8")


@pytest.mark.parametrize("path, text, named", [
    (LANE_01, "[]", LANE_01),
    (LANE_01, '[{"id": "B", ', LANE_01),
    (LANE_01, '{"id": "B"}', LANE_01),
    (LANE_01, json.dumps([{"id": "A", "nodeids": [DIR_TEST]}, {"id": "B7", "nodeids": []}]), f"{LANE_01} row B7"),
    (LANE_01, None, LANE_01),                                                  # deleted
    ("docs/sync/review/canary-lanes-20270101/lane-09.json", '[{"id": "Z", "nodeids": ["tests/test_canary_x.py::test_holds"]}]',
     "docs/sync/review/canary-lanes-20270101/lane-09.json"),                   # there, not listed
    (canary_lane.MANIFEST_LIST, None, canary_lane.MANIFEST_LIST),
    (REGISTRY, "[]", "fork-features.json"),
    (REGISTRY, '[{"feature": ', "fork-features.json"),
    (REGISTRY, '[{"feature": "beta", "tests": []}]', "fork-features.json row beta"),
    (REGISTRY, '[{"feature": "beta"}]', "fork-features.json row beta"),
])
def test_an_input_that_names_no_test_is_red_and_named(tmp_path, path, text, named):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    if text is None:
        (repo / path).unlink()
    else:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    result = _run(repo)
    assert named in result.failed_ids
    assert any(line.startswith("BAD INPUT") and named.split(" row ")[-1] in line for line in result.failures)
    assert DIR_TEST in result.executed   # the rest of the lane still ran


def test_a_manifest_row_that_says_why_it_has_no_test_is_accepted(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    (repo / LANE_01).write_text(json.dumps([{"id": "A", "nodeids": [DIR_TEST]}, {"id": "HA", "nodeids": [], "not_covered": "why"}]),
                                encoding="utf-8")
    result = _run(repo)
    assert result.ok, result.failures


def test_registering_the_canary_directory_does_not_hide_a_deleted_test_under_it(tmp_path):
    # Prism 092956fec3a2
    gone = "tests/fork_canaries/test_dir.py::test_gone"
    result = _run(_lane_repo(tmp_path, [gone, canary_lane.CANARY_DIR]))
    assert result.not_collected == {gone} and DIR_TEST in result.executed


@pytest.mark.parametrize("marker, body", [("@pytest.mark.xfail", "assert False"), ("", "pytest.xfail('later')"),
                                          ("@pytest.mark.xfail(strict=True)", "pytest.xfail('later')")])
def test_non_strict_xfail_is_red(tmp_path, marker, body):
    repo = _lane_repo(tmp_path, ["tests/test_soft.py::test_soft"])
    (repo / "tests/test_soft.py").write_text(f"import pytest\n\n{marker}\ndef test_soft():\n    {body}\n", encoding="utf-8")
    result = _run(repo)
    assert result.failed_ids == {"tests/test_soft.py::test_soft"} and "non-strict xfail" in result.failures[0]


def test_parts_cover_every_file_once_and_take_about_equal_time(tmp_path):
    repo = _lane_repo(tmp_path, [])
    files = {f"tests/test_{i}.py": [f"tests/test_{i}.py::test_a"] for i in range(23)}
    slow = {"tests/test_0.py": 90, "tests/test_1.py": 40}
    (repo / canary_lane.SLOW_FILES).write_text("# s file\n" + "".join(f"{s} {f}\n" for f, s in slow.items()), encoding="utf-8")
    parts = [canary_lane.select_part(repo, files, (k, 4)) for k in range(1, 5)]
    assert sorted(f for part in parts for f in part) == sorted(files)
    seconds = [sum(slow.get(f, canary_lane.OTHER_FILE_S) for f in part) for part in parts]
    assert max(seconds) - min(seconds) <= canary_lane.OTHER_FILE_S


def test_the_workflow_runs_every_part():
    yaml = pytest.importorskip("yaml")
    job = yaml.safe_load((REPO_ROOT / ".github/workflows/fork-canary-lane.yml").read_text(encoding="utf-8"))["jobs"]["canary-lane"]
    lanes = job["strategy"]["matrix"]["lane"]
    for group in ("dir", "files"):
        parts = [lane.split()[1] for lane in lanes if lane.startswith(group + " ")]
        assert parts and parts == [f"{k}/{len(parts)}" for k in range(1, len(parts) + 1)]
        lanes = [lane for lane in lanes if not lane.startswith(group + " ")]
    assert lanes == ["ptb"]


@pytest.mark.parametrize("event, ref, cancels", [
    ("push", "refs/heads/main", False),  # t_7247019e: one run at a time, never cut off once it started
    ("push", "refs/heads/sync/upstream-parity-20261222", True),
    ("pull_request", "refs/pull/7/merge", True),
])
def test_a_newer_push_replaces_the_waiting_main_run_and_never_the_running_one(event, ref, cancels):
    block = yaml.safe_load((REPO_ROOT / ".github/workflows/fork-canary-lane.yml").read_text(encoding="utf-8"))["concurrency"]

    def render(key, run_id):
        return gha.render(block[key], {"github": {"event_name": event, "ref": ref, "run_id": run_id,
                                                  "event": {"pull_request": {"number": "7"}}}})

    assert render("group", "1") == render("group", "2")
    assert gha.truthy(render("cancel-in-progress", "1")) is cancels


@pytest.mark.platforms("posix")
def test_a_pull_request_with_an_unlisted_manifest_fails_and_names_the_line(tmp_path):
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows/fork-canary-lane.yml").read_text(encoding="utf-8"))["jobs"]
    script = next(s["run"] for s in jobs["scope"]["steps"] if s.get("name") == "every lane manifest is on the list")
    other = LANE_01.replace("lane-01", "lane-02-new")
    for rel, text in ((LANE_01, "[]"), (canary_lane.MANIFEST_LIST, f"# why\n{LANE_01}\n")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")

    def check():
        _git(tmp_path, "add", "-A")
        return subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, capture_output=True, text=True,
                              encoding="utf-8", timeout=60, check=False)

    _git(tmp_path, "init", "-q", "-b", "main")
    assert check().returncode == 0
    (tmp_path / other).write_text("[]", encoding="utf-8")
    red = check()
    assert red.returncode == 1 and f"add the line '{other}' to {canary_lane.MANIFEST_LIST}" in red.stdout
    # and the real tree passes its own check
    assert subprocess.run(["bash", "-e", "-c", script], cwd=REPO_ROOT, timeout=60, check=False).returncode == 0


def test_canary_directory_runs_as_one_process_including_unregistered_files(tmp_path):
    # test_b passes alone and fails after test_a in the same interpreter: only the shared process sees it, so its
    # rerun passes and it stays on show as a flake
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    d = repo / "tests/fork_canaries"
    (d / "test_a.py").write_text("import sys\n\ndef test_a():\n    sys.leaked = 1\n", encoding="utf-8")
    (d / "test_b.py").write_text("import sys\n\ndef test_b():\n    assert not hasattr(sys, 'leaked')\n", encoding="utf-8")
    (d / "test_broken.py").write_text("import no_such_module_x\n", encoding="utf-8")
    (d / "test_modskip.py").write_text("import pytest\npytest.importorskip('no_such_module_x')\n", encoding="utf-8")
    result = _run(repo)
    assert "tests/fork_canaries/test_dir.py::test_d" in result.executed
    assert result.failed_ids == {"tests/fork_canaries/test_modskip.py"}
    assert set(result.flakes) == {"tests/fork_canaries/test_b.py::test_b"}
    assert result.not_collected == {"tests/fork_canaries/test_broken.py"}


def test_the_parts_of_the_canary_directory_run_and_judge_everything_once(tmp_path):
    repo = _lane_repo(tmp_path, [canary_lane.CANARY_DIR])
    d = repo / canary_lane.CANARY_DIR
    gone = f"{canary_lane.CANARY_DIR}/test_gone.py::test_x"
    _lane(repo, [DIR_TEST, gone])
    (d / "sub").mkdir()
    for name in ("sub/test_unregistered.py", "test_a.py"):
        (d / name).write_text("def test_u():\n    assert True\n", encoding="utf-8")
    (d / "test_broken.py").write_text("import no_such_module_x\n", encoding="utf-8")
    parts = [canary_lane.run_lane(repo, python=sys.executable, ptb_python=None, group="dir", part=(k, 2), timeout_s=120)
             for k in (1, 2)]
    assert sorted(item for part in parts for item in part.executed) == [
        f"{canary_lane.CANARY_DIR}/sub/test_unregistered.py::test_u", f"{canary_lane.CANARY_DIR}/test_a.py::test_u", DIR_TEST]
    assert sorted(item for part in parts for item in part.not_collected) == [
        f"{canary_lane.CANARY_DIR}/test_broken.py", gone]
    assert all(part.executed for part in parts) and not any(part.failed_ids for part in parts)


def test_a_timed_out_process_names_the_test_that_was_running(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_canary_x.py::test_holds"])
    # as in this repo's own settings: a long test gets its threads' stacks dumped, which fills the output's end
    (repo / "pytest.ini").write_text("[pytest]\nfaulthandler_timeout = 2\n", encoding="utf-8")
    (repo / canary_lane.CANARY_DIR / "test_hang.py").write_text(
        "import time\n\ndef test_before():\n    pass\n\ndef test_hangs():\n    time.sleep(600)\n", encoding="utf-8")
    result = canary_lane.run_lane(repo, python=sys.executable, ptb_python=None, group="dir", timeout_s=15)
    [line] = result.failures
    assert line.startswith(f"NO REPORT {canary_lane.CANARY_DIR} (rc -1): timed out after 15s in "
                           f"{canary_lane.CANARY_DIR}/test_hang.py::test_hangs")
    assert "its output ends:\n" in line and line.rstrip().endswith("in _run_module_as_main")   # the dump's last frame


def test_json_record_counts_and_exit_code(tmp_path, capsys):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds", f"{f}::test_red", f"{f}::test_gone", f"{f}::test_skipped_here"])
    _allow(repo, f"{f}::test_skipped_here | fleet-host | only runs there\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "x")
    out = tmp_path / "record.json"
    assert cli.main(["canary-lane", "--worktree", str(repo), "--python", sys.executable, "--json", str(out)]) == 1
    got = json.loads(out.read_text(encoding="utf-8"))
    assert got.pop("seconds") >= 0
    assert got == {"sha": _git(repo, "rev-parse", "HEAD"), "group": "all", "passed": 2, "failed": 1,
                   "skipped_allowed": 1, "failed_allowed": 0, "not_collected": 1, "failed_ids": [f"{f}::test_gone", f"{f}::test_red"],
                   "flakes": []}


# Every body appends its name to runs.txt: the ledger of what ran, in which process.
RERUN_SRC = '''
import os
import pathlib
import pytest

def ran(name):
    path = pathlib.Path("runs.txt")
    before = path.read_text() if path.exists() else ""
    path.write_text(before + f"{name} {os.getpid()}\\n")
    return before.count(name + " ") + 1

def test_holds():
    ran("holds")

def test_red():
    ran("red")
    assert False, "the fork behavior is gone"

@pytest.mark.parametrize("n", [1, 2])
def test_flaky(n):
    assert ran(f"flaky{n}") > 1 or n == 2, "first run only"

@pytest.fixture
def broken_once():
    assert ran("setup") > 1

def test_setup(broken_once):
    pass

def test_skipped():
    ran("skipped")
    pytest.skip("not here")

def test_skips_when_rerun():
    if ran("then-skips") > 1:
        pytest.skip("not twice")
    assert False

@pytest.mark.xfail(strict=True, raises=AssertionError)
def test_xfails_when_rerun():
    if ran("then-xfails") == 1:
        raise RuntimeError("not the declared failure")
    assert False
'''


def _rerun(tmp_path, capsys, names: list[str], *argv: str):
    """main() over the planted file -> (exit code, record, printed lines, name -> pids that ran it)."""
    f = "tests/test_rerun.py"
    repo = _lane_repo(tmp_path, [f"{f}::{name}" for name in names])
    (repo / f).write_text(RERUN_SRC, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "x")
    out = tmp_path / "record.json"
    rc = cli.main(["canary-lane", "--worktree", str(repo), "--python", sys.executable, "--json", str(out), *argv])
    pids: dict[str, list[str]] = {}
    for line in (repo / "runs.txt").read_text(encoding="utf-8").splitlines():
        name, pid = line.split()
        pids.setdefault(name, []).append(pid)
    return rc, json.loads(out.read_text(encoding="utf-8")), capsys.readouterr().out.splitlines(), pids


def test_red_then_green_is_a_flake_on_show_and_the_group_is_green(tmp_path, capsys):
    f = "tests/test_rerun.py"
    rc, got, lines, pids = _rerun(tmp_path, capsys, ["test_holds", "test_flaky", "test_setup"], "--group", "files")
    assert (rc, got["failed"], got["failed_ids"], lines[-1]) == (0, 0, [], "canary-lane: GREEN")
    assert [line for line in lines if "FLAKE" in line] == [f"canary-lane: FLAKE {f}::test_flaky[1]",
                                                           f"canary-lane: FLAKE {f}::test_setup"]
    assert [(e["id"], e["first"].split(":")[0], e["rerun"]) for e in got["flakes"]] == [
        (f"{f}::test_flaky[1]", "failed", "passed"), (f"{f}::test_setup", "error in setup", "passed")]
    assert "first run only" in got["flakes"][0]["first"]
    # only the red items ran again, once, in one other process
    assert {name: len(runs) for name, runs in pids.items()} == {"holds": 1, "flaky1": 2, "flaky2": 1, "setup": 2}
    assert pids["flaky1"] == pids["setup"] and len(set(pids["flaky1"])) == 2


def test_red_twice_stays_red_beside_a_flake_and_there_is_no_third_run(tmp_path, capsys):
    f = "tests/test_rerun.py"
    rc, got, lines, pids = _rerun(tmp_path, capsys, ["test_red", "test_flaky"], "--group", "files")
    assert (rc, got["failed_ids"], lines[-1]) == (1, [f"{f}::test_red"], "canary-lane: RED")
    assert [e["id"] for e in got["flakes"]] == [f"{f}::test_flaky[1]"]
    assert any(line.startswith(f"RED {f}::test_red: failed: ") for line in lines)
    assert len(pids["red"]) == 2


def test_a_rotten_neighbour_id_does_not_cost_the_red_one_its_rerun(tmp_path, capsys):
    f = "tests/test_rerun.py"   # one uncollectable id sends the file down the one-process-per-id path
    rc, got, _, pids = _rerun(tmp_path, capsys, ["test_red", "test_flaky", "test_gone"], "--group", "files")
    assert (rc, got["failed_ids"]) == (1, [f"{f}::test_gone", f"{f}::test_red"])
    assert [e["id"] for e in got["flakes"]] == [f"{f}::test_flaky[1]"] and len(pids["red"]) == 2


def test_a_skip_is_never_rerun_and_never_a_way_out_of_red(tmp_path, capsys):
    f = "tests/test_rerun.py"
    rc, got, _, pids = _rerun(tmp_path, capsys, ["test_skipped", "test_skips_when_rerun"], "--group", "files")
    assert (rc, got["flakes"]) == (1, [])
    assert got["failed_ids"] == [f"{f}::test_skipped", f"{f}::test_skips_when_rerun"]
    assert {name: len(runs) for name, runs in pids.items()} == {"skipped": 1, "then-skips": 2}


def test_a_rerun_that_fails_as_a_strict_xfail_is_no_pass(tmp_path, capsys):
    f = "tests/test_rerun.py"
    rc, got, _, pids = _rerun(tmp_path, capsys, ["test_xfails_when_rerun"], "--group", "files")
    assert (rc, got["failed_ids"], got["flakes"]) == (1, [f"{f}::test_xfails_when_rerun"], [])
    assert len(pids["then-xfails"]) == 2


@pytest.mark.parametrize("run,code", [(1, 3), (2, 1), (2, 3)])
def test_a_session_that_does_not_end_well_makes_no_flake(tmp_path, run, code):
    # run 1: the red item's own process broke off (exit 3), so it gets no rerun; run 2: the item passes, its session not
    f = "tests/test_rerun.py"
    hook = ("import pathlib\n\ndef pytest_sessionfinish(session):\n"
            f"    if pathlib.Path('runs.txt').read_text().count('flaky1') == {run}:\n"
            f"        session.exitstatus = {code}\n")
    repo = _lane_repo(tmp_path, [f"{f}::test_flaky"])
    (repo / f).write_text(RERUN_SRC, encoding="utf-8")
    (repo / "tests/conftest.py").write_text(hook, encoding="utf-8")
    result = canary_lane.run_lane(repo, python=sys.executable, ptb_python=None, group="files", timeout_s=120)
    assert result.failed_ids == {f"{f}::test_flaky[1]"} and not result.flakes


def test_the_deploy_gate_run_of_the_allow_list_has_no_rerun(tmp_path):
    f = "tests/test_rerun.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_setup"])
    (repo / f).write_text(RERUN_SRC, encoding="utf-8")
    _allow(repo, f"{f}::test_setup | fleet-host | only runs there\n")
    result = canary_lane.run_platforms(repo, ["fleet-host"], python=sys.executable)
    assert result.failed_ids == {f"{f}::test_setup"} and not result.flakes


def test_renamed_or_deleted_nodeid_is_red_with_repoint_remedy(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds", f"{f}::test_renamed_away", "tests/test_gone.py::test_y"])
    result = _run(repo)
    missing = [line for line in result.failures if line.startswith("NOT COLLECTED")]
    assert {m.split()[2] for m in missing} == {f"{f}::test_renamed_away", "tests/test_gone.py::test_y"}
    assert all("repoint" in m for m in missing)
    assert result.executed.get(f"{f}::test_holds") == "passed"   # one rotten nodeid never smears the healthy ones


def test_red_canary_is_red(tmp_path):
    f = "tests/test_canary_x.py"
    result = _run(_lane_repo(tmp_path, [f"{f}::test_red"]))
    assert len(result.failures) == 1
    assert result.failures[0].startswith(f"RED {f}::test_red: failed: ") and "the fork behavior is gone" in result.failures[0]


def test_xfail_run_false_never_executes_so_it_is_not_coverage(tmp_path):
    # Prism c001f9d1a1f7: xfail(run=False) reports from setup; the body never runs
    repo = _lane_repo(tmp_path, ["tests/test_guard.py::test_guard"])
    (repo / "tests/test_guard.py").write_text(
        "import pytest\n\n@pytest.mark.xfail(run=False, strict=True, reason='x')\ndef test_guard():\n    assert False\n",
        encoding="utf-8")
    result = _run(repo)
    assert not result.ok and result.failures[0].startswith("SKIPPED tests/test_guard.py::test_guard")
    assert "tests/test_guard.py::test_guard" not in result.executed


def test_nonzero_pytest_exit_with_passing_items_is_red(tmp_path):
    # Prism 808f1e4f5851 / 38481748ef84: a session hook (or interrupted teardown) fails the run after passing items
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds"])
    (repo / "tests/conftest.py").write_text("def pytest_sessionfinish(session):\n    session.exitstatus = 1\n",
                                            encoding="utf-8")
    result = _run(repo)
    assert [line.split(": rc 1")[0] for line in result.failures] == [f"PYTEST EXIT {canary_lane.CANARY_DIR}", f"PYTEST EXIT {f}"]


def test_member_whose_body_never_ran_is_red_not_a_skipped_member(tmp_path):
    # Prism 6c8f20320fee (Apollo-proven on 0ab6cf0e): setup passed, no call report (pytest.exit before the
    # call, a session hook that ends the run), sibling passed -> the old classifier filed it as a skipped
    # member (WARN) and the lane read GREEN while the guard never executed.
    f = "tests/test_canary_x.py"
    data = {"collected": [f + "::test_a", f + "::test_b"], "errors": [], "rc": 0, "reports": [
        {"nodeid": f + "::test_a", "when": w, "outcome": "passed", "xfail": False, "reason": ""}
        for w in ("setup", "call", "teardown")] + [
        {"nodeid": f + "::test_b", "when": w, "outcome": "passed", "xfail": False, "reason": ""}
        for w in ("setup", "teardown")]}
    result = canary_lane.LaneResult()
    canary_lane._classify_checked(f, [f], data, result)
    assert not result.ok
    assert result.failures == [f"NO CALL {f}::test_b: setup passed but the test body never ran (session ended "
                               "before the call; not coverage)"]


def test_interrupt_in_fixture_teardown_is_red(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_td.py::test_a"])
    (repo / "tests/test_td.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef fx():\n    yield\n    raise KeyboardInterrupt\n\n"
        "def test_a(fx):\n    assert True\n", encoding="utf-8")
    assert not _run(repo).ok


def test_changed_from_sees_both_sides_of_a_rename(tmp_path):
    # Prism e85a3140eaba: git diff --name-only lists only the new path of a rename by default
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "tests").mkdir()
    (repo / "tests/test_guarded.py").write_text("def test_a():\n    assert 1 + 1 == 2\n" * 5, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "pr")
    _git(repo, "mv", "tests/test_guarded.py", "tests/test_unregistered_name.py")
    _git(repo, "commit", "-q", "-m", "rename")
    assert "tests/test_guarded.py" in canary_lane.changed_from(repo, "main")


def test_inherited_pytest_addopts_cannot_deselect_registered_members(tmp_path, monkeypatch):
    # Prism 7ca5450ad8e2
    f = "tests/test_canary_x.py"
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_holds")
    result = _run(_lane_repo(tmp_path, [f]))
    assert f"{f}::test_red" in result.failed_ids


def test_canaries_run_in_the_clean_environment_of_run_tests_sh(tmp_path, monkeypatch):
    # CI run of PR 1240: setup-pm's HERMES_RUNTIME_DIR reached the tests and turned a cron canary red
    monkeypatch.setenv("HERMES_RUNTIME_DIR", "/somewhere/tools")
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    repo = _lane_repo(tmp_path, ["tests/test_env.py"])
    (repo / "tests/test_env.py").write_text(
        "import os\n\ndef test_env():\n    assert 'HERMES_RUNTIME_DIR' not in os.environ\n"
        "    assert os.environ['TZ'] == 'UTC'\n", encoding="utf-8")
    result = _run(repo)
    assert result.ok, result.failures


def test_changed_from_returns_non_ascii_paths_unquoted(tmp_path):
    # Prism 5b1bbed43d18: default core.quotePath C-quotes non-ASCII names
    repo = tmp_path / "q"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "tests").mkdir()
    (repo / "tests/test_café.py").write_text("def test_a(): pass\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add")
    assert canary_lane.changed_from(repo, "main") == ["tests/test_café.py"]


def test_ptb_nodeids_without_a_ptb_interpreter_are_red_not_dropped(tmp_path):
    repo = _lane_repo(tmp_path, ["tests/test_thing_ptb.py::test_a", "tests/test_sender.py::test_b"])
    (repo / "tests/test_sender.py").write_text('import pytest\npytest.importorskip("telegram", reason="x")\n',
                                               encoding="utf-8")
    result = _run(repo)
    assert result.failed_ids == {"tests/test_thing_ptb.py::test_a", "tests/test_sender.py::test_b"}
    assert all("python-telegram-bot" in line for line in result.failures)


def test_affected_reads_registry_canaries_registered_tests_and_paths(tmp_path):
    f = "tests/test_canary_x.py"
    repo = _lane_repo(tmp_path, [f"{f}::test_holds"])
    manifest = repo / "docs/sync/fork-features.json"
    entry = json.loads(manifest.read_text(encoding="utf-8"))
    entry[0]["paths"] = ["gateway/run_turn.py"]
    entry[0]["tests"] = ["tests/gateway/test_footer.py::test_a"]
    manifest.write_text(json.dumps(entry), encoding="utf-8")
    for changed in (["docs/sync/fork-features.json"], ["tests/fork_canaries/test_new.py"],
                    ["tests/gateway/test_footer.py"], ["gateway/run_turn.py"], ["scripts/hermes_parity/cli.py"]):
        assert canary_lane.is_affected(manifest, changed)[0], changed
    assert not canary_lane.is_affected(manifest, ["README.md", "gateway/other.py"])[0]


# ---- parity-pr-check -------------------------------------------------------------------------------

def _sync_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sync"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "docs/sync").mkdir(parents=True)
    (repo / "docs/sync/fork-features.json").write_text("[]\n", encoding="utf-8")
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "upstream")
    _git(repo, "checkout", "-q", "upstream")
    (repo / "up.py").write_text("u = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "upstream work")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "sync/upstream-2026-10-18")
    _git(repo, "merge", "-q", "--no-ff", "-m", "parity: upstream sync", "upstream")
    return repo


def _commit(repo: Path, msg: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", msg)


def _check(repo: Path) -> list[str]:
    return parity_pr_check.check(repo, base="main", head="HEAD", upstream="upstream")[0]


def test_repair_commit_without_a_test_is_refused(tmp_path):
    repo = _sync_repo(tmp_path)
    _commit(repo, "fix(gateway): restore footer kwargs the merge dropped", {"src.py": "x = 2\n"})
    errors = _check(repo)
    assert len(errors) == 1 and "restore without a canary" in errors[0]


def test_repair_commit_with_an_unregistered_test_is_refused(tmp_path):
    repo = _sync_repo(tmp_path)
    _commit(repo, "fix: restore x regressed by parity merge", {"src.py": "x = 2\n", "tests/test_x.py": "def test_x(): pass\n"})
    errors = _check(repo)
    assert len(errors) == 1 and "canary not registered" in errors[0]


def test_test_only_fix_and_already_registered_test_and_exempt_trailer_pass(tmp_path):
    repo = _sync_repo(tmp_path)
    # the base already guards tests/test_y.py; a sync repair that updates it needs no new row
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "register y", {"tests/test_y.py": "def test_y(): pass\n", "docs/sync/fork-features.json": json.dumps([
        {"feature": "y", "tests": ["tests/test_y.py"], "paths": ["src.py"], "why": "", "lifecycle": "fork-permanent"}])})
    _git(repo, "checkout", "-q", "sync/upstream-2026-10-18")
    _git(repo, "merge", "-q", "--no-edit", "main")
    base = _git(repo, "rev-parse", "main")
    _commit(repo, "fix(tests): heal a flaky fixture on the parity branch", {"tests/test_other.py": "def test_o(): pass\n"})
    _commit(repo, "fix: restore y regressed by the merge", {"src.py": "x = 3\n", "tests/test_y.py": "def test_y(): assert 1\n"})
    _commit(repo, "fix(ci): pin a tool the merge bumped\n\nCanary-Exempt: CI tool pin, no fork behavior restored",
            {"tool.cfg": "v=2\n"})
    errors, exempt = parity_pr_check.check(repo, base=base, head="HEAD", upstream="upstream")
    assert errors == []
    assert len(exempt) == 1 and "CI tool pin" in exempt[0]


def test_repair_commit_with_a_registered_test_passes(tmp_path):
    repo = _sync_repo(tmp_path)
    _commit(repo, "fix: restore x regressed by parity merge", {"src.py": "x = 2\n", "tests/test_x.py": "def test_x(): pass\n"})
    _commit(repo, "fork-features: register x", {"docs/sync/fork-features.json": json.dumps([
        {"feature": "x", "tests": ["tests/test_x.py::test_x"], "paths": ["src.py"], "why": "", "lifecycle": "fork-permanent"},
    ])})
    assert _check(repo) == []


def test_parity_classifier_reads_the_conventions_past_syncs_used():
    # measured: #510 parity-merge-20260807, #643 sync/upstream-2026-08-29, #1624 "parity: upstream sync ..."
    assert parity_pr_check.is_parity_pr("merge: parity sync with upstream (3,466 commits)", "parity-merge-20260807", 3503)
    assert parity_pr_check.is_parity_pr("anything", "sync/upstream-2026-08-29", 12)
    assert parity_pr_check.is_parity_pr("parity: upstream sync 2026-10-01 (NousResearch 612d8e44 into fork)", "x", 0)
    assert parity_pr_check.is_parity_pr("Merge upstream parity into sync/upstream-x", "", 0)
    assert parity_pr_check.is_parity_pr("big", "feature/x", 1001)
    # Prism 279d972beb71: #1312's title, without the help of its branch name or size
    assert parity_pr_check.is_parity_pr(SYNC_PR[0] + " (t_180ce439)", "x", 0)
    for title, head in (("deploy-parity: record lane", "fix/x"), ("fix(pool): pool_parity lint", "a/b"),
                        ("test(parity): pin claude-apx label", "t/y"),
                        # repair PRs after a sync: #1385, #1435, #1324
                        ("Fix the deploy-grade reds since the parity merge (t_873fc84c)", "d/x"),
                        ("fix: leftovers of the 2026-12-22 parity merge (t_b174d602)", "d/y"),
                        ("tests: drop the row the parity merge made unreachable", "parity/fix-atomic-write"),
                        ("Upstream parity: restore the footer the merge dropped", "d/z")):
        assert not parity_pr_check.is_parity_pr(title, head, 5), title


SYNC_PR = ("Upstream parity: merge NousResearch main at 8868ca718caa into the fork", "sync/upstream-parity-20261222", 10000)
ORDINARY_PR = ("fix: leftovers of the 2026-12-22 parity merge", "daedalus/leftovers", 1)


def _run_gate_step(tmp_path, event, gate, lane_rc, classify_rc=0):
    """Runs the workflow's own step body with the env its expressions give ``event``: a (title, head, commits) pull
    request or the name of a pushed branch. ``gate`` is the repository variable FORK_CANARY_GATE, "" when it is unset.
    The canary run is faked; the PR classifier is real unless classify_rc."""
    root = Path(parity_pr_check.__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/fork-canary-lane.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["canary-lane"]["steps"] if s.get("name") == "run the canaries")
    if isinstance(event, str):
        github = {"event_name": "push", "ref": f"refs/heads/{event}", "ref_name": event, "event": {}}
    else:
        title, head, commits = event
        github = {"event_name": "pull_request", "ref": "refs/pull/1312/merge", "ref_name": "1312/merge",
                  "event": {"pull_request": {"title": title, "head": {"ref": head}, "commits": commits}}}
    context = {"github": github, "matrix": {"lane": "files 1/6"},
               "vars": {"FORK_CANARY_GATE": gate} if gate else {}}
    fake = tmp_path / "python"
    fake.write_text(f'#!/usr/bin/env bash\n[ "$3" = canary-lane ] && exit {lane_rc}\n'
                    f'[ {classify_rc} = 0 ] || exit {classify_rc}\n'
                    f'PYTHONPATH="{root}" exec "{sys.executable}" "$@"\n', encoding="utf-8")
    fake.chmod(0o755)
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True, env={
        **os.environ, **{k: gha.to_string(gha.render(v, context)) for k, v in {**workflow["env"], **step["env"]}.items()},
        "HERMES_PYTHON": str(fake), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}, check=False)


@pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow step's bash")
@pytest.mark.parametrize("event, gate, lane_rc, want, warns", [
    (SYNC_PR, "", 1, 1, False),
    (ORDINARY_PR, "", 1, 0, True),
    (SYNC_PR, "advisory-all", 1, 0, True),
    (ORDINARY_PR, "required", 1, 1, False),
    (SYNC_PR, "", 0, 0, False),
    # a push has no PR fields, only the branch name (Prism 5e07f90a0d4e)
    # main has no sync name: it fails so that the main-red watchers see it (t_b462be94)
    ("main", "", 1, 1, False),
    ("main", "", 0, 0, False),
    ("main", "advisory", 1, 0, True),
    ("main", "advisory-all", 1, 0, True),
    ("parity/fix-atomic-write", "", 1, 0, True),
    ("sync/upstream-parity-20261222", "", 1, 1, False),
    ("parity-merge-20260807", "", 1, 1, False),
    ("sync/upstream-parity-20261222", "advisory-all", 1, 0, True),
])
def test_workflow_gate_blocks_a_red_lane_on_sync_prs_and_main_only(tmp_path, event, gate, lane_rc, want, warns):
    out = _run_gate_step(tmp_path, event, gate, lane_rc)
    assert out.returncode == want, out.stdout + out.stderr
    assert ("::warning" in out.stdout) is warns


@pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow step's bash")
def test_workflow_gate_explains_a_classifier_that_failed(tmp_path):
    # Prism c40aa3c5c5fc: `bash -e` ended the step at the assignment, with nothing in the log
    out = _run_gate_step(tmp_path, ORDINARY_PR, "", lane_rc=1, classify_rc=7)
    assert out.returncode != 0
    errors = [line for line in out.stdout.splitlines() if line.startswith("::error")]
    assert len(errors) == 1 and "parity-classify failed (exit 7)" in errors[0] and "could not be classified" in errors[0]
    # a green lane and the kill switch never ask the classifier
    assert _run_gate_step(tmp_path, ORDINARY_PR, "", lane_rc=0, classify_rc=7).returncode == 0
    assert _run_gate_step(tmp_path, SYNC_PR, "advisory-all", lane_rc=1, classify_rc=7).returncode == 0


def test_only_fork_side_repair_commits_count(tmp_path):
    repo = _sync_repo(tmp_path)
    # an upstream commit titled fix arrives through the merge: it is upstream's, not a fork repair
    _git(repo, "checkout", "-q", "upstream")
    _commit(repo, "fix: upstream bug", {"up.py": "u = 2\n"})
    _git(repo, "checkout", "-q", "sync/upstream-2026-10-18")
    _git(repo, "merge", "-q", "--no-ff", "-m", "parity: upstream sync 2", "upstream")
    _commit(repo, "chore: resolve conflict notes", {"notes.md": "n\n"})
    assert _check(repo) == []


def test_empty_exempt_trailer_does_not_borrow_the_next_line_as_its_reason(tmp_path):
    # Prism f59b188cd0eb: `\s*` after the colon crossed the newline into `Signed-off-by: ...`
    repo = _sync_repo(tmp_path)
    _commit(repo, "fix: restore x regressed by parity merge\n\nCanary-Exempt:\nSigned-off-by: Some One <s@example.com>",
            {"src.py": "x = 2\n"})
    errors, exempt = parity_pr_check.check(repo, base="main", head="HEAD", upstream="upstream")
    assert exempt == []
    assert len(errors) == 1 and "restore without a canary" in errors[0]


def test_new_test_in_a_file_registered_only_by_another_nodeid_is_refused(tmp_path):
    # Prism bcadb1cf511b: the registry names file::test_old, the repair adds test_new in the same file;
    # the lane never runs test_new, so the repair is not guarded
    repo = _sync_repo(tmp_path)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "register old", {"tests/test_z.py": "def test_old():\n    assert 1\n",
                                   "docs/sync/fork-features.json": json.dumps([
        {"feature": "z", "tests": ["tests/test_z.py::test_old"], "paths": ["src.py"], "why": "", "lifecycle": "fork-permanent"}])})
    _git(repo, "checkout", "-q", "sync/upstream-2026-10-18")
    _git(repo, "merge", "-q", "--no-edit", "main")
    base = _git(repo, "rev-parse", "main")
    _commit(repo, "fix: restore z regressed by the merge",
            {"src.py": "x = 4\n", "tests/test_z.py": "def test_old():\n    assert 1\n\n\ndef test_new():\n    assert 2\n"})
    errors, _ = parity_pr_check.check(repo, base=base, head="HEAD", upstream="upstream")
    assert len(errors) == 1 and "canary not registered" in errors[0]
    # changing the registered nodeid itself (or registering the new one) guards the repair
    _commit(repo, "fix: restore z harder", {"src.py": "x = 5\n", "tests/test_z.py":
            "def test_old():\n    assert 3\n\n\ndef test_new():\n    assert 2\n"})
    errors, _ = parity_pr_check.check(repo, base=base, head="HEAD", upstream="upstream")
    assert len(errors) == 1 and "restore z regressed" in errors[0]
    _commit(repo, "fork-features: register z new", {"docs/sync/fork-features.json": json.dumps([
        {"feature": "z", "tests": ["tests/test_z.py::test_old", "tests/test_z.py::test_new"], "paths": ["src.py"],
         "why": "", "lifecycle": "fork-permanent"}])})
    assert parity_pr_check.check(repo, base=base, head="HEAD", upstream="upstream")[0] == []


def test_class_and_parametrized_registrations_cover_their_changed_members(tmp_path):
    repo = _sync_repo(tmp_path)
    _commit(repo, "fix: restore c regressed by parity merge", {"src.py": "x = 2\n", "tests/test_c.py":
            "import pytest\n\nclass TestC:\n    def test_m(self):\n        assert 1\n\n\n"
            "@pytest.mark.parametrize('n', [1])\ndef test_p(n):\n    assert n\n"})
    _commit(repo, "fork-features: register c", {"docs/sync/fork-features.json": json.dumps([
        {"feature": "c", "tests": ["tests/test_c.py::TestC"], "paths": ["src.py"], "why": "", "lifecycle": "fork-permanent"}])})
    assert _check(repo) == []
    _commit(repo, "fix: restore p regressed by parity merge", {"src.py": "x = 3\n", "tests/test_c.py":
            "import pytest\n\nclass TestC:\n    def test_m(self):\n        assert 1\n\n\n"
            "@pytest.mark.parametrize('n', [1, 2])\ndef test_p(n):\n    assert n\n"})
    assert len(_check(repo)) == 1
    _commit(repo, "fork-features: register p", {"docs/sync/fork-features.json": json.dumps([
        {"feature": "c", "tests": ["tests/test_c.py::TestC", "tests/test_c.py::test_p[1]"], "paths": ["src.py"],
         "why": "", "lifecycle": "fork-permanent"}])})
    assert _check(repo) == []


def test_repair_test_with_a_non_ascii_path_is_seen(tmp_path):
    # Prism b83db54ce8eb: core.quotePath quoted the path, so _is_test_file never matched it
    repo = _sync_repo(tmp_path)
    _git(repo, "config", "core.quotePath", "true")
    _commit(repo, "fix: restore e regressed by parity merge", {"src.py": "x = 2\n", "tests/test_café.py": "def test_e(): pass\n"})
    _commit(repo, "fork-features: register e", {"docs/sync/fork-features.json": json.dumps([
        {"feature": "e", "tests": ["tests/test_café.py"], "paths": ["src.py"], "why": "", "lifecycle": "fork-permanent"}])})
    assert _check(repo) == []
    assert "tests/test_café.py" in parity_pr_check.touched_files(repo, _git(repo, "rev-parse", "HEAD~1"))
