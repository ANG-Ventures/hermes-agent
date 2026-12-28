"""search_files: what a note about hidden and gitignored matches may say (t_988a689b, t_ab46e5cf)."""

import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_backends.local import LocalEnvironment
from tests.tools.builtin.files._search_lanes import _j
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files import refused
from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import search_tool


def _no_time_limit(monkeypatch):
    """The note about hidden files has 2 s, and a busy host used them up."""
    from tools.builtin.files import search as file_search

    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(file_search, "engine_seconds", lambda deadline, limit: 60)


@pytest.fixture
def catch_all(tmp_path, monkeypatch):
    """A repo whose .gitignore skips everything but ``*.py``."""
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    _no_time_limit(monkeypatch)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    repo = tmp_path / "repo"
    for name in ("seen/a.py", "seen/gone.txt", "dark/b.txt", "node_modules/d.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("NOTE_TOKEN = 1\n")
    (repo / ".git").mkdir()
    (repo / ".gitignore").write_text("*\n!*/\n!*.py\n")
    return repo


@pytest.fixture(params=["native", "shell"])
def transport(request, monkeypatch):
    """rg run directly (local POSIX), or through the backend's shell as remote backends do."""
    if request.param == "shell":
        monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "0")
    return request.param


def _said(r: dict) -> str:
    """Everything a content search says beside its rows."""
    return " ".join(str(r.get(key, "")) for key in ("warning", "complete", "_omitted", "_hint", "error"))


def _said_on_hit_and_miss(refused, text, pattern, task, path, **kwargs):
    """What the search says when ``pattern`` is in the refused files, and when it is not."""
    out = []
    for hit in (True, False):
        for f in refused:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text if hit else "nothing here\n")
        out.append(_said(_j(search_tool(pattern, path=str(path), task_id=f"{task}-{hit}", **kwargs))))
    return out


@pytest.mark.parametrize("output_mode", ["content", "files_only", "count"])
@pytest.mark.parametrize("limit", [50, 1])  # 1: the answer is cut, so there is no ``complete`` line
def test_partial_answer_names_only_the_skipped_files(catch_all, transport, output_mode, limit):
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    r = _j(search_tool("NOTE_TOKEN", path=str(catch_all), output_mode=output_mode, limit=limit,
                       task_id=f"t-ig-{transport}-{output_mode}-{limit}"))
    said = _said(r)
    assert r["total_count"] >= 1 and ("Incomplete" in said) is (limit == 1) and ("complete" in r) is (limit == 50)
    assert "gone.txt" in said and "b.txt" in said
    assert not any(name in said for name in ("a.py", "z.py", "d.py"))  # visible, visible, pruned dependency tree


def test_merged_folders_keep_each_folders_note(catch_all, transport):
    r = _j(search_tool("NOTE_TOKEN", path=f"{catch_all / 'seen'} {catch_all / 'dark'}", task_id=f"t-ig-mp-{transport}"))
    w = r["warning"]
    assert r["total_count"] == 1 and "searched 2" in w
    assert "Incomplete" in w and "gone.txt" in w and "0 matches in visible files" in w and "b.txt" in w


@pytest.mark.parametrize("pattern", ["NOTE_TOKEN", "note_token", "NOTE_TOKEN = [0-9]"])
@pytest.mark.parametrize("roots, limit", [("seen", 50), ("seen", 1), ("dark", 50), ("seen,dark", 50)],
                         ids=["partial", "cut", "zero-match", "merged"])
@pytest.mark.parametrize("copies", [1, 60])  # 60: more refused files than a zero-match probe keeps lines
def test_what_is_said_does_not_move_with_a_refused_file(catch_all, transport, pattern, roots, limit, copies):
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    refused = [catch_all / root / f"p{i}" / ".env" for i in range(copies) for root in roots.split(",")]
    hit, miss = _said_on_hit_and_miss(refused, "NOTE_TOKEN = 1\n", pattern, f"t-ig-same-{transport}-{pattern}-{roots}-{limit}-{copies}",
                                      ",".join(str(catch_all / root) for root in roots.split(",")), limit=limit)
    assert hit == miss and ".env" not in hit


