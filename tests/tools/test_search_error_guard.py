"""Regression tests for the rg/grep error guard in content search.

The guard in ``_search_with_rg`` / ``_search_with_grep`` had two defects on
``origin/main`` (see PR replacing #39710):

1. **Unreachable on a hard error.** Both methods pipe the search through
   ``| head`` with no ``pipefail``, so the pipeline reported head's exit code
   (0), masking rg/grep's error code (2). The guard never fired, and the
   error text — merged into stdout by ``_exec`` (``stderr=subprocess.STDOUT``)
   — was parsed as bogus match lines instead of being surfaced.

2. **Would have nuked partial results if it ever did fire.** A broad
   ``exit_code == 2`` check discards real matches whenever rg/grep also hit a
   non-fatal error (e.g. one unreadable file in a tree that otherwise
   matched), which both tools signal with exit 2.

The fix adds ``set -o pipefail`` so the real exit code propagates, splits
tool diagnostics from match output by *shape*, and only surfaces an error
when exit==2 AND no usable match payload remains.

These tests drive the real methods through the real local terminal backend.
"""

import os
import shutil

import pytest

from tools.file_operations import ShellFileOperations
from tools.file_operations_search import _pattern_has_regex_newline, _split_tool_diagnostics
from tools.environments.local import LocalEnvironment


def _ops(root):
    return ShellFileOperations(LocalEnvironment(cwd=str(root)), cwd=str(root))


@pytest.fixture
def match_tree(tmp_path):
    """A tree with several files all containing 'needle'."""
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text(f"needle line {i}\n")
    return tmp_path


@pytest.fixture
def partial_error_tree(tmp_path):
    """A tree with matches plus one unreadable file (forces exit 2 + matches)."""
    for i in range(4):
        (tmp_path / f"f{i}.txt").write_text(f"needle line {i}\n")
    sub = tmp_path / "sub"
    sub.mkdir()
    locked = sub / "locked.txt"
    locked.write_text("needle in locked\n")
    os.chmod(locked, 0o000)
    yield tmp_path
    os.chmod(locked, 0o755)  # let pytest clean up tmp_path


# Run every test once per available backend method.
_METHODS = ["_search_with_grep"]
if shutil.which("rg"):
    _METHODS.append("_search_with_rg")


def _search(ops, method, pattern, path, **kw):
    fn = getattr(ops, method)
    return fn(pattern, str(path), kw.get("file_glob"), kw.get("limit", 50),
              kw.get("offset", 0), kw.get("output_mode", "content"),
              kw.get("context", 0))


@pytest.mark.parametrize("method", _METHODS)
class TestSearchErrorGuard:
    def test_happy_path_returns_matches(self, method, match_tree):
        res = _search(_ops(match_tree), method, "needle", match_tree)
        assert res.error is None
        assert len(res.matches) == 5

    def test_hard_error_is_surfaced(self, method, match_tree):
        # An invalid regex makes rg/grep exit 2 with only diagnostics in
        # stdout. The guard MUST surface it — not return empty matches.
        res = _search(_ops(match_tree), method, "[", match_tree)
        assert res.error is not None, "search error was silently swallowed"
        assert "Search failed" in res.error
        assert not res.matches


    def test_count_mode_with_partial_error(self, method, partial_error_tree):
        res = _search(_ops(partial_error_tree), method, "needle",
                      partial_error_tree, output_mode="count")
        assert res.error is None
        assert res.total_count >= 4


class TestSearchContentNewlineWarning:
    def test_odd_backslash_n_is_detected_as_regex_newline(self):
        assert _pattern_has_regex_newline(r"needle\n")
        assert _pattern_has_regex_newline(r"needle\\\n")


    def test_literal_backslash_n_pattern_does_not_warn(self, match_tree):
        res = _ops(match_tree).search(
            r"absent\\npattern",
            path=str(match_tree),
            target="content",
        )

        assert res.error is None
        assert res.total_count == 0
        assert res.warning is None


class TestSplitToolDiagnostics:
    """Unit coverage for the shape-based diagnostic/payload splitter."""

    def test_pure_error_has_empty_payload(self):
        out = "rg: regex parse error:\n    (?:[)\n       ^\nerror: unclosed character class\n"
        diagnostics, payload = _split_tool_diagnostics(out)
        assert payload.strip() == ""
        assert "regex parse error" in diagnostics


    def test_context_lines_and_separator_are_payload(self):
        out = "a.py:5:hit\na.py-6-after\n--\nb.py:9:hit\n"
        diagnostics, payload = _split_tool_diagnostics(out)
        assert diagnostics == ""
        assert "--" in payload
        assert "a.py-6-after" in payload


    def test_context_line_ending_in_os_error_text_stays_payload(self):
        # A context line whose content reads like an I/O error is still a result.
        out = ("dir/f-12-x.py:7:hit\n"
               "dir/f-12-x.py-8-log: Permission denied (os error 13)\n")
        diagnostics, payload = _split_tool_diagnostics(out)
        assert diagnostics == ""
        assert payload == out.strip()


    def test_match_line_ending_in_os_error_text_stays_payload(self):
        out = "a-1-b.py:3:raise OSError: Permission denied (os error 13)\n"
        diagnostics, payload = _split_tool_diagnostics(out)
        assert diagnostics == ""
        assert payload == out.strip()


