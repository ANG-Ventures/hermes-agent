"""A lookup by name checks a few files; it walks the skill folders only when the name table cannot answer.

``skill_view`` walked every skill folder per lookup (10,000 file calls, 20 s in a busy gateway) and one
``skill_manage`` patch walked them seven times (t_e5b3bfc4). Every refresh here is run by the test
(``skills_refresh.refresh()``), as another process changes the files in between.
"""
import json
import os
import shutil
import threading

import pytest

from agent import skill_folders, skills_refresh
from tests.tools.test_skill_search import _set_config, _write_skill, home
from tools import skill_manager_tool as smt, skill_name_index, skills_tool as st

pytestmark = pytest.mark.skipif(os.name == "nt", reason="no settled file times: every name is read again")


@pytest.fixture
def skills(home, monkeypatch):  # health: allow F811 -- pytest fixture
    monkeypatch.setattr(skills_refresh, "REFRESH_SECONDS", 3600.0)
    monkeypatch.setattr(st, "mtime_is_racy", lambda ns: False)  # settled, without waiting two seconds
    monkeypatch.setattr(smt, "HERMES_HOME", home)
    _set_config(home)
    root = home / "skills"
    for i in range(30):
        _write_skill(root, f"cat{i % 3}", f"skill-{i}", "Use when testing.", body=f"Body {i}.")
    skills_refresh.clear()
    st.clear_skills_cache()
    yield root
    skills_refresh.clear()


@pytest.fixture
def folder_reads(skills, monkeypatch):
    """Skill folders this thread lists."""
    seen, real, me = [], os.scandir, threading.current_thread()

    def scandir(path="."):
        if threading.current_thread() is me and isinstance(path, (str, os.PathLike)) and str(path).startswith(str(skills)):
            seen.append(os.fspath(path))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    return seen


def _declaring(root, category, folder, name, body=""):
    """SKILL.md in ``<category>/<folder>`` whose header says ``name: <name>``."""
    path = _write_skill(root, category, folder, "Use when testing.", body=body) / "SKILL.md"
    path.write_text(path.read_text(encoding="utf-8").replace(f"name: {folder}", f"name: {name}"), encoding="utf-8")
    return path


def _view(name):
    return json.loads(st.skill_view(name))


def _warm(name="skill-1"):
    _view(name)  # asks for the table
    skills_refresh.refresh()


def _patch(name, old="Body", new="Text"):
    return json.loads(smt.skill_manage(action="", name="", operations=[
        {"action": "patch", "name": name, "old_string": old, "new_string": new}]))


def test_a_warm_view_reads_a_few_folders(skills, folder_reads):
    assert _view("skill-7")["success"]
    assert len(folder_reads) > 30  # no table yet: today's walk
    skills_refresh.refresh()
    folder_reads.clear()
    for name in ("skill-7", "cat2/skill-8", "skill-9"):
        assert _view(name)["success"]
    assert len(folder_reads) <= 6, folder_reads


def test_a_pass_walks_the_folders_once_for_the_index_and_the_table(skills, monkeypatch):
    from agent.prompt_builder import build_skills_system_prompt
    skills_refresh.fresh(("index", "probe"), build_skills_system_prompt)
    _warm()
    walks, real = [], skill_folders.walk
    monkeypatch.setattr(skill_folders, "walk", lambda top, *links: walks.append(top) or real(top, *links))
    skills_refresh.refresh()
    assert walks == [str(skills)]


def test_a_second_skill_of_the_same_name_is_refused_after_one_refresh(skills):
    _warm()
    _write_skill(skills, "cat9", "skill-1", "Use when testing.", body="Another skill.")
    skills_refresh.refresh()
    refused = _view("skill-1")
    assert not refused["success"] and sorted(refused["load_names"]) == ["cat1/skill-1", "cat9/skill-1"]


def test_skill_manage_refuses_a_shared_display_name_at_once(skills):
    """The table still says one skill holds the name; the walk before the write sees both."""
    first = _declaring(skills, "cat0", "dir-a", "shown", body="Body a.")
    smt._table_guess("shown")  # asks for the table
    skills_refresh.refresh()
    assert smt._table_guess("shown") == first.parent
    second = _declaring(skills, "cat1", "dir-b", "shown", body="Body b.")
    assert smt._table_guess("shown") == first.parent
    assert not _patch("shown")["success"]
    assert "Body a." in first.read_text(encoding="utf-8") and "Body b." in second.read_text(encoding="utf-8")


