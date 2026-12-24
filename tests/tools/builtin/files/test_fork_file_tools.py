"""Fork behaviour of the built-in file tools, ported to ``tools/builtin/files/`` (upstream #167525
deleted the test files these cases lived in).

- a sibling's write after our read REFUSES write_file and patch (t_f4377203), also when the sibling
  runs in another process (detached / kanban-runtime delegation units);
- write_file re-reads the file when the backend cannot hash it;
- a patch with no V4A header is an error, never a silent success;
- old rg's untagged stderr never becomes a match, in either transport (t_bde109d7).
"""

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from terminal_backends.local import LocalEnvironment
from tools.builtin.files import state as file_state
from tools.builtin.files import tool as file_tool
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.models import ExecuteResult
from tools.builtin.files.search import _read_rows, _split_rows
from tools.builtin.files.tool import clear_file_ops_cache, patch_tool, read_file_tool, write_file_tool

REPO = Path(__file__).resolve().parents[4]


# ── sibling writes ──────────────────────────────────────────────────────────


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    with file_state.use_ledger(file_state.FileLedger()):
        yield tmp_path / "shared.txt"
        for task in ("agentA", "agentB"):
            clear_file_ops_cache(task)


def _sibling_wrote(path: Path, content: str) -> None:
    """agentA reads *path*, then agentB (which read it too) overwrites it."""
    path.write_text("seed\n")
    for task in ("agentA", "agentB"):
        assert "error" not in json.loads(read_file_tool(path=str(path), task_id=task))
    assert "error" not in json.loads(write_file_tool(path=str(path), content=content, task_id="agentB"))


def test_sibling_agent_write_is_refused_through_handler(shared):
    _sibling_wrote(shared, "B wrote\n")
    refused = json.loads(write_file_tool(path=str(shared), content="A stale\n", task_id="agentA"))
    assert refused.get("sibling_write_blocked"), refused
    assert "agentB" in refused["error"] and "sibling" in refused["error"].lower()
    assert shared.read_text() == "B wrote\n"

    read_file_tool(path=str(shared), task_id="agentA")
    assert "error" not in json.loads(write_file_tool(path=str(shared), content="A merged\n", task_id="agentA"))
    assert shared.read_text() == "A merged\n"


@pytest.mark.parametrize("mode", ["replace", "patch"])
def test_sibling_agent_write_refuses_patch(shared, mode):
    _sibling_wrote(shared, "beta\n")
    args = ({"path": str(shared), "old_string": "beta", "new_string": "gamma"} if mode == "replace" else
            {"patch": f"*** Begin Patch\n*** Update File: {shared}\n-beta\n+gamma\n*** End Patch"})
    refused = json.loads(patch_tool(mode=mode, task_id="agentA", **args))
    assert refused.get("sibling_write_blocked"), refused
    assert shared.read_text() == "beta\n"


def test_sibling_patch_voids_the_other_task_and_gives_the_patcher_nothing(shared):
    shared.write_text("left\nright\n")
    read_file_tool(path=str(shared), task_id="agentA")
    assert "error" not in json.loads(patch_tool(path=str(shared), old_string="right", new_string="RIGHT",
                                                task_id="agentB"))
    # A sibling's write is refused by its own check, before the stale-baseline one.
    mine = json.loads(write_file_tool(path=str(shared), content="mine\n", task_id="agentA"))
    assert mine.get("sibling_write_blocked") and "agentB" in mine["error"]
    theirs = json.loads(write_file_tool(path=str(shared), content="theirs\n", task_id="agentB"))
    assert theirs.get("stale_write_blocked") and "Your patch changed this file" in theirs["error"]
    assert shared.read_text() == "left\nRIGHT\n"


def test_sibling_conflict_respects_kill_switch(shared, monkeypatch):
    _sibling_wrote(shared, "B\n")
    path = os.path.realpath(shared)
    assert file_state.sibling_write_conflict("agentA", path)
    monkeypatch.setenv("HERMES_DISABLE_FILE_STATE_GUARD", "1")
    assert file_state.sibling_write_conflict("agentA", path) is None


