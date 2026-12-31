"""Exercise the initial planner's hosted label without dispatching a workflow."""

import yaml

from tests.ci.test_plumbing_runner_routing import MIRROR_LABELS, PLUMBING, WORKFLOWS, _resolve


def test_same_repo_pr_and_main_push_detect_leave_the_test_label():
    job = yaml.safe_load((WORKFLOWS / "ci.yaml").read_text())["jobs"]["detect"]
    route = job["runs-on"]
    assert not job.get("needs")
    for event in ("pull_request", "push"):
        assert _resolve(route, {}, event=event) == "ubuntu-24.04"
        assert _resolve(route, {"CI_DETECT_LEGACY": "1"}, event=event) == "ubuntu-latest"
    for event in ("merge_group", "workflow_dispatch", "workflow_call"):
        assert _resolve(route, {}, event=event) == "ubuntu-latest"
    for variables in ({}, {PLUMBING: MIRROR_LABELS}, {PLUMBING: "invalid"}):
        assert _resolve(route, variables, event="pull_request", head_repo="outside/fork") == "ubuntu-latest"