def test_a_lock_the_table_does_not_show_yet_still_stops_the_write(skills, monkeypatch):
    """The preflight asks the table, which names the old holder; the walk finds a locked skill instead."""
    from tools import skill_usage
    old = _declaring(skills, "cat0", "dir-a", "shown", body="Body a.")
    smt._table_guess("shown")
    skills_refresh.refresh()
    skill_usage.set_locked("shown-dir", True)
    new = _declaring(skills, "cat1", "shown-dir", "shown", body="Body b.")
    preflight = smt._background_review_preflight

    def then_the_old_holder_goes(action, name):
        try:
            return preflight(action, name)
        finally:
            shutil.rmtree(old.parent, ignore_errors=True)
    monkeypatch.setattr(smt, "_background_review_preflight", then_the_old_holder_goes)
    result = json.loads(smt.skill_manage(action="patch", name="shown", old_string="Body", new_string="Text"))
    assert result.get("_locked") and "Body b." in new.read_text(encoding="utf-8")


@pytest.mark.parametrize("batch", [False, True])
def test_a_lock_on_the_old_holder_does_not_stop_a_write_to_the_new_one(skills, batch):
    """The table still names the old, locked holder of the display name; the walk finds the new one."""
    from tools import skill_usage
    old = _declaring(skills, "cat0", "dir-a", "shown", body="Body a.")
    smt._table_guess("shown")
    skill_usage.set_locked("dir-a", True)
    skills_refresh.refresh()
    assert smt._table_guess("shown") == old.parent
    assert _patch("shown").get("_locked")  # it does hold the name: refused
    new = _write_skill(skills, "cat1", "shown", "Use when testing.", body="Body b.") / "SKILL.md"
    assert smt._table_guess("shown") == old.parent
    op = {"action": "patch", "name": "shown", "old_string": "Body", "new_string": "Text"}
    result = _patch("shown") if batch else json.loads(smt.skill_manage(**op))
    assert result["success"], result
    assert "Text b." in new.read_text(encoding="utf-8") and "Body a." in old.read_text(encoding="utf-8")


def test_a_target_that_moved_during_the_wait_for_its_lock_is_locked_too(skills, monkeypatch):
    """Another profile holds the target's lock and moves the skill meanwhile: the write locks the new place."""
    old = skills / "cat1" / "skill-1"
    first, real, taken = smt._skill_target_lock_path("skill-1"), smt.skill_file_lock, []

    def lock(path):
        if path == first and old.exists():  # the wait ends, and the skill has moved
            old.rename(skills / "cat2" / "skill-1")
        taken.append(path)
        return real(path)
    monkeypatch.setattr(smt, "skill_file_lock", lock)
    held = []
    handler = smt._ACTION_HANDLERS["patch"]
    monkeypatch.setitem(smt._ACTION_HANDLERS, "patch",
                        lambda args: held.append(set(smt._held_locks.paths)) or handler(args))
    result = json.loads(smt.skill_manage(action="patch", name="skill-1", old_string="Body", new_string="Text"))
    assert result["success"], result
    second = smt._skill_target_lock_path("skill-1")
    assert first in taken and second != first
    assert second in held[0] and first not in held[0]
    assert not smt._held_locks.paths


@pytest.mark.parametrize("batch", [False, True])
def test_a_moved_skill_of_an_unmounted_shared_group_is_locked_too(skills, monkeypatch, batch):
    """No walk finds such a skill, so only a second library lookup shows that it moved during the wait."""
    library = skills.parent / "skills-shared"
    old = _write_skill(library, "group-a", "far", "Use when testing.", body="Body far.")
    (library / "group-b").mkdir()
    monkeypatch.setattr(smt, "_exec_tier_refusal", lambda *_: None)  # its reader ships with a real library
    assert smt._find_skill("far") is None
    first, real = smt._skill_target_lock_path("far"), smt.skill_file_lock

    def lock(path):
        if path == first and old.exists():
            old.rename(library / "group-b" / "far")
        return real(path)
    monkeypatch.setattr(smt, "skill_file_lock", lock)
    held = []
    handler = smt._ACTION_HANDLERS["patch"]
    monkeypatch.setitem(smt._ACTION_HANDLERS, "patch",
                        lambda args: held.append(set(smt._held_locks.paths)) or handler(args))
    op = {"action": "patch", "name": "far", "old_string": "Body", "new_string": "Text"}
    result = _patch("far") if batch else json.loads(smt.skill_manage(**op))
    assert result["success"], result
    second = smt._skill_target_lock_path("far")
    assert second != first and second in held[0] and first not in held[0]
    assert not smt._held_locks.paths


