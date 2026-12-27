"""Fork settings inside workflow files that upstream also edits (parity slice 3, NO-GUARD lines of lanes 02, 46, 47).

A merge that takes upstream's step drops one of these without a conflict or a red job, so each is read here.
"""
import re
import runpy
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _jobs(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))["jobs"]


def _step(name: str, title: str) -> dict:
    found = [s for job in _jobs(name).values() for s in job.get("steps", []) if s.get("name") == title]
    assert len(found) == 1, f"{name}: {len(found)} steps named {title!r}"
    return found[0]


@pytest.mark.parametrize("title", [
    "Ratchet the PR against the base branch tip",
    "Run ruff + ty diff gate",
])
def test_the_new_lint_gates_report_and_do_not_block(title):
    # Ruling 2026-12-22: the code-health ratchet and the ty diff are advisory on the fork.
    assert _step("lint.yml", title)["continue-on-error"] is True


def test_every_static_guard_blocks_in_ci():
    # t_176d02e9: nine guards ran in a continue-on-error step, so main collected findings behind a green job.
    guards = runpy.run_path(str(ROOT / "scripts" / "check"))["_GUARDS"]
    lint = _step("lint.yml", "Run static guards")
    assert "--full" in lint["run"]  # a push to main judges the whole tree, not the diff
    blocking = [str(s.get("run", "")) for name in ("lint.yml", "repo-guards.yml") for job in _jobs(name).values()
                for s in job.get("steps", []) if not s.get("continue-on-error")]
    ran = {name for name, argv in guards.items()
           if name in re.split(r"[\s,']+", lint["run"]) or any(argv[0] in run for run in blocking)}
    assert ran == set(guards)
    assert not lint.get("continue-on-error")


def test_blob_size_and_prompt_surface_run_on_a_manual_run_only():
    steps = [s for job in _jobs("repo-guards.yml").values() for s in job["steps"]]
    for script in ("scripts/ci/check_blob_size.py", "pr_diff_report.py prompt-surface"):
        [step] = [s for s in steps if script in str(s.get("run", ""))]
        assert "inputs.event_name == 'workflow_dispatch'" in step["if"]


def test_install_e2e_reads_release_tags_from_upstream():
    # Releases are cut on NousResearch/hermes-agent; the fork's own tags are not releases.
    step = _step("install-e2e.yml", "Read release tags from upstream")
    assert "github.repository != 'NousResearch/hermes-agent'" in step["if"]
    assert "NousResearch/hermes-agent.git" in step["run"]


def test_a_push_to_main_never_cancels_the_windows_update_run():
    workflow = yaml.safe_load((ROOT / ".github/workflows/windows-install-update-e2e.yml").read_text(encoding="utf-8"))
    assert "github.ref != 'refs/heads/main'" in workflow["concurrency"]["cancel-in-progress"]
    assert "github.run_id" in workflow["concurrency"]["group"]


def test_yaml_and_mem0_stay_installable_for_the_fork():
    # The fork's mem0 provider installs from this extra, and its CI lints read workflows through PyYAML.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(req.startswith("mem0ai==") for req in project["project"]["optional-dependencies"]["mem0"])
    groups = [req for group in project["dependency-groups"].values() for req in group if isinstance(req, str)]
    assert any(req.startswith("pyyaml==") for req in groups)
    assert "lint" in project["tool"]["ruff"]
