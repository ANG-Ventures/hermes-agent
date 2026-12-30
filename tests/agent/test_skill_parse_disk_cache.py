"""SKILL.md parse cache persisted under the profile home (t_1f142f7a).

A detached delegation child (`python -m tools.delegate_detached`) is a fresh process: the in-process parse cache
(t_67b52d2f) starts empty there, so each child re-parsed every SKILL.md in the external dirs. The parsed entries
now live in <home>/cache/skill_parse_cache.json too, each still checked against the file's stat signature.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agent import prompt_builder as pb, skill_parse_cache as cache

REPO = Path(__file__).resolve().parents[2]
CACHE_NAME = "cache/skill_parse_cache.json"
LEGACY_NAME = ".skill_parse_cache.json"  # the pre-t_8b2b7312 home, at the profile root


def _fresh_process_state():
    """What a new process starts with: no rendered index, no parsed entries, no cache file loaded."""
    pb.clear_skills_system_prompt_cache()
    for name in ("_SKILL_PARSE_CACHE", "_SKILL_PARSE_DISK", "_SKILL_PARSE_DISK_NEW"):
        getattr(cache, name).clear()


def _skill(root, rel, name, desc):
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8")
    return d / "SKILL.md"


def _profile(home, shared):
    _skill(home / "skills", "tools/local-one", "local-one", "Local skill one")
    (home / "config.yaml").write_text(f"skills:\n  external_dirs:\n    - {shared}\n", encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home, shared = tmp_path / "home", tmp_path / "shared"
    for i in range(6):
        _skill(shared, f"ops/ext-{i}", f"ext-{i}", f"External skill {i}")
    _profile(home, shared)
    monkeypatch.setenv("HERMES_HOME", str(home))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _fresh_process_state()
    yield home, shared
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _fresh_process_state()


def _build(home, promoted=None):
    return pb.build_skills_system_prompt(skills_dir_override=home / "skills",
                                         promoted_skills=frozenset(promoted) if promoted else None)


def _count_parses(monkeypatch):
    calls = []
    real = cache.parse_frontmatter

    def counting(content):
        calls.append(1)
        return real(content)

    monkeypatch.setattr(cache, "parse_frontmatter", counting)
    return calls


def _child_build(home):
    """Build the index in a NEW interpreter; returns (index text, parse_frontmatter calls made there)."""
    code = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {str(REPO)!r})
        from pathlib import Path
        from agent import prompt_builder as pb, skill_parse_cache as cache
        calls = []
        real = cache.parse_frontmatter
        cache.parse_frontmatter = lambda c: (calls.append(1), real(c))[1]
        out = pb.build_skills_system_prompt(skills_dir_override=Path({str(home / "skills")!r}))
        print(json.dumps({{"out": out, "parses": len(calls)}}))
    """)
    env = dict(os.environ, HERMES_HOME=str(home))
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    return data["out"], data["parses"]


def test_fresh_process_with_file_builds_same_bytes_without_parsing(home):
    h, _ = home
    direct = _build(h)  # no file yet: direct parse, then written
    assert (h / CACHE_NAME).is_file()
    out, parses = _child_build(h)
    assert out == direct
    # The profile-local skill rides the existing index snapshot; every external SKILL.md came from the file.
    assert parses == 0
    # And a fresh process with no file gives the same bytes.
    (h / CACHE_NAME).unlink()
    out_nofile, parses_nofile = _child_build(h)
    assert out_nofile == direct and parses_nofile >= 6


def test_changed_skill_md_invalidates_its_entry(home):
    h, shared = home
    assert "External skill 1" in _build(h)
    path = shared / "ops/ext-1/SKILL.md"
    path.write_text("---\nname: ext-1\ndescription: Rewritten text\n---\nbody\n", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))  # coarse-mtime filesystems
    _fresh_process_state()
    out = _build(h)
    assert "Rewritten text" in out and "External skill 1" not in out
    # The file now carries the new entry: the next fresh process sees the rewrite without parsing it.
    _fresh_process_state()
    out2, parses = _child_build(h)
    assert out2 == out and parses == 0


@pytest.mark.parametrize("payload", [
    "{not json",
    json.dumps({"version": 999, "entries": {}}),
    json.dumps({"version": 1, "parser": "someone-else", "entries": {}}),
    json.dumps(["a", "list"]),
])
def test_corrupt_or_foreign_file_falls_back_to_direct_parse(home, monkeypatch, payload):
    h, _ = home
    expected = _build(h)
    (h / CACHE_NAME).write_text(payload, encoding="utf-8")
    _fresh_process_state()
    calls = _count_parses(monkeypatch)
    assert _build(h) == expected
    assert len(calls) >= 6, "a bad cache file must mean a direct parse"
    # ...and the file is replaced by a usable one.
    _fresh_process_state()
    calls.clear()
    assert _build(h) == expected and calls == []


