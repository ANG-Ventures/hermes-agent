"""A turn reads the skill index and the skill hints; it never walks the skill folders (t_db81792c).

Both used to walk every skill folder in front of each reply. The background refresh does it now, and
a skill added or edited by another process must still reach the turns that follow.
"""
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import tools.skill_search as ss
from agent import prompt_builder as pb, skill_folders, skill_utils, skills_refresh
from agent.skill_commands import reload_skills
from agent.skills_index_delta import stage_skills_index_note
from agent.system_prompt import _skills_prompt
from agent.turn_context import _merge_skill_hints, consume_skills_index_note
from tests.tools.test_skill_search import _ORCHARD_Q, _orchard, _set_config, _write_skill, home
from tests.waiting import wait_until
from tools import skill_usage
from hermes_cli.profiles import create_profile, delete_profile
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def skills(home):  # health: allow F811 -- pytest fixture
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _orchard(home)
    _set_config(home, suggestions=True)
    return home / "skills"


def _agent():
    return SimpleNamespace(valid_tool_names={"skills_list", "skill_view", "skill_manage"}, platform="discord",
                           provider="openrouter", api_mode="chat_completions", session_id="s1")


def _turn(agent, prompt):
    """The two skill steps of a turn: (index note, hint)."""
    stage_skills_index_note(agent, prompt, [])
    return consume_skills_index_note(agent), _merge_skill_hints(
        agent, [{"role": "user", "content": _ORCHARD_Q}], 0, _ORCHARD_Q, "")


@pytest.fixture
def folder_reads(monkeypatch):
    """Folders listed (``os.walk`` uses ``os.scandir`` too), as (thread, path)."""
    seen, real = [], os.scandir

    def scandir(path="."):
        seen.append((threading.current_thread(), os.fspath(path)))
        return real(path)
    monkeypatch.setattr(os, "scandir", scandir)
    return seen


def _by_this_thread(folder_reads):
    return [path for thread, path in folder_reads if thread is threading.current_thread()]


def test_a_turn_never_walks_the_skill_folders(skills, folder_reads):
    prompt = _skills_prompt(_agent())
    skills_refresh.clear()  # a restored prompt in a process that has kept nothing
    folder_reads.clear()
    assert _turn(_agent(), prompt) == ("", "")
    assert _by_this_thread(folder_reads) == []

    skills_refresh.refresh()
    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
    skills_refresh.refresh()
    folder_reads.clear()
    note, hint = _turn(_agent(), prompt)
    assert "    - terraform-ops: Plan infra." in note and "- orchard-ledger:" in hint
    assert _by_this_thread(folder_reads) == []


@pytest.fixture
def skill_stats(skills, monkeypatch):
    """Paths under the skills folder that this thread asked the filesystem about."""
    seen, me = [], threading.current_thread()

    def spy(name):
        real = getattr(os, name)

        def call(path=".", *args, **kwargs):
            if threading.current_thread() is me and not isinstance(path, int) and os.fspath(path).startswith(str(skills)):
                seen.append(os.fspath(path))
            return real(path, *args, **kwargs)
        monkeypatch.setattr(os, name, call)
    for name in ("stat", "lstat", "scandir"):
        spy(name)
    return seen


def test_a_second_new_session_does_not_look_at_the_skill_files(skills, skill_stats):
    """t_23b7c3c2: 4,112 stat calls per new session took 0.1 s alone and 10 to 17 s in a gateway with other turns."""
    first = _skills_prompt(_agent())
    assert [p for p in skill_stats if p.endswith("SKILL.md")]
    skill_stats.clear()

    assert _skills_prompt(_agent()) == first
    assert skill_stats == []

    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")  # another program's write
    skills_refresh.refresh()
    skill_stats.clear()
    assert "- terraform-ops: Plan infra." in _skills_prompt(_agent())
    assert skill_stats == []


def test_a_new_kind_of_session_uses_the_walk_of_the_last_pass(skills, skill_stats):
    """A subagent or another platform has its own index over the same files."""
    _skills_prompt(_agent())
    skills_refresh.refresh()
    skill_stats.clear()
    other = _agent()
    other.valid_tool_names = {"skills_list", "skill_view", "terminal"}

    assert "- orchard-ledger:" in _skills_prompt(other)
    assert not [p for p in skill_stats if p.endswith((".md", "orchard-ledger"))]


def test_a_new_session_right_after_a_wording_switch_has_the_new_paragraph(skills, tmp_path, monkeypatch):
    """The kept index is up to a pass old, and a session keeps the paragraph it starts with. The wording is the
    agent's own profile's, also on a thread bound to no profile."""
    own = _agent()
    own._session_db = SimpleNamespace(db_path=skills.parent / "state.db")
    assert "partially relevant" in _skills_prompt(own)
    (tmp_path / "launch").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    config = skills.parent / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\n  prompt_wording: calm\n", encoding="utf-8")
    assert "partially relevant" not in _skills_prompt(own)


