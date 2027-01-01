"""A skill written in this process costs the next new session that skill, not all of them (t_23b7c3c2).

In the live gateway some session called ``skill_manage`` every 95 s. Each call threw the kept index and every file
digest away, so 79 of 82 slow prompt builds read ~2,100 skill files again on the turn, 8 s each.
"""
import json
import os
import shutil
import threading
from types import SimpleNamespace

import pytest

from agent import prompt_builder as pb, skill_utils, skills_refresh
from agent.system_prompt import _skills_prompt
from tests.tools.test_skill_search import _write_skill
from tools import skill_manager_tool
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def shared(tmp_path, monkeypatch):
    """A profile with one local skill and two shared folders, as last seen by two passes; no pass runs by itself."""
    monkeypatch.setattr(skills_refresh, "_loop", lambda: None)
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    one, two = tmp_path / "one", tmp_path / "two"
    _write_skill(home / "skills", "notes", "local-notes", "Take notes.")
    for n in range(4):
        _write_skill(one, "ops", f"ops-{n}", f"Operate {n}.")
        _write_skill(two, "art", f"art-{n}", f"Draw {n}.")
    (home / "config.yaml").write_text(f"skills:\n  external_dirs:\n    - {one}\n    - {two}\n", encoding="utf-8")
    skills_refresh.clear()
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _index(), _index("subagent")
    skills_refresh.refresh()
    skills_refresh.refresh()  # answered from the render cache: it must leave the next session as much as the first
    yield one
    skills_refresh.clear()


def _index(platform="discord", *promoted) -> str:
    return _skills_prompt(SimpleNamespace(
        valid_tool_names={"skills_list", "skill_view", "skill_manage"}, platform=platform, provider="openrouter",
        api_mode="chat_completions", session_id="s1", _delegate_skills=promoted)) or ""


def _from_scratch(*args):
    """The index as a process that kept nothing builds it."""
    skills_refresh.clear()
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    return _index(*args)


def _manage(action, name, **args):
    result = json.loads(skill_manager_tool.skill_manage(action, name, **args))
    assert result["success"], result


def _content(name, description, body="Steps."):
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\n{body}\n"


@pytest.fixture
def skill_reads(shared, monkeypatch):
    """Skill folders and files this thread asked the filesystem about."""
    seen, me = [], threading.current_thread()

    def spy(name):
        real = getattr(os, name)

        def call(path=".", *args, **kwargs):
            if threading.current_thread() is me and not isinstance(path, int) and os.path.basename(
                    os.path.dirname(path := os.fspath(path))) in {"ops", "art", *(f"{k}-{n}" for k in ("ops", "art") for n in range(4))}:
                seen.append(path)
            return real(path, *args, **kwargs)
        monkeypatch.setattr(os, name, call)
    for name in ("stat", "lstat", "scandir"):
        spy(name)
    return seen


def test_a_new_kind_of_session_reads_no_shared_skill(skill_reads):
    skill_reads.clear()
    assert "ops-1: Operate 1." in _index("subagent", "ops-1")
    assert skill_reads == []


@pytest.mark.parametrize("write", [
    lambda: _manage("patch", "ops-1", old_string="# ops-1", new_string="# ops-1 again"),
    lambda: _manage("write_file", "ops-1", file_path="references/more.md", file_content="More."),
], ids=["body", "reference"])
def test_a_write_that_changes_no_row_leaves_the_kept_index(skill_reads, write, monkeypatch):
    before = _index()
    write()
    monkeypatch.setattr(pb, "build_skills_system_prompt", lambda **_: pytest.fail("worked out again"))
    skill_reads.clear()
    assert _index() == before
    assert skill_reads == []


def test_after_a_changed_description_only_that_skill_is_read(skill_reads):
    _index()
    _manage("edit", "ops-1", content=_content("ops-1", "Use when operating one."))
    _manage("edit", "ops-1", content=_content("ops-1", "Use when operating it."))
    skill_reads.clear()
    for args in ((), ("subagent", "ops-1")):
        assert "ops-1: Use when operating it." in _index(*args)
    assert not [path for path in skill_reads if "ops-1" not in path]


