"""A card for a profile that runs without the skills index is warned about when it names no skill, never refused."""
import json
from pathlib import Path

import pytest

from agent.prompt_trim import OFF_FILE
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb

WARNING = "this card names no skill"


@pytest.fixture
def smith(tmp_path, monkeypatch):
    """Profile ``smith`` with the trim on and one skill, ``docker-ops``, in an external dir."""
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    shared = tmp_path / "shared"
    (shared / "docker-ops").mkdir(parents=True)
    (shared / "docker-ops" / "SKILL.md").write_text("---\nname: docker-ops\ndescription: x\n---\nbody\n")
    for name, enabled in (("smith", "true"), ("mason", "false")):
        profile = home / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(
            f"agent:\n  prompt_trim:\n    enabled: {enabled}\nskills:\n  external_dirs:\n    - {shared}\n")
    kb.init_db()
    return home / "profiles" / "smith"


def _create(assignee, body, *extra):
    out = kc.run_slash(f"--board default create 'card' --assignee {assignee} --body '{body}' {' '.join(extra)}")
    assert "Created t_" in out, out
    return out


@pytest.mark.parametrize("body, warned", [
    ("fix the parser", True),
    ("fix `parser.py` in `docker`", True),              # backticked, but not a skill
    ("follow `kanban-worker`", True),                   # every worker has it already
    ("use the `docker-ops` skill", False),
    ("do it\nskills: docker-ops", False),
    ("do it\n- **skills:** none", False),
    ("do it\n**Skills**: docker-ops", False),
    ("do it\n**skills:**", True),                       # names nothing
])
def test_warns_only_when_the_body_names_no_skill(smith, body, warned):
    assert (WARNING in _create("smith", body)) is warned


def test_a_skill_attached_to_the_card_counts(smith):
    assert WARNING not in _create("smith", "fix the parser", "--skill docker-ops")


def test_silent_for_a_profile_with_its_index_and_after_the_off_switch(smith):
    assert WARNING not in _create("mason", "fix the parser")
    (smith / OFF_FILE).touch()
    assert WARNING not in _create("smith", "fix the parser")


def test_the_create_tool_returns_the_warning(smith):
    from tools import kanban_tools as kt
    out = json.loads(kt._handle_create({"title": "card", "assignee": "smith", "body": "fix it",
                                        "unhomed": True, "board": "default"}))
    assert out["task_id"] and WARNING in out["skill_warning"]