def test_a_single_refused_file_in_a_path_list_is_not_confirmed(catch_all, transport):
    # For one file rg prints a bare count with no name, so there was no path to check.
    env = catch_all / "seen" / ".env"
    hit, miss = _said_on_hit_and_miss([env], "FAKEKEY_A = 1\n", "^fakekey_a", f"t-ig-single-{transport}",
                                      f"{env},{catch_all / 'seen' / 'a.py'}")
    assert hit == miss and "case-insensitive" not in hit


@pytest.mark.parametrize("pattern", ["NOTE_TOKEN", "note_token"])
def test_a_refused_file_reached_through_a_link_and_dotdot_is_not_named(tmp_path, monkeypatch, transport, pattern):
    home, work = tmp_path / ".hermes", tmp_path / "work"
    (home / "skills").mkdir(parents=True)
    work.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (work / "lnk").symlink_to(home / "skills")
    (work / "a.py").write_text("other = 1\n")
    (home / ".gitignore").write_text("auth.json\n")
    (home / ".git").mkdir()
    for i, path in enumerate((f"{work}/lnk/../auth.json,{work}/a.py", f"{work}/lnk/..,{work}/a.py")):
        hit, miss = _said_on_hit_and_miss([home / "auth.json"], "NOTE_TOKEN = 1\n", pattern,
                                          f"t-ig-lnk-{transport}-{pattern}-{i}", path)
        assert hit == miss and "match" not in hit


@pytest.mark.parametrize("sep", ["\u2028", "\n", "\r"], ids=["u2028", "newline", "cr"])
@pytest.mark.parametrize("home, roots, limit, pattern", [
    ("seen", "seen", 50, "NOTE_TOKEN"), ("seen", "seen", 1, "NOTE_TOKEN"), ("dark", "dark", 50, "NOTE_TOKEN"),
    ("dark", "seen,dark", 50, "NOTE_TOKEN"),
    # searched from inside, where these files are visible: the case and literal probes list visible files only
    ("dark", "dark/.hermes", 50, "note_token"), ("dark", "dark/.hermes", 50, "NOTE_LITERAL[1]"),
], ids=["partial", "cut", "zero-match", "merged", "zero-match-case", "zero-match-literal"])
def test_a_refused_file_with_a_line_break_in_its_name_is_not_named(
        catch_all, monkeypatch, transport, sep, home, roots, limit, pattern):
    """Split at the break, the tail of the name was checked as a path of its own, and passed."""
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    vault = catch_all / home / ".hermes" / "vault"
    monkeypatch.setenv("HERMES_HOME", str(vault.parent))
    ext = "py" if roots.endswith(".hermes") else "txt"  # visible / gitignored: only the note could name it
    hit, miss = _said_on_hit_and_miss(
        [vault / f"draft{sep}report.{ext}", vault / f"x{sep}y" / f"tail.{ext}"], "NOTE_TOKEN = 1 NOTE_LITERAL[1]\n",
        pattern, f"t-ig-sep-{transport}-{ord(sep)}-{home}-{roots}-{limit}-{pattern}",
        ",".join(str(catch_all / root) for root in roots.split(",")), limit=limit)
    assert hit == miss and "report." not in hit and "tail." not in hit


_FOUR_ANSWERS = pytest.mark.parametrize("roots, limit, pattern", [
    ("seen", 50, "NOTE_TOKEN"), ("seen", 1, "NOTE_TOKEN"), ("dark", 50, "NOTE_TOKEN"), ("seen,dark", 50, "NOTE_TOKEN"),
], ids=["partial", "cut", "zero-match", "merged"])


@_FOUR_ANSWERS
@pytest.mark.parametrize("folder", ["browser-profile", "mcp-tokens", "skills/.hub", ".env"])
def test_a_folder_named_like_a_refused_one_is_refused_only_in_a_hermes_home(
        catch_all, monkeypatch, transport, folder, roots, limit, pattern):
    """The probes skipped these names everywhere, so ``none match`` was said of a readable project file."""
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    inside = catch_all / roots.split(",")[-1] / folder / "example.txt"
    path = ",".join(str(catch_all / root) for root in roots.split(","))
    task = f"t-ig-folder-{transport}-{folder}-{roots}-{limit}"
    hit, miss = _said_on_hit_and_miss([inside], "NOTE_TOKEN = 1\n", pattern, task, path, limit=limit)
    assert str(inside) in hit and str(inside) not in miss
    if folder != ".env":  # the rules refuse a file of that name, not a folder
        monkeypatch.setenv("HERMES_HOME", str(inside.parents[len(Path(folder).parts)]))
        hit, miss = _said_on_hit_and_miss([inside], "NOTE_TOKEN = 1\n", pattern, f"{task}-home", path, limit=limit)
        assert hit == miss and "example.txt" not in hit


