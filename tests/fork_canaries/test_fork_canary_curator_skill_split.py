"""Fork canary: ``hermes curator run`` splits an oversized local skill without losing a byte (A33).

Surface: ``agent/curator.py::run_curator_review`` -> ``_split_agent_tree`` -> ``agent/skill_split.py``.

A SKILL.md over the 100 KB patch cap silently refuses every edit. ``tests/agent/test_skill_split.py`` tests the
splitter alone and the curator suites stayed green with the call removed. Driven through the real CLI parser with
``curator.consolidate`` off, so no model is called.
"""

from __future__ import annotations

from hermes_constants import get_hermes_home
from tests.agent.test_curator_shared_e2e import _mk_big_skill


def _setup():
    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "curator:\n  enabled: true\n  consolidate: false\n  split_over_kb: 60\n", encoding="utf-8")
    skill = _mk_big_skill(home / "skills", "devops", "big-skill", kb=80)
    return skill, (skill / "SKILL.md").read_text(encoding="utf-8")


def test_curator_run_splits_the_oversized_skill_and_says_so(capsys):
    """RED-PROVABLE: in agent/curator.py ``run_curator_review`` replace
    ``_split_agent_tree(split_threshold, dry_run)`` with ``{"split": [], "errors": []}``, or make
    ``_split_agent_tree`` skip ``skill_split.plan_split``."""
    from agent.skill_split import join_split_skill
    from hermes_cli.curator import cli_main

    skill, original = _setup()
    assert cli_main(["run"]) == 0

    lean = (skill / "SKILL.md").read_text(encoding="utf-8")
    assert len(lean.encode("utf-8")) <= 60 * 1024 < len(original.encode("utf-8"))
    assert "-> see references/" in lean and list((skill / "references").glob("*.md"))
    assert "split 1 local" in capsys.readouterr().out
    assert join_split_skill(skill) is True
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == original


def test_curator_dry_run_reports_the_split_and_writes_nothing(capsys):
    """RED-PROVABLE: same call-site edit; the preview line disappears."""
    from hermes_cli.curator import cli_main

    skill, original = _setup()
    assert cli_main(["run", "--dry-run"]) == 0
    assert "split 1 local" in capsys.readouterr().out
    assert (skill / "SKILL.md").read_text(encoding="utf-8") == original
    assert not (skill / "references").exists()
