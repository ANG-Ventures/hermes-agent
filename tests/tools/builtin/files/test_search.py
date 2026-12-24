"""Behavior contracts and Hypothesis differential oracle for search_files across rg, grep, and find."""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import ExecuteResult, ShellFileOperations
from tools.builtin.files.search import (
    _extract_unreadable_paths,
    _is_permission_only_error,
    _split_rows,
    named_files,
)
from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import search_tool


def _j(raw: str) -> dict:
    return json.loads(raw)


def _bind_local(monkeypatch, tmp_path):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))


class _StubSearchEnv:
    is_local = False
    uses_host_filesystem = False
    cwd = "/repo"

    def __init__(self, responder):
        self._responder = responder
        self.commands: list[str] = []

    def execute(self, command, **kwargs):
        self.commands.append(command)
        return self._responder(command, kwargs)


def _python_literal_oracle(root: Path, needle: str) -> set[tuple[str, int]]:
    hits: set[tuple[str, int]] = set()
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if needle in line:
                hits.add((str(p.resolve()), idx))
    return hits


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
@settings(max_examples=6)
@given(
    needle=st.sampled_from(["NEEDLE_A", "TOKEN_42", "alpha_beta"]),
    files=st.lists(
        st.tuples(
            st.sampled_from(["a.txt", "sub/b.py", "with space.txt", "-dash.txt", ".hidden/secret.txt"]),
            st.lists(st.sampled_from(["NEEDLE_A here", "TOKEN_42 val", "alpha_beta x", "plain line"]), min_size=1, max_size=4),
        ),
        min_size=1,
        max_size=5,
    ),
)
def test_literal_search_differential_oracle_rg_native_shell_and_grep(tmp_path_factory, needle, files):
    root = tmp_path_factory.mktemp("srch")
    for rel, lines in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    expected = _python_literal_oracle(root, needle)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(root)), cwd=str(root))

    for lane in ("rg-native", "rg-shell", "grep"):
        with patch.object(ops.shell, "native_read_enabled", return_value=(lane == "rg-native")):
            if lane == "grep":
                real_has = ops.shell.has_command
                with patch.object(ops.shell, "has_command", side_effect=lambda c, cwd=None: False if c == "rg" else real_has(c, cwd=cwd)):
                    r = ops.search(needle, path=str(root), target="content", limit=50)
            else:
                r = ops.search(needle, path=str(root), target="content", limit=50)
            assert r.error is None
            got = {(str(Path(m.path).resolve()), m.line_number) for m in r.matches}
            assert got == expected, f"lane={lane} mismatch: got={got} expected={expected}"


def test_giant_line_containment_and_dash_named_file_preview(tmp_path):
    """Replays 406f527546d: long-line tail -c window must pass '--' before a dash-named file."""
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    dash_file = tmp_path / "-weird.min.js"
    prefix = "x" * 1200
    dash_file.write_text(f"{prefix}TARGET_MATCH_HERE{'y' * 1200}\n", encoding="utf-8")

    # Search the relative dash-prefixed path directly so m.path starts with '-' (not './-').
    r = ops.search("TARGET_MATCH_HERE", path="-weird.min.js", target="content", limit=10)
    assert r.error is None and r.total_count == 1
    assert "TARGET_MATCH_HERE" in r.matches[0].content
    assert len(r.matches[0].content) < 1200


def test_dead_session_cwd_still_searches_absolute_path(tmp_path):
    """Replays d5df86b4a01: native rg must not fail with [Errno 2] after session cwd is deleted."""
    gone = tmp_path / "gone_cwd"
    target_dir = tmp_path / "target"
    gone.mkdir()
    target_dir.mkdir()
    (target_dir / "hit.py").write_text("FIND_ME = 1\n", encoding="utf-8")

    ops = ShellFileOperations(LocalEnvironment(cwd=str(gone)), cwd=str(gone))
    gone.rmdir()
    r = ops.search("FIND_ME", path=str(target_dir), target="content")
    assert r.error is None and r.total_count == 1


