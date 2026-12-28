"""Searches that read rules cut down: names in another spelling, links, the time limit, and what an engine says
when it fails (t_ed480ab5, t_f90d0f52)."""

import os
import shutil
import sys
import time
from types import SimpleNamespace

import pytest

from agent import file_safety
from agent.file_safety import get_read_block_error
from tools.builtin.files import refused
from tools.builtin.files import search as file_search
from tests.tools.builtin.files.search_refused_lanes import _search, _write
from tests.tools.builtin.files.search_refused_lanes import (  # noqa: PLC0414 -- fixtures: the self-alias keeps F811 quiet
    lane as lane, ops as ops, refused_rows as refused_rows)

pytestmark = pytest.mark.platforms("linux", "macos")


# --- names in another spelling, links ------------------------------------------------------------


@pytest.mark.parametrize("name", [".env.\u017ftaging", ".ENV.te\ufb06"])
def test_an_env_name_with_a_folding_letter_is_not_read(tmp_path, ops, refused_rows, name):
    assert get_read_block_error(str(tmp_path / "work" / name))
    good = _write(tmp_path / "work" / "a.txt")
    shut = _write(tmp_path / "work" / "p" / name)
    if hasattr(os, "geteuid") and os.geteuid():
        shut.chmod(0)  # an engine that opens it reports an unreadable path
    for file_glob in (None, "*", ".env*", "{.env*,*.txt}"):
        replies = []
        for word in ("nothing\n", "needle\n"):
            for i in range(5):
                _write(tmp_path / "work" / f"d{i}" / name, word)
            replies.append(_search(tmp_path / "work", file_glob=file_glob))
        assert replies[0] == replies[1] and "unreadable" not in str(replies)
        # grep and find read no braces
        assert replies[0]["total_count"] == (file_glob in (None, "*") or (file_glob[0] == "{" and ops.shell.has_command("rg")))
    assert good.exists() and not refused_rows


@pytest.mark.parametrize("limit", [2, 50])
def test_a_refused_file_behind_a_followed_link_changes_no_count(tmp_path, monkeypatch, ops, limit):
    """No exclusion names a link's path, so here the check on each row has to do it, before the page is cut."""
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(_write(tmp_path / "ripgreprc", "--follow\n--sort=path\n")))
    for i in range(4):
        _write(tmp_path / "work" / f"mine{i}.txt")
    (tmp_path / "work" / "link").symlink_to(tmp_path / "home")
    replies = []
    for word in ("nothing\n", "needle\n"):
        for i in range(20):
            _write(tmp_path / "home" / "vault" / f"secret{i}.txt", word)
        replies.append([_search(tmp_path / "work", output_mode=mode, limit=limit) for mode in ("content", "files_only", "count")])
    assert replies[0] == replies[1] and "secret" not in str(replies)
    assert "secret" not in str(_search(tmp_path / "work", pattern="*", target="files"))
    assert [reply["total_count"] for reply in replies[1]][1:] == ([3, 2] if limit == 2 else [4, 4])


@pytest.mark.parametrize("folder,name,file_glob", [
    (".env", ".env.production", "*"), (".env", ".env.production", ".*"), (".env", ".envrc", "{*,x/y}"),
    (".env.l", ".env.local", "**/*"), (".env.te", ".env.te\ufb06", "*"), (".env", ".env.local", "{a,b,}" * 12 + "*")])
def test_an_env_file_whose_name_goes_on_from_the_working_directory_is_not_read(tmp_path, ops, refused_rows, folder, name, file_glob):
    """rg takes its directory off as bytes: from ``/p/.env``, ``/p/.env.production`` is ``.production`` to a glob."""
    work = tmp_path / "work"
    _write(work / folder / "inside.txt")
    _write(work / "a.txt")
    replies = []
    for word in ("nothing\n", "needle\n"):
        _write(work / name, word * 1000)
        replies.append(_search(work, cwd=work / folder, file_glob=file_glob, limit=500))
    assert replies[0] == replies[1] and not refused_rows


