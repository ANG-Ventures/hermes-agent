"""The SKILL.md parse memo must skip unchanged files, re-parse edited ones, and never leak a shared value."""
import json
import os

import pytest

from agent import skills_refresh
from tools import skills_tool as st


@pytest.fixture
def skills_home(tmp_path, monkeypatch):
    skills = tmp_path / ".hermes" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(skills.parent))
    monkeypatch.setattr(st, "SKILLS_DIR", skills)
    st.clear_skills_cache()
    skills_refresh.clear()  # no background pass over an earlier test's folders reads files meanwhile
    yield skills
    st.clear_skills_cache()


def _write(skills, rel, name, desc="d"):
    (skills / rel).mkdir(parents=True, exist_ok=True)
    md = skills / rel / "SKILL.md"
    md.write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\nBody\n", encoding="utf-8")
    return md


def _count_parses(monkeypatch, marker):
    """Install a fresh counting parser; returns the list that grows on every parse of text containing *marker*."""
    real, seen = st._parse_frontmatter, []

    def counting(text):
        if marker in text:
            seen.append(1)
        return real(text)

    monkeypatch.setattr(st, "_parse_frontmatter", counting)
    return seen


def _lookup_and_rescan(name):
    assert json.loads(st.skill_view(name))["success"] is True  # declared-name lookup walks every file
    st._SKILLS_CACHE.clear()  # TTL-style rescan: drops catalog rows, keeps the parse memo
    return {s["name"] for s in st.find_all_skills()}


def test_unchanged_file_is_not_reparsed_but_edited_file_is(skills_home, monkeypatch):
    _write(skills_home, "cat/dir-a", "alpha")
    other = _write(skills_home, "cat/dir-b", "beta")
    seen = _count_parses(monkeypatch, "name: beta")
    _lookup_and_rescan("alpha")
    assert seen  # warm-up parses the other skill
    seen.clear()
    for _ in range(3):
        assert "beta" in _lookup_and_rescan("alpha")
    assert seen == []  # unchanged content: name lookup and catalog rescan both reuse the parse

    seen = _count_parses(monkeypatch, "name: beta")  # a replaced parser never gets the old results
    _lookup_and_rescan("alpha")
    assert seen

    other.write_text("---\nname: gamma\ndescription: d\n---\n\nBody\n", encoding="utf-8")
    seen = _count_parses(monkeypatch, "name: gamma")
    names = _lookup_and_rescan("gamma")
    assert seen and "gamma" in names and "beta" not in names


def test_memo_served_description_is_isolated_from_caller_mutation(skills_home, monkeypatch):
    seen = _count_parses(monkeypatch, "name: alpha")
    _write(skills_home, "cat/dir-a", "alpha", desc="[initial]")
    st.find_all_skills()[0]["description"].append("caller-only")
    seen.clear()
    st._SKILLS_CACHE.clear()
    assert st.find_all_skills()[0]["description"] == ["initial"]
    assert seen == []  # served from the memo, yet untouched by the earlier caller's mutation


@pytest.mark.skipif(os.name == "nt", reason="names are never kept on Windows")
def test_a_lookup_opens_only_the_files_that_changed(skills_home, monkeypatch):
    others = [_write(skills_home, f"cat/dir-{i}", f"declared-{i}") for i in range(5)]
    monkeypatch.setattr(st, "mtime_is_racy", lambda ns: False)  # settled, without waiting two seconds
    reads = []
    real = st.skills_tool_plugin._read_skill_text
    monkeypatch.setattr(st.skills_tool_plugin, "_read_skill_text", lambda path: reads.append(path) or real(path))
    dirs = [skills_home]
    find = lambda name: [md for _dir, md in st._collect_skill_candidates(name, None, dirs)]
    assert find("declared-3") == [others[3]]
    reads.clear()
    assert find("declared-4") == [others[4]] and reads == []

    others[2].write_text("---\nname: renamed\ndescription: d\n---\n\nBody\n", encoding="utf-8")
    assert find("renamed") == [others[2]] and reads == [others[2]]
    others[1].unlink()
    assert find("declared-1") == []
    st.clear_skills_cache()
    reads.clear()
    find("declared-0")
    assert len(reads) == 4  # an explicit reload reads every file again


def test_a_file_written_within_the_clock_tick_is_read_every_time(skills_home, monkeypatch):
    md = _write(skills_home, "cat/dir-a", "alpha")
    monkeypatch.setattr(st, "mtime_is_racy", lambda ns: True)
    assert st._declared_skill_name(md) == "alpha"
    assert str(md) not in st._DECLARED_NAMES
