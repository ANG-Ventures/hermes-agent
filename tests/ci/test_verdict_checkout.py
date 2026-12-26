"""Exercise the final gate with just the trusted CI tools and no remote."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("workflow", ["ci.yaml", "ci-local.yaml"])
def test_verdict_reuses_checked_out_base(tmp_path, workflow):
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    steps = jobs["all-checks-pass"]["steps"]
    checkout = steps[0]["with"]
    assert checkout["sparse-checkout"] == "/scripts/ci/"
    assert checkout["sparse-checkout-cone-mode"] is False
    gate = next(s for s in steps if s.get("name", "").startswith("Quarantine list"))

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, text=True, stdin=subprocess.DEVNULL
        ).strip()

    git("init", "-q")
    tools = tmp_path / "scripts/ci"
    tools.mkdir(parents=True)
    (tools / "flake_quarantine.json").write_text('{"schema":1,"entries":[]}')
    checker = tools / "flake_quarantine.py"
    checker.write_text((ROOT / "scripts/ci/flake_quarantine.py").read_text())
    git("add", "scripts")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "base",
    )
    # A failed redundant fetch could silently take the fallback. Trace the call,
    # and require the committed checker, not a modified working copy.
    checker.write_text("raise SystemExit(42)")
    trace = tmp_path / "trace"
    subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            "gh() { cat scripts/ci/flake_quarantine.json; }\n" + gate["run"],
        ],
        cwd=tmp_path,
        check=True,
        stdin=subprocess.DEVNULL,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "BASE_SHA": git("rev-parse", "HEAD"),
            "GIT_TRACE": str(trace),
            "REPO": "test/repo",
            "HEAD_SHA": "head",
        },
    )
    assert "git fetch" not in trace.read_text()
