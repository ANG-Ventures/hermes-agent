"""A spill stub must name a path the RECEIVING agent can open (t_ad44f109).

Measured on t_94e91559: a dispatcher-placed pool worker (agent on the Studio, tools over
``TERMINAL_ENV=ssh`` on a pool host, ``TERMINAL_SSH_SYNC_FILES=false``) read its card as its FIRST
tool call. No terminal env existed yet, so ``get_active_env`` returned None, the storage layer
took the host-side branch and handed the worker a Studio ``$HERMES_HOME/cache/spillover`` path
that its ssh-backed read_file could not open.
"""

import os
import subprocess
import sys

import pytest

from tools.results import PERSISTED_OUTPUT_TAG, extract_persisted_path, maybe_persist_tool_result

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash-backed fake remote")


class _FakeRemoteEnv:
    """A remote-like backend: commands run in bash with a DIFFERENT home and temp dir than
    the writer process, the way an ssh pool host does."""

    def __init__(self, reader_root):
        self.home = reader_root / "home"
        self.tmp = reader_root / "tmp"
        self.home.mkdir(parents=True)
        self.tmp.mkdir(parents=True)

    def get_temp_dir(self):
        return str(self.tmp)

    def execute(self, cmd, timeout=None, stdin_data=None, **_kw):
        r = subprocess.run(["bash", "-c", cmd], input=stdin_data or "", capture_output=True,
                           text=True, timeout=timeout, env={**os.environ, "HOME": str(self.home)})
        return {"output": r.stdout + r.stderr, "returncode": r.returncode}

    def read_file(self, path):
        r = self.execute(f"cat -- {path!r}")
        return r["output"] if r["returncode"] == 0 else None


@pytest.fixture
def writer_home(tmp_path, monkeypatch):
    home = tmp_path / "writer" / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    import tools.results as trs
    monkeypatch.setattr(trs, "_spillover_pruned_homes", set())
    return home


def _content():
    return "HEAD-MARKER\n" + ("x" * 79 + "\n") * 2000 + "TAIL-MARKER newest review\n"


def test_no_env_yet_on_remote_backend_never_names_a_writer_side_path(writer_home):
    """First tool call of a placed worker: env=None, backend ssh. RED at main (stub named the
    writer's spillover path)."""
    content = _content()
    result = maybe_persist_tool_result(content=content, tool_name="kanban_show",
                                       tool_use_id="toolu_first", env=None, threshold=30_000)
    assert str(writer_home) not in result
    assert extract_persisted_path(result) is None
    # Bounded inline head+tail preview that says so.
    assert "HEAD-MARKER" in result and "TAIL-MARKER newest review" in result
    assert "not saved" in result
    assert len(result) < len(content) // 2


def test_remote_env_stub_path_is_readable_by_the_reader(writer_home, tmp_path):
    """With the env up, the stub's path must open on the reader's side."""
    env = _FakeRemoteEnv(tmp_path / "reader")
    content = _content()
    result = maybe_persist_tool_result(content=content, tool_name="kanban_show",
                                       tool_use_id="toolu_second", env=env, threshold=30_000)
    assert PERSISTED_OUTPUT_TAG in result
    path = extract_persisted_path(result)
    assert path and str(writer_home) not in path
    assert env.read_file(path) == content