def test_an_ordinary_file_is_found_beside_an_env_file_rg_cannot_tell_from_it(tmp_path, ops):
    """Both are ``.production`` to a glob. The refused one is then left to the check on each row."""
    work = tmp_path / "work"
    ordinary, _ = _write(work / ".env" / ".production"), _write(work / ".env.production")
    reply = _search(work, cwd=work / ".env", file_glob="*", output_mode="files_only")
    assert reply.get("files", []) == ([str(ordinary)] if ops.shell.has_command("rg") else [])  # grep skips hidden folders


@pytest.mark.skipif(sys.platform != "linux", reason="needs file names that differ in case only")
@pytest.mark.parametrize("host_fs", [True, False])
@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_an_ordinary_file_in_capitals_is_found_beside_the_cut_name(tmp_path, monkeypatch, ops, host_fs):
    """From ``.env``, rg reads ``.PRODUCTION`` there as it reads ``.env.PRODUCTION`` beside it."""
    ordinary = _write(tmp_path / "work" / ".env" / ".PRODUCTION", "needle\n")
    spelling = next(cut for cut in map(lambda s: s[4:], refused._refused_spellings()) if "".join(c[-1] for c in cut) == ".production")
    monkeypatch.setattr(type(ops.shell), "host_fs", host_fs)
    there = refused._files_in(ops.shell, str(ordinary.parent), [spelling, (".", "Qq")])
    assert there == [True, False]
    assert spelling not in refused._cut_spellings(ops.shell, [str(ordinary.parent)])
    ordinary.unlink()
    assert spelling in refused._cut_spellings(ops.shell, [str(ordinary.parent)])


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
@pytest.mark.parametrize("name", [".production", ".PRODUCTION"])
@pytest.mark.parametrize("unknown", ["a link to itself", "the folder"])
def test_an_ordinary_file_is_found_when_a_look_beside_it_fails(tmp_path, monkeypatch, ops, name, unknown):
    """What cannot be told may be there: a link to itself made every name of the folder count as absent."""
    folder = tmp_path / "work" / ".env"
    ordinary = _write(folder / name)
    if unknown == "the folder":
        def fail(path="."):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(refused, "os", SimpleNamespace(**{**vars(os), "scandir": fail, "listdir": fail}))
    else:
        (folder / "loop").symlink_to("loop")
    assert _search(tmp_path / "work", cwd=folder, file_glob="*", output_mode="files_only").get("files") == [str(ordinary)]


@pytest.mark.parametrize("root", ["-work", "(", "!", ","])
def test_a_relative_root_find_could_take_for_an_option_is_searched(tmp_path, monkeypatch, ops, refused_rows, root):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / root / "vh"))
    _write(tmp_path / root / "vh" / "auth.json")
    for name in ("a.txt", "sub/b.txt", "vh/c.txt"):
        _write(tmp_path / root / name)
    found = _search(root, cwd=tmp_path, output_mode="files_only")
    assert {os.path.normpath(tmp_path / path) for path in found["files"]} == {
        str(tmp_path / root / name) for name in ("a.txt", "sub/b.txt", "vh/c.txt")}
    listed = _search(root, cwd=tmp_path, pattern="*", target="files")
    assert {os.path.normpath(path) for path in listed["files"]} == {
        f"{root}/{name}" for name in ("a.txt", "sub", "sub/b.txt", "vh", "vh/c.txt")}
    assert not refused_rows


# --- time ----------------------------------------------------------------------------------------


