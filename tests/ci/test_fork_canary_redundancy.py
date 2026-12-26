"""No test selection: only avoid provisioning unrelated tools on ordinary PRs."""
from pathlib import Path

import pytest
import yaml

from scripts.hermes_parity import canary_setup as setup

ROOT = Path(__file__).resolve().parents[2]
PR = dict(title="kanban: records", head="fix/records", commits=2)
CHANGE = ["hermes_cli/kanban_records.py", "tests/hermes_cli/test_kanban_records.py"]


def test_real_shards_keep_consumers():
    plans = [setup.plan(ROOT, (i, 6), CHANGE, **PR) for i in range(1, 7)]
    assert any(not apt for apt, _ in plans)
    assert any(not ink for _, ink in plans)
    for i, (apt, ink) in enumerate(plans, 1):
        files = setup.files_for_part(ROOT, (i, 6))
        for file in files:
            if file.startswith("tests/e2e/core/tui_pty/"):
                assert apt and ink
            if file.startswith("tests/e2e/core/cli_tmux/") or file in {
                "tests/agent/test_redact_cards.py", "tests/tools/test_web_extract_local_pdf.py",
            }:
                assert apt


@pytest.mark.parametrize("paths", [[], ["unknown"], ["pyproject.toml"], ["docs/sync/fork-features.json"],
                                   ["tests/conftest.py"], ["ui-tui/package.json"], ["tests/fixtures/child_env.py"],
                                   ["tests/hermes_cli/test_kanban_x.py\nother"], ["gateway/run.py"]])
def test_fallback(paths):
    assert setup.plan(ROOT, (1, 6), CHANGE + paths if paths else [], **PR) == (True, True)


@pytest.mark.parametrize("override", [dict(title="Merge upstream parity into main"), dict(head="sync/foo"),
                                      dict(head="parity/fix"), dict(commits=2000), dict(commits=0)])
def test_sync_or_incomplete(override):
    assert setup.plan(ROOT, (1, 6), CHANGE, **(PR | override)) == (True, True)


def test_workflow_defaults_to_full():
    job = yaml.safe_load((ROOT / '.github/workflows/fork-canary-lane.yml').read_text())['jobs']['canary-lane']
    steps = {s.get('name'): s for s in job['steps']}
    choose = steps['Check canary tool dependencies']
    from tests.ci._gha_expr import condition, render

    pr = {'title': 'kanban admit', 'head': {'repo': {'full_name': 'own'}}}
    github = {'event_name': 'pull_request', 'repository': 'own', 'event': {'pull_request': pr}}
    ctx = {'github': github, 'vars': {}, 'matrix': {'lane': 'files 1/6'}, 'env': {'FORK_CANARY_GATE': 'advisory'}}
    depth = job['steps'][0]['with']['fetch-depth']
    assert condition(choose['if'], ctx) and int(render(depth, ctx)) == 2
    for other in [dict(vars={'CI_FORK_CANARY_FULL': '1'}), dict(github=github | {'repository': 'fork'}),
                  dict(github=github | {'event_name': 'push'}), dict(github=github | {'event_name': 'workflow_dispatch'})]:
        assert not condition(choose['if'], ctx | other)
        assert int(render(depth, ctx | other)) == 1
    assert not condition(choose['if'], ctx | {'env': {'FORK_CANARY_GATE': 'required'}})
    assert choose['continue-on-error'] is True
    assert "steps.tools.outputs.ink != 'omit'" in steps['Build the Ink TUI']['if']
    assert "steps.tools.outputs.apt" in steps['Install the tools the canaries need']['run']
    assert 'if' not in steps['run the canaries']