def test_auto_multiline_zero_match_hints_and_multipath_search(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("def foo():\n    return 42\nTOKEN_ALPHA = 1\n", encoding="utf-8")
    hidden = proj / ".secret"
    hidden.mkdir()
    (hidden / "h.txt").write_text("HIDDEN_ONLY_VAL\n", encoding="utf-8")

    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))

    # Auto-multiline \n regex matches across lines when rg is present.
    if ops.shell.has_command("rg"):
        r_ml = ops.search(r"def foo\(\):\n\s+return 42", path=str(proj), target="content")
        assert r_ml.error is None and r_ml.total_count >= 1

    # Case mismatch & hidden-only zero-match hints name the files that matched, not just a count.
    r_case = ops.search("token_alpha", path=str(proj), target="content")
    case_hint = r_case.warning or ""
    assert r_case.total_count == 0 and "case-insensitive" in case_hint and "a.py" in case_hint
    r_hid = ops.search("HIDDEN_ONLY_VAL", path=str(proj), target="content")
    hidden_hint = r_hid.warning or ""
    assert r_hid.total_count == 0 and "hidden or gitignored" in hidden_hint and "h.txt" in hidden_hint

    # Multi-path search (space- or comma-separated) merges existing roots and skips missing with note.
    other = tmp_path / "dir with space"
    other.mkdir()
    (other / "b.py").write_text("TOKEN_ALPHA = 2\n", encoding="utf-8")
    r_multi = ops.search("TOKEN_ALPHA", path=f"{proj}, {other}, {tmp_path / 'nope'}", target="content")
    assert r_multi.error is None and r_multi.total_count == 2

    # Blank path normalizes to '.'; secret token in HERMES_HOME config redacted in search results.
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    synth = "3JcQ1UqZ8mNp4Rt6vWx2Yb9Ad0Ef7Gh5Ij2kS"
    (home / "config.yaml").write_text(f"ADS_API_TOKEN: {synth}\n", encoding="utf-8")
    raw = search_tool(pattern="ADS_API_TOKEN", path=str(home), task_id="tssec")
    assert synth not in raw
    from tools.registry import registry

    dispatched = registry.dispatch("search_files", {"pattern": "TOKEN_ALPHA", "path": "   "}, task_id="tsblank")
    r_blank = dispatched if isinstance(dispatched, dict) else _j(dispatched)
    assert not r_blank.get("error")

    # Densify keeps verbose rows below 5 matches and groups rows by path from 5 up.
    sparse = ops.search("TOKEN_ALPHA", path=str(proj), target="content").to_dict(densify=True)
    assert "matches_text" not in sparse and [m["content"] for m in sparse["matches"]] == ["TOKEN_ALPHA = 1"]
    for name, hits in (("many.py", 3), ("mid.py", 2)):
        (proj / name).write_text("TOKEN_ALPHA\n" * hits, encoding="utf-8")
    dense = ops.search("TOKEN_ALPHA", path=str(proj), target="content", limit=50).to_dict(densify=True)
    assert "matches" not in dense
    assert "many.py\n  1: TOKEN_ALPHA\n  2: TOKEN_ALPHA\n  3: TOKEN_ALPHA" in dense["matches_text"]

    # Count mode ranks highest-first and states the total. The ranking lives in search_tool; ops.search
    # keeps rg's parallel walk order, which can already be the ranking, so hand search_tool path order.
    real_search = ShellFileOperations.search

    def path_ordered(self, *args, **kwargs):
        result = real_search(self, *args, **kwargs)
        if result.counts:
            result.counts = dict(sorted(result.counts.items()))
        return result

    monkeypatch.setattr(ShellFileOperations, "search", path_ordered)
    r_cnt = _j(search_tool(pattern="TOKEN_ALPHA", path=str(proj), output_mode="count", task_id="tscount"))
    assert [(Path(p).name, n) for p, n in r_cnt["counts"].items()] == [("many.py", 3), ("mid.py", 2), ("a.py", 1)]
    assert r_cnt["total_count"] == 6 and "6 matching lines in 3 files" in r_cnt["complete"]
    r_fo = ops.search("TOKEN_ALPHA", path=str(proj), target="content", output_mode="files_only")
    assert r_fo.error is None and len(r_fo.files) == 3