@pytest.mark.skipif(sys.platform != "linux", reason="needs a filesystem that keeps names that are not UTF-8")
@_FOUR_ANSWERS
def test_a_refused_file_below_a_name_that_is_not_utf8_is_not_named(
        catch_all, monkeypatch, transport, roots, limit, pattern):
    """The name was decoded with U+FFFD in it, and that other path passed the read check."""
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    home = catch_all / roots.split(",")[-1] / os.fsdecode(b"h\xff") / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    hit, miss = _said_on_hit_and_miss(
        [home / "vault" / "report.txt"], "NOTE_TOKEN = 1\n", pattern, f"t-ig-utf8-{transport}-{roots}-{limit}",
        ",".join(str(catch_all / root) for root in roots.split(",")), limit=limit)
    assert hit == miss and "report." not in hit
    assert ("not valid UTF-8" in hit) is ("Complete:" in hit)


@pytest.mark.parametrize("option", ["--color=always", "--pretty", "--path-separator=|"])
@pytest.mark.parametrize("root, pattern", [("seen", "NOTE_TOKEN"), ("dark", "NOTE_TOKEN"), ("dark/.hermes", "note_token")],
                         ids=["partial", "zero-match", "zero-match-case"])
def test_a_users_ripgrep_config_does_not_get_a_refused_file_named(
        catch_all, monkeypatch, transport, option, root, pattern):
    """Color codes or another separator in a hint path made the read check miss it."""
    config = catch_all.parent / "ripgreprc"
    config.write_text(option + "\n")
    vault = catch_all / root.partition("/")[0] / ".hermes" / "vault"
    monkeypatch.setenv("HERMES_HOME", str(vault.parent))
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    # An environment of its own: the session search_tool shares would keep the variable for later tests.
    ops = ShellFileOperations(LocalEnvironment(cwd=str(catch_all)), cwd=str(catch_all))
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda task_id="default": ops)
    name = "report.py" if root.endswith(".hermes") else "report.txt"  # visible / gitignored, as above
    hit, miss = _said_on_hit_and_miss([vault / name], "NOTE_TOKEN = 1\n", pattern,
                                      f"t-ig-rc-{transport}-{option}-{root}", catch_all / root)
    assert hit == miss and "report." not in hit


@pytest.mark.parametrize("sep", ["\u2028", "\n", "\r"], ids=["u2028", "newline", "cr"])
@pytest.mark.parametrize("root", ["seen", "dark"])
def test_an_allowed_file_with_a_line_break_in_its_name_is_named_whole(catch_all, transport, sep, root):
    name = catch_all / root / f"draft{sep}5{sep}report.txt"
    name.write_text("NOTE_TOKEN = 1\n")
    said = _said(_j(search_tool("NOTE_TOKEN", path=str(catch_all / root),
                                task_id=f"t-ig-whole-{transport}-{root}-{ord(sep)}")))
    assert str(name) in said and said.count("draft") == 1


def test_the_file_bound_counts_files_when_names_hold_newlines(catch_all, transport):
    for i in range(9):
        (catch_all / "dark" / f"a\n{i}.txt").write_text("NOTE_TOKEN = 1\n")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(catch_all)))
    words = ["rg", "--count", "--with-filename", "--no-ignore", "NOTE_TOKEN", str(catch_all / "dark")]
    for limit, kept in ((4, 4), (10, 10), (50, 10)):
        counts, _code = ops.searcher._rg_hint_counts(words, limit, timeout=30)
        assert len(counts) == kept and {str(p) for p in (catch_all / "dark").iterdir()} >= set(counts)


@pytest.mark.parametrize("output_mode", ["content", "files_only", "count"])
def test_visible_files_with_odd_names_or_bytes_are_not_called_hidden(tmp_path, monkeypatch, output_mode):
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("plain.py", "my file.py", "x:12:y.py"):
        (repo / name).write_text("NOTE_TOKEN = 1\n")
    (repo / "late_nul.py").write_bytes(b"NOTE_TOKEN = 1\n" + b"x" * 200_000 + b"\n\0\n")
    r = _j(search_tool("NOTE_TOKEN", path=str(repo), output_mode=output_mode, task_id=f"t-ig-odd-{output_mode}"))
    assert r["total_count"] >= 1 and "not shown" not in _said(r)


