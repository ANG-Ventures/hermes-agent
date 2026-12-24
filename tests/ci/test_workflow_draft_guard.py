"""Fork (t_2a433671): a draft pull request starts no CI job; ``CI_RUN_ON_DRAFTS=1`` turns it back on.

Upstream has no such guard, so a parity merge that takes upstream's copy of a workflow drops it silently.
"""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

# Workflows whose jobs run on a draft on purpose, with the reason.
_RUNS_ON_DRAFTS: dict[str, str] = {}


def _on_pull_request(workflow: dict) -> bool:
    on = workflow.get("on", workflow.get(True))
    return "pull_request" in (on if isinstance(on, (list, dict)) else [on])


def _pull_request_workflows() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.iterdir() if p.suffix in {".yml", ".yaml"}
                  and _on_pull_request(yaml.safe_load(p.read_text(encoding="utf-8"))))


@pytest.mark.parametrize("name", _pull_request_workflows())
def test_no_first_job_runs_on_a_draft(name):
    if name in _RUNS_ON_DRAFTS:
        pytest.skip(_RUNS_ON_DRAFTS[name])
    jobs = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
    first = {job: spec for job, spec in jobs.items() if not spec.get("needs")}
    unguarded = [job for job, spec in first.items()
                 if "github.event.pull_request.draft" not in str(spec.get("if", "")) and spec.get("if") is not False]
    assert unguarded == [], f"{name}: add the draft guard of .github/workflows/nix.yml to {unguarded}"