def test_the_refused_places_are_worked_out_a_few_times_per_search(tmp_path, monkeypatch, ops):
    """With 25 profiles that took 110 ms for every path in the answer."""
    for i in range(300):
        _write(tmp_path / "work" / f"{i}.txt")
    calls = []
    real = file_safety._credential_store_dirs
    monkeypatch.setattr(file_safety, "_credential_store_dirs", lambda **kw: calls.append(1) or real(**kw))
    for path, options in ((tmp_path / "work", {}), (tmp_path / "work", {"pattern": "NEEDLE"}), (tmp_path / "work" / "gone", {})):
        calls.clear()
        _search(path, limit=500, **options)
        assert len(calls) <= 6, calls  # the search root twice, then once for each list of rows


def _all_time_used(monkeypatch, ops, seconds_per_run):
    """A clock that moves ``seconds_per_run`` (or all the time given, if less) with each engine run. Returns those runs."""
    used = []
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + sum(used))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)
    real = ops.searcher._run_rg_rows

    def run(words, fetch, timeout, **options):
        rows = real(words, fetch, timeout, **options)
        used.append(min(seconds_per_run, timeout))
        return rows._replace(exit_code=124, limit_reason="search_timeout") if timeout < seconds_per_run else rows

    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    return used


@pytest.mark.parametrize("lane", ["native"], indirect=True)
@pytest.mark.parametrize("pattern", ["needle", "NEEDLE", "n(o)pe"])
@pytest.mark.parametrize("seconds", [20, 45, 100])
def test_one_time_limit_covers_the_search_and_its_hints(tmp_path, monkeypatch, ops, seconds, pattern):
    """Each hint had 30 s of its own, on top of the 60 of the search."""
    _write(tmp_path / "work" / "a.txt")
    _write(tmp_path / "work" / ".hidden.txt")
    used = _all_time_used(monkeypatch, ops, seconds)
    reply = _search(tmp_path / "work", pattern=pattern)
    assert used and sum(used) <= 61
    assert (reply.get("limit_reason") == "search_timeout") is (seconds > 60)
    assert reply["total_count"] == (pattern == "needle")


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_folders_searched_after_the_time_is_up_are_reported_as_cut(tmp_path, monkeypatch, ops):
    for name in "abc":
        _write(tmp_path / name / "x.txt")
    used = _all_time_used(monkeypatch, ops, 100)
    reply = _search(f"{tmp_path}/a,{tmp_path}/b,{tmp_path}/c")
    assert reply["truncated"] and reply["limit_reason"] == "search_timeout" and reply["total_count"] < 3 and sum(used) <= 61


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_file_name_search_cut_while_it_sorts_keeps_its_folders_and_says_so(tmp_path, monkeypatch, ops):
    """It answered with the files alone, as if complete, and only a kill ended the loop that stats each folder."""
    names = {str(_write(tmp_path / "work" / f"{i}.txt")) for i in range(3)}
    for i in range(40):
        (tmp_path / "work" / f"d{i}").mkdir()
        names.add(str(tmp_path / "work" / f"d{i}"))
    real = ops.shell.run

    def slow_stat(command, *args, **options):
        if "stat -c%Y" in command:  # a second for each path, and nothing but the loop's own clock to end it
            command, options["timeout"] = f'stat() {{ sleep 1; command stat "$@"; }}; {command}', 300
        return real(command, *args, **options)

    monkeypatch.setattr(ops.shell, "run", slow_stat)
    monkeypatch.setattr(refused, "_SEARCH_SECONDS", 10)
    start = time.monotonic()
    reply = _search(tmp_path / "work", pattern="*", target="files", limit=200, order="modified")
    took = time.monotonic() - start
    assert set(reply["files"]) == names and reply["truncated"] and reply["limit_reason"] == "search_timeout"
    assert took < 30  # 10 and a busy host; one stat for each folder alone takes 40