@pytest.mark.parametrize("root, limit", [("seen", 1), ("dark", 50)])
def test_more_than_five_files_name_five_and_no_number(catch_all, root, limit):
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    for i in range(8):
        (catch_all / root / f"f{i}.txt").write_text("NOTE_TOKEN = 1\n")
    w = _j(search_tool("NOTE_TOKEN", path=str(catch_all / root), limit=limit, task_id=f"t-ig-five-{root}"))["warning"]
    assert w.count(".txt") == 5 and "(and more)" in w and " 8" not in w and " 9" not in w


def _home_with_netrc(home: Path) -> None:
    (home / "repo").mkdir(parents=True)
    for name in ("a.py", "z.py", ".netrc", "repo/a.py", "repo/z.py", "repo/.hidden"):
        (home / name).write_text("NOTE_TOKEN = 1\n")


def _assert_home_not_named(search, noted: bool) -> None:
    """Uncut and cut answers: hidden files are named only below a home, never at or above it."""
    for limit in (50, 1):
        said = _said(search(limit))
        assert ".netrc" not in said and (".hidden" in said) is noted


@pytest.mark.parametrize("root, noted", [("home/u", False), ("home", False), ("link", False), ("home/u/repo", True)])
def test_no_hidden_file_is_named_at_the_local_home_or_above_it_or_through_a_link(tmp_path, monkeypatch, root, noted):
    _home_with_netrc(tmp_path / "home" / "u")
    (tmp_path / "link").symlink_to(tmp_path / "home" / "u")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr("tools.builtin.files.search._HOME", str(tmp_path / "home" / "u"))
    _assert_home_not_named(lambda limit: _j(search_tool("NOTE_TOKEN", path=str(tmp_path / root), limit=limit,
                                                        task_id=f"t-ig-home-{root}")), noted)


@pytest.mark.parametrize("mode", ["profile", "isolated", "auto", "real"])
@pytest.mark.parametrize("root, noted", [("vh/home", False), ("vh", False), ("link", False), ("vh/home/repo", True)])
def test_no_hidden_file_is_named_at_the_profile_home_in_any_home_mode(tmp_path, monkeypatch, mode, root, noted):
    from terminal_backends.local import _make_run_env

    home = tmp_path / "vh" / "home"
    _home_with_netrc(home)
    (tmp_path / "link").symlink_to(home)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "vh"))
    monkeypatch.setenv("TERMINAL_HOME_MODE", mode)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)  # "auto" means profile in a container
    assert (_make_run_env({}).get("HOME") == str(home)) is (mode in ("profile", "isolated"))
    _assert_home_not_named(lambda limit: _j(search_tool("NOTE_TOKEN", path=str(tmp_path / root), limit=limit,
                                                        task_id=f"t-ig-ph-{mode}-{root}")), noted)


def _through_the_tool(monkeypatch, ops, path, task):
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda task_id="default": ops)
    return lambda limit: _j(search_tool("NOTE_TOKEN", path=str(path), limit=limit, task_id=task))


@pytest.mark.parametrize("home, root, noted", [("own", "own", False), ("own", "own/repo", True), ("", "own/repo", True)])
def test_no_hidden_file_is_named_at_a_home_the_terminal_session_exported(tmp_path, monkeypatch, home, root, noted):
    _home_with_netrc(tmp_path / "own")
    env = LocalEnvironment(cwd=str(tmp_path))
    env.execute(f"export HOME='{home and tmp_path / home}'")
    _assert_home_not_named(_through_the_tool(monkeypatch, ShellFileOperations(env), tmp_path / root,
                                             f"t-ig-exp-{home}-{root}"), noted)


class _WrappedShellEnv:
    """A backend that is not local, whose shell runs ``prefix`` before each command."""
    is_local = False
    uses_host_filesystem = False

    def __init__(self, cwd: Path, prefix: str):
        self.cwd, self._prefix, self._inner = str(cwd), prefix, LocalEnvironment(cwd=str(cwd))

    def execute(self, command, **kwargs):
        return self._inner.execute(f"{self._prefix}; {command}", **kwargs)


