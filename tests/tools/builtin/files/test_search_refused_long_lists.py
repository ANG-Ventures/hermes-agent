"""Searches that read rules cut down, over many profiles and long lists of names (t_ed480ab5, t_f90d0f52)."""

import json
import os
import random
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.file_safety import read_rules
from tools.builtin.files import refused
from tools.builtin.files import search as file_search
from tools.builtin.files.tool import search_tool
from tests.tools.builtin.files.search_refused_lanes import _FILES, _TREES, _search, _write
from tests.tools.builtin.files.search_refused_lanes import (  # noqa: PLC0414 -- fixtures: the self-alias keeps F811 quiet
    lane as lane, ops as ops, refused_rows as refused_rows)

pytestmark = pytest.mark.platforms("linux", "macos")


def _full_home(home: Path, profiles: int) -> None:
    for place in (home, *(home / "profiles" / f"profile-{i:03}" for i in range(profiles))):
        for name in _FILES:
            _write(place / name)
        for name in _TREES:
            _write(place / name / "x.txt")
        _write(place / "mine.txt")


@pytest.mark.parametrize("options", [
    {"output_mode": "files_only"}, {"pattern": "*.txt", "target": "files"}, {"pattern": "NEEDLE"}], ids=["content", "names", "hint"])
def test_a_home_with_many_profiles_can_be_searched(tmp_path, monkeypatch, refused_rows, ops, options):
    """Linux takes 128 KiB in one argument of bash: ``Argument list too long``. On macOS rg ended with ``error
    building NFA``, and with grep the hint, which asks rg, went missing."""
    home = tmp_path / ("h" * 60) / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _full_home(home, 100)
    mine = sorted(map(str, home.rglob("mine.txt")))
    reply = _search(home, limit=200, **options)
    assert "error" not in reply and not refused_rows
    if options.get("pattern") == "NEEDLE":
        assert reply["total_count"] == 0 and "casing" in reply.get("warning", ""), reply
    else:
        assert reply["files"] == mine and len(mine) == 101


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_the_exclusions_of_many_profiles_stay_few_where_case_is_ignored(tmp_path, monkeypatch, ops):
    """7,900 words for this home before paths were put together, and rg gave up at some 5,000; 52 since."""
    monkeypatch.setattr(refused, "_FOLDS_CASE", True)
    home = tmp_path / "home"
    _full_home(home, 40)
    places = refused.refused_below(ops.shell, str(home), read_rules())
    assert len(places) > 1000
    for cwd in (tmp_path, home, home / "profiles"):
        words = shlex.split(" ".join(refused.rg_refused_args(ops.shell, {str(home): places}, None, cwd=str(cwd))))
        assert len(words) <= 100, (cwd, len(words))


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_many_profiles_can_be_searched_where_case_is_ignored(tmp_path, monkeypatch, ops, refused_rows):
    """macOS: rg ended with ``error building NFA`` from some 25 profiles on. Each lacks other places here."""
    monkeypatch.setattr(refused, "_FOLDS_CASE", True)
    home = tmp_path / "home"
    _full_home(home, 50)
    for i in range(50):
        for name in _FILES[i % 7::7]:
            (home / "profiles" / f"profile-{i:03}" / name).unlink()
    for cwd in (tmp_path, home, home / "profiles"):
        found = _search(home, cwd=cwd, output_mode="files_only", limit=200)
        assert "error" not in found and found["total_count"] == 51, cwd
    assert not refused_rows


def test_paths_put_together_match_those_paths_and_nothing_else(tmp_path):
    if not (rg := shutil.which("rg")):
        pytest.skip("rg not installed")
    assert sorted(refused._rg_together(["v", "v/a", "v/b"])) == ["v", "v/{a,b}"]
    pick = random.Random(7)
    parts = ["a", "b", "B2", "p-1", "x,y", "{c}", "[d]", "e f", "wide\u3000", "\u00e9", "g*", "back\\s", "!h"]
    for round_ in range(25):
        base = tmp_path / str(round_)
        paths = {"/".join(pick.choice(parts) for _ in range(pick.randint(1, 4))) + ".t" for _ in range(60)}
        for path in paths:
            _write(base / path)
        out = set(pick.sample(sorted(paths), 25))
        globs = [word for glob in refused._rg_together(sorted(out)) for word in ("--iglob", f"!/{glob}")]
        listed = subprocess.run([rg, "--files", "--hidden", "--no-ignore", *globs], cwd=base, capture_output=True, text=True, check=False)
        assert listed.returncode in (0, 1) and set(listed.stdout.splitlines()) == paths - out, sorted(out)


