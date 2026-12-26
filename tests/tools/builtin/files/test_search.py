"""Behavior contracts and Hypothesis differential oracle for search_files across rg, grep, and find."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from terminal_backends.local import LocalEnvironment
from tools.builtin.files.models import named_files
from tools.builtin.files.operations import ExecuteResult, ShellFileOperations
from tools.builtin.files.search import (
    _read_diagnostics,
    _split_rows,
)
from tools.builtin.files import refused
from tools.builtin.files import tool as file_tool
from tools.builtin.files.tool import search_tool
from tools.terminal_tool import record_session_cwd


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
    denied = _read_diagnostics("rg: /a/locked: Permission denied (os error 13)", ["/a"])
    assert denied.permission_only and denied.skipped == 1
    assert not _read_diagnostics("rg: regex parse error", ["/a"]).permission_only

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


# --- hidden and gitignored matches: what a note may say (t_988a689b, t_ab46e5cf) -----------------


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


# --- a refused file changes no count, page or hint (t_ed480ab5) ---------------------------------


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("readable, limit, offset", [(4, 50, 0), (4, 3, 0), (4, 4, 0), (4, 2, 2), (0, 3, 0)])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_the_whole_reply_is_the_same_whether_or_not_refused_files_match(
        tmp_path, monkeypatch, lane, readable, limit, offset):
    """Refused rows used to count toward ``total_count`` and take places on the page."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    vault = home / "vault"
    vault.mkdir(parents=True)
    for i in range(readable):
        (home / f"r{i}.txt").write_text("needle\n", encoding="utf-8")
    refused = [vault / f"{i}.txt" for i in range(12)] + [home / "auth.json"]
    task = f"t-same-{lane}"
    _lane_ops(monkeypatch, lane, task)
    for mode, context in (("content", 0), ("content", 1), ("files_only", 0), ("count", 0)):
        replies = []
        for text in ("needle\n", "nothing\n"):
            for path in refused:  # the first alone fills a context page, which reads 200 rows more
                path.write_text(text * (300 if path is refused[0] else 2), encoding="utf-8")
            reply = _j(search_tool(pattern="needle", path=str(home), output_mode=mode, context=context,
                                   limit=limit, offset=offset, task_id=task))
            # Which readable files a cut page holds varies between runs of a parallel engine; how many does not.
            for key in ("matches", "files", "counts"):
                reply[key] = len(reply.get(key, ()))
            replies.append(reply)
        assert replies[0] == replies[1], (mode, context)
        shown = max(replies[0][key] for key in ("matches", "files", "counts"))
        assert shown == len(range(readable)[offset:offset + limit]), (mode, context)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("order", ["discovery", "modified"])
@pytest.mark.parametrize("limit", [50, 4])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_file_listing_does_not_count_refused_names(tmp_path, monkeypatch, lane, limit, order):
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    vault = home / "vault"
    vault.mkdir(parents=True)
    for i in range(4):
        (home / f"r{i}.txt").write_text("x", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-list-{lane}")
    if order == "modified":
        if lane != "grep" and ops.searcher._modified_rg_capability_error(ops.shell.resolve_command("rg")):
            pytest.skip("needs ripgrep 14 or newer")
        if lane == "grep" and sys.platform == "darwin":
            pytest.skip("needs GNU find")
    replies = []
    for step in range(2):
        if step:
            for i in range(60):
                (vault / f"{i}.txt").write_text("x", encoding="utf-8")
            (vault / "folder.txt").mkdir()
        reply = _j(search_tool(pattern="*.txt", target="files", path=str(home), limit=limit, order=order,
                               task_id=f"t-list-{lane}"))
        reply["files"] = len(reply.get("files", ()))
        replies.append(reply)
    assert replies[0] == replies[1] and replies[0]["files"] == min(limit, 4)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode-000 files")
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_refused_match_beside_an_unreadable_file_reads_as_no_match(tmp_path, monkeypatch, lane):
    """The engine then exits 2, and printed rows, refused or not, chose between two answers."""
    _bind_local(monkeypatch, tmp_path)
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "locked.txt").write_text("x\n", encoding="utf-8")
    (home / "locked.txt").chmod(0)
    task = f"t-exit2-{lane}"
    _lane_ops(monkeypatch, lane, task)
    for mode in ("content", "files_only", "count"):
        replies = []
        for text in ("needle\n", "nothing\n"):
            (home / "vault" / "x.txt").write_text(text, encoding="utf-8")
            replies.append(_j(search_tool(pattern="needle", path=str(home), output_mode=mode, task_id=task)))
        assert replies[0] == replies[1] and replies[0]["total_count"] == 0, mode


