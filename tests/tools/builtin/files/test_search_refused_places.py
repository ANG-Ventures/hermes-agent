"""search_files: the engines never read a refused place (t_ed480ab5)."""

import os
import sys
import time

import pytest

from tests.tools.builtin.files._search_lanes import _bind_local, _j, _lane_ops
from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import search_tool
from tools.terminal_tool import record_session_cwd


def _rows_checked(monkeypatch):
    """Every path a search result row was checked for, whether the read rules refused it."""
    seen = {}
    real = file_tool._search_call

    def spy(task_id, ran_in):
        call = real(task_id, ran_in)
        checked = call.refused
        call.refused = lambda path: seen.setdefault(path, checked(path))
        return call

    monkeypatch.setattr(file_tool, "_search_call", spy)
    return seen


def _refused_tree(home):
    """One matching file in each kind of place the read rules refuse, and three readable ones."""
    profile = home / "profiles" / "p"
    bad = [home / "auth.json", home / "vault" / "a.txt", home / "vault" / "deep" / "b.txt", home / "auth" / "google_oauth.json",
           home / "skills" / ".hub" / "c.txt", profile / "auth.json", profile / "mcp-tokens" / "d.txt",
           home / "proj" / ".env", home / "proj" / ".ENV.Local"]
    good = [home / "r.txt", profile / "notes.txt", home / "proj" / "vault" / "mine.txt"]
    for path in (*bad, *good):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n" * 3, encoding="utf-8")
    return bad, good


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("name", [".hermes", "home", "h[1]*{a} b\\c"])
@pytest.mark.parametrize("spelling", ["plain", "slash", "dot", "relative", "dotdot", "link", "parent", "several"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_no_engine_prints_a_row_of_a_refused_place(tmp_path, monkeypatch, lane, spelling, name):
    _bind_local(monkeypatch, tmp_path)
    top = tmp_path / "top"
    home = top / name
    monkeypatch.setenv("HERMES_HOME", str(home))
    _refused_tree(home)
    (top / "link").symlink_to(home)
    task = f"t-row-{lane}"
    ops = _lane_ops(monkeypatch, lane, task)
    seen = _rows_checked(monkeypatch)
    cwd, path = {
        "plain": (tmp_path, home), "slash": (tmp_path, f"{home}/"), "dot": (home, "."), "relative": (top, f"./{name}"),
        "dotdot": (home / "proj", ".."), "link": (top, top / "link"), "parent": (home, top),
        "several": (top, f"{home}/vault,{home}"),
    }[spelling]
    ops.shell.run(f"cd {ops.shell.quote(str(cwd))}")
    record_session_cwd(task, str(cwd))
    # A hidden home is not searched from above.
    expected = set() if spelling == "parent" and name == ".hermes" else {"r.txt", "notes.txt", "mine.txt"}
    for args in (dict(), dict(context=1), dict(output_mode="files_only"), dict(output_mode="count"),
                 dict(target="files"), dict(target="files", order="modified")):
        if lane == "grep" and sys.platform == "darwin" and "order" in args:
            continue  # needs GNU find
        seen.clear()
        reply = _j(search_tool(pattern="*.txt" if args.get("target") else "needle", path=str(path), task_id=task, **args))
        assert not reply.get("error"), (args, reply)
        assert not [row for row, refused in seen.items() if refused], args
        assert {os.path.basename(row) for row in seen} == expected, args


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("glob", [".env*", "*", "*.env", "{.env,x.txt}", ".[e]nv", "!*.md"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_file_glob_does_not_let_the_engine_into_refused_files(tmp_path, monkeypatch, lane, glob):
    """A folder named ``.env`` (a virtualenv) stays searchable exactly when it was."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    _refused_tree(home)
    (home / "proj2" / ".env").mkdir(parents=True)
    for path in (home / "proj2" / ".env" / ".env.sample", home / "proj2" / ".env" / "x.txt", home / ".env.sample"):
        path.write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-glob-{lane}")
    ungated = ops.search("needle", path=str(home), file_glob=glob, output_mode="files_only", limit=200)
    refuses = file_tool._search_call(f"t-glob-{lane}", "/").refuses
    seen = _rows_checked(monkeypatch)
    reply = _j(search_tool(pattern="needle", path=str(home), file_glob=glob, output_mode="files_only", limit=200,
                           task_id=f"t-glob-{lane}"))
    assert set(reply.get("files", ())) == {path for path in ungated.files if not refuses(path)}
    assert not [row for row, no in seen.items() if no]


def test_every_place_a_search_skips_is_one_the_read_rules_refuse(tmp_path, monkeypatch):
    from agent.file_safety import get_read_block_error, read_rules

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "profiles" / "p").mkdir(parents=True)
    denied = read_rules()
    places = [*denied.file_places, *denied.tree_places]
    assert {tmp_path.resolve() / "home" / rest for rest in ("auth.json", "vault", "skills/.hub", "mcp-tokens")} <= set(places)
    assert [place for place in places if not get_read_block_error(str(place))] == []


def _unordered(reply: dict) -> dict:
    """``reply`` with its rows sorted: a parallel engine returns the files in an order that varies between runs."""
    for key in ("matches", "matches_text"):
        if key in reply:
            reply[key] = sorted(map(str, reply[key].splitlines() if key == "matches_text" else reply[key]))
    return reply


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_huge_refused_file_does_not_cut_the_answer(tmp_path, monkeypatch, lane):
    """Its rows filled the output cap: the reply said truncated, and complete when it held no match."""
    from tools.builtin.files import search as file_search

    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setattr(file_search, "_STDOUT_RETAIN_BYTES", 64 * 1024)
    home = tmp_path / ".hermes"
    home.mkdir()
    for i in range(3):
        (home / f"r{i}.txt").write_text("needle\n", encoding="utf-8")
    task = f"t-huge-{lane}"
    _lane_ops(monkeypatch, lane, task)
    replies = []
    for word in ("needle\n", "nothing\n"):
        (home / "auth.json").write_text(word * 20_000, encoding="utf-8")
        replies.append(_unordered(_j(search_tool(pattern="needle", path=str(home), task_id=task))))
    assert replies[0] == replies[1] and replies[0]["total_count"] == 3 and not replies[0].get("truncated")


@pytest.mark.platforms("linux", "macos")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode-000 files")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_refused_rows_do_not_hide_the_unreadable_file_warning(tmp_path, monkeypatch, lane):
    """They filled the page, and grep stopped before it reached the locked file."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    # A walk in creation order or in reverse meets a full page, then a refused file, then the locked one.
    before, locked, after = home / "auth.json", home / "zz" / "lock.txt", home / "vault" / "x.txt"
    for path in (home / "r1.txt", before, locked, after, home / "r2.txt"):
        path.parent.mkdir(exist_ok=True)
        path.write_text("needle\n" * 3, encoding="utf-8")  # few: grep prints them in one go, at its end
    locked.chmod(0)
    task = f"t-lock-{lane}"
    _lane_ops(monkeypatch, lane, task)
    # ripgrep walks in parallel: at a full page it stops before or after the locked file, so there it gets room.
    limit = 1 if lane == "grep" else 10
    replies = []
    for word in ("needle\n", "nothing\n"):
        for path in (before, after):
            path.write_text(word * 20_000, encoding="utf-8")
        replies.append(_unordered(_j(search_tool(pattern="needle", path=str(home), limit=limit, task_id=task))))
    assert replies[0] == replies[1]
    assert "Skipped 1 unreadable" in replies[0]["warning"]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_refused_matches_take_no_time(tmp_path, monkeypatch, lane):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    for i in range(20):
        (home / f"r{i}.txt").write_text("needle\n", encoding="utf-8")
    _lane_ops(monkeypatch, lane, f"t-time-{lane}")
    best = {}
    for word in ("nothing\n", "needle\n"):
        for i in range(3000):
            (home / "vault" / f"{i}.txt").write_text(word, encoding="utf-8")
        for run in range(3):
            start = time.monotonic()
            reply = _j(search_tool(pattern="needle", path=str(home), task_id=f"t-time-{lane}-{word[0]}{run}"))
            best[word] = min(best.get(word, 999.0), time.monotonic() - start)
            assert reply["total_count"] == 20
    assert best["needle\n"] <= 2 * best["nothing\n"] + 0.5, best  # half a second for a busy host


@pytest.mark.platforms("linux", "macos")
def test_grouped_text_is_not_used_for_a_path_that_reads_like_a_row(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    root = tmp_path / "  5: d"
    root.mkdir()
    (root / "a.txt").write_text("needle\n" * 5, encoding="utf-8")
    ops = _lane_ops(monkeypatch, "native", "t-rowlike")
    ops.shell.run(f"cd {ops.shell.quote(str(tmp_path))}")
    reply = _j(search_tool(pattern="needle", path="  5: d", task_id="t-rowlike"))
    assert "matches_text" not in reply and [m["path"] for m in reply["matches"]] == ["  5: d/a.txt"] * 5


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("piece", [
    "home/auth.json", "{}/home/auth.json", "home/vault", "home/vault/deep/b.txt", "proj/.env", "proj/../home/auth.json", "link"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_refused_piece_of_a_search_path_reads_the_same_whether_or_not_it_exists(tmp_path, monkeypatch, lane, piece):
    """The note said "searched 2 that exist" for one that is there, and "skipped missing" for one that is not."""
    _bind_local(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    piece = piece.format(tmp_path)
    for name in ("proj/m.txt", "home/r.txt"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text("needle\n", encoding="utf-8")
    for name in (*(f"a{n:02}.txt" for n in range(19)), "autz.txt"):  # a "not found" reply looks at the first 20 names
        (tmp_path / "home" / name).write_text("x\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "home" / "auth.json")
    searches = [dict(path=path, **args) for path in (f"proj/m.txt {piece}", f"{piece},proj", f"no.txt {piece}", f"{piece} no.txt")
                for args in (dict(pattern="needle"), dict(pattern="needle", output_mode="files_only"),
                             dict(pattern="*.txt", target="files"))]
    replies = []
    for there in (False, True):
        if there:
            _refused_tree(tmp_path / "home")
            (tmp_path / "proj" / ".env").write_text("needle\n", encoding="utf-8")
        task = f"t-piece-{lane}-{there}"  # its own: a "not found" reply is cached
        _lane_ops(monkeypatch, lane, task)
        replies.append([_j(search_tool(task_id=task, **args)) for args in searches])
    assert replies[0] == replies[1]
    for reply in replies[1][:6]:
        if "Access denied" in reply.get("error", ""):
            continue  # the string as a whole reads as a refused place, as in ``home/vault/deep/b.txt,proj``
        assert f"searched 1 that exist; not searched, the read rules refuse: {piece}" in reply["warning"], reply


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("path", ["home/auth.jso*,absent", "home/AUTH.JSON,absent", "home/authx absent", "home/auth.jso"])
@pytest.mark.parametrize("lane", ["native", "shell"])
def test_similar_paths_do_not_tell_whether_a_refused_file_exists(tmp_path, monkeypatch, lane, path):
    """The refused file took a place among the 20 names looked at, and ``auth.txt`` was no longer suggested."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    search_tool(pattern="needle", path="none", task_id=f"t-similar-{lane}")  # a process's first search fills the home
    (home / "auth.txt").write_text("x\n", encoding="utf-8")
    before = sum(name < "auth.json" for name in os.listdir(home) if not name.startswith("."))
    for n in range(19 - before):  # so ``auth.txt`` is the 20th name
        (home / f"a{n:02}.txt").write_text("x\n", encoding="utf-8")
    errors = []
    for there in (False, True):
        if there:
            (home / "auth.json").write_text("needle\n", encoding="utf-8")
        task = f"t-similar-{lane}-{there}"  # its own: a "not found" reply is cached
        _lane_ops(monkeypatch, lane, task)
        errors.append(_j(search_tool(pattern="needle", path=path, output_mode="files_only", task_id=task))["error"])
    assert errors[0] == errors[1]
    if "AUTH.JSON" not in path or sys.platform == "linux":  # elsewhere that is the refused file's own name
        assert errors[1].endswith("Similar paths: home/auth.txt")
