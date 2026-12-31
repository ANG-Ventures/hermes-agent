"""Per-file SKILL.md parse cache under the skills-index LRU (t_67b52d2f).

The rendered index is cached per render-input key (tools, toolsets, platform, compact/promoted sets), so a key the
LRU has not seen (every delegate_task child's brief) used to re-read and YAML-parse every SKILL.md in the external
dirs. The parse is now reused per file while its stat signature is unchanged; these tests pin that the output is the
same bytes, that edits and additions show up, that profiles stay apart, and that a broken cache falls back.
"""

import os

import pytest

from agent import prompt_builder as pb, skill_parse_cache


def _drop_parse_cache():
    skill_parse_cache._SKILL_PARSE_CACHE.clear()


def _skill(root, rel, name, desc):
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8")
    return d / "SKILL.md"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    shared = tmp_path / "shared"
    _skill(home / "skills", "tools/local-one", "local-one", "Local skill one")
    _skill(shared, "ops/ext-one", "ext-one", "External skill one")
    _skill(shared, "ops/ext-two", "ext-two", "External skill two")
    (home / "config.yaml").write_text(f"skills:\n  external_dirs:\n    - {shared}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _drop_parse_cache()
    yield home, shared
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _drop_parse_cache()


def _build(home, promoted=None):
    return pb.build_skills_system_prompt(skills_dir_override=home / "skills",
                                         promoted_skills=frozenset(promoted) if promoted else None)


def _count_parses(monkeypatch):
    calls = []
    real = skill_parse_cache.parse_frontmatter

    def counting(content):
        calls.append(1)
        return real(content)

    monkeypatch.setattr(skill_parse_cache, "parse_frontmatter", counting)
    return calls


def test_new_lru_key_reuses_parse_and_is_byte_identical(home, monkeypatch):
    h, _ = home
    first = _build(h)
    assert "External skill one" in first and "Local skill one" in first
    calls = _count_parses(monkeypatch)
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)  # force the full render path, parse cache kept
    warm = _build(h)
    assert calls == [], "unchanged SKILL.md files were parsed again"
    _drop_parse_cache()
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    direct = _build(h)
    assert warm == direct == first
    # A key the LRU has never seen (a subagent brief) is served from parsed entries too.
    calls.clear()
    _build(h, promoted={"not-a-skill"})
    assert calls == []


def test_changed_skill_md_invalidates(home):
    h, shared = home
    assert "External skill one" in _build(h)
    path = shared / "ops/ext-one/SKILL.md"
    path.write_text("---\nname: ext-one\ndescription: Rewritten text\n---\nbody\n", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))  # coarse-mtime filesystems
    out = _build(h, promoted={"other-key"})  # new LRU key: the path a gateway takes on its next subagent
    assert "Rewritten text" in out and "External skill one" not in out


def test_added_skill_md_appears(home):
    h, shared = home
    assert "ext-three" not in _build(h)
    _skill(shared, "ops/ext-three", "ext-three", "External skill three")
    assert "External skill three" in _build(h, promoted={"other-key"})


def test_two_profiles_do_not_share_entries(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    _skill(a / "skills", "tools/same-name", "same-name", "Profile A text")
    _skill(b / "skills", "tools/same-name", "same-name", "Profile B text")
    monkeypatch.setenv("HERMES_HOME", str(a))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _drop_parse_cache()
    try:
        out_a = pb.build_skills_system_prompt(skills_dir_override=a / "skills")
        out_b = pb.build_skills_system_prompt(skills_dir_override=b / "skills")
        assert "Profile A text" in out_a and "Profile B text" not in out_a
        assert "Profile B text" in out_b and "Profile A text" not in out_b
    finally:
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        _drop_parse_cache()


def test_cache_failure_falls_back_to_direct_parse(home, monkeypatch):
    h, _ = home
    expected = _build(h)
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _drop_parse_cache()

    def broken(_st):
        raise RuntimeError("signature exploded")

    monkeypatch.setattr(pb, "_build_skills_manifest", lambda _dir: {})  # it reads the same signature
    monkeypatch.setattr(skill_parse_cache, "file_signature", broken)
    assert _build(h) == expected
    assert not skill_parse_cache._SKILL_PARSE_CACHE, "a failed signature must not store an entry"


@pytest.mark.skipif(os.name != "posix", reason="symlink + '..' resolution is POSIX")
def test_symlink_dotdot_home_does_not_alias_another_profile(tmp_path, monkeypatch):
    # /base/link -> /store/subdir, so /base/link/../p resolves to /store/p while abspath() spells it /base/p.
    base, store = tmp_path / "base", tmp_path / "store"
    (store / "subdir").mkdir(parents=True)
    base.mkdir()
    (base / "link").symlink_to(store / "subdir")
    _skill(base / "p" / "skills", "ops/demo", "demo", "Base profile text")
    _skill(store / "p" / "skills", "ops/demo", "demo", "Store profile text")
    aliased = base / "link" / ".." / "p" / "skills"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "unused-home"))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _drop_parse_cache()
    try:
        out_base = pb.build_skills_system_prompt(skills_dir_override=base / "p" / "skills")
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)  # LRU miss, parse cache kept
        out_alias = pb.build_skills_system_prompt(skills_dir_override=aliased)
        assert "Base profile text" in out_base
        assert "Store profile text" in out_alias and "Base profile text" not in out_alias
    finally:
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        _drop_parse_cache()


def test_a_wider_index_limit_is_not_served_the_narrow_clip(home):
    """The cached description is width-independent: raising skills.index_desc_limit shows the whole text."""
    h, shared = home
    text = "Use when " + "a wide description must survive the cache " * 4 + "end"
    _skill(shared, "ops/ext-one", "ext-one", text)
    assert text not in _build(h)
    cfg = h / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "  index_desc_limit: 400\n", encoding="utf-8")
    assert text in _build(h)