def test_a_retried_refusal_is_still_checked_under_the_lock(skills, monkeypatch):
    """The table's refusal is lifted by the walk; then a locked skill takes the name before the lock is held."""
    from tools import skill_usage
    old = _declaring(skills, "cat0", "dir-a", "shown", body="Body a.")
    smt._table_guess("shown")
    skill_usage.set_locked("dir-a", True)
    skill_usage.set_locked("dir-b", True)
    skills_refresh.refresh()
    new = _write_skill(skills, "cat1", "shown", "Use when testing.", body="Body b.")
    preflight, late = smt._background_review_preflight, []

    def then_a_locked_skill_takes_the_name(action, name):
        refusal = preflight(action, name)
        if not late:
            assert refusal is None
            shutil.rmtree(new)
            shutil.rmtree(old.parent)
            late.append(_declaring(skills, "cat2", "dir-b", "shown", body="Body c."))
        return refusal
    monkeypatch.setattr(smt, "_background_review_preflight", then_a_locked_skill_takes_the_name)
    result = json.loads(smt.skill_manage(action="patch", name="shown", old_string="Body", new_string="Text"))
    assert result.get("_locked") and "Body c." in late[0].read_text(encoding="utf-8")


def test_changes_by_another_process(skills, folder_reads):
    _warm()
    _write_skill(skills, "cat0", "added", "Use when testing.")
    assert _view("added")["success"]  # not in the table: the walk finds it at once
    (skills / "cat1" / "skill-4").rename(skills / "cat1" / "renamed")
    shutil.rmtree(skills / "cat2" / "skill-5")
    assert _view("renamed")["success"]
    assert not _view("skill-5")["success"]  # its file is gone: the walk confirms it
    edited = skills / "cat0" / "skill-6" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8").replace("name: skill-6", "name: other"), encoding="utf-8")
    assert _view("skill-6")["name"] == "other" and _view("other")["success"]

    skills_refresh.refresh()
    folder_reads.clear()
    assert _view("added")["success"] and _view("renamed")["success"] and _view("other")["success"]
    assert len(folder_reads) <= 6, folder_reads
    assert not _view("skill-5")["success"]


def test_a_file_changed_by_another_process_is_looked_up_in_the_folders(skills, folder_reads):
    _warm()
    edited = skills / "cat1" / "skill-1" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "One more line.\n", encoding="utf-8")
    folder_reads.clear()
    assert "One more line." in _view("skill-1")["content"] and len(folder_reads) > 30
    skills_refresh.refresh()
    folder_reads.clear()
    assert _view("skill-1")["success"] and len(folder_reads) <= 2, folder_reads


@pytest.mark.parametrize("woken_by_a_write", [False, True])
def test_an_edit_by_this_process_shows_at_once_and_a_running_pass_does_not_undo_it(skills, monkeypatch, woken_by_a_write):
    _warm()
    if woken_by_a_write:  # the pass has then seen a newer write than the table it dropped
        skills_refresh.expire()
    real = skill_name_index._read_root.__wrapped__

    def slow(folder):
        root = real(folder)
        assert _patch("skill-1")["success"]  # lands while the pass holds its older answer
        return root
    monkeypatch.setattr(skill_name_index, "_read_root", slow)
    skills_refresh.refresh()
    table = skills_refresh.read((skills_refresh.NAMES, (str(skills),)), lambda: None)
    assert table is None
    assert "Text 1." in _view("skill-1")["content"]


def test_an_edit_walks_the_folders_once(skills, monkeypatch):
    smt._table_guess("skill-1")
    skills_refresh.refresh()
    walks, real = [], smt._iter_skill_dirs
    monkeypatch.setattr(smt, "_iter_skill_dirs", lambda root: walks.append(root) or real(root))
    assert _patch("skill-1")["success"]
    assert walks == [skills]