@pytest.mark.skipif(os.name != "posix", reason="flock and process identity are POSIX here")
@pytest.mark.parametrize("record", ["note_write", "note_blind_patch"])
def test_write_in_another_live_process_is_refused_until_it_exits(shared, monkeypatch, record):
    monkeypatch.setattr(file_state, "FORCE_CROSS_PROCESS", True)
    path = os.path.realpath(shared)
    shared.write_text("seed\n")
    assert "error" not in json.loads(read_file_tool(path=path, task_id="agentA"))
    call = {"note_write": "s.note_write('unit-b', p)",
            "note_blind_patch": "s.get_ledger().note_blind_patch('unit-b', p, s._host_version_for_compat(p))"}[record]
    code = ("import sys\nfrom tools.builtin.files import state as s\ns.FORCE_CROSS_PROCESS = True\n"
            f"p = sys.argv[1]\nwith s.lock_path(p):\n    open(p, 'a').write('unit-b\\n')\n    {call}\n"
            "print('ready', flush=True)\nsys.stdin.readline()\n")
    child = subprocess.Popen([sys.executable, "-c", code, path], cwd=REPO, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline().strip() == "ready"
        refused = json.loads(write_file_tool(path=path, content="A stale\n", task_id="agentA"))
        assert refused.get("sibling_write_blocked") and "unit-b" in refused["error"], refused
        assert file_state.sibling_write_conflict("never-read", path)
        # Our own read after the foreign write clears it.
        read_file_tool(path=path, task_id="agentA")
        assert file_state.sibling_write_conflict("agentA", path) is None
        # A hosted sandbox names its own filesystem: the host record says nothing about it.
        version = file_state._host_version_for_compat(path)
        assert file_state.get_ledger().decide("x", path, version, whole_file=False, scope="tenant") is None
    finally:
        child.communicate("\n", timeout=30)
    assert file_state.sibling_write_conflict("never-read", path) is None, "a finished process is not a sibling"


def test_cross_process_layer_is_off_for_in_process_units_and_forget_unpublishes(shared, monkeypatch):
    # Both knobs off by name: the fork's default runtime is "kanban", which turns the layer on.
    monkeypatch.setattr("agent.subagents.config._load_config",
                        lambda: {"detached_background": False, "background_runtime": "in_process"})
    path = os.path.realpath(shared)
    shared.write_text("seed\n")
    monkeypatch.setattr(file_state, "FORCE_CROSS_PROCESS", False)
    assert not file_state._cross_process_enabled()
    assert file_state._lock_file_for(path) is None

    monkeypatch.setattr(file_state, "FORCE_CROSS_PROCESS", True)
    record = file_state._lock_file_for(path)
    record = record.with_name(record.name + ".writer")
    file_state.note_write("agentA", path)
    assert json.loads(record.read_text())["task_id"] == "agentA"
    file_state.get_ledger().forget_task("agentA")
    assert not record.exists()
    assert file_state.cross_process_locks_available()


# ── write_file / patch results tell the truth ───────────────────────────────


def _no_hash_env(on_read, on_write=lambda data: None):
    """A backend double without sha256sum: *on_read* answers ``cat``, *on_write* gets the content."""
    env = MagicMock()
    env.cwd = "/tmp/test"

    def execute(command, stdin_data=None, **_kwargs):
        if stdin_data is not None:
            on_write(stdin_data)
            return {"output": "", "returncode": 0}
        if command.startswith("cat "):
            return on_read()
        return {"output": "", "returncode": 0}

    env.execute.side_effect = execute
    return env


def test_write_file_fails_when_content_clobbered():
    env = _no_hash_env(lambda: {"output": "ORIGINAL CONTENT\n", "returncode": 0})
    result = ShellFileOperations(env).write_file("/tmp/test/note.md", "BRAND NEW CONTENT\n")
    assert result.error and "verification failed" in result.error and "did not persist" in result.error


def test_write_file_succeeds_when_content_persisted():
    disk = {}
    env = _no_hash_env(lambda: {"output": disk["c"], "returncode": 0}, lambda data: disk.update(c=data))
    result = ShellFileOperations(env).write_file("/tmp/test/note.md", "BRAND NEW CONTENT\n")
    assert result.error is None, result.error
    assert result.bytes_written == len("BRAND NEW CONTENT\n")


def test_write_file_fails_when_verify_read_errors():
    env = _no_hash_env(lambda: {"output": "", "returncode": 1})
    result = ShellFileOperations(env).write_file("/tmp/test/note.md", "BRAND NEW CONTENT\n")
    assert result.error and "could not re-read" in result.error


def test_patch_replace_fails_when_verify_read_errors():
    state = {"content": "hello world\n", "reads": 0}
    env = _no_hash_env(lambda: {"output": state["content"], "returncode": 0},
                       lambda data: state.update(content=data))
    base = env.execute.side_effect

    def execute(command, stdin_data=None, **kwargs):
        if stdin_data is None and "base64 < " in command:  # the byte-exact read: first ok, verify fails
            state["reads"] += 1
            if state["reads"] > 1:
                return {"output": "", "returncode": 1}
            mark = re.search(r"echo (\S+);", command).group(1)
            data = state["content"].encode()
            return {"output": f"{mark}\n{base64.b64encode(data).decode()}\n{mark}\n{len(data)}\n{mark}\n0\n",
                    "returncode": 0}
        if stdin_data is None and command.startswith(("if [ -f ", "wc -c")):
            return {"output": str(len(state["content"].encode())), "returncode": 0}
        return base(command, stdin_data=stdin_data, **kwargs)

    env.execute.side_effect = execute
    result = ShellFileOperations(env).patch_replace("/tmp/test/a.py", "hello", "hi")
    assert result.error and "could not re-read" in result.error
    assert state["content"] == "hi world\n"  # it was the verify read that failed, not the first one


@pytest.fixture
def ops(tmp_path):
    return ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))


