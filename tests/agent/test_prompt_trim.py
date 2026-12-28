"""``agent.prompt_trim``: a profile's sessions start without the skills index, and either off switch restores today's
prompt byte for byte at the next session start."""
import base64
from unittest.mock import patch

import pytest
import yaml

from agent import prompt_builder as pb
from agent.prompt_trim import OFF_FILE, SKILLS_POINTER, drop_soul_sections, profile_prompt_trim
from agent.skills_index_delta import stage_skills_index_note
from run_agent import AIAgent
from hermes_cli.kanban_loop_remote import make_home
from hermes_cli.kanban_loop_stub import home_tar

SOUL = """# Smith: SOUL.md

You are Smith.

## Identity

Builder.

## Voice

Terse.
```
## Git discipline (inside a fence)
```

## Git discipline

Small diffs.
"""
TOOLS = ("terminal", "skills_list", "skill_view", "skill_manage", "skill_search")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Not this checkout: its live `git status` is in the prompt, and one that times out makes two builds differ.
    empty = tmp_path / "cwd"
    empty.mkdir()
    monkeypatch.chdir(empty)
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    (tmp_path / "SOUL.md").write_text(SOUL, encoding="utf-8")
    skill = tmp_path / "skills" / "devops" / "docker-ops" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: docker-ops\ndescription: Run containers.\n---\nBody.\n", encoding="utf-8")
    return tmp_path


def _trim(home, enabled, sections=("Voice",)):
    (home / "config.yaml").write_text(yaml.safe_dump(
        {"agent": {"prompt_trim": {"enabled": enabled, "drop_soul_sections": list(sections)}}}), encoding="utf-8")


def _start(tools=TOOLS, platform="cli"):
    """A new session's agent, built the way every surface builds one, and its system prompt."""
    defs = [{"type": "function", "function": {"name": n, "description": n, "parameters": {"type": "object", "properties": {}}}}
            for n in tools]
    with (patch("tools.schemas.get_tool_definitions", return_value=defs), patch("agent.process_bootstrap.OpenAI")):
        agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_memory=True, platform=platform, session_id="s1")
        return agent, agent._build_system_prompt()


def test_trim_replaces_the_index_and_drops_only_the_named_text(home):
    today = _start()[1]
    assert "- docker-ops: Run containers." in today and "# Finishing the job" in today and "## Voice" in today
    _trim(home, True)
    prompt = _start()[1]
    assert SKILLS_POINTER in prompt and "docker-ops" not in prompt
    assert "# Finishing the job" not in prompt and "# Parallel tool calls" not in prompt
    assert "## Voice" not in prompt and "Terse." not in prompt and "inside a fence" not in prompt
    assert "Builder." in prompt and "## Git discipline\n\nSmall diffs." in prompt


@pytest.mark.parametrize("switch", ["config", "file"])
def test_each_off_switch_restores_todays_prompt_at_the_next_start(home, switch):
    today = _start()[1]
    _trim(home, True)
    running, trimmed = _start()
    assert trimmed != today
    if switch == "config":
        _trim(home, False)
    else:
        (home / OFF_FILE).touch()
    assert _start()[1] == today
    assert running._build_system_prompt() == trimmed      # a running conversation keeps its own prompt


def test_the_off_file_reaches_a_worker_on_a_pool_host(home, tmp_path, monkeypatch):
    """Its home is a copy without the file, packed on the board's host and unpacked on the pool host."""
    def dispatched():
        start = {"task": "t_1", "profile": "smith", "slots": {}, "registry": "",
                 "home": base64.b64encode(home_tar(home)).decode()}
        return make_home(start, tmp_path / "runs")

    _trim(home, True)
    before = dispatched()
    assert profile_prompt_trim(before).drop_soul_sections == ("Voice",)
    (home / OFF_FILE).touch()
    after = dispatched()
    assert profile_prompt_trim(after) is None
    assert sorted(p.name for p in after.iterdir()) == sorted(p.name for p in before.iterdir())  # nothing more is copied
    monkeypatch.setenv("HERMES_HOME", str(after))
    prompt = _start()[1]
    assert SKILLS_POINTER not in prompt and "## Voice" in prompt and "# Finishing the job" in prompt


def test_the_index_stays_where_skill_search_is_missing_and_for_subagents(home):
    _trim(home, True)
    no_search = tuple(t for t in TOOLS if t != "skill_search")
    assert "- docker-ops: Run containers." in _start(no_search)[1]
    assert SKILLS_POINTER not in _start(platform="subagent")[1]


def test_flipping_the_trim_between_turns_never_announces_the_whole_catalog(home):
    """A gateway builds an agent per turn against the stored prompt, so the two sides can disagree."""
    full_agent, full = _start()
    _trim(home, True)
    trimmed_agent, trimmed = _start()
    assert not stage_skills_index_note(trimmed_agent, full, [])
    assert not stage_skills_index_note(full_agent, trimmed, [])


@pytest.mark.parametrize("name", ["Voices", "Smith: SOUL.md"])  # renamed; only a level-1 heading
def test_a_name_that_is_no_section_removes_nothing_and_is_logged(caplog, name):
    assert drop_soul_sections(SOUL, (name,)) == SOUL
    assert f"no section ['{name}']" in caplog.text


def test_inline_code_in_a_dropped_section_does_not_swallow_the_next_one():
    soul = "## Voice\n```make test```\nTerse.\n\n## Identity\nBuilder.\n"
    assert drop_soul_sections(soul, ("Voice",)) == "## Identity\nBuilder.\n"


def test_dropped_sections_use_none_of_the_size_limit(home, caplog):
    """The limit used to cut first: it kept a stub of the dropped section and lost the middle of a kept one."""
    kept = "KEEP " * 200                                # with "Identity": about 1,600 characters, under the limit below
    (home / "SOUL.md").write_text(f"## Identity\n{'a' * 500}\n## Voice\n{'b' * 3_000}\n## Git discipline\n{kept}\n")
    _trim(home, True)
    with (home / "config.yaml").open("a") as f:
        f.write("context_file_max_chars: 2000\n")
    prompt = _start()[1]
    assert kept.strip() in prompt and "b" * 50 not in prompt and "truncated SOUL.md" not in prompt
    assert "SOUL.md TRUNCATED" not in caplog.text and "no section" not in caplog.text


def test_a_malformed_value_leaves_the_trim_off(home):
    for raw in (None, True, "on", {"enabled": "false"}, {"drop_soul_sections": ["Voice"]}):
        (home / "config.yaml").write_text(yaml.safe_dump({"agent": {"prompt_trim": raw}}), encoding="utf-8")
        assert profile_prompt_trim(home) is None
