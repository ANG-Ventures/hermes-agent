"""search_files and file names that could break its result rows: line breaks, notices, unreadable files (t_64a10c01)."""

import json
import os
import shutil
import subprocess
import time

import pytest

from terminal_backends.local import LocalEnvironment
from tests.tools.builtin.files._search_lanes import _bind_local, _j, _lane_ops
from tools.builtin.files.models import named_files
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.search import (
    _split_rows,
)
from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import search_tool
from tools.terminal_tool import record_session_cwd


_SHAPES = [("content", 0), ("content", 1), ("files_only", 0), ("count", 0), ("files", 0)]


def _search_shape(root, task, shape, context):
    if shape == "files":
        raw = search_tool(pattern="*.txt", target="files", path=str(root), task_id=task)
    else:
        raw = search_tool(pattern="needle", path=str(root), output_mode=shape, context=context, task_id=task)
    # ``warning`` and ``complete`` are notes from separate probes, not the results under test.
    return {k: v for k, v in _j(raw).items() if k not in ("warning", "complete")}


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("name", ["head\ntail.txt", "head\n9:tail.txt", "head\n-9-tail.txt", "head\rtail.txt",
                                  "head\u2028tail.txt", "tail.txt\n"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_refused_file_never_shows_through_an_odd_name(tmp_path, monkeypatch, lane, name):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "notes").mkdir()
    (home / "vault" / name).write_text("before SECRET\nneedle SECRET\nafter SECRET\n", encoding="utf-8")
    (home / "notes" / "fine.txt").write_text("needle visible\n", encoding="utf-8")
    # rg's binary-file notice has no NUL; read as part of the next path it would hide that path.
    (home / "notes" / "a.bin").write_bytes(b"needle bin\n" + b"x\n" * 40000 + b"\0\0\n")
    for shape, context in _SHAPES:
        task = f"t-odd-{lane}-{shape}-{context}"
        _lane_ops(monkeypatch, lane, task)
        text = json.dumps(_search_shape(home, task, shape, context))
        assert "SECRET" not in text and "tail" not in text, (shape, context, text)
        assert "fine.txt" in text, (shape, context, text)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_readable_file_with_a_newline_in_its_name_is_found_by_its_real_name(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    odd = proj / "a\n9:b.txt"
    odd.write_text("one\nneedle here\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-real-{lane}")
    assert [(m.path, m.line_number, m.content) for m in ops.search("needle", path=str(proj)).matches] == [
        (str(odd), 2, "needle here")]
    assert ops.search("needle", path=str(proj), output_mode="files_only").files == [str(odd)]
    assert ops.search("needle", path=str(proj), output_mode="count").counts == {str(odd): 1}
    assert ops.search("*.txt", path=str(proj), target="files").files == [str(odd)]


@pytest.mark.platforms("linux", "macos")
def test_a_backend_that_drops_nul_bytes_fails_without_quoting_its_output(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, "shell", "t-dropnul")
    real = ops.shell.env.execute

    def dropping(*args, **kwargs):
        reply = real(*args, **kwargs)
        return {**reply, "output": reply["output"].replace("\0", "")}

    monkeypatch.setattr(ops.shell.env, "execute", dropping)
    raw = search_tool(pattern="needle", path=str(home), task_id="t-dropnul")
    assert "NUL" in _j(raw)["error"] and "SECRET" not in raw


@pytest.mark.platforms("linux", "macos")
def test_native_reader_stops_at_its_byte_bound_when_no_record_ends(tmp_path, monkeypatch):
    from tools.builtin.files import search as file_search

    monkeypatch.setattr(file_search, "_STDOUT_RETAIN_BYTES", 1024 * 1024)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    for end in ("newline", "nul"):  # neither stream ever ends a record
        source = "cat /dev/zero" if end == "newline" else "yes"
        result = ops.searcher._run_rg_native(["sh", "-c", f"'{source}'"], 10**9, timeout=60, nul=end == "nul")
        assert result.exit_code == 141  # its own verdict, not the 60 s deadline
        assert len(result.stdout) <= 1024 * 1024 + 65536


def test_named_files_are_bounded_in_bytes():
    long = [f"/r/{i}/" + "d" * 4000 + f"/f{i}.txt" for i in range(6)]
    shown = named_files(long)
    assert len(shown.encode()) < 1100 and "f0.txt" in shown and shown.endswith("(+5 more)")
    assert named_files(["/a", "/b"]) == "/a, /b"


@pytest.mark.platforms("linux", "macos")
def test_the_hidden_file_notes_stay_small_with_very_long_paths(tmp_path, monkeypatch):
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    deep = proj / ".hidden"
    for _ in range(2):  # each path fits macOS's 1,024 bytes; five together are far past the note's bound
        deep = deep / ("d" * 240)
    deep.mkdir(parents=True)
    for i in range(5):
        (deep / f"f{i}.txt").write_text("needle\nonlyhidden\n", encoding="utf-8")
    (proj / "seen.txt").write_text("needle\n", encoding="utf-8")
    complete = _j(search_tool(pattern="needle", path=str(proj), task_id="t-long"))["complete"]
    warning = _j(search_tool(pattern="onlyhidden", path=str(proj), task_id="t-long"))["warning"]
    assert "f0.txt" in complete and len(complete.encode()) < 2000
    assert ".txt" in warning and len(warning.encode()) < 2000


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_newlines_in_a_name_do_not_use_up_the_page(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    odd = proj / "a\nb\nc.txt"
    odd.write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-page-{lane}")
    one = ops.search("needle", path=str(proj), limit=1)
    assert [m.path for m in one.matches] == [str(odd)] and not one.truncated and not one.warning
    assert ops.search("needle", path=str(proj), limit=1, output_mode="count").counts == {str(odd): 1}
    (proj / "z.txt").write_text("needle\n", encoding="utf-8")
    pages = [ops.search("needle", path=str(proj), limit=1, offset=at) for at in (0, 1)]
    # Each page is its own search and rg's order varies between runs, so both pages may hold the same file.
    assert all(len(page.matches) == 1 for page in pages)
    assert {m.path for page in pages for m in page.matches} <= {str(odd), str(proj / "z.txt")}
    assert [page.truncated for page in pages] == [True, False] and not pages[0].warning


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_file_named_like_a_binary_notice_is_found(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    named = proj / "binary file (found copy).txt"
    named.write_text("needle\n", encoding="utf-8")
    found = _lane_ops(monkeypatch, lane, f"t-notice-{lane}").search("needle", path=str(proj))
    assert [m.path for m in found.matches] == [str(named)] and not found.warning


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_file_whose_name_holds_a_whole_binary_notice_line_is_found(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    named = proj / "binary file (found copy)\nnotes.txt"
    named.write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-notice-line-{lane}")
    found = ops.search("needle", path=str(proj))
    assert [m.path for m in found.matches] == [str(named)] and not found.warning
    assert ops.search("needle", path=str(proj), output_mode="count").counts == {str(named): 1}


def test_a_binary_notice_in_an_unknown_wording_never_joins_the_next_path():
    rows = ["/r/a.bin\0" + "1:hit", "/r/a.bin: odd binary file note (found x)", "/r/vault/b.txt\0" + "1:SECRET",
            "/r/c.txt\0" + "1:hit", ""]
    assert _split_rows("\n".join(rows), "/r") == ([("/r/a.bin", "1:hit"), ("/r/c.txt", "1:hit")], 1)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_search_root_named_like_a_binary_notice_is_searched(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "binary file (found copy)\nproject"
    proj.mkdir()
    plain = proj / "plain.txt"
    plain.write_text("needle\n", encoding="utf-8")
    # A real notice in front of the next path must still not become part of it.
    (proj / "a.bin").write_bytes(b"needle bin\n" + b"x\n" * 40000 + b"\0\0\n")
    ops = _lane_ops(monkeypatch, lane, f"t-notice-root-{lane}")
    found = ops.search("needle", path=str(proj))
    assert str(plain) in [m.path for m in found.matches] and not found.warning
    assert {m.path for m in found.matches} <= {str(plain), str(proj / "a.bin")}
    assert ops.search("needle", path=str(proj), output_mode="count").counts[str(plain)] == 1


@pytest.mark.platforms("linux", "macos")
def test_a_count_that_fails_is_not_given_to_the_next_file(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "bad.txt").write_text("needle\n", encoding="utf-8")
    good = proj / "head\ntail.txt"
    good.write_text("needle\n", encoding="utf-8")
    count = tmp_path / "count.sh"
    count.write_text('case "$1" in *bad.txt) exit 2;; esac\ngrep -c needle -- "$1"\n', encoding="utf-8")
    ops = _lane_ops(monkeypatch, "grep", "t-badcount")
    monkeypatch.setattr(ops.searcher, "_grep_count_cmd", lambda pattern, mode: f"sh '{count}'")
    result = ops.search("needle", path=str(proj), output_mode="count")
    assert result.counts == {str(good): 1} and "1 result row(s) could not be read" in result.warning


@pytest.mark.platforms("linux", "macos")
def test_directories_with_a_newline_keep_ignore_rules_and_newest_first_order(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    for name in ("scratch\ncopy.txt", "folder.txt"):
        (proj / name).mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    (proj / ".gitignore").write_text("scratch*/\n", encoding="utf-8")
    newest = proj / "new\ncopy.txt"
    for path, age in ((proj / "old.txt", 300), (newest, 0)):
        path.write_text("x", encoding="utf-8")
        os.utime(path, (time.time() - age,) * 2)
    os.utime(proj / "folder.txt", (time.time() - 100,) * 2)
    ops = _lane_ops(monkeypatch, "native", "t-dirs")
    if ops.searcher._modified_rg_capability_error(ops.shell.resolve_command("rg")):
        pytest.skip("needs ripgrep 14 or newer")
    assert ops.search("*.txt", path=str(proj), target="files", order="modified").files == [
        str(newest), str(proj / "folder.txt"), str(proj / "old.txt")]


@pytest.mark.platforms("linux", "macos")
def test_grouped_text_is_not_used_for_a_path_that_spans_lines(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    odd = proj / "a\nb.txt"
    odd.write_text("needle\n" * 5, encoding="utf-8")
    _lane_ops(monkeypatch, "native", "t-grouped")
    reply = _j(search_tool(pattern="needle", path=str(proj), task_id="t-grouped"))
    assert "matches_text" not in reply and [m["path"] for m in reply["matches"]] == [str(odd)] * 5


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("refused_first", [True, False])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_match_that_is_not_utf8_does_not_hide_the_next_path(tmp_path, monkeypatch, lane, refused_first):
    """``grep -I`` holds such a match back but still prints its ``--``, which joined the refused path after it."""
    _bind_local(monkeypatch, tmp_path)
    vault = tmp_path / ".hermes" / "vault"
    vault.mkdir(parents=True)
    files = [(vault / "x.txt", b"NEEDLE QSECRET\n"),
             *((vault / f"{i}.dat", b"caf\xe9 NEEDLE\n") for i in range(6)),  # some are read before x.txt
             (tmp_path / ".hermes" / "fine.txt", b"NEEDLE visible\n")]
    for path, content in files if refused_first else files[::-1]:
        path.write_bytes(content)
    _lane_ops(monkeypatch, lane, f"t-sep-{lane}")
    raw = search_tool(pattern="NEEDLE", path=str(tmp_path / ".hermes"), context=1, task_id=f"t-sep-{lane}")
    assert "QSECRET" not in raw and "x.txt" not in raw and "fine.txt" in raw


def test_every_run_of_group_separators_is_removed():
    text = "--\n--\n/r/a\x001:x\n--\n--\n--\n/r/b\x002:y\n"
    for root in ("/r", ""):
        assert _split_rows(text, root) == ([("/r/a", "1:x"), ("/r/b", "2:y")], 0)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode-000 files")
@pytest.mark.parametrize("name", ["head.txt", "head\ntail.txt", "head: Permission denied\nrg: tail.txt"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_unreadable_files_are_counted_but_not_named(tmp_path, monkeypatch, lane, name):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "fine.txt").write_text("needle visible\n", encoding="utf-8")
    refused, allowed = home / "vault" / name, home / name
    for path in (refused, allowed):
        path.write_text("needle\n", encoding="utf-8")
        path.chmod(0)
    for shape in ("content", "files_only", "count"):
        for pattern in ("needle", "absent"):
            task = f"t-locked-{lane}"
            _lane_ops(monkeypatch, lane, task)
            raw = search_tool(pattern=pattern, path=str(home), output_mode=shape, task_id=task)
            assert "head" not in raw and "tail" not in raw, raw
            warning = _j(raw)["warning"]
            assert "Skipped 1 unreadable path(s)" in warning  # the refused one is not even looked at


@pytest.mark.platforms("linux", "macos")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode-000 files")
@pytest.mark.parametrize("line_break", ["\n", "\r", "\v", "\f", "\x85", "\u2028"], ids=["LF", "CR", "VT", "FF", "NEL", "LS"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_no_part_of_an_unreadable_name_is_shown(tmp_path, monkeypatch, lane, line_break):
    # Searched from inside, the part after the break can look like a whole message about a path below ".".
    home = tmp_path / ".hermes"
    shut = home / "shut"  # not a refused folder: the engines skip those, so they would report nothing
    shut.mkdir(parents=True)
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("TERMINAL_CWD", str(home))
    (home / "fine.txt").write_text("needle\n", encoding="utf-8")
    for start in ("", "rg: ", "grep: ", "find: '"):
        bad = shut / f"RFNa{line_break}{start}.RFNb.txt"
        bad.write_text("needle\n", encoding="utf-8")
        bad.chmod(0)
    # A folder whose name ends in a whole tool prefix puts the search root right behind the break.
    deep = shut / f"RFNa{line_break}grep: " / str(home).lstrip("/")
    deep.mkdir(parents=True)
    (deep / "RFNb.txt").write_text("needle\n", encoding="utf-8")
    (deep / "RFNb.txt").chmod(0)
    task = f"t-break-{lane}-{ord(line_break)}"
    ops = _lane_ops(monkeypatch, lane, task)
    ops.shell.run(f"cd {ops.shell.quote(str(home))}")
    for path in (".", str(home)):
        for shape in ("content", "files_only", "count"):
            for pattern in ("needle", "absent"):
                raw = search_tool(pattern=pattern, path=path, output_mode=shape, task_id=task)
                assert "RFN" not in raw, raw
                if pattern == "needle":
                    assert "fine.txt" in raw and "unreadable path(s)" in raw, raw


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_the_text_of_an_engine_error_is_never_shown(tmp_path, monkeypatch, lane, readable):
    """An error that is not "Permission denied" can name a refused file too."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    row = f"printf '%s\\0001:needle\\n' '{home}/fine.txt'" if readable else ":"
    engine = tmp_path / "engine"
    engine.write_text(f"#!/bin/sh\n{row}\necho 'rg: {home}/vault/RFN.txt: Input/output error (os error 5)' >&2\n"
                      "exit 2\n", encoding="utf-8")
    engine.chmod(0o755)
    searcher = _lane_ops(monkeypatch, lane, f"t-text-{lane}").searcher
    if lane == "grep":
        monkeypatch.setattr(searcher, "_grep_cmd", lambda *args: [str(engine)])
        monkeypatch.setattr(searcher, "_root_under_hidden_dir", lambda path: False)
        result = searcher._search_with_grep("needle", str(home), None, 50, 0, "content", 0)
    else:
        result = searcher._search_with_rg("needle", str(home), None, 50, 0, "content", 0, rg_executable=str(engine))
    assert "RFN" not in f"{result.error} {result.warning}"
    if readable:
        assert result.error is None and len(result.matches) == 1 and "1 error(s)" in result.warning
    else:
        assert "reported an error (exit 2)" in result.error and "not shown" in result.error


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("option", ["", "--debug", "--trace"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_bad_pattern_or_glob_is_named_whatever_the_ripgrep_config(tmp_path, monkeypatch, lane, option):
    _bind_local(monkeypatch, tmp_path)
    config = tmp_path / "ripgreprc"
    config.write_text(f"{option}\n", encoding="utf-8")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.txt").write_text("foo(x\n", encoding="utf-8")
    # A new environment: a live shell keeps the config path it started with.
    ops = ShellFileOperations(LocalEnvironment(cwd=str(proj)), cwd=str(proj))
    if lane == "grep":
        real_has = ops.shell.has_command
        monkeypatch.setattr(ops.shell, "has_command", lambda cmd, cwd=None: cmd != "rg" and real_has(cmd, cwd))
    elif not ops.shell.has_command("rg"):
        pytest.skip("rg not installed")
    error = ops.search("foo(x", path=str(proj)).error
    assert "pattern is not a regular expression" in error and "foo(x" in error
    assert ops.search(r"foo\(x", path=str(proj)).total_count == 1
    if lane != "grep":
        for result in (ops.search("foo", path=str(proj), file_glob="[z"),
                       ops.search("[z", path=str(proj), target="files")):
            assert "does not accept the file glob" in result.error and "[z" in result.error


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
@pytest.mark.parametrize("moved", ["task", "shell"])
def test_a_relative_search_from_a_hermes_home_does_not_show_a_refused_file(tmp_path, monkeypatch, lane, moved):
    """The task itself is in the home, or only the shared shell is: another task's ``cd`` left it there."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "vault" / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
    (home / "fine.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "work.txt").write_text("needle\n", encoding="utf-8")
    task = f"t-moved-{lane}-{moved}"
    ops = _lane_ops(monkeypatch, lane, task)
    if moved == "task":
        record_session_cwd(task, str(home))
    else:
        ops.shell.run(f"cd {ops.shell.quote(str(home))}")
    seen = "fine.txt" if moved == "task" else "work.txt"
    for shape, context in _SHAPES:
        raw = json.dumps(_search_shape(".", task, shape, context))
        assert seen in raw and "SECRET" not in raw and "x.txt" not in raw, (shape, raw)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("moment", ["search", "note"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_cd_by_another_task_during_a_search_does_not_show_a_refused_file(tmp_path, monkeypatch, lane, moment):
    """The shell moves right before the search, or away and back around the first probe of the ``complete`` note."""
    _bind_local(monkeypatch, tmp_path)
    home, ws = tmp_path / ".hermes", tmp_path / "ws"
    (home / "vault").mkdir(parents=True)
    ws.mkdir()
    (home / "vault" / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
    (ws / "work.txt").write_text("needle\n", encoding="utf-8")
    task = f"t-cd-{lane}-{moment}"
    ops = _lane_ops(monkeypatch, lane, task)
    record_session_cwd(task, str(ws))
    real_search, real_rows, probes = ops.search, ops.searcher._run_rg_rows, []

    def search(*args, **kwargs):
        if moment == "search":
            ops.shell.env.cwd = str(home)
        return real_search(*args, **kwargs)

    def rows(words, *args, **kwargs):
        if moment == "search" or not any("--count" in word for word in words):
            return real_rows(words, *args, **kwargs)
        probes.append(words)
        ops.shell.env.cwd = str(home if len(probes) == 1 else ws)
        try:
            return real_rows(words, *args, **kwargs)
        finally:
            ops.shell.env.cwd = str(ws)

    monkeypatch.setattr(ops, "search", search)
    monkeypatch.setattr(ops.searcher, "_run_rg_rows", rows)
    for shape in ("content", "files_only", "count"):
        probes.clear()
        ops.shell.env.cwd = str(ws)
        raw = search_tool(pattern="needle", path=".", output_mode=shape, task_id=task)
        assert "work.txt" in raw and "SECRET" not in raw and "x.txt" not in raw, (shape, raw)
        if moment == "note" and lane != "grep":
            assert probes, "the note ran no probe"


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_cd_by_the_same_task_during_a_search_does_not_show_a_refused_file(tmp_path, monkeypatch, lane):
    """The task leaves the Hermes home while its search there runs (a parallel tool call), so only the directory
    the search ran in still says that ``vault`` is refused: neither the task's record nor the shell does."""
    _bind_local(monkeypatch, tmp_path)
    home, ws = tmp_path / ".hermes", tmp_path / "ws"
    (home / "vault").mkdir(parents=True)
    ws.mkdir()
    (home / "vault" / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
    (home / "fine.txt").write_text("needle\n", encoding="utf-8")
    task = f"t-own-cd-{lane}"
    ops = _lane_ops(monkeypatch, lane, task)
    real_search = ops.search

    def search(*args, **kwargs):
        result = real_search(*args, **kwargs)
        record_session_cwd(task, str(ws))
        ops.shell.env.cwd = str(ws)
        return result

    monkeypatch.setattr(ops, "search", search)
    for shape, context in _SHAPES:
        record_session_cwd(task, str(home))
        ops.shell.env.cwd = str(home)
        raw = json.dumps(_search_shape(".", task, shape, context))
        assert "fine.txt" in raw and "SECRET" not in raw and "x.txt" not in raw, (shape, raw)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("line_break", ["\n", "\r", "\x85", "\u2028"], ids=["LF", "CR", "NEL", "LS"])
def test_similar_paths_do_not_print_part_of_a_name(tmp_path, monkeypatch, line_break):
    _bind_local(monkeypatch, tmp_path)
    vault, plain = tmp_path / ".hermes" / "vault", tmp_path / "plain"
    vault.mkdir(parents=True)
    plain.mkdir()
    (vault / "x.txt").write_text("{}", encoding="utf-8")
    (plain / f"note{line_break}RFNlink").symlink_to(vault / "x.txt")
    (plain / f"note{line_break}RFNfile").write_text("{}", encoding="utf-8")
    (plain / "RFNdirect").symlink_to(vault / "x.txt")
    error = _j(search_tool(pattern="x", path=str(plain / "RF"), task_id="t-similar-break"))["error"]
    assert "Path not found" in error and "Similar paths" not in error and "RFN" not in error
    (plain / "RFplain.txt").write_text("{}", encoding="utf-8")
    error = _j(search_tool(pattern="x", path=str(plain / "RFp"), task_id="t-similar-break"))["error"]
    assert error.endswith(f"Similar paths: {plain / 'RFplain.txt'}")


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_similar_paths_do_not_list_a_refused_folder(tmp_path, monkeypatch, lane):
    """``vault/RF`` is a dead link out of the home, so the check on the path itself lets it through and only the
    listing can refuse ``vault``."""
    _bind_local(monkeypatch, tmp_path)
    home, ws = tmp_path / ".hermes", tmp_path / "ws"
    (home / "vault").mkdir(parents=True)
    ws.mkdir()
    (ws / "open.txt").write_text("{}", encoding="utf-8")
    (home / "vault" / "RF").symlink_to(ws / "gone.txt")
    (home / "vault" / "RFNout").symlink_to(ws / "open.txt")
    task = f"t-refused-parent-{lane}"
    _lane_ops(monkeypatch, lane, task)
    record_session_cwd(task, str(home))
    assert _j(search_tool(pattern="x", path="vault/RF", task_id=task))["error"] == "Path not found: vault/RF"


@pytest.mark.platforms("linux", "macos")
def test_similar_paths_do_not_name_a_refused_file(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    for name in ("auth.json", "auth_notes.txt"):
        (home / name).write_text("{}", encoding="utf-8")
    error = _j(search_tool(pattern="x", path=str(home / "auth"), task_id="t-similar"))["error"]
    assert "auth_notes.txt" in error and "auth.json" not in error


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("option", ["--null-data", "--debug", "--trace"])
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_a_ripgrep_config_does_not_bring_a_refused_file_back(tmp_path, monkeypatch, lane, option):
    _bind_local(monkeypatch, tmp_path)
    config = tmp_path / "ripgreprc"
    config.write_text(f"{option}\n--sort=path\n", encoding="utf-8")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "vault" / "head: Permission denied\nrg: tail.txt").write_text("needle SECRET\n", encoding="utf-8")
    (home / "a.txt").write_text("needle one\nneedle two\n", encoding="utf-8")
    (home / "z.txt").write_text("needle three\n", encoding="utf-8")
    # A new environment: a live shell keeps the config path it started with.
    ops = ShellFileOperations(LocalEnvironment(cwd=str(home)), cwd=str(home))
    if not ops.shell.has_command("rg"):
        pytest.skip("rg not installed")
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda task_id="default": ops)
    for shape, context in _SHAPES[:4]:
        raw = search_tool(pattern="needle", path=str(home), output_mode=shape, context=context, task_id=f"t-cfg-{lane}")
        assert "SECRET" not in raw and "head" not in raw and "tail" not in raw, raw
        assert "a.txt" in raw and "z.txt" in raw, raw
    assert len(ops.search("needle", path=str(home / "a.txt")).matches) == 2


@pytest.mark.parametrize("notice", [
    "/r/a.bin: WARNING: stopped searching binary file after match (found \"\\0\" byte around offset 9)",
    "/r/a.bin: binary file matches (found \"\\0\" byte around offset 9)",
    "WARNING: stopped searching binary file /r/a.bin after match (found \"\\0\" byte around offset 9)",
    "Binary file /r/a.bin matches (found \"\\0\" byte around offset 9)"])
def test_the_row_behind_a_known_binary_notice_is_kept(notice):
    text = f"/r/a.bin\x001:hit\n{notice}\n--\n/r/c.txt\x001:hit\n"
    assert _split_rows(text, "/r") == ([("/r/a.bin", "1:hit"), ("/r/c.txt", "1:hit")], 0)