def test_local_backend_without_env_keeps_host_spill(tmp_path, monkeypatch):
    """No regression for the plain local case: the host path is the reader's path."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    import tools.results as trs
    monkeypatch.setattr(trs, "_spillover_pruned_homes", set())
    result = maybe_persist_tool_result(content=_content(), tool_name="kanban_show",
                                       tool_use_id="toolu_local", env=None, threshold=30_000)
    path = extract_persisted_path(result)
    assert path and os.access(path, os.R_OK)


# t_a4726ebe: the tools that write their own spill file named a writer-side path (terminal, execute_code)
# or ``~/.hermes/cache/...`` on a host that receives no synced files (web, browser, delegation).

def _terminal_spill(writer_home, env):
    import json
    from tools.terminal_tool_result import finalize_foreground_result
    spill = writer_home / "cache" / "terminal-output" / "out-1-2-ab.log"
    spill.parent.mkdir(parents=True)
    spill.write_text(_content(), encoding="utf-8")
    result = json.loads(finalize_foreground_result(
        command="make", env=env, env_type=os.environ["TERMINAL_ENV"], effective_task_id="t", task_id="t",
        session_id=None, session_key="", workdir=None, command_cwd=None, approval_note=None,
        result={"output": "cut", "returncode": 0, "full_output_path": str(spill),
                "output_total_chars": len(_content())}))
    return f"{result.get('full_output_path', '')} {result['truncation_note']}"


def _exec_spill(writer_home, env):
    from tools.code_execution_tool import _truncate_stdout_text
    return _truncate_stdout_text(_content())[1]["warning"]


def _web_spill(writer_home, env):
    from tools.web_tools_truncate import _truncate_with_footer
    return _truncate_with_footer(_content(), "https://example.com/doc", 5_000)[0].partition("[TRUNCATED]")[2]


def _browser_spill(writer_home, env):
    from tools.browser_tool_snapshot import _truncate_snapshot
    return _truncate_snapshot(_content(), max_chars=5_000)[-400:]


def _delegate_spill(writer_home, env):
    from agent.subagents.results import _trim_summary_with_footer
    return _trim_summary_with_footer(_content(), 5_000, 0)[0].partition("[SUMMARY TRUNCATED]")[2]


_SPILLERS = [_terminal_spill, _exec_spill, _web_spill, _browser_spill, _delegate_spill]


def _named_paths(note):
    import re
    return re.findall(r"((?:~|/)[\w./~-]*\.(?:log|txt|md))", note)


@pytest.fixture
def pool_worker(tmp_path, writer_home, monkeypatch):
    """The placement's env: ssh backend, no file sync, one active remote env."""
    import terminal_backends.lifecycle as lifecycle
    monkeypatch.setenv("TERMINAL_SSH_SYNC_FILES", "false")
    env = _FakeRemoteEnv(tmp_path / "reader")
    monkeypatch.setattr(lifecycle, "ensure_task_env", lambda task_id=None: env)
    return env


@pytest.mark.parametrize("spill", _SPILLERS)
def test_pool_worker_can_read_the_path_it_is_given(spill, writer_home, pool_worker):
    """RED at main for all five: the path exists only on the writer's host."""
    note = spill(writer_home, pool_worker)
    paths = _named_paths(note)
    assert paths, note
    for path in paths:
        assert path.startswith(str(pool_worker.tmp)), note
        assert pool_worker.read_file(path) == _content()


@pytest.mark.parametrize("spill", _SPILLERS)
def test_no_path_is_named_when_the_copy_fails(spill, writer_home, pool_worker, monkeypatch):
    monkeypatch.setattr(pool_worker, "execute", lambda *a, **k: {"output": "", "returncode": 255})
    note = spill(writer_home, pool_worker)
    assert str(writer_home) not in note and "~/.hermes" not in note and str(pool_worker.tmp) not in note
    if spill is _terminal_spill:
        assert "not readable from this host" in note and "2>&1" in note
    if spill is _web_spill:
        assert "not readable from this host" in note and "char_limit" in note


@pytest.mark.parametrize("spill", _SPILLERS)
def test_local_backend_keeps_the_host_path_and_copies_nothing(spill, writer_home, monkeypatch):
    import terminal_backends.lifecycle as lifecycle
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setattr(lifecycle, "ensure_task_env", lambda task_id=None: pytest.fail("no env needed"))
    note = spill(writer_home, None)
    paths = _named_paths(note)
    assert paths and all(p.startswith(str(writer_home)) and os.path.exists(p) for p in paths), note


def test_synced_ssh_backend_keeps_the_synced_path(writer_home, monkeypatch):
    import terminal_backends.lifecycle as lifecycle
    monkeypatch.delenv("TERMINAL_SSH_SYNC_FILES", raising=False)
    monkeypatch.setattr(lifecycle, "ensure_task_env", lambda task_id=None: pytest.fail("no copy needed"))
    assert "~/.hermes/cache/web/" in _web_spill(writer_home, None)


def test_prune_removes_old_copies_and_spares_older_archives(writer_home, pool_worker):
    archive = pool_worker.tmp / "hermes-results" / "toolu_old.txt"  # maybe_persist_tool_result's, maybe the last copy
    stale = archive.parent / "cut" / "out-old.txt"
    stale.parent.mkdir(parents=True)
    for old in (archive, stale):
        old.write_text("old", encoding="utf-8")
        os.utime(old, (1, 1))
    _terminal_spill(writer_home, pool_worker)
    assert archive.exists() and not stale.exists()


def test_docker_mount_at_the_same_path_is_shared(writer_home, monkeypatch):
    """Hermes run as root: the host cache path and its container path are the same string."""
    import terminal_backends.credential_files as cf
    from tools.results import agent_readable_spill_path
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    page = writer_home / "cache" / "web" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("x", encoding="utf-8")
    monkeypatch.setattr(cf, "map_cache_path_to_container", lambda host_path, **_kw: host_path)
    assert agent_readable_spill_path(str(page)) == str(page)