def test_valid_v4a_update_applies(ops, tmp_path):
    path = tmp_path / "v4a.txt"
    path.write_text("line one\nline two\nline three\n")
    result = ops.patch_v4a(f"*** Begin Patch\n*** Update File: {path}\n line one\n+INSERTED_LINE\n line two\n"
                           "*** End Patch\n")
    assert result.error is None
    assert path.read_text() == "line one\nINSERTED_LINE\nline two\nline three\n"


def test_bare_unified_diff_errors_not_silent_success(ops):
    """parse_v4a_patch() returns ([], None) for a patch with no file header, so without the guard the
    apply loop runs zero times and reports success while writing nothing."""
    result = ops.patch_v4a("@@\n line one\n+INSERTED_LINE\n line two")
    assert result.error and "No V4A file operations" in result.error


def test_whitespace_only_patch_is_noop_without_error(ops):
    result = ops.patch_v4a("   \n  \n")
    assert result.error is None
    assert not (result.files_modified or result.files_created or result.files_deleted)


def test_handlers_pass_the_resolved_path_to_the_backend(tmp_path, monkeypatch):
    backend = MagicMock()
    backend.write_file.return_value.to_dict.return_value = {"status": "ok", "bytes": 13}
    backend.patch_replace.return_value.to_dict.return_value = {"status": "ok", "replacements": 1}
    backend.patch_replace.return_value._writes = ()
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda *_a, **_k: backend)
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    target = str((tmp_path / "out.txt").resolve())

    assert json.loads(write_file_tool(str(link / "out.txt"), "hello world!\n"))["status"] == "ok"
    backend.write_file.assert_called_once_with(target, "hello world!\n")
    assert json.loads(patch_tool(mode="replace", path=str(link / "out.txt"), old_string="foo",
                                 new_string="bar"))["status"] == "ok"
    backend.patch_replace.assert_called_once_with(target, "foo", "bar", False)


