"""A search judges its results against one lookup of the refused locations, with the verdicts of a check per path."""

import json
from pathlib import Path

import pytest

from agent import file_safety
from tools.builtin.files import tool as files_tool
from tools.builtin.files.models import SearchMatch, SearchResult


pytestmark = pytest.mark.platforms("linux", "macos")  # the fixtures link files and folders


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes-root"
    for profile in ("one", "two", "three"):
        (root / "profiles" / profile / "mcp-tokens").mkdir(parents=True)
        (root / "profiles" / profile / "auth.json").write_text("needle")
        (root / "profiles" / profile / "mcp-tokens" / "t.json").write_text("needle")
    (root / "auth.json").write_text("needle")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(file_safety, "_hermes_home_path", lambda: root)
    monkeypatch.setattr(file_safety, "_hermes_root_path", lambda: root)
    return root


@pytest.fixture
def paths(home, tmp_path):
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    for name in ("a.py", "sub/b.py", ".env", ".env.example", "sub/auth.json"):
        (work / name).write_text("needle")
    (work / "innocent.txt").symlink_to(home / "profiles" / "two" / "auth.json")
    (work / "linked").symlink_to(home / "profiles" / "three", target_is_directory=True)
    return [str(p) for p in (
        work / "a.py", work / "sub" / "b.py", work / ".env", work / ".env.example", work / "sub" / "auth.json",
        work / "innocent.txt", work / "linked" / "auth.json", work / "linked" / "mcp-tokens" / "t.json",
        home / "auth.json", home / "profiles" / "one" / "auth.json", home / "profiles" / "one" / "notes.md")]


def _filter(result):
    files_tool._filter_read_blocked_search_results(result, files_tool._search_call("default", "").refuses)


def _result(paths):
    return SearchResult(total_count=4 * len(paths), matches=[SearchMatch(path=p, line_number=n, content="needle") for p in paths for n in (1, 2)],
                        files=list(paths), counts=dict.fromkeys(paths, 2))


def test_the_pass_refuses_exactly_what_a_check_per_path_refuses(paths):
    allowed = [p for p in paths if not file_safety.get_read_block_error(p)]
    assert 0 < len(allowed) < len(paths)
    result = _result(paths)
    _filter(result)
    assert result.files == allowed and list(result.counts) == allowed
    assert [m.path for m in result.matches] == [p for p in allowed for _ in (1, 2)]
    assert result.total_count <= 4 * len(allowed)


def test_the_refused_locations_are_looked_up_once_however_many_rows(paths, monkeypatch):
    lookups = []
    real = file_safety._credential_store_dirs
    monkeypatch.setattr(file_safety, "_credential_store_dirs", lambda **kw: lookups.append(1) or real(**kw))
    _filter(_result(paths * 5))
    assert len(lookups) == 1
    lookups.clear()
    _filter(SearchResult())
    assert lookups == []


def test_profiles_that_cannot_be_listed_once_do_not_open_the_whole_batch(paths, home, monkeypatch):
    """A busy gateway out of file descriptors: the lookup fails once, then works again."""
    secret = str(home / "profiles" / "one" / "auth.json")
    real, failures = Path.iterdir, [OSError(24, "Too many open files")]

    def iterdir(self):
        if self == home / "profiles" and failures:
            raise failures.pop()
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    result = _result([secret, *paths])
    _filter(result)
    assert not failures and secret not in result.files


def test_a_real_search_looks_the_locations_up_a_fixed_number_of_times(home, tmp_path, monkeypatch):
    lookups = []
    real = file_safety._credential_store_dirs
    monkeypatch.setattr(file_safety, "_credential_store_dirs", lambda **kw: lookups.append(1) or real(**kw))

    def search(folder, files):
        (tmp_path / folder).mkdir()
        for i in range(files):
            (tmp_path / folder / f"f{i}.txt").write_text("needle\n")
        lookups.clear()
        out = json.loads(files_tool.search_tool("needle", path=str(tmp_path / folder), limit=100))
        assert out["total_count"] == files
        return len(lookups)

    assert search("few", 2) == search("many", 40)


@pytest.mark.parametrize("native", ["1", "0"])
def test_a_profile_that_appears_while_the_engine_runs_is_refused(home, monkeypatch, native):
    """The rows are judged by where the refused places are after the engine has answered, not when it started."""
    from tools.builtin.files import search as file_search

    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    late = home / "profiles" / "late"
    (home / "notes.txt").write_text("needle")
    real = file_search._read_rows

    def answered(result, **options):  # the engine has read the file before its folder became a profile's
        rows = real(result, **options)
        (late / "vault").mkdir(parents=True, exist_ok=True)
        (late / "vault" / "x.txt").write_text("needle")
        return rows._replace(text=rows.text + f"{late}/vault/x.txt\0" + "1:needle\n")

    monkeypatch.setattr(file_search, "_read_rows", answered)
    out = json.loads(files_tool.search_tool("needle", path=str(home), limit=100))
    assert out["total_count"] == 1 and "late" not in json.dumps(out)