@pytest.mark.platforms("linux", "macos")
def test_a_search_that_spends_its_time_on_refused_rows_says_it_was_cut(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    odd = tmp_path / "work" / "odd"  # refused by the check alone: no read rule states it as a place
    odd.mkdir(parents=True)
    (odd / "x.txt").write_text("needle\n" * 50, encoding="utf-8")
    ops = _lane_ops(monkeypatch, "native", "t-spent")
    spent = []
    monkeypatch.setattr(refused, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + 60 * len(spent)))
    call = refused.SearchCall(lambda path: spent.append(path) or "/odd/" in path)
    result = ops.search("needle", path=str(odd.parent), limit=1, call=call)
    assert result.truncated and result.limit_reason == "search_timeout" and result.total_count == 0


def _slow_read_check(monkeypatch):
    """A list of read checks; each one appended takes 0.05 s of the search's clock, out of 10. Nothing else takes
    any: a busy host must not use the time up."""
    from tools.builtin.files import search as file_search

    calls = []
    clock = SimpleNamespace(monotonic=lambda: 0.05 * len(calls))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)
        monkeypatch.setattr(module, "_SEARCH_SECONDS", 10)
    return calls


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("mode", ["content", "files_only", "count"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_the_time_limit_covers_the_read_checks(tmp_path, monkeypatch, lane, mode):
    _bind_local(monkeypatch, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    for i in range(300):
        (work / f"{i}.txt").write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-limit-{lane}")
    checks = _slow_read_check(monkeypatch)
    result = ops.search("needle", path=str(work), output_mode=mode, limit=250,
                        call=refused.SearchCall(lambda path: checks.append(path) is None))
    assert result.truncated and result.limit_reason == "search_timeout" and result.total_count == 0
    assert 0 < len(checks) <= 200  # 10 s of 0.05 s each


def _engine_out_of_time(monkeypatch, ops):
    """Every engine run prints its rows, then uses all the time it was given; returns those times. The rest of the
    search takes none: it has seconds, which a busy host used up."""
    from tools.builtin.files import search as file_search

    given = []
    clock = SimpleNamespace(monotonic=lambda: float(sum(given)))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)

    def timed_out(run):
        def wrapped(command, *args, timeout=60, **kwargs):
            result = run(command, *args, timeout=timeout, **kwargs)
            if "\0" not in result.stdout:  # not an engine run
                return result
            given.append(timeout)
            return ExecuteResult(stdout=f"{result.stdout}\n[Command timed out after {timeout}s]", exit_code=124)
        return wrapped

    monkeypatch.setattr(ops.shell, "run", timed_out(ops.shell.run))
    native = ops.searcher._run_rg_native
    monkeypatch.setattr(ops.searcher, "_run_rg_native",
                        lambda words, fetch, timeout, **kw: timed_out(
                            lambda _c, timeout: native(words, fetch, timeout, **kw))(words, timeout=timeout))
    return given


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("shape", ["content", "files_only", "count", "files"])
@pytest.mark.parametrize("lane", ["native", "shell", "grep"])
def test_a_search_cut_by_the_time_limit_keeps_the_rows_it_had(tmp_path, monkeypatch, lane, shape):
    _bind_local(monkeypatch, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    for i in range(20):
        (work / f"{i}.txt").write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, lane, f"t-cut-{lane}")
    given = _engine_out_of_time(monkeypatch, ops)
    options = {"target": "files"} if shape == "files" else {"output_mode": shape}
    result = ops.search("*.txt" if shape == "files" else "needle", path=str(work),
                        call=refused.SearchCall(lambda path: path.endswith("/7.txt")), **options)
    assert result.total_count == 19 and result.truncated and result.limit_reason == "search_timeout"
    assert len(given) == 1 and given[0] < 60  # the read checks are inside the limit, not on top of it


@pytest.mark.platforms("linux", "macos")
def test_a_hint_cut_by_its_time_limit_keeps_the_counts_it_had(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    (tmp_path / "x.txt").write_text("needle\n", encoding="utf-8")
    ops = _lane_ops(monkeypatch, "native", "t-hint-cut")
    _engine_out_of_time(monkeypatch, ops)
    words = [ops.shell.resolve_command("rg"), "--count", "--with-filename", "-e", "needle", "--", str(tmp_path)]
    assert ops.searcher._rg_hint_counts(words, 50, timeout=30) == ({str(tmp_path / "x.txt"): 1}, 124)


@pytest.mark.platforms("linux", "macos")
def test_the_time_limit_of_a_hint_covers_its_read_checks(tmp_path, monkeypatch):
    _bind_local(monkeypatch, tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    for i in range(300):
        (work / f"{i}.txt").write_text("needle\n", encoding="utf-8")
    searcher = _lane_ops(monkeypatch, "native", "t-hint-limit").searcher
    checks = _slow_read_check(monkeypatch)
    monkeypatch.setattr(searcher, "read_refused", lambda path, rules=None: checks.append(path))
    assert searcher.hidden_match_counts("needle", str(work), None, timeout=10) is None
    assert 0 < len(checks) <= 200


# --- the engines never read a refused place (t_ed480ab5) -----------------------------------------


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
