"""CI_SLICE_SECONDS: ci.yaml plans the slice count from a time target; unset keeps the fixed count (t_3f9dff15)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.ci import slice_target
from scripts.run_tests_parallel import _split_pathspec

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("seconds,want", [
    ("240", 89), ("200", 107), ("531.25", 40),
    ("2000", 40), ("10", 120),  # never under the default, never over the hosted-job limit
    ("", 40), ("abc", 40), ("0", 40), ("-240", 40), ("nan", 40), ("inf", 40),
])
def test_slice_count_for_a_target(seconds, want):
    assert slice_target.slices_for(85_000, seconds, 40) == want


def test_no_durations_keep_the_default(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("def test_a(): pass\n")
    assert slice_target.suite_worker_seconds(tmp_path) == 0
    assert slice_target.slices_for(0, "240", 40) == 40


def test_only_files_of_the_checkout_count(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("def test_a(): pass\n")
    (tmp_path / "test_durations.json").write_text(json.dumps({"tests/test_a.py": 30, "tests/test_deleted.py": 900}))
    assert slice_target.suite_worker_seconds(tmp_path) == 30


def _plan(tmp_path, workflow, **env):
    """The slices ci.yaml's real `Generate test slices` script plans for six 100-second test files."""
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
    [step] = [s for s in jobs["detect"]["steps"] if s.get("id") == "matrix"]
    # Copies, not links: the planner takes the repo root from its own real path.
    for name in subprocess.check_output(["git", "ls-files", "scripts/*.py"], cwd=ROOT, text=True).split():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, tmp_path / name)
    (tmp_path / "tests").mkdir()
    names = [f"tests/test_{c}.py" for c in "abcdef"]
    for name in names:
        (tmp_path / name).write_text("def test_it(): pass\n")
    (tmp_path / "test_durations.json").write_text(json.dumps(dict.fromkeys(names, 100)))
    out = tmp_path / "out"
    base = dict.fromkeys(step["env"], "") | {
        "slice_count": "2", "TEST_SCOPE": "full", "CHANGED_FILES": "[]", "GITHUB_OUTPUT": str(out)}
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env={**os.environ, **base, **env}, check=True, timeout=120)
    rows = json.loads(dict(line.split("=", 1) for line in out.read_text().splitlines())["matrix"])["slice"]
    assert sorted(f for r in rows for f in _split_pathspec(r["files"])) == names
    return len(rows)


@pytest.mark.parametrize("workflow", ["ci.yaml", "ci-local.yaml"])
@pytest.mark.parametrize("env,want", [
    ({"EVENT_NAME": "pull_request"}, 2),
    ({"EVENT_NAME": "pull_request", "CI_SLICE_SECONDS": "50"}, 3),
    ({"EVENT_NAME": "push", "CI_SLICE_SECONDS": "50"}, 3),
    ({"EVENT_NAME": "pull_request", "CI_SLICE_SECONDS": "-x"}, 2),
    ({"EVENT_NAME": "merge_group", "CI_SLICE_SECONDS": "50"}, 2),
    ({"EVENT_NAME": "push", "CI_SLICE_SECONDS": "50", "CI_PY_TEST_PLAN": "old"}, 2),
], ids=["unset", "pull_request", "push", "bad_value", "merge_group", "old_plan"])
def test_ci_plans_from_the_variable(tmp_path, workflow, env, want):
    assert _plan(tmp_path, workflow, **env) == want