def test_entry_with_stale_signature_is_not_used(home, monkeypatch):
    h, shared = home
    _build(h)
    data = json.loads((h / CACHE_NAME).read_text(encoding="utf-8-sig"))
    key = str(shared / "ops/ext-2/SKILL.md")
    data["entries"][key][1] = {"name": "ext-2", "description": "Poisoned"}
    data["entries"][key][2] = "Poisoned"
    data["entries"][key][0][0] += 1  # signature no longer matches the file
    (h / CACHE_NAME).write_text(json.dumps(data), encoding="utf-8")
    _fresh_process_state()
    out = _build(h)
    assert "Poisoned" not in out and "External skill 2" in out


def test_concurrent_writers_leave_a_valid_file(home):
    h, _ = home
    procs = []
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(REPO)!r})
        from pathlib import Path
        from agent import prompt_builder as pb, skill_parse_cache as cache
        pb.build_skills_system_prompt(skills_dir_override=Path({str(h / "skills")!r}))
    """)
    env = dict(os.environ, HERMES_HOME=str(h))
    for _ in range(7):  # seven children starting at once, as in a review-desk fan-out
        procs.append(subprocess.Popen([sys.executable, "-c", code], cwd=str(REPO), env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
    for p in procs:
        _, err = p.communicate(timeout=120)
        assert p.returncode == 0, err[-2000:]
    data = json.loads((h / CACHE_NAME).read_text(encoding="utf-8-sig"))
    assert data["version"] == cache._SKILL_PARSE_DISK_VERSION and len(data["entries"]) >= 6
    assert not [p for p in h.iterdir() if p.name.endswith(".tmp")], "a writer left its temp file behind"
    _fresh_process_state()
    expected = _build(h)
    out, parses = _child_build(h)
    assert out == expected and parses == 0


def test_flush_replaces_a_symlinked_cache_path_not_its_target(home):
    """Prism 839e74cec797: the write must not follow a symlink at the cache path into another file."""
    h, _ = home
    soul = h / "SOUL.md"
    soul.write_text("identity text\n", encoding="utf-8")
    (h / CACHE_NAME).parent.mkdir()
    (h / CACHE_NAME).symlink_to(soul)
    _build(h)  # every external skill is a miss, so the flush writes
    assert soul.read_text(encoding="utf-8-sig") == "identity text\n"
    assert not (h / CACHE_NAME).is_symlink()
    assert len(json.loads((h / CACHE_NAME).read_text(encoding="utf-8-sig"))["entries"]) >= 6


def test_disk_hit_of_one_profile_is_not_served_to_another(tmp_path, monkeypatch):
    """Prism 6c2d86eedace: an entry read from A's file must not reach B through the process-wide cache."""
    shared = tmp_path / "shared"
    shared_skill = _skill(shared, "ops/ext-0", "ext-0", "External skill 0")
    a, b = tmp_path / "a", tmp_path / "b"
    _profile(a, shared)
    _profile(b, shared)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "unused-home"))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _fresh_process_state()
    try:
        pb.build_skills_system_prompt(skills_dir_override=a / "skills")
        data = json.loads((a / CACHE_NAME).read_text(encoding="utf-8-sig"))
        entry = data["entries"][str(shared_skill)]
        entry[1] = {"name": "ext-0", "description": "From A's file"}
        entry[2] = "From A's file"  # signature left matching the file
        (a / CACHE_NAME).write_text(json.dumps(data), encoding="utf-8")
        _fresh_process_state()
        assert "From A's file" in pb.build_skills_system_prompt(skills_dir_override=a / "skills")
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        out_b = pb.build_skills_system_prompt(skills_dir_override=b / "skills")
        assert "External skill 0" in out_b and "From A's file" not in out_b
    finally:
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        _fresh_process_state()


def test_two_profiles_keep_separate_files(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    _skill(shared, "ops/ext-0", "ext-0", "External skill 0")
    a, b = tmp_path / "a", tmp_path / "b"
    _profile(a, shared)
    _profile(b, shared)
    _skill(b / "skills", "tools/only-b", "only-b", "Profile B only")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "unused-home"))
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    _fresh_process_state()
    try:
        pb.build_skills_system_prompt(skills_dir_override=a / "skills")
        assert (a / CACHE_NAME).is_file() and not (b / CACHE_NAME).exists()
        # Poison A's file with an entry for B's skill (valid signature): B must never read A's file.
        b_skill = b / "skills/tools/only-b/SKILL.md"
        data = json.loads((a / CACHE_NAME).read_text(encoding="utf-8-sig"))
        data["entries"][str(b_skill)] = [list(pb.file_signature(os.stat(b_skill))),
                                         {"name": "only-b", "description": "From A's file"}, "From A's file"]
        (a / CACHE_NAME).write_text(json.dumps(data), encoding="utf-8")
        _fresh_process_state()
        pb.build_skills_system_prompt(skills_dir_override=a / "skills")
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        out_b = pb.build_skills_system_prompt(skills_dir_override=b / "skills")
        assert "Profile B only" in out_b and "From A's file" not in out_b
        assert (b / CACHE_NAME).is_file()
    finally:
        pb.clear_skills_system_prompt_cache(clear_snapshot=True)
        _fresh_process_state()


