"""ci.yaml's real `Generate test slices` step: which machines the planned slices ask for."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
HOSTED = '["ubuntu-latest"]'
OURS = '["self-hosted","universal-ci"]'


def _generate(tmp_path, **env) -> list[dict]:
    """Run the step's script on a small plugin scope; the slices of its `matrix` output."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8"))
    [step] = [s for s in workflow["jobs"]["detect"]["steps"] if s.get("id") == "matrix"]
    plugin = next(p.name for p in sorted((ROOT / "tests/plugins").iterdir()) if p.is_dir() and any(p.glob("test_*.py")))
    script = step["run"]
    assert "${{" not in script
    for name in ("scripts", "tests", "plugins"):
        (tmp_path / name).symlink_to(ROOT / name)
    out = tmp_path / "out"
    base = {k: "" for k in step["env"]}
    base.update({"slice_count": "4", "TEST_SCOPE": f"plugin:{plugin}", "CHANGED_FILES": '["plugins/x/a.py"]', "GITHUB_OUTPUT": str(out), **env})
    subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env={**os.environ, **base}, check=True, timeout=120)
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    return json.loads(outputs["matrix"])["slice"]


@pytest.mark.parametrize("same_repo", ["true", "false"])
def test_a_pull_request_runs_every_slice_on_github_hosted(tmp_path, same_repo):
    # A slice that names one of our hosts waits for as long as that host is down (t_f301f1c0): 11 pull-request
    # runs hung 15 to 58 min on 2026-12-26. The two CI_PR_* variables are the ones that sent slices there.
    slices = _generate(tmp_path, EVENT_NAME="pull_request", SAME_REPO=same_repo, GH_REF="refs/pull/1/merge",
                       CI_SELF_HOSTED_LAST_N="2", CI_PR_SELF_HOSTED_SLICES="1", CI_PR_OWN_RUNNER_HOSTS="fast-1")
    # Every planned slice is in the one matrix the `test` job runs: none was set aside for another job.
    planned = json.loads((tmp_path / "ci-overflow/matrix.json").read_text(encoding="utf-8"))["slice"]
    assert len(planned) >= 2 and slices == planned
    assert {s["runs_on"] for s in slices} == {HOSTED}


def test_main_pushes_keep_their_own_routing(tmp_path):
    slices = _generate(tmp_path, EVENT_NAME="push", SAME_REPO="false", GH_REF="refs/heads/main", CI_SELF_HOSTED_LAST_N="1")
    assert [s["runs_on"] for s in slices].count(OURS) == 1
