"""pr-slices-own-runners.yml (t_799f973b): PR slices on our runners, defined on main where a PR cannot edit them."""
from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SAME_REPO = "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository"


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
    assert """github.run_attempt == 1 && '["self-hosted","universal-ci"]' || '["ubuntu-latest"]'""" in runs_on