def test_an_unchanged_header_is_not_read_again_by_skill_manage(skills, monkeypatch):
    assert smt._find_skill("no-such") is None
    parsed = []
    monkeypatch.setattr(st.skills_tool_plugin, "_read_skill_text", lambda path: parsed.append(path))
    assert smt._find_skill("no-such") is None
    assert parsed == []


@pytest.mark.parametrize("key", ["name_index", "background_refresh"])
def test_switched_off_every_view_walks(skills, folder_reads, key):
    _warm()
    config = skills.parent / "config.yaml"
    config.write_text(f"skills:\n  {key}: false\n", encoding="utf-8")
    folder_reads.clear()
    assert _view("skill-7")["success"]
    assert len(folder_reads) > 30


@pytest.mark.require_symlinks
@pytest.mark.parametrize("loop", [False, True])
def test_the_table_and_the_walk_name_the_same_candidates(skills, loop):
    """Whatever the table is willing to answer is what the walk answers."""
    _write_skill(skills, "cat0", "twin", "Use when testing.")
    _write_skill(skills, "cat1", "twin", "Use when testing.")
    _declaring(skills, "cat1/deep/er", "nested", "shown")
    for flat in ("flat.md", "cat0/twin.md", "cat0/sub/low.md", "cat0/skill-0/owned.md", ".archive/skill-3.md",
                 "cat0/skill-0/references/skill-9.md"):
        (skills / flat).parent.mkdir(parents=True, exist_ok=True)
        (skills / flat).write_text("---\nname: x\n---\nBody\n", encoding="utf-8")
    (skills / "cat2" / "linked").symlink_to(skills / "cat0" / "skill-3", target_is_directory=True)
    if loop:  # the refresh pass sees each skill again through it; the walk prunes it
        (skills / "cat2" / "loop").symlink_to(skills, target_is_directory=True)
    (skills / "cat2" / "dangling.md").symlink_to(skills / "nowhere")
    outside = skills.parent / "outside"  # reached only through a link that the qualified name spells out
    outside.mkdir()
    for flat in (outside / "note.md", skills / "cat1" / "via" / "note.md"):
        flat.parent.mkdir(exist_ok=True)
        flat.write_text("---\nname: x\n---\nBody\n", encoding="utf-8")
    (skills / "cat0" / "via").symlink_to(outside, target_is_directory=True)
    dirs = [skills]
    table = skill_name_index.NameTable(dirs)
    names = ["flat", "twin", "low", "sub/low", "cat0/sub/low", "owned", "nested", "shown", "linked", "dangling",
             "cat1/twin", "cat1/deep/er/nested", "note", "via/note", "cat0/via/note", "x", "README", "absent", *(f"skill-{i}" for i in range(30))]
    answered = []
    for name in names:
        candidates = st._collect_skill_candidates(name, None, dirs, table.matches)
        if table.confirms(name, candidates):
            answered.append(name)
            if name != "skill-3":  # a flat file in an excluded folder does not compete with a real skill
                assert candidates == st._collect_skill_candidates(name, None, dirs), name
    assert loop or {"shown", "nested", "skill-0", "skill-29"} <= set(answered)
    assert not {"absent", "owned", "README", "flat", "low", "sub/low", "twin", "cat1/twin", "via/note"} & set(answered)


def _suggested(name):
    refused = _view(name)
    assert not refused["success"]
    return refused["available_skills"]


def _catalog_names():
    """What a failed lookup listed before the name table: the head of the full catalog."""
    st._SKILLS_CACHE.clear()  # not clear_skills_cache(): it drops the name table too
    return [s["name"] for s in st.sort_skills(st.find_all_skills())[:20]]


def test_a_failed_lookup_lists_names_without_building_the_catalog(skills, monkeypatch):
    _warm()
    expected = _catalog_names()
    monkeypatch.setattr(st, "find_all_skills", lambda **_: pytest.fail("built the whole catalog"))
    read, real = [], st._read_skill_text
    monkeypatch.setattr(st, "_read_skill_text", lambda path: read.append(path) or real(path))
    assert _suggested("nothing-like-it") == expected
    assert len(expected) == 20 and len(set(read)) == 20


