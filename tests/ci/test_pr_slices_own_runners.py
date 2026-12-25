"""PR slices on our runners (t_799f973b): pr-slices-own-runners.yml, defined on main, and tests.yml's routing to it."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from scripts import run_tests_parallel as rtp

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SAME_REPO = "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository"
HOSTED = '["ubuntu-latest"]'
OURS = '["self-hosted","universal-ci"]'


def _load(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 parses `on` as True
    return data


def test_steps_are_the_hosted_slice_steps():
    own = _load("pr-slices-own-runners.yml")["jobs"]["test"]
    hosted = _load("tests.yml")["jobs"]["test"]
    for key in ("name", "steps", "timeout-minutes"):
        assert own[key] == hosted[key], key


def test_fork_pull_requests_never_reach_our_runners():
    workflow = _load("pr-slices-own-runners.yml")
    assert set(workflow["on"]) == {"workflow_call"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"test"}
    job = workflow["jobs"]["test"]
    assert job["if"] == SAME_REPO  # a fork's call is skipped before a runner is asked for
    assert SAME_REPO + " && " in job["runs-on"]


def test_a_rerun_goes_to_github_hosted():
    runs_on = _load("pr-slices-own-runners.yml")["jobs"]["test"]["runs-on"]
    assert """github.run_attempt == 1 && matrix.slice.own_host && format('["self-hosted","universal-ci","{0}"]', """ \
        """matrix.slice.own_host) || '["ubuntu-latest"]'""" in runs_on


def _route(n, event="pull_request", same_repo="true", free="", slices=6, hosts="fast-1,fast-2"):
    matrix = {"slice": [{"index": i + 1, "runs_on": HOSTED} for i in range(slices)]}
    rtp._route_pr_own_slices(matrix, n, hosts, free, event, same_repo)
    ours = [s for s in matrix["slice"] if s["runs_on"] == OURS]
    assert ours == [s for s in matrix["slice"] if s.get("own_host")]  # every slice of ours names its host
    return len(ours)


@pytest.mark.parametrize("n,ours", [("2", 2), ("99", 5), ("", 0), (None, 0), ("0", 0), ("-1", 0), ("x", 0)])
def test_same_repo_pull_request_gets_n_and_keeps_one_hosted(n, ours):
    assert _route(n) == ours


@pytest.mark.parametrize("event,same_repo", [
    ("pull_request", "false"), ("pull_request", ""), ("pull_request", None), ("pull_request_target", "true"),
    ("push", "true"), ("merge_group", "true"), ("workflow_dispatch", "true"), (None, "true"),
])
def test_forks_and_other_events_stay_hosted(event, same_repo):
    assert _route("4", event=event, same_repo=same_repo) == 0


def test_the_published_free_slot_figure_caps_the_split():
    now = time.time()
    assert _route("4", free=json.dumps({"at": now, "free": 3})) == 3
    assert _route("4", free=json.dumps({"at": now, "free": 40})) == 4
    assert _route("4", free=json.dumps({"at": now, "free": 0})) == 0
    # A figure nobody refreshed, or garbage, is a pool we cannot vouch for.
    assert _route("4", free=json.dumps({"at": now - 3600, "free": 40})) == 0
    assert _route("4", free="garbage") == 0
    assert _route("4", free="[]") == 0


@pytest.mark.parametrize("hosts", ["", None, " , ", 'fast-1,x","y', "fast 1", "-x"])
def test_no_slice_is_ours_without_a_valid_host_list(hosts):
    assert _route("4", hosts=hosts) == 0


def test_our_slices_take_the_hosts_in_turn():
    matrix = {"slice": [{"index": i + 1, "runs_on": HOSTED} for i in range(6)]}
    rtp._route_pr_own_slices(matrix, "3", "fast-1, fast-2", "", "pull_request", "true")
    assert [s.get("own_host") for s in matrix["slice"]] == [None, None, None, "fast-1", "fast-2", "fast-1"]


def _generate(tmp_path, **env):
    """Run tests.yml's real `Generate test slices` script on a small plugin scope; its two matrix outputs."""
    [step] = [s for s in _load("tests.yml")["jobs"]["generate"]["steps"] if s.get("id") == "matrix"]
    plugin = next(p.name for p in sorted((ROOT / "tests/plugins").iterdir()) if p.is_dir() and any(p.glob("test_*.py")))
    script = step["run"].replace("${{ inputs.slice_count }}", "4").replace("${{ inputs.test_scope }}", f"plugin:{plugin}")
    assert "${{" not in script
    for name in ("scripts", "tests", "plugins"):
        (tmp_path / name).symlink_to(ROOT / name)
    out = tmp_path / "out"
    base = {k: "" for k in step["env"]}
    base.update({"CHANGED_FILES": '["plugins/x/a.py"]', "GITHUB_OUTPUT": str(out), **env})
    subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env={**os.environ, **base}, check=True, timeout=120)
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    own = json.loads(outputs["own_matrix"])["slice"] if outputs["own_matrix"] else []
    return json.loads(outputs["matrix"])["slice"], own


PR = {"EVENT_NAME": "pull_request", "GH_REF": "refs/pull/1/merge", "CI_SELF_HOSTED_LAST_N": "2",
      "CI_PR_SELF_HOSTED_SLICES": "1", "CI_PR_OWN_RUNNER_HOSTS": "fast-1"}


def test_tests_yml_splits_every_slice_into_exactly_one_matrix(tmp_path):
    hosted, own = _generate(tmp_path, SAME_REPO="true", **PR)
    assert {s["runs_on"] for s in hosted} == {HOSTED} and [(s["runs_on"], s["own_host"]) for s in own] == [(OURS, "fast-1")]
    assert [s["index"] for s in hosted + own] == list(range(1, len(hosted) + 2))


@pytest.mark.parametrize("change", [
    {"SAME_REPO": "false"},                                                       # fork
    {"SAME_REPO": "true", "CI_PR_SELF_HOSTED_SLICES": ""},                        # switched off
    {"SAME_REPO": "true", "CI_PR_OWN_RUNNER_HOSTS": ""},                          # no host named
    {"SAME_REPO": "true", "CHANGED_FILES": '["a.py", ".github/workflows/tests.yml"]'},  # edits CI
])
def test_tests_yml_keeps_these_pull_requests_on_github_hosted(tmp_path, change):
    hosted, own = _generate(tmp_path, **{**PR, **change})
    assert own == [] and len(hosted) >= 2 and {s["runs_on"] for s in hosted} == {HOSTED}


def test_main_pushes_keep_their_own_routing(tmp_path):
    hosted, own = _generate(tmp_path, EVENT_NAME="push", SAME_REPO="false", GH_REF="refs/heads/main",
                            CI_SELF_HOSTED_LAST_N="1", CI_PR_SELF_HOSTED_SLICES="8")
    assert own == [] and [s["runs_on"] for s in hosted].count(OURS) == 1


def test_our_slices_are_defined_on_main():
    jobs = _load("tests.yml")["jobs"]
    call = jobs["test-own-runners"]
    assert call["uses"] == "ANG-Ventures/hermes-agent/.github/workflows/pr-slices-own-runners.yml@main"
    assert call["if"] == "needs.generate.outputs.own_matrix != ''"