@pytest.mark.parametrize("root, noted", [("home/u", False), ("home", False), ("home/u/repo", True)])
def test_no_hidden_file_is_named_at_a_remote_users_home(tmp_path, monkeypatch, root, noted):
    home = tmp_path / "home" / "u"
    _home_with_netrc(home)
    ops = ShellFileOperations(_WrappedShellEnv(tmp_path, f"export HOME={home}"))
    _assert_home_not_named(_through_the_tool(monkeypatch, ops, tmp_path / root, f"t-ig-rem-{root}"), noted)


@pytest.mark.parametrize("prefix", ["echo motd", "set -x", "BASH_XTRACEFD=1; set -x"])
def test_what_the_backends_shell_prints_does_not_join_a_refused_path(catch_all, monkeypatch, prefix):
    monkeypatch.setenv("HERMES_HOME", str(catch_all / ".hermes"))
    vault = catch_all / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "x.py").write_text("NOTE_TOKEN = 1\n")
    ops = ShellFileOperations(_WrappedShellEnv(catch_all, prefix))
    ops.shell._rg_resolution_cache["rg"] = "rg"
    ops.searcher._remote_home = "/home/u"  # the noise joins ``echo $HOME`` too, and then no hidden file is named
    assert "a.py" in (ops.searcher._zero_match_probe("note_token", str(catch_all / "seen"), None) or "")
    assert not ops.searcher._zero_match_probe("note_token", str(vault), None)
    assert set(ops.hidden_match_counts("NOTE_TOKEN", str(catch_all))) == {
        str(catch_all / name) for name in ("seen/a.py", "seen/gone.txt", "dark/b.txt")}


def test_a_cut_answer_with_too_many_visible_files_stops_after_one_extra_run(catch_all, monkeypatch):
    (catch_all / "seen" / "z.py").write_text("NOTE_TOKEN = 1\n")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(catch_all)))
    monkeypatch.setattr("tools.builtin.files.search._HIDDEN_MATCH_BOUND", 1)
    runs, real = [], ops.searcher._rg_hint_counts
    monkeypatch.setattr(ops.searcher, "_rg_hint_counts", lambda words, *a, **k: runs.append(words) or real(words, *a, **k))
    r = ops.search("NOTE_TOKEN", path=str(catch_all), target="content", limit=1)
    assert r.truncated and not r.warning and len(runs) == 1


@pytest.mark.parametrize("last_refused_matches", [True, False])
def test_refused_files_do_not_use_up_the_case_hint(tmp_path, monkeypatch, transport, last_refused_matches):
    """A ``file_glob`` outranks the probe's file type, so 50 matching ``.env`` files filled its 50 places."""
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    config = tmp_path / "ripgreprc"
    config.write_text("--sort=path\n")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    repo = tmp_path / "repo"
    for i in range(50):
        (repo / f"p{i:02}").mkdir(parents=True)
        (repo / f"p{i:02}" / ".env").write_text("NEEDLE\n" if i < 49 or last_refused_matches else "other\n")
    (repo / "z.txt").write_text("NEEDLE\n")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(repo)), cwd=str(repo))
    warning = ops.search("needle", path=str(repo), file_glob="*").warning or ""
    assert "case-insensitive" in warning and str(repo / "z.txt") in warning and ".env" not in warning


def test_a_refused_file_does_not_move_the_hidden_file_bound(catch_all, monkeypatch, transport):
    monkeypatch.setattr("tools.builtin.files.search._HIDDEN_MATCH_BOUND", 4)  # three readable files match
    home = catch_all / "profile-home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    hit, miss = _said_on_hit_and_miss([home / "browser-profile" / ".private.txt"], "NOTE_TOKEN = 1\n", "NOTE_TOKEN",
                                      f"t-ig-bound-{transport}", catch_all)
    assert hit == miss and "gone.txt" in hit and "not verified" not in hit
    (catch_all / "dark" / "c.txt").write_text("NOTE_TOKEN = 1\n")  # the bound still holds for readable files
    said = _said(_j(search_tool("NOTE_TOKEN", path=str(catch_all), task_id=f"t-ig-bound-full-{transport}")))
    assert "not verified" in said
