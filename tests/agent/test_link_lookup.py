"""t_65ab534b: the read deny-list looks each profile home up once, and still sees every link made, moved or removed."""
import os
import time
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from agent import file_safety, link_lookup
from tests.lock_releases import count_lock_releases

NAMES = ("auth.json", ".env", "vault", "cache/secrets.json", "platforms/whatsapp/session")


@pytest.fixture
def settled(monkeypatch):
    """Folders count as long unchanged, so what was found in them is kept."""
    monkeypatch.setattr(link_lookup, "_KNOWN", {})
    monkeypatch.setattr(link_lookup, "_SETTLED_S", -1e9)


def _next_tick(folder: Path) -> None:
    """Return once a change in *folder* gets another timestamp than one made before the call."""
    probe = folder / "tick"
    probe.touch()
    before, deadline = probe.stat().st_ctime_ns, time.monotonic() + 30
    while probe.stat().st_ctime_ns == before and time.monotonic() < deadline:
        os.utime(probe)


def _resolved(home: Path) -> list[Path]:
    links = link_lookup.LinkLookup()
    return [links.resolve(home, name) for name in NAMES]


_CHANGES = st.lists(st.tuples(st.sampled_from([*NAMES, "cache", "platforms", "platforms/whatsapp"]),
                              st.sampled_from(["file", "folder", "link", "remove"])), max_size=8)


@pytest.mark.platforms("posix")
@settings(max_examples=40)
@given(changes=_CHANGES)
def test_it_answers_as_resolve_does_after_every_change(changes, tmp_path_factory):
    root = tmp_path_factory.mktemp("links").resolve()
    home, outside, ticks = root / "home", root / "outside", root / "ticks"
    for folder in (home, outside, ticks, home / "platforms" / "whatsapp"):
        folder.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(link_lookup, "_KNOWN", {})
        patch.setattr(link_lookup, "_SETTLED_S", -1e9)
        assert _resolved(home) == [(home / name).resolve() for name in NAMES]
        for index, (name, change) in enumerate(changes):
            _next_tick(ticks)
            path = home / name
            if os.path.lexists(path):
                path.rename(outside / f"old-{index}")
            if change != "remove":
                if not path.parent.is_dir():  # missing, or a file or a dangling link by now
                    continue
                if change == "file":
                    path.write_text("x", encoding="utf-8")
                elif change == "folder":
                    path.mkdir()
                else:
                    path.symlink_to(outside)
            assert _resolved(home) == [(home / each).resolve() for each in NAMES]


@pytest.mark.platforms("posix")
def test_a_folder_changed_just_now_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(link_lookup, "_KNOWN", {})
    _resolved(tmp_path)
    assert link_lookup._KNOWN == {}


@pytest.mark.platforms("posix")
def test_a_second_check_makes_a_few_file_calls_a_home(tmp_path, monkeypatch, settled):
    for index in range(20):
        (tmp_path / "profiles" / f"p{index}").mkdir(parents=True)
    monkeypatch.setattr(file_safety, "_hermes_home_path", lambda: tmp_path)
    monkeypatch.setattr(file_safety, "_hermes_root_path", lambda: tmp_path)
    file_safety.read_rules()
    assert count_lock_releases(file_safety.read_rules) < 21 * 4  # 21 homes; 4,896 with a call for each part of each path


@pytest.mark.platforms("posix")
def test_a_store_moved_behind_a_link_is_refused_at_the_next_read(tmp_path, monkeypatch, settled):
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    (home / "profiles" / "work").mkdir(parents=True)
    elsewhere.mkdir()
    monkeypatch.setattr(file_safety, "_hermes_home_path", lambda: home)
    monkeypatch.setattr(file_safety, "_hermes_root_path", lambda: home)
    target = elsewhere / "notes.txt"
    target.write_text("x", encoding="utf-8")
    assert file_safety.get_read_block_error(str(target)) is None
    _next_tick(elsewhere)
    (home / "profiles" / "work" / "auth.json").symlink_to(target)
    assert "credential store" in file_safety.get_read_block_error(str(target))