@pytest.mark.parametrize("write", [
    lambda: _manage("edit", "ops-1", content=_content("ops-1", "Use when operating it.")),
    lambda: _manage("edit", "ops-1", content=_content("renamed", "Use when operating it.")),
    lambda: _manage("edit", "ops-1", content=_content("art-1", "Use when two share a name.")),
    lambda: _manage("create", "fresh", content=_content("fresh", "Use when new."), category="ops"),
    lambda: _manage("delete", "ops-1"),
    lambda: _manage("delete", "local-notes"),
], ids=["description", "renamed", "name taken", "create", "delete", "delete local"])
def test_the_index_after_a_write_is_the_one_built_from_scratch(shared, write):
    before = _index()
    write()
    kept = _index(), _index("subagent", "ops-2")
    assert kept[0] != before
    assert kept == (_from_scratch(), _from_scratch("subagent", "ops-2"))


def test_a_write_during_a_pass_is_not_lost_when_the_pass_ends(shared, monkeypatch):
    real, wrote = pb.build_skills_system_prompt, []

    def build(**kwargs):
        text = real(**kwargs)
        if not wrote:
            wrote.append(_manage("edit", "ops-1", content=_content("ops-1", "Use when operating it.")))
        return text
    monkeypatch.setattr(pb, "build_skills_system_prompt", build)
    _index()  # the pass works an answer out the way its newest caller would
    skills_refresh.refresh()
    assert wrote and "ops-1: Use when operating it." in _index()
    assert "ops-1: Use when operating it." in _index("subagent", "ops-1")


def test_a_row_edited_behind_a_later_write_is_not_taken_for_unchanged(shared):
    """Another program changes the row, then a write here changes only the body."""
    skill = shared / "ops" / "ops-1" / "SKILL.md"
    _index()
    skill.write_text(_content("ops-1", "Use when edited by hand."), encoding="utf-8")
    _manage("patch", "ops-1", old_string="Steps.", new_string="Other steps.")
    assert "ops-1: Use when edited by hand." in _index()


def _as(home, call, *args, **kwargs):
    """*call* the way a gateway that serves several profiles runs it for the one at *home*."""
    token = set_hermes_home_override(str(home))
    try:
        return call(*args, **kwargs)
    finally:
        reset_hermes_home_override(token)


def test_an_edit_behind_a_link_shows_in_every_profile_that_links_the_skill(shared, tmp_path):
    """Two profiles link one skill folder, a third lists the library itself; each edit, through any of them, shows."""
    library, homes = tmp_path / "library", [tmp_path / name for name in ("a", "b", "c")]
    _write_skill(library, "kept", "linked", "Old description.")
    for home in homes[:2]:
        (home / "skills").mkdir(parents=True)
        (home / "skills" / "linked").symlink_to(library / "kept" / "linked")
    (homes[2] / "skills").mkdir(parents=True)
    (homes[2] / "config.yaml").write_text(f"skills:\n  external_dirs:\n    - {library}\n", encoding="utf-8")

    for home in homes:
        assert "linked: Old description." in _as(home, _index)
    skills_refresh.refresh()
    assert {str(home / "skills") for home in homes} <= {root for _walk, root in skills_refresh._last_walks.seen}
    for n, writer in enumerate((homes[0], homes[2])):
        _as(writer, _manage, "edit", "linked", content=_content("linked", f"Description {n}."))
        for home in homes:
            assert f"linked: Description {n}." in _as(home, _index)


def test_an_edit_of_a_file_another_profile_links_as_its_skill_shows_there(shared, tmp_path):
    """The file is no skill where it is written, so nothing about the writer's own index changes."""
    other = tmp_path / "other"
    _manage("write_file", "ops-1", file_path="references/variant.md", file_content=_content("variant", "Old words."))
    (other / "skills" / "variant").mkdir(parents=True)
    (other / "skills" / "variant" / "SKILL.md").symlink_to(shared / "ops" / "ops-1" / "references" / "variant.md")
    _index(), _as(other, _index)
    skills_refresh.refresh()
    assert "variant: Old words." in _as(other, _index)
    _manage("write_file", "ops-1", file_path="references/variant.md", file_content=_content("variant", "New words."))
    kept = _as(other, _index)
    skills_refresh.refresh()
    assert "variant: New words." in _as(other, _index)  # by the next pass at the latest
    assert "variant: New words." in kept