@pytest.mark.parametrize("lane", ["native"], indirect=True)
@pytest.mark.parametrize("locked", [False, True])
def test_a_file_name_search_that_lost_its_folders_to_the_time_limit_says_so(tmp_path, monkeypatch, ops, locked):
    if locked and os.geteuid() == 0:
        pytest.skip("root reads mode-000 folders")
    (tmp_path / "work" / "sub").mkdir(parents=True)
    (tmp_path / "work" / "sub").chmod(0 if locked else 0o755)
    monkeypatch.setattr(ops.searcher, "_search_directories_with_find", lambda *args: ([], "search_timeout"))
    reply = _search(tmp_path / "work", pattern="*", target="files")
    (tmp_path / "work" / "sub").chmod(0o755)  # the test runner removes it
    assert reply["total_count"] == 0 and reply["truncated"] and reply["limit_reason"] == "search_timeout"
    assert ("unreadable" in reply.get("warning", "")) is locked


def test_waiting_for_another_search_costs_no_search_time(tmp_path, monkeypatch, ops):
    _write(tmp_path / "work" / "a.txt")
    waited = []
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + sum(waited))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)
    real = file_search._acquire_filename_search_roots
    monkeypatch.setattr(file_search, "_acquire_filename_search_roots", lambda keys: waited.append(500) or real(keys))
    reply = _search(tmp_path / "work", pattern="*.txt", target="files")
    assert waited and reply["files"] == [str(tmp_path / "work" / "a.txt")] and "limit_reason" not in reply


def test_an_engine_run_leaves_the_last_second(tmp_path, monkeypatch, ops):
    """With 3 s left, a search that needs 58.5 s lost its rows; with none, no row of a cut run could be checked."""
    _write(tmp_path / "work" / "a.txt")
    for module in (file_search, refused):  # a busy host takes no time off it
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    given = []
    real, native = ops.shell.run, ops.searcher._run_rg_native

    def run(command, *args, **options):
        if "printf '\\000'" in command or options.get("stdin_data"):
            given.append(options["timeout"])
        return real(command, *args, **options)

    monkeypatch.setattr(ops.shell, "run", run)
    monkeypatch.setattr(ops.searcher, "_run_rg_native",
                        lambda words, fetch, timeout, **options: given.append(timeout) or native(words, fetch, timeout, **options))
    _search(tmp_path / "work", pattern="needle")
    assert given[0] == 59


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_an_rg_that_does_not_end_at_once_leaves_time_for_its_rows(tmp_path, monkeypatch, ops):
    """The second between TERM and KILL was the whole reserve: no row was checked, and the reply was empty."""
    path = _write(tmp_path / "work" / "a.txt")
    shim = _write(tmp_path / "bin" / "rg", f"#!/bin/sh\ntrap '' TERM\nprintf '%s\\0' '{path}'\nsleep 30\nsleep 30\n")
    shim.chmod(0o755)
    grace = []
    real = file_search._kill_process_group_posix
    monkeypatch.setattr(file_search, "_kill_process_group_posix",
                        lambda proc, term_grace_s=1.0: grace.append(term_grace_s) or real(proc, term_grace_s))
    result = ops.searcher._run_rg_native([str(shim)], 50, timeout=1.5, merge_stderr=True, nul=True)
    assert result.exit_code == 124 and str(path) in result.stdout
    assert grace[0] <= refused._CHECK_SECONDS / 2


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_no_second_walk_starts_in_the_time_kept_for_the_checks(tmp_path, monkeypatch, ops):
    monkeypatch.setattr(file_search, "_SORTED_HERE", 5)
    for n in range(8):
        _write(tmp_path / "work" / f"{n}.txt", "x\n")
    now, walks = [0.0], []
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real = ops.searcher._run_rg_rows

    def run(words, *args, **options):
        walks.append(words[0])
        rows = real(words, *args, **options)
        now[0] = 59.2  # of 60, and the last one is kept
        return rows

    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    reply = _search(tmp_path / "work", pattern="*.txt", target="files", limit=2)
    assert len(walks) == 1 and len(reply["files"]) == 2
    assert reply["truncated"] and reply["limit_reason"] == "search_timeout"


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_the_hidden_files_note_costs_the_same_beside_refused_matches(tmp_path, monkeypatch, ops):
    """It has 2 s: what it does in them, rows to check included, must not depend on what a refused file holds."""
    for name in ("a.txt", "b.txt", ".hid.txt"):
        _write(tmp_path / "work" / name, "needle\n" * 3)
    work = []
    real = ops.searcher._run_rg_rows

    def run(words, fetch, timeout, **options):
        rows = real(words, fetch, timeout, **options)
        work.append((fetch, sorted(rows.text.split("\n"))))
        return rows

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "work" / "home"))
    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    for module in (file_search, refused):  # a busy host does not use the 2 s up
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(file_search, "engine_seconds", lambda deadline, limit: 60)
    seen = []
    for word in ("nothing\n", "needle\n"):
        for i in range(1100):  # more than the note reads at first
            _write(tmp_path / "work" / "home" / "vault" / f"{i}.txt", word)
        for name in (".env", "sub/.env.local", ".ENV.test"):
            _write(tmp_path / "work" / name, word)
        work.clear()
        reply = _search(tmp_path / "work", output_mode="count", limit=1)
        assert ".hid.txt" in reply["warning"]
        seen.append(work[1:])
    assert seen[0] == seen[1] and seen[0]