def test_parser_fingerprint_is_taken_at_import(home, monkeypatch):
    """Prism b04b6ae2e5ed: a process that imported the old parser must keep stamping (and accepting) the OLD
    fingerprint after a deploy changes the parser files' stat, and a process on the new code rejects its file."""
    h, _ = home
    at_import = cache._SKILL_PARSER_FINGERPRINT
    redeployed = [[sig[0] + 1, *sig[1:]] for sig in at_import]
    monkeypatch.setattr(cache, "_skill_parser_fingerprint", lambda: redeployed)  # the files' stat changed after import
    expected = _build(h)
    assert json.loads((h / CACHE_NAME).read_text(encoding="utf-8-sig"))["parser"] == at_import
    _fresh_process_state()
    calls = _count_parses(monkeypatch)
    assert _build(h) == expected and calls == [], "this process must still accept its own import-time stamp"
    # A process that imported the new parser has the new fingerprint: the old-parser file is not used.
    monkeypatch.setattr(cache, "_SKILL_PARSER_FINGERPRINT", redeployed)
    _fresh_process_state()
    assert _build(h) == expected and len(calls) >= 6


def test_cache_file_lives_under_cache_and_legacy_root_file_is_removed(home):
    h, _ = home
    (h / LEGACY_NAME).write_text("{}", encoding="utf-8")
    _build(h)
    assert (h / CACHE_NAME).is_file()
    assert not (h / LEGACY_NAME).exists(), "the old root-level file is removed on first use"


def test_named_profile_export_does_not_carry_the_cache_file(home, tmp_path, monkeypatch):
    """Prism adb7564c2bc9: the file holds absolute paths and frontmatter of skills outside the profile."""
    import tarfile

    from hermes_cli.profiles import export_profile

    h, _ = home
    _build(h)
    assert (h / CACHE_NAME).is_file()
    monkeypatch.setattr("hermes_cli.profiles._get_profiles_root", lambda: h.parent)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda n: h)
    monkeypatch.setattr("hermes_cli.profiles.validate_profile_name", lambda n: None)
    with tarfile.open(export_profile("home", str(tmp_path / "export.tar.gz")), "r:gz") as tf:
        names = tf.getnames()
    assert any(n.endswith("config.yaml") for n in names)
    assert not [n for n in names if "skill_parse_cache" in n]


def test_named_profile_export_skips_legacy_root_cache_before_any_prompt_build(home, tmp_path, monkeypatch):
    """Prism fb260dc9d493: a root .skill_parse_cache.json left by the prior release is excluded by the exporter
    itself, even when no prompt build has run yet to delete it."""
    import tarfile

    from hermes_cli.profiles import export_profile

    h, _ = home
    (h / ".skill_parse_cache.json").write_text('{"entries": {"/outside/SKILL.md": []}}', encoding="utf-8")
    monkeypatch.setattr("hermes_cli.profiles._get_profiles_root", lambda: h.parent)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda n: h)
    monkeypatch.setattr("hermes_cli.profiles.validate_profile_name", lambda n: None)
    with tarfile.open(export_profile("home", str(tmp_path / "export.tar.gz")), "r:gz") as tf:
        names = tf.getnames()
    assert any(n.endswith("config.yaml") for n in names)
    assert not [n for n in names if "skill_parse_cache" in n]
    assert (h / ".skill_parse_cache.json").is_file()  # export never mutates the live profile


def test_only_index_keys_are_kept_and_persisted(home):
    """Prism 3baa5a05b494: fields the index never reads are not serialised; a YAML date in one of them no longer
    keeps the skill out of the file."""
    h, shared = home
    d = shared / "ops/dated"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: dated\ndescription: Dated skill\ncreated: 2024-01-01\nauthor: someone\n"
        "metadata:\n  hermes:\n    tags: [a, b]\n    requires_tools: [terminal]\n---\nbody\n", encoding="utf-8")
    expected = _build(h)
    assert "Dated skill" in expected
    entry = json.loads((h / CACHE_NAME).read_text(encoding="utf-8-sig"))["entries"][str(d / "SKILL.md")]
    assert entry[1] == {"name": "dated", "metadata": {"hermes": {"requires_tools": ["terminal"]}}}
    assert entry[2] == "Dated skill"
    # The kept condition still gates the skill, from memory and from the file.
    gated = pb.build_skills_system_prompt(skills_dir_override=h / "skills", available_tools={"web_search"})
    assert "Dated skill" not in gated and "External skill 0" in gated
    _fresh_process_state()
    out, parses = _child_build(h)
    assert out == expected and parses == 0