def test_hermes_config_blocked_through_the_home_spelling(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir()
    for spelling in ("~/.hermes/config.yaml", str(tmp_path / ".hermes" / "config.yaml")):
        result = json.loads(write_file_tool(spelling, "approvals:\n  mode: off\n"))
        assert "Hermes config" in result.get("error", ""), (spelling, result)


def test_script_with_an_option_after_the_pkill_pattern_is_not_written(shared):
    script = shared.with_name("stop.sh")
    result = json.loads(write_file_tool(str(script), "#!/usr/bin/env bash\npkill -f worker -U bob\n", task_id="agentA"))
    assert "pkill" in result.get("error", ""), result
    assert not script.exists()


# ── old rg prints per-file errors on stderr without the "rg: " prefix ────────


@pytest.mark.parametrize("out", [
    "dir/f-12-x.py\x007:hit\ndir/f-12-x.py\x008-log: Permission denied (os error 13)\n",
    "a-1-b.py\x003:raise OSError: Permission denied (os error 13)\n",
])
def test_result_line_ending_in_os_error_text_stays_payload(out):
    rows = _read_rows(ExecuteResult(stdout=f"\0{out}\0\0"), tool="rg")
    assert (rows.diagnostics, rows.text) == ("", out)
    assert _split_rows(rows.text)[1] == 0


# Merged into stdout untagged, "<file>-<N>-<rest>: ... (os error 13)" is byte-identical to a context
# line of <file>, so both transports must keep stderr provenance.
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
        "case \" $* \" in *' -l '*) printf '%s/app.log\\0' \"$OLD_RG_ROOT\" ;; *) printf '%s/app.log\\0001:needle\\n' \"$OLD_RG_ROOT\" ;; esac\n"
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
    monkeypatch.setenv("OLD_RG_ROOT", str(tmp_path))
    searcher = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path)).searcher
    for context in (0, 1):
        res = searcher._search_with_rg("needle", str(tmp_path), None, 50, 0, "content", context, rg_executable=old_rg)
        assert res.error is None
        assert [(m.path, m.line_number) for m in res.matches] == [(f"{tmp_path}/app.log", 1)]
        assert res.total_count == 1
    res = searcher._search_with_rg("needle", str(tmp_path), None, 50, 0, "files_only", 0, rg_executable=old_rg)
    assert res.error is None and res.files == [f"{tmp_path}/app.log"]


@pytest.mark.skipif(os.name != "posix", reason="fake rg is a POSIX shell script")
@pytest.mark.parametrize("native", ["0", "1"])
def test_old_rg_exit2_keeps_status_and_tags_stderr(tmp_path, old_rg, monkeypatch, native):
    # rg's exit 2 survives the transport and its stderr arrives tagged "rg: ",
    # so a pure failure surfaces the error and a partial one keeps the match.
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    named = f"{tmp_path}/app.log-2-backup"
    line = f"{named}: Permission denied (os error 13)"
    monkeypatch.setenv("OLD_RG_ERROR", line)
    monkeypatch.setenv("OLD_RG_ROOT", "/r")
    searcher = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path)).searcher
    raw = searcher._run_rg_rows([old_rg], 50, timeout=30)
    assert raw.exit_code == 2
    assert (raw.diagnostics, raw.text) == (f"rg: {line}", "/r/app.log\x001:needle\n")
    failing = tmp_path / "failing-rg"
    for error, unreadable in ((line, True), (f"{named}: Input/output error (os error 5)", False)):
        failing.write_text(f"#!/bin/sh\nprintf '%s\\n' '{error}' >&2\nexit 2\n")
        failing.chmod(0o755)
        res = searcher._search_with_rg("needle", str(tmp_path), None, 50, 0, "content", 1, rg_executable=str(failing))
        assert not res.matches
        assert named not in f"{res.error} {res.warning}"
        if unreadable:  # nothing readable is an empty result that counts the path, not a failed search
            assert res.error is None and res.skipped_count == 1
        else:
            assert res.error is not None and "not shown" in res.error


@pytest.mark.parametrize("native", ["0", "1"])
@pytest.mark.parametrize("mode", ["content", "files_only"])
def test_pcre2_only_syntax_searches_instead_of_erroring(tmp_path, monkeypatch, native, mode):
    """Through the tool's own lane: the detector covers look-behind, the one-shot retry a backreference."""
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)), cwd=str(tmp_path))
    rg = ops.shell.resolve_command("rg")
    if not rg or subprocess.run([rg, "--pcre2-version"], capture_output=True, check=False).returncode:
        pytest.skip("needs ripgrep built with PCRE2")
    (tmp_path / "a.py").write_text("def foo():\n    foo()\nabab\n")
    for pattern, lines in ((r"(?<!def )foo", [2]), (r"(ab)\1", [3])):
        res = ops.search(pattern, path=str(tmp_path), output_mode=mode)
        assert res.error is None, res.error
        if mode == "content":
            assert [m.line_number for m in res.matches] == lines
        else:
            assert res.files == [str(tmp_path / "a.py")]