def test_deleting_a_library_skill_removes_it_where_it_was_linked(shared, tmp_path):
    home = tmp_path / "home"
    (home / "skills" / "mine").symlink_to(shared / "ops" / "ops-1")
    _index(), skills_refresh.refresh()
    shutil.rmtree(shared / "ops" / "ops-1")
    pb.clear_skills_system_prompt_cache(written=shared / "ops" / "ops-1")
    kept = _index()
    assert "ops-1" not in kept and kept == _from_scratch()


@pytest.mark.parametrize("ours", ["local", "shared"])
def test_a_body_edit_that_makes_two_copies_differ_takes_the_bare_name_away(shared, tmp_path, ours):
    root = shared if ours == "shared" else tmp_path / "home" / "skills"
    for at in (root / "arxiv", root / "research" / "arxiv"):
        at.mkdir(parents=True)
        (at / "SKILL.md").write_text(_content("arxiv", "Find papers."), encoding="utf-8")
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    before = _index()
    skills_refresh.refresh()
    skill = root / "arxiv" / "SKILL.md"
    skill.write_text(_content("arxiv", "Find papers.", "New steps."), encoding="utf-8")
    pb.clear_skills_system_prompt_cache(clear_snapshot=True, written=skill.parent)
    kept = _index(), _index("subagent", "ops-2")
    assert kept[0] != before
    assert kept == (_from_scratch(), _from_scratch("subagent", "ops-2"))


def test_a_skill_written_inside_another_shows_at_once(shared):
    _index()
    for description in ("Use for child tasks.", "Use for other child tasks."):
        _manage("write_file", "ops-1", file_path="child/SKILL.md", file_content=_content("child", description))
        assert f"child: {description}" in _index()


def test_an_edit_beside_a_skill_for_another_environment_keeps_it_hidden(shared, monkeypatch):
    """After a restart the local rows come from the disk snapshot, and an edit reads only the edited one again."""
    monkeypatch.setitem(skill_utils._ENV_DETECT_CACHE, "docker", False)
    home = pb.get_hermes_home()
    _manage("create", "boxed", content="---\nname: boxed\ndescription: Use in a box.\nenvironments: [docker]\n---\n\nSteps.\n")
    assert "boxed" not in _from_scratch()
    skills_refresh.clear()
    pb.clear_skills_system_prompt_cache()
    assert (home / ".skills_prompt_snapshot.json").exists()
    assert "boxed" not in _index()
    _manage("edit", "local-notes", content=_content("local-notes", "Use when taking notes."))
    kept = _index()
    assert "local-notes: Use when taking notes." in kept and "boxed" not in kept


def test_a_kanban_skill_follows_the_profiles_opt_in(shared):
    """Prism bdf96c9da2f9: no skill file changes with the opt-in, so the first index built was served after it too."""
    config = pb.get_hermes_home() / "config.yaml"
    off = config.read_text(encoding="utf-8")
    _manage("create", "board", content="---\nname: board\ndescription: Use on a board.\nenvironments: [kanban]\n---\n\nSteps.\n")
    assert "Use on a board." not in _from_scratch()
    for text, offered in ((off + "toolsets: [kanban]\n", True), (off, False)):
        config.write_text(text, encoding="utf-8")
        assert ("Use on a board." in pb.build_skills_system_prompt()) is offered
        skills_refresh.refresh()
        assert ("Use on a board." in _index()) is offered  # the kept index, after its next pass


def test_a_header_no_row_can_be_made_of_costs_only_that_skill(shared):
    _index()
    _manage("edit", "ops-1", content="---\nname: ops-1\ndescription: Operate.\nplatforms: true\n---\n\nSteps.\n")
    kept = _index()
    assert "ops-1:" not in kept and "ops-2: Operate 2." in kept
    assert kept == _from_scratch()