def test_a_skill_this_process_wrote_is_in_the_next_new_session(skills):
    _skills_prompt(_agent())
    skills_refresh.refresh()
    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
    pb.clear_skills_system_prompt_cache()  # what every in-process writer calls
    assert "- terraform-ops: Plan infra." in _skills_prompt(_agent())


def test_a_new_session_after_reload_skills_has_the_hand_added_skill(skills):
    _skills_prompt(_agent())
    skills_refresh.refresh()
    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")  # by hand
    assert "terraform-ops" in [row["name"] for row in reload_skills()["added"]]
    assert "- terraform-ops: Plan infra." in _skills_prompt(_agent())


def test_a_new_session_follows_an_archive_and_a_restore_in_this_process(skills):
    """The curator moves skill folders inside the gateway."""
    skill_usage.mark_agent_created("orchard-ledger")
    assert "- orchard-ledger:" in _skills_prompt(_agent())
    for move, listed in ((skill_usage.archive_skill, False), (skill_usage.restore_skill, True)):
        skills_refresh.refresh()
        ok, message = move("orchard-ledger")
        assert ok, message
        assert ("- orchard-ledger:" in _skills_prompt(_agent())) is listed


@pytest.mark.parametrize("how", ["hermes", "hermes, same inode", "by hand"])
def test_a_recreated_profile_does_not_inherit_the_deleted_ones_skills(skills, tmp_path, monkeypatch, how):
    """The multiplexer outlives a profile: the kept index, hints and folder walks were keyed by its path alone."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    if how == "hermes, same inode":  # ext4 hands a freed inode number to the next folder
        monkeypatch.setattr(skill_utils, "_folder_identity", lambda folder: (1, 2, None))

    def session(tools=("skills_list", "skill_view", "skill_manage")):
        agent = _agent()
        agent.valid_tool_names = set(tools)
        token = set_hermes_home_override(root / "profiles" / "work")
        try:
            return _skills_prompt(agent), ss.build_skill_hints(_ORCHARD_Q)[1]
        finally:
            reset_hermes_home_override(token)

    def create():
        made = create_profile("work", no_alias=True, no_skills=True)
        _set_config(made, suggestions=True)
        return made

    old = create()
    _orchard(old)
    session()
    skills_refresh.refresh()
    prompt, hints = session()
    assert "orchard-ledger" in prompt and "orchard-ledger" in hints

    if how == "by hand":
        old.rename(tmp_path / "gone")  # still there, so its inode number is not free
    else:
        with patch("hermes_cli.profiles._cleanup_gateway_service"), patch("hermes_cli.profiles._stop_profile_backends"):
            delete_profile("work", yes=True)
    _write_skill(create() / "skills", "notes", "new-skill", "Take notes.")
    for tools in (("skills_list", "skill_view", "skill_manage"), ("skills_list", "skill_view", "terminal")):
        prompt, hints = session(tools)
        assert "new-skill" in prompt and "orchard-ledger" not in prompt and "orchard-ledger" not in hints


def test_a_new_session_does_not_trust_an_index_that_stopped_refreshing(skills, monkeypatch):
    _skills_prompt(_agent())
    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
    monkeypatch.setattr(skills_refresh, "SETTLED_MAX_AGE_SECONDS", 0.0)
    assert "- terraform-ops: Plan infra." in _skills_prompt(_agent())


def test_a_skill_added_and_edited_elsewhere_is_seen_without_a_turn_asking(skills, monkeypatch):
    """The file changes alone reach the next turn; nothing in this process announces them. The live
    interval leaves room for a slow pass inside a minute."""
    assert skills_refresh.REFRESH_SECONDS <= 30
    monkeypatch.setattr(skills_refresh, "REFRESH_SECONDS", 0.05)
    skills_refresh.expire()  # a thread already waiting out the long interval picks up the short one
    agent = _agent()
    prompt = _skills_prompt(agent)
    wait_until(lambda: _turn(_agent(), prompt)[1], timeout=20)

    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
    wait_until(lambda: "- terraform-ops: Plan infra." in _turn(_agent(), prompt)[0], timeout=20)
    _write_skill(skills, "devops", "terraform-ops", "Plan and apply infra.")
    wait_until(lambda: "- terraform-ops: Plan and apply infra." in _turn(_agent(), prompt)[0], timeout=20)
    wait_until(lambda: ss.build_skill_hints("plan and apply terraform infra")[1] == ["terraform-ops"], timeout=20)


def test_a_pass_walks_a_folder_once_for_both_answers(skills, monkeypatch):
    prompt = _skills_prompt(_agent())
    _turn(_agent(), prompt)
    ss.wait_for_background_builds()
    walks, real = [], skill_folders.walk
    monkeypatch.setattr(skill_folders, "walk", lambda top, *links: walks.append(top) or real(top, *links))
    skills_refresh.refresh()
    assert walks == [str(skills)]


def test_a_pass_that_began_before_a_prompt_was_built_does_not_undo_it(skills, monkeypatch):
    """Otherwise the turn would tell the model that a skill its own prompt lists is gone."""
    agent = _agent()
    _skills_prompt(agent)
    real, built = pb.build_skills_system_prompt, []

    def slow(**kwargs):
        old = real(**kwargs)
        if not built:  # the pass has its answer; a skill lands and a new prompt is built before it is published
            built.append("")
            _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
            skills_refresh.WALKED.set(None)
            built[0] = _skills_prompt(agent)
        return old
    monkeypatch.setattr(pb, "build_skills_system_prompt", slow)
    skills_refresh.clear()
    _skills_prompt(agent, kept=True)
    skills_refresh.refresh()
    assert "terraform-ops" in built[0] and _turn(agent, built[0])[0] == ""


def _broken():
    raise RuntimeError("this caller's context is gone")


def test_a_later_caller_repairs_an_entry_whose_first_caller_stopped_working():
    skills_refresh.clear()
    first_works = [True]
    key = ("search", ("a profile", "a cwd"))
    skills_refresh.fresh(key, lambda: "old" if first_works[0] else _broken())
    first_works[0] = False
    skills_refresh.refresh()
    assert skills_refresh.read(key, lambda: "new") == "old"  # the turn does not wait
    skills_refresh.refresh()
    assert skills_refresh.read(key, lambda: "new") == "new"


def test_an_answer_that_stops_refreshing_is_logged(caplog):
    skills_refresh.clear()
    key = ("search", ("a profile", "a cwd"))

    def warnings():
        return [r.getMessage() for r in caplog.records if r.name == skills_refresh.__name__ and r.levelname == "WARNING"]
    skills_refresh.fresh(key, lambda: "old")
    skills_refresh.read(key, _broken)
    skills_refresh.refresh()
    assert warnings() == []
    skills_refresh.refresh()
    assert len(warnings()) == 1 and "a profile" in warnings()[0]
    skills_refresh.read(key, lambda: "new")
    skills_refresh.refresh()  # works again: the count starts over
    skills_refresh.read(key, _broken)
    skills_refresh.refresh()
    assert len(warnings()) == 1


def test_a_slow_pass_is_followed_by_the_whole_interval(monkeypatch):
    """t_80e24f69: on a loaded host a pass took as long as the interval, so passes ran back to back in every worker."""
    clock, waits, stop = [1000.0], [], RuntimeError("enough")

    class Wake:
        def wait(self, seconds):
            waits.append(seconds)
            if len(waits) == 4:
                raise stop
            clock[0] += seconds

        def clear(self):
            pass

    def slow_pass(*, everything):
        clock[0] += 45.0
        if len(waits) == 2:
            skills_refresh.expire()  # a skill written during the pass is not lost
    monkeypatch.setattr(skills_refresh, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(skills_refresh, "_wake", Wake())
    monkeypatch.setattr(Wake, "set", lambda self: None, raising=False)
    monkeypatch.setattr(skills_refresh, "refresh", slow_pass)
    monkeypatch.setattr(skills_refresh, "_next_pass", 1000.0)
    with pytest.raises(RuntimeError, match="enough"):
        skills_refresh._loop()
    assert waits == [0.0, skills_refresh.REFRESH_SECONDS, 0.0, skills_refresh.REFRESH_SECONDS]


def test_nine_scopes_are_not_rebuilt_by_every_pass(tmp_path, skills):
    """A gateway serving more profiles than the index cache held rebuilt every index in every pass."""
    for n in range(9):
        profile = tmp_path / f"profile{n}"
        _write_skill(profile / "skills", "notes", f"note-{n}", "Write notes.")
        _set_config(profile, suggestions=True)
        token = set_hermes_home_override(profile)
        try:
            ss.build_skill_hints("write notes")
        finally:
            reset_hermes_home_override(token)
    skills_refresh.refresh()
    built = ss.search_stats()["index_builds"]
    skills_refresh.refresh()
    assert ss.search_stats()["index_builds"] == built >= 9


def test_switched_off_a_turn_sees_a_new_skill_itself_and_a_pass_does_nothing(skills):
    agent = _agent()
    prompt = _skills_prompt(agent)
    config = skills.parent / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "  background_refresh: false\n", encoding="utf-8")
    _write_skill(skills, "devops", "terraform-ops", "Plan infra.")
    note, hint = _turn(_agent(), prompt)
    assert "- terraform-ops: Plan infra." in note and "- orchard-ledger:" in hint

    ran = []
    skills_refresh.fresh(("search", "probe"), lambda: ran.append(1))
    skills_refresh.refresh()
    assert ran == [1]
