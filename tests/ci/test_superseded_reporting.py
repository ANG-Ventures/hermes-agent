"""A cancelled PR run must end without queueing its reporting jobs.

A new push cancels the PR's older run, but an ``always()`` job survives the cancel and
waits for a machine. The older run stays alive, and the per-PR concurrency group keeps the
new head at zero jobs until it ends. The real ``if:`` expressions are evaluated here for a
cancelled run and for a run in which only one job was cancelled: the second still needs a
red verdict.
"""
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from scripts.ci.evaluate_needs import evaluate_needs
from tests.ci import _gha_expr as gha

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
GATE, LABELS = "all-checks-pass", "review-labels"
STATUS_FUNCTIONS = ("always()", "cancelled()", "failure()", "success()")

RUN_CANCELLED = {"always": True, "cancelled": True, "failure": False, "success": False}
# A job timed out, was cancelled alone, or lost its machine: the run itself goes on.
JOB_CANCELLED = {"always": True, "cancelled": False, "failure": False, "success": False}
JOB_FAILED = {"always": True, "cancelled": False, "failure": True, "success": False}
ALL_GREEN = {"always": True, "cancelled": False, "failure": False, "success": True}

pytestmark = pytest.mark.parametrize("orchestrator", ["ci.yaml", "ci-local.yaml"])


def _jobs(orchestrator: str) -> dict:
    return YAML(typ="safe").load((WORKFLOWS / orchestrator).read_text(encoding="utf-8"))["jobs"]


def _runs(job: dict, status: dict, event: str = "pull_request", *, draft: bool = False,
          release: bool = False, fork: bool = False) -> bool:
    pull_request = {"draft": draft, "head": {"repo": {"full_name": "someone/fork" if fork else "o/r"}}}
    return gha.condition(job["if"], {
        "__status__": status,
        "github": {"event_name": event, "repository": "o/r", "ref": "refs/heads/main",
                   "event": {"pull_request": pull_request} if event == "pull_request" else {}},
        "inputs": {"release": release},
        "vars": {},
        "needs": {"detect": {"result": "success", "outputs": {"event_name": event, "ci_review": "true"}},
                  "repo-guards": {"result": "success", "outputs": {}}},
    })


@pytest.mark.parametrize("fork", [False, True])
def test_no_job_of_a_cancelled_pr_run_waits_for_a_machine(orchestrator, fork):
    # A job without a status function gets GitHub's implicit success(), false in a cancelled run.
    explicit = {name: job for name, job in _jobs(orchestrator).items()
                if any(fn in str(job.get("if", "")) for fn in STATUS_FUNCTIONS)}
    assert {GATE, LABELS} <= explicit.keys()
    assert [name for name, job in explicit.items() if _runs(job, RUN_CANCELLED, fork=fork)] == []


@pytest.mark.parametrize("status", [JOB_CANCELLED, JOB_FAILED, ALL_GREEN])
@pytest.mark.parametrize("name", [GATE, LABELS])
def test_a_live_pr_run_still_reports(orchestrator, name, status):
    job = _jobs(orchestrator)[name]
    assert _runs(job, status)
    assert _runs(job, status, fork=True)
    assert not _runs(job, status, draft=True)  # drafts skip CI, as before


@pytest.mark.parametrize("result", ["cancelled", "failure"])
def test_one_cancelled_or_failed_job_makes_the_verdict_red(orchestrator, result):
    needs = {name: {"result": "success", "outputs": {}} for name in _jobs(orchestrator)[GATE]["needs"]}
    assert evaluate_needs(needs) == {}
    needs["tests"]["result"] = result
    assert "tests" in evaluate_needs(needs)


@pytest.mark.parametrize(("event", "release"), [
    ("push", False), ("merge_group", False), ("workflow_dispatch", False),
    ("workflow_dispatch", True), ("push", True),
])
@pytest.mark.parametrize("status", [RUN_CANCELLED, JOB_CANCELLED, JOB_FAILED, ALL_GREEN])
def test_other_events_always_get_a_verdict(orchestrator, event, release, status):
    assert _runs(_jobs(orchestrator)[GATE], status, event, release=release)


def test_a_cancelled_gate_cannot_conclude_skipped(orchestrator):
    # In a cancelled run GitHub concludes a `runs-on` job `cancelled` but a `uses:` job
    # `skipped`, and a skipped required check counts as passing.
    gate = _jobs(orchestrator)[GATE]
    assert "runs-on" in gate and "uses" not in gate