def _completeness_proj(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    proj = tmp_path / "proj"
    proj.mkdir()
    for name, hits in (("one.py", 1), ("two.py", 3), ("three.py", 2)):
        (proj / name).write_text("hit\n" * hits, encoding="utf-8")
    return proj


@pytest.mark.parametrize("engine", ["rg", "grep"])
@pytest.mark.parametrize("mode", ["content", "files_only", "count"])
def test_a_page_that_holds_every_row_is_complete_and_one_row_short_is_truncated(tmp_path, monkeypatch, engine, mode):
    proj = _completeness_proj(tmp_path, monkeypatch)
    rows = {"content": 6, "files_only": 3, "count": 3}[mode]
    task = f"t-complete-{engine}-{mode}"
    ops = file_tool._get_file_ops(task_id=task)
    if not ops.shell.has_command(engine):
        pytest.skip(f"{engine} not installed")
    real_has = ops.shell.has_command
    monkeypatch.setattr(ops.shell, "has_command",
                        lambda cmd, cwd=None: real_has(cmd, cwd) if cmd not in ("rg", "grep") or cmd == engine else False)

    full = _j(search_tool(pattern="hit", path=str(proj), output_mode=mode, limit=rows, task_id=task))
    assert "truncated" not in full and full["complete"].startswith("Complete: ")
    short = _j(search_tool(pattern="hit", path=str(proj), output_mode=mode, limit=rows - 1, task_id=task))
    assert short["truncated"] is True and short["total_count_is_lower_bound"] is True
    assert "complete" not in short and f"offset={rows - 1}" in short["_hint"]


@pytest.mark.parametrize("change", [{"context": 1}, {"output_mode": "count"}])
def test_repeat_guard_distinguishes_search_result_shapes(tmp_path, monkeypatch, change):
    _bind_local(monkeypatch, tmp_path)
    path = tmp_path / "sample.txt"
    path.write_text("before\nhit\nafter\n", encoding="utf-8")

    def search(**kwargs):
        return _j(search_tool("hit", path=str(path), task_id="repeat-shape", **kwargs))

    for _ in range(3):
        assert search()["matches"][0]["content"] == "hit"
    changed = search(**change)
    assert "error" not in changed and "_warning" not in changed
    if "context" in change:
        assert [m["content"] for m in changed["matches"]] == ["before", "hit", "after"]
    else:
        assert list(changed["counts"].values()) == [1]
    search(**change)
    assert "_warning" in search(**change)
    assert search(**change)["already_searched"] == 4


@pytest.mark.parametrize("tool", ["search", "read"])
def test_repeat_guard_does_not_claim_changed_files_are_unchanged(tmp_path, monkeypatch, tool):
    _bind_local(monkeypatch, tmp_path)
    path = tmp_path / "moving.txt"
    task = f"moving-{tool}"
    results = []
    for i in range(1, 5):
        path.write_text("hit" * i if tool == "search" else "hithithit\n" + "x" * i, encoding="utf-8")
        raw = (search_tool("hit", path=str(path), task_id=task) if tool == "search"
               else file_tool.read_file_tool(str(path), limit=1, task_id=task))
        results.append(_j(raw))
    assert "hithithit" in json.dumps(results[2])
    assert "not changed" not in results[2]["_warning"].lower()
    assert "BLOCKED" in results[3]["error"]
    assert "not changed" not in results[3]["error"].lower()
    if tool == "search":
        assert "requested" in results[2]["_warning"]
        assert "requested" in results[3]["error"]
        assert "not run" in results[3]["error"]


def test_negative_context_values_share_one_repeat_key(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    path = tmp_path / "sample.txt"
    path.write_text("before\nhit\nafter\n", encoding="utf-8")
    seq = [_j(search_tool("hit", path=str(path), context=c, task_id="neg-ctx")) for c in (-1, -2, -3, -4)]
    assert [m["content"] for m in seq[0]["matches"]] == ["hit"]
    assert "_warning" in seq[2] and seq[3]["already_searched"] == 4


def test_later_pages_and_context_rows_never_feed_the_claim(tmp_path, monkeypatch):
    proj = _completeness_proj(tmp_path, monkeypatch)
    task = "t-complete-pages"
    second = _j(search_tool(pattern="hit", path=str(proj), output_mode="files_only", limit=2, offset=2, task_id=task))
    assert len(second["files"]) == 1 and "complete" not in second  # a final page is not the whole answer
    pages = [_j(search_tool(pattern="hit", path=str(proj), output_mode="count", limit=1, offset=o,
                            task_id=task)).get("counts", {}) for o in (0, 1, 2, 3)]
    assert [len(p) for p in pages] == [1, 1, 1, 0]  # one row per page, not the whole prefix

    ctx_dir = tmp_path / "ctx"
    ctx_dir.mkdir()
    (ctx_dir / "a.py").write_text("before\nhit\nafter\n", encoding="utf-8")
    ctx = _j(search_tool(pattern="hit", path=str(ctx_dir), context=1, task_id=task))
    assert ctx["complete"].startswith("Complete: 3 result rows in 1 files")  # 1 hit + 2 context rows
    assert [m["content"] for m in ctx["matches"]] == ["before", "hit", "after"]


def _rg_files_env(version: str = "ripgrep 14.1.1\n", rg_path: str = "/usr/bin/rg", files_reply=None):
    """A remote backend with rg at *rg_path*; *files_reply(command)* answers ``--files`` / find listings."""
    def resp(cmd, _kw):
        if cmd.startswith("test -e "):
            return {"output": "exists\n", "returncode": 0}
        if cmd.startswith("command -v rg"):
            return {"output": f"{rg_path}\n" if rg_path else "", "returncode": 0 if rg_path else 1}
        if "--version" in cmd:
            return {"output": version, "returncode": 0}
        if files_reply is not None and ("--files" in cmd or "{ find " in cmd):
            return files_reply(cmd)
        return {"output": "", "returncode": 1}
    return _StubSearchEnv(resp)


@pytest.mark.parametrize("engine", ["rg", "find"])
def test_bounded_filename_total_is_serialized_as_a_lower_bound(engine, monkeypatch):
    listing = [f"/repo/file-{index:03}.py" for index in range(200)]

    def files_reply(cmd):
        fetch_limit = int(re.findall(r"head -n (\d+)", cmd)[0])
        return {"output": "\0" + "".join(f"{name}\0" for name in listing[:fetch_limit]) + "\0\0", "returncode": 0}

    ops = ShellFileOperations(_rg_files_env(rg_path="/usr/bin/rg" if engine == "rg" else "", files_reply=files_reply))
    if engine == "find":
        monkeypatch.setattr(ops.shell, "has_command", lambda command, cwd=None: command == "find")
    result = ops.search("*.py", path="/repo", target="files", limit=50)
    serialized = result.to_dict()
    assert result.total_count == 51 and len(result.files) == 50
    assert serialized["truncated"] is True and serialized["total_count_is_lower_bound"] is True


@pytest.mark.parametrize("version", ["ripgrep 13.0.0\n", "ripgrep unknown\n", "ripgrep 14.1\n",
                                     "ripgrep 14.1.1-alpha..1\n"])
def test_modified_requires_parseable_ripgrep_14_before_search(version):
    def never(cmd):
        raise AssertionError(f"search must not run: {cmd}")

    env = _rg_files_env(version=version, rg_path="/opt/Rip Grep/rg", files_reply=never)
    ops = ShellFileOperations(env)
    first = ops.search("*.py", path="/repo", target="files", order="modified")
    second = ops.search("*.py", path="/repo", target="files", order="modified")
    assert "ripgrep 14" in (first.error or "").lower() and second.error == first.error
    assert len([c for c in env.commands if "--version" in c]) == 1  # the verdict is cached per executable

    accepted = _rg_files_env(version="ripgrep 14.1.1 (rev abc123)\n", rg_path="/opt/Rip Grep/rg",
                             files_reply=lambda cmd: {"output": "\0/repo/a.py\0\0\0", "returncode": 0})
    ok = ShellFileOperations(accepted).search("*.py", path="/repo", target="files", order="modified")
    assert ok.error is None and ok.files == ["/repo/a.py"]
    assert [c for c in accepted.commands if "--files" in c and "--sortr=modified" in c]


class _BashRecordingEnv:
    """Local bash executor that records the largest stdout it returned: the transport, not the preview."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.max_stdout = 0

    def execute(self, command, timeout=60, **kwargs):
        proc = subprocess.run(["bash", "-c", command], capture_output=True, text=True, errors="replace",
                              timeout=timeout + 30, check=False)
        out = proc.stdout + (proc.stderr or "")
        self.max_stdout = max(self.max_stdout, len(out))
        return {"output": out, "returncode": proc.returncode}


_GIANT = 5 * 1024 * 1024  # one 5 MB line: the whole line crossing the transport is >= this
_STDOUT_CEILING = 1024 * 1024


@pytest.mark.parametrize("engine", ["rg", "grep"])
def test_giant_single_line_match_is_bounded_at_the_engine(tmp_path, engine):
    if shutil.which(engine) is None:
        pytest.skip(f"{engine} not installed")
    (tmp_path / "trace.json").write_text('{"needle": "' + "x" * _GIANT + '"}', encoding="utf-8")
    (tmp_path / "small.py").write_text("needle = 1\n", encoding="utf-8")
    env = _BashRecordingEnv(str(tmp_path))
    ops = ShellFileOperations(env)
    ops.shell.has_command = lambda cmd, cwd=None: cmd == engine

    result = ops.search("needle", path=str(tmp_path), target="content")
    assert result.error is None
    assert {os.path.basename(m.path) for m in result.matches} == {"trace.json", "small.py"}  # reported, not omitted
    assert all(len(m.content) <= 500 for m in result.matches)
    assert env.max_stdout < _STDOUT_CEILING, f"{engine} sent {env.max_stdout} bytes: the line crossed whole"


def test_long_line_preview_shows_the_match_not_the_line_start(tmp_path):
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    (tmp_path / "bundle.js").write_text("q" * 1200 + "needle()" + "z" * 300 + "\n", encoding="utf-8")
    (tmp_path / "cjk.txt").write_text("first\n" + "漢" * 200 + "needle" + "字" * 400 + "\n", encoding="utf-8")
    (tmp_path / "dump.json").write_text('{"k": "' + "x" * _GIANT + "needle" + "y" * 1000 + '"}', encoding="utf-8")
    (tmp_path / "exact.txt").write_text("a" * 494 + "needle\n", encoding="utf-8")
    env = _BashRecordingEnv(str(tmp_path))
    ops = ShellFileOperations(env)
    ops.shell.has_command = lambda cmd, cwd=None: cmd == "rg"

    previews = {os.path.basename(m.path): m.content
                for m in ops.search("needle", path=str(tmp_path), target="content").matches}
    assert previews["exact.txt"] == "a" * 494 + "needle"
    assert "needle" in previews["bundle.js"] and "needle" in previews["dump.json"]
    assert "needle" in previews["cjk.txt"] and "\ufffd" not in previews["cjk.txt"] and "first" not in previews["cjk.txt"]
    assert all(len(c) <= 500 for c in previews.values())
    assert env.max_stdout < _STDOUT_CEILING


def test_hidden_probe_names_local_ignored_files_and_prunes_dependency_trees(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    if shutil.which("rg") is None:
        pytest.skip("rg not installed")
    d = tmp_path / "proj"
    dependency = d / "node_modules" / "package" / ".hidden"
    dependency.mkdir(parents=True)
    (dependency / "dependency.js").write_text("BOUNDED_HIDDEN_TOKEN = true\n", encoding="utf-8")
    (d / ".project-local").mkdir()
    (d / ".project-local" / "settings.cfg").write_text("BOUNDED_HIDDEN_TOKEN = true\n", encoding="utf-8")
    (d / ".gitignore").write_text("node_modules/\n.project-local/\n", encoding="utf-8")

    r = _j(search_tool("BOUNDED_HIDDEN_TOKEN", path=str(d), task_id="t-zm-pruned-hidden"))
    warning = r.get("warning", "")
    assert r["total_count"] == 0 and "hidden or gitignored" in warning
    assert "settings.cfg" in warning and "dependency.js" not in warning


def test_missing_relative_path_hint_lists_dash_named_parent(tmp_path):
    # An absolute parent starts with `/` and is never an ls option; the relative spelling
    # `--width/gone` is what the `--` separator protects.
    (tmp_path / "--width").mkdir()
    (tmp_path / "--width" / "gone_sibling.txt").write_text("x\n", encoding="utf-8")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    assert "gone_sibling.txt" in (ops.searcher._path_not_found_result("--width/gone").error or "")


def test_find_and_rg_budget_timeout_sigpipe_and_engine_errors(tmp_path):
    # Timeout preserves partial results; hard regex error fails closed; SIGPIPE benign iff >= fetch_limit.
    def make_env(output: str, code: int):
        def resp(cmd, _kw):
            if "exists" in cmd:
                return {"output": "exists\n", "returncode": 0}
            if cmd.startswith("command -v "):
                return {"output": "/usr/bin/rg\n" if "rg" in cmd else "yes\n", "returncode": 0}
            return {"output": output, "returncode": code}
        return _StubSearchEnv(resp)

    to_ops = ShellFileOperations(make_env("\0/repo/a.py\x001:foo\n\n[Command timed out after 30s]", 124))
    r_to = to_ops.search("foo", path="/repo", target="content")
    assert r_to.error is None and r_to.truncated is True and len(r_to.matches) == 1

    err_ops = ShellFileOperations(make_env("\0\0\0rg: regex parse error", 2))
    assert err_ops.search("[", path="/repo", target="content").error

    # find fallback: discovery & modified & SIGPIPE rules & broad local root refusal.
    def find_env(output: str, code: int):
        def resp(cmd, _kw):
            if cmd.startswith("command -v rg"):
                return {"output": "", "returncode": 1}
            if cmd.startswith("command -v find"):
                return {"output": "yes\n", "returncode": 0}
            return {"output": output, "returncode": code}
        return _StubSearchEnv(resp)

    r_disc = ShellFileOperations(find_env("\0/n/a.py\0/n/b.py\0/n/c.py\0/n/d.py\0\0\0", 141)).searcher._search_files(
        "*.py", "/n", limit=2, offset=1, order="discovery"
    )
    assert r_disc.error is None and r_disc.files == ["/n/b.py", "/n/c.py"]

    r_sig_short = ShellFileOperations(find_env("\0/n/a.py\0\0\0", 141)).searcher._search_files(
        "*.py", "/n", limit=2, offset=1, order="discovery"
    )
    assert r_sig_short.error is not None

    r_mod = ShellFileOperations(find_env("\x0030 /n/new.py\x0020 /n/mid.py\x0010 /n/old.py\0\0\0", 0)).searcher._search_files(
        "*.py", "/n", limit=1, offset=1, order="modified"
    )
    assert r_mod.error is None and r_mod.files == ["/n/mid.py"]

    # Invalid file order errors cleanly.
    assert ShellFileOperations(LocalEnvironment(cwd=str(tmp_path))).search("*.py", path=str(tmp_path), target="files", order="bogus").error

    # A name may hold what looks like a line number.
    assert _split_rows("dir/file-12-name.py\x008-context here\n") == ([("dir/file-12-name.py", "8-context here")], 0)


def test_git_fsmonitor_hardening_hidden_dirs_and_permission_helpers(tmp_path):
    # Pure permission diagnostic classification & path extraction.
    assert _is_permission_only_error("rg: /a/locked: Permission denied (os error 13)")
    assert not _is_permission_only_error("rg: regex parse error")
    assert _extract_unreadable_paths("rg: /a/locked: Permission denied (os error 13)") == ["/a/locked"]

    # Real git repo: .gitignore honored and core.fsmonitor never executed.
    if shutil.which("git") is None:
        return
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = tmp_path / "fsmon_ran"
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", f"touch {marker}"], check=True)
    (repo / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (repo / "ignored_dir").mkdir()
    (repo / "kept_dir").mkdir()

    ops = ShellFileOperations(LocalEnvironment(cwd=str(repo)), cwd=str(repo))
    r = ops.search("*_dir", path=str(repo), target="files")
    assert r.error is None and not marker.exists()
    assert any("kept_dir" in f for f in r.files) and not any("ignored_dir" in f for f in r.files)


@pytest.mark.platforms("linux", "macos")
def test_completeness_spaced_filenames_and_permission_degradation(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads chmod-000 dirs")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    (tmp_path / "visible file.txt").write_text("hit\n", encoding="utf-8")
    (tmp_path / "report.txt ").write_text("trailing_space_hit\n", encoding="utf-8")
    (tmp_path / "report.txt").write_text("other\n", encoding="utf-8")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        r = ops.search("hit", path=".", target="content", output_mode="files_only")
        assert r.error is None
        assert any("visible file.txt" in f for f in r.files)
        r_trail = ops.search("trailing_space_hit", path=".", target="content", output_mode="files_only")
        assert r_trail.error is None and any(f.endswith("report.txt ") for f in r_trail.files)
    finally:
        locked.chmod(0o755)


@pytest.mark.platforms("windows")
def test_windows_drive_root_breadth_and_native_rg_args(tmp_path, monkeypatch):
    from tools.builtin.files import search as file_search

    monkeypatch.setattr(file_search, "_HOME", "C:/Users/alice")
    ops = ShellFileOperations(LocalEnvironment(str(tmp_path)))
    assert ops.searcher._is_broad_local_search_root("D:/") is True
    assert ops.searcher._is_broad_local_search_root("D:/repo") is False


@pytest.mark.platforms("windows")
def test_off_path_windows_rg_miss_is_reprobed_then_success_is_cached(tmp_path, monkeypatch):
    local_app_data = tmp_path / "Local Data"
    candidate = local_app_data / "Microsoft" / "WinGet" / "Links" / "rg.exe"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "User Profile"))
    monkeypatch.delenv("SCOOP", raising=False)
    ops = ShellFileOperations(LocalEnvironment(str(tmp_path)))
    probes = []

    def command_v_miss(command, **kwargs):
        probes.append(command)
        return ExecuteResult(stdout="", exit_code=1)

    monkeypatch.setattr(ops.shell, "run", command_v_miss)

    assert ops.shell.resolve_command("rg") is None  # a miss is not cached: rg may be installed next
    candidate.parent.mkdir(parents=True)
    candidate.write_text("")
    expected = str(candidate).replace("\\", "/")
    assert ops.shell.resolve_command("rg") == expected
    assert ops.shell.resolve_command("rg") == expected  # ...and a hit is
    assert probes == ["command -v rg 2>/dev/null", "command -v rg 2>/dev/null"]


@pytest.mark.platforms("windows")
def test_remote_msys_shaped_executable_is_not_rewritten_as_controller_path():
    env = _rg_files_env(rg_path="/c/remote-tools/rg",
                        files_reply=lambda cmd: {"output": "\0/repo/a.py\0\0\0", "returncode": 0})
    result = ShellFileOperations(env).search("*.py", path="/repo", target="files")
    rg_commands = [c for c in env.commands if "--files" in c]
    assert result.files
    assert "'/c/remote-tools/rg' --files" in rg_commands[0]
    assert "C:/remote-tools/rg" not in rg_commands[0]


# --- a file name cannot break the result rows (t_64a10c01) ---------------------------


def _lane_ops(monkeypatch, lane, task):
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    ops = file_tool._get_file_ops(task_id=task)
    engine = "grep" if lane == "grep" else "rg"
    if not ops.shell.has_command(engine):
        pytest.skip(f"{engine} not installed")
    if lane == "grep":
        real_has = ops.shell.has_command
        monkeypatch.setattr(ops.shell, "has_command", lambda cmd, cwd=None: cmd != "rg" and real_has(cmd, cwd))
    return ops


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
    (home / "vault").mkdir(parents=True)
    (home / "vault" / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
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