# Old rg prints per-file I/O errors on stderr WITHOUT the "rg: " prefix. Once
# merged into stdout, "<file>-<N>-<rest>: ... (os error 13)" is byte-identical
# to a context line of <file>, so both transports must keep stderr provenance.
_OLD_RG_ERRORS = [
    "/tmp/pytest-686-/locked.txt: Permission denied (os error 13)",  # t_8a7ca846
    "/tmp/a-12-b/locked.txt: Permission denied (os error 13)",       # t_8a7ca846
    "/tmp/pytest-686/locked.txt: Permission denied (os error 13)",   # t_8a7ca846
    "app.log-20261218-backup: Permission denied (os error 13)",      # Prism c68bf5e23399
    "app.log-2-backup: Permission denied (os error 13)",             # Prism cb840e773ba5
]


@pytest.fixture
def old_rg(tmp_path):
    """A stand-in for old rg: real matches on stdout, a bare os error on stderr, exit 2."""
    script = tmp_path / "old-rg"
    script.write_text(
        "#!/bin/sh\n"
        "case \" $* \" in *' -l '*) echo app.log ;; *) printf 'app.log:1:needle\\n' ;; esac\n"
        "printf '%s\\n' \"$OLD_RG_ERROR\" >&2\n"
        "exit 2\n")
    script.chmod(0o755)
    return str(script)


@pytest.mark.skipif(os.name != "posix", reason="fake rg is a POSIX shell script")
@pytest.mark.parametrize("native", ["0", "1"])
@pytest.mark.parametrize("error_line", _OLD_RG_ERRORS)
def test_old_rg_bare_os_error_never_becomes_a_match(tmp_path, old_rg, monkeypatch, native, error_line):
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    monkeypatch.setenv("OLD_RG_ERROR", error_line)
    ops = _ops(tmp_path)
    for context in (0, 1):
        res = ops._search_with_rg("needle", str(tmp_path), None, 50, 0, "content", context,
                                  rg_executable=old_rg)
        assert res.error is None
        assert [(m.path, m.line_number) for m in res.matches] == [("app.log", 1)]
        assert res.total_count == 1
    res = ops._search_with_rg("needle", str(tmp_path), None, 50, 0, "files_only", 0,
                              rg_executable=old_rg)
    assert res.error is None and res.files == ["app.log"]


@pytest.mark.skipif(os.name != "posix", reason="fake rg is a POSIX shell script")
@pytest.mark.parametrize("native", ["0", "1"])
def test_old_rg_exit2_keeps_status_and_tags_stderr(tmp_path, old_rg, monkeypatch, native):
    # rg's exit 2 survives the transport and its stderr arrives tagged "rg: ",
    # so a pure failure surfaces the error and a partial one keeps the match.
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    line = "app.log-2-backup: Permission denied (os error 13)"
    monkeypatch.setenv("OLD_RG_ERROR", line)
    ops = _ops(tmp_path)
    raw = ops._run_rg_bounded([old_rg], 50, timeout=30, merge_stderr=True,
                              shell_prefix="set -o pipefail; ")
    assert raw.exit_code == 2
    assert f"rg: {line}" in raw.stdout.splitlines()
    assert "app.log:1:needle" in raw.stdout.splitlines()
    diagnostics, payload = _split_tool_diagnostics(raw.stdout)
    assert payload == "app.log:1:needle"
    assert diagnostics == f"rg: {line}"
    # Upstream 2a8640174f/bf04f868d4: an unreadable path alone is a skip the result names; any other
    # exit 2 without matches still fails closed.
    unexplained = "app.log-2-backup: Input/output error (os error 5)"
    failing = tmp_path / "failing-rg"
    results = {}
    for message in (line, unexplained):
        failing.write_text(f"#!/bin/sh\nprintf '%s\\n' '{message}' >&2\nexit 2\n")
        failing.chmod(0o755)
        results[message] = ops._search_with_rg("needle", str(tmp_path), None, 50, 0, "content", 1,
                                               rg_executable=str(failing))
        assert not results[message].matches
    assert results[line].error is None and results[line].skipped_paths == ["app.log-2-backup"]
    assert "app.log-2-backup" in (results[line].warning or "")
    assert results[unexplained].error is not None and unexplained in results[unexplained].error
