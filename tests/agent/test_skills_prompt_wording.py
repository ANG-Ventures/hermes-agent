"""``skills.prompt_wording``: ``default`` keeps the shipped bytes, ``calm`` swaps one paragraph and nothing else."""
import pytest

from agent.prompt_builder import build_skills_system_prompt, clear_skills_system_prompt_cache

# The shipped text around the paragraph, spelled out: comparing against the module's own constant would pin nothing.
DEFAULT_PARAGRAPH = (
    "Before replying, scan the skills below. If a skill matches or is even partially relevant to your task, you MUST "
    "load it with skill_view(name) and follow its instructions. Err on the side of loading — it is always better to "
    "have context you don't need than to miss critical steps, pitfalls, or established workflows. Skills contain "
    "specialized knowledge — API endpoints, tool-specific commands, and proven workflows that outperform "
    "general-purpose approaches. Load the skill even if you think you could handle the task with basic tools like "
    "{basic_tools}. Skills also encode the user's preferred approach, conventions, and quality standards for tasks "
    "like code review, planning, and testing — load them even for tasks you already know how to do, because the skill "
    "defines how it should be done here."
)
REST = """
If a skill has issues, fix it with skill_manage(action='patch').
After difficult/iterative tasks, offer to save as a skill. If a skill you loaded was missing steps, had wrong \
commands, or needed pitfalls you discovered, update it before finishing.

<available_skills>
  - demo-ops: Use when the demo needs operating.
</available_skills>

Only proceed without loading a skill if genuinely none are relevant to the task."""


def _home(path, config=""):
    skill = path / "skills" / "demo" / "demo-ops"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-ops\ndescription: Use when the demo needs operating.\n---\n\nBody.\n", encoding="utf-8")
    (path / "config.yaml").write_text(config, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _interactive_and_fresh(monkeypatch):
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)
    clear_skills_system_prompt_cache(clear_snapshot=True)
    yield
    clear_skills_system_prompt_cache(clear_snapshot=True)


@pytest.mark.parametrize("config", [
    "", "skills:\n  prompt_wording: default\n", "skills:\n  prompt_wording: loud\n", "skills:\n  prompt_wording: true\n",
], ids=["unset", "default", "unknown", "not-a-string"])
@pytest.mark.parametrize("tools, basic_tools", [
    (None, "web_search or terminal"), ({"skill_view", "terminal"}, "terminal"),
], ids=["any-tools", "no-web"])
def test_everything_but_calm_is_the_shipped_block_byte_for_byte(tmp_path, config, tools, basic_tools):
    home = _home(tmp_path / "home", config)
    prompt = build_skills_system_prompt(available_tools=tools, skills_dir_override=home / "skills")
    assert prompt == "## Skills\n" + DEFAULT_PARAGRAPH.format(basic_tools=basic_tools) + REST


def test_calm_replaces_only_the_paragraph(tmp_path):
    home = _home(tmp_path / "home", "skills:\n  prompt_wording: calm\n")
    prompt = build_skills_system_prompt(skills_dir_override=home / "skills")
    assert prompt.startswith("## Skills\n") and prompt.endswith(REST)
    paragraph = prompt.removeprefix("## Skills\n").removesuffix(REST)
    assert paragraph and "\n" not in paragraph and "skill_view(name)" in paragraph
    for pushy in ("MUST", "partially relevant", "Err on the side", "even if you think", "already know how to do"):
        assert pushy not in paragraph


def test_each_profile_in_one_process_gets_its_own_wording_and_a_flip_is_not_served_from_cache(tmp_path):
    calm = _home(tmp_path / "calm", "skills:\n  prompt_wording: calm\n")
    plain = _home(tmp_path / "plain")

    def pushes(home):
        return "partially relevant" in build_skills_system_prompt(skills_dir_override=home / "skills")

    assert [pushes(calm), pushes(plain), pushes(calm)] == [False, True, False]
    (calm / "config.yaml").write_text("skills:\n  prompt_wording: default\n", encoding="utf-8")
    assert pushes(calm)


def test_one_shot_text_ignores_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    calm, plain = _home(tmp_path / "calm", "skills:\n  prompt_wording: calm\n"), _home(tmp_path / "plain")
    assert (build_skills_system_prompt(skills_dir_override=calm / "skills")
            == build_skills_system_prompt(skills_dir_override=plain / "skills"))