def test_a_failed_lookup_lists_the_closest_names_first(skills, monkeypatch):
    for name in ("kanban-worker", "kanban-orchestrator", "aaa"):
        _write_skill(skills, "zoo", name, "Use when testing.")
    hidden = _write_skill(skills, "zoo", "kanban-wroke", "Use when testing.") / "SKILL.md"
    hidden.write_text(hidden.read_text(encoding="utf-8").replace("name:", "platforms: [nowhere]\nname:", 1), encoding="utf-8")
    _warm()
    monkeypatch.setattr(st, "find_all_skills", lambda **_: pytest.fail("built the whole catalog"))
    read, real = [], st._read_skill_text
    monkeypatch.setattr(st, "_read_skill_text", lambda path: read.append(path) or real(path))
    listed = _suggested("kanban-wroker")
    assert listed[0] == "kanban-worker" and not {"kanban-wroke", "aaa"} & set(listed)
    assert len(set(read)) <= len(listed) + 1  # the hidden one
    many = _suggested("skil-7")
    assert many[0] == "skill-7" and len(many) == 20


def test_a_close_name_renamed_or_removed_since_the_pass_is_left_out(skills):
    for name in ("kanban-worker", "kanban-worked", "kanban-works"):
        _write_skill(skills, "zoo", name, "Use when testing.")
    _warm()
    edited = skills / "zoo" / "kanban-worker" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8").replace("name: kanban-worker", "name: other"), encoding="utf-8")
    shutil.rmtree(skills / "zoo" / "kanban-worked")
    assert _suggested("kanban-wroker") == ["kanban-works"]


def test_a_failed_lookup_lists_what_the_catalog_lists(skills, monkeypatch):
    """Hidden, disabled, shadowed, same-name, uncategorized and badly named skills, and a declared name."""
    external = skills.parent / "external"
    monkeypatch.setattr("agent.skill_utils.get_external_skills_dirs", lambda: [external])
    _set_config(skills.parent, disabled=["skill-3", "cat1/twin"])
    _write_skill(external, "", "loose", "Use when testing.")
    _write_skill(external, "zoo", "skill-0", "Use when testing.", body="Shadowed by the profile's own.")
    _write_skill(skills, "cat0", "twin", "Use when testing.", body="One.")
    _write_skill(skills, "cat1", "twin", "Use when testing.", body="Two.")
    _declaring(skills, "cat0", "aaa", "shown")
    other_os = _declaring(skills, "cat0", "aab", "other-os")
    other_os.write_text(other_os.read_text(encoding="utf-8").replace("name:", "platforms: [nowhere]\nname:", 1), encoding="utf-8")
    _declaring(skills, "cat0", "aad", "17")
    _warm()
    expected = _catalog_names()
    assert {"loose", "shown", "cat0/twin"} <= set(expected)
    assert not {"other-os", "aad", "17", "skill-3", "cat1/twin"} & set(expected)
    assert st._listed_names_from_table(20) == expected == _suggested("absent")
    assert st._listed_names_from_table(100) == [s["name"] for s in st.sort_skills(st.find_all_skills())]


@pytest.mark.require_symlinks
def test_a_link_loop_leaves_the_listed_names_to_the_catalog(skills):
    (skills / "cat0" / "loop").symlink_to(skills, target_is_directory=True)
    _warm()
    assert st._listed_names_from_table(20) is None
    assert _suggested("absent") == _catalog_names()


def test_a_listed_name_changed_by_another_process_is_not_listed_from_the_table(skills):
    _warm()
    edited = skills / "cat0" / "skill-0" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8").replace("name: skill-0", "name: other"), encoding="utf-8")
    shutil.rmtree(skills / "cat0" / "skill-12")
    listed = _suggested("absent")
    assert "other" in listed and not {"skill-0", "skill-12"} & set(listed)


def test_switched_off_a_failed_lookup_builds_the_catalog(skills, monkeypatch):
    _warm()
    (skills.parent / "config.yaml").write_text("skills:\n  name_index: false\n", encoding="utf-8")
    built, real = [], st.find_all_skills
    monkeypatch.setattr(st, "find_all_skills", lambda **kw: built.append(1) or real(**kw))
    assert len(_suggested("absent")) == 20 and built == [1]