@pytest.mark.parametrize("limit,sorted_here", [(3, 20_000), (7, 20_000), (7, 5)])
def test_pages_of_file_names_hold_every_name_once(tmp_path, monkeypatch, ops, limit, sorted_here):
    """rg's threads print in another order each time. A list of more than ``_SORTED_HERE`` names is sorted by rg."""
    monkeypatch.setattr(file_search, "_SORTED_HERE", sorted_here, raising=False)
    rnd = random.Random(limit)
    names = set()
    for _ in range(40):
        path = _write(tmp_path / "work" / rnd.choice(["a", "a.b", "a-b", "B", "a/c", "zz/deep/er", "."]) / f"{rnd.randint(0, 999)}.txt")
        names |= {str(path), *(str(parent) for parent in path.parents if (tmp_path / "work") in parent.parents)}
    pages = []
    for offset in range(0, len(names) + limit, limit):
        reply = json.loads(search_tool(pattern="*", target="files", path=str(tmp_path / "work"), limit=limit, offset=offset, task_id=f"t-page-{offset}"))
        pages += reply.get("files", [])
        if not reply.get("truncated"):
            break
    assert sorted(pages) == sorted(names)


@pytest.mark.parametrize("lane,roots", [
    ("native", ["work"]), ("shell", ["work"]), ("native", ["work/z", "work/a"]), ("shell", ["work/z", "work/a"]),
    ("grep", ["work/z", "work/a"]), ("native", ["work/a", "work"]), ("grep", ["work/a", "work"])], indirect=["lane"])
@pytest.mark.parametrize("sorted_here", [20_000, 5])
def test_pages_of_matching_files_hold_every_file_once(tmp_path, monkeypatch, ops, roots, sorted_here):
    """A ``files_only`` page came in the order rg's threads printed, and one of several roots from each root's own page."""
    monkeypatch.setattr(file_search, "_SORTED_HERE", sorted_here)
    names = [str(_write(tmp_path / "work" / folder / f"{n}.txt")) for folder in ("a", "a/b", "z", "z/c/d") for n in range(12)]
    pages, limit = [], 5
    for offset in range(0, len(names) + limit, limit):
        reply = json.loads(search_tool(pattern="needle", path=",".join(str(tmp_path / root) for root in roots),
                                       output_mode="files_only", limit=limit, offset=offset, task_id=f"t-match-page-{offset}"))
        pages += reply.get("files", [])
        if not reply.get("truncated"):
            break
    assert sorted(pages) == sorted(names)


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_long_list_from_several_roots_starts_with_the_first_path(tmp_path, monkeypatch, ops):
    monkeypatch.setattr(file_search, "_SORTED_HERE", 5)
    for root in "za":
        for n in range(8):
            _write(tmp_path / "work" / root / f"{n}.txt", "x\n")
    reply = _search(f"{tmp_path}/work/z,{tmp_path}/work/a", pattern="*.txt", target="files", limit=2)
    assert reply["files"] == [str(tmp_path / "work" / "a" / f"{n}.txt") for n in (0, 1)]


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_newest_first_holds_below_a_root_that_starts_with_a_dash(tmp_path, ops):
    old = _write(tmp_path / "-work" / "old.txt", "x\n")
    new = tmp_path / "-work" / "newdir"
    new.mkdir()
    os.utime(old, (1_000_000_000, 1_000_000_000))
    files = _search("-work", cwd=tmp_path, pattern="*", target="files", order="modified", limit=1)["files"]
    assert [os.path.basename(name) for name in files] == ["newdir"]