# --- what an engine says -------------------------------------------------------------------------


@pytest.mark.parametrize("file_glob", [None, "*.none"])  # with no file to search, find runs no grep
def test_a_pattern_the_engine_cannot_read_is_an_error_not_an_empty_answer(tmp_path, ops, file_glob):
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt")
    reply = _search(tmp_path, pattern="zzz(", file_glob=file_glob)
    assert "not a regular expression" in reply.get("error", "") and "complete" not in reply


def test_a_warning_of_find_is_no_error(tmp_path, ops):
    """``find: warning: -path home// will not match anything because it ends with /``"""
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt")
    reply = _search(f"{tmp_path}/home//", pattern="absent")
    assert reply["total_count"] == 0 and "error" not in reply and "error(s)" not in reply.get("warning", "")


@pytest.mark.parametrize("lane", ["grep"], indirect=True)
@pytest.mark.parametrize("found", [True, False])
def test_an_error_of_grep_is_reported_when_find_runs_it(tmp_path, monkeypatch, ops, found):
    """find ends 1 whatever grep ended with."""
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt", "needle\n" if found else "nothing\n")
    real = shutil.which("grep")
    shim = _write(tmp_path / "bin" / "grep", "#!/bin/sh\n" + f'"{real}" "$@"\n[ "$1" != -nHE ] || {{ echo "grep: x: Input/output error" >&2; exit 2; }}\n')
    shim.chmod(0o755)
    monkeypatch.setitem(ops.shell.env.env, "PATH", f"{shim.parent}:{os.environ['PATH']}")
    ops.shell.run(f"export PATH={shim.parent}:$PATH")
    reply = _search(tmp_path / "home")
    assert ("1 error(s)" in reply["warning"] and reply["total_count"] == 1) if found else "reported an error" in reply["error"]


@pytest.mark.parametrize("long_command", [30_000, 0])
def test_a_nul_is_refused_before_any_engine_runs(tmp_path, monkeypatch, ops, long_command):
    """bash drops a NUL from its stdin: ``nee\\0dle`` was searched as ``needle`` once the command was a long one."""
    monkeypatch.setattr(refused, "_LONG_COMMAND", long_command)
    _write(tmp_path / "work" / "a.txt")
    for options in ({"pattern": "nee\0dle"}, {"file_glob": "*.t\0xt"}, {"pattern": "*.t\0xt", "target": "files"}):
        assert _search(tmp_path / "work", **options) == {"error": "embedded null byte"}
    assert "embedded null" in _search(f"{tmp_path}/wo\0rk")["error"]
    with pytest.raises(ValueError, match="embedded null byte"):
        ops.search("needle", path=f"{tmp_path}/wo\0rk")
