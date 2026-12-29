"""kanban_attach fails closed when the path cannot be proven to be the file
the agent meant (FleetReview retro-backfill C6, hermes-agent#1024)."""

from __future__ import annotations

import hashlib
import json

import pytest


@pytest.fixture
def worker_env(monkeypatch, tmp_path, kanban_worker):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="worker-test", assignee="test-worker")
        kb.claim_task(conn, tid)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    return tid


def _stored(tid):
    from pathlib import Path
    from hermes_cli import kanban_db as kb

    conn = kb.connect()
    try:
        return [Path(a.stored_path).read_bytes() for a in kb.list_attachments(conn, tid)]
    finally:
        conn.close()


def test_trailing_space_path_is_not_rewritten_to_a_sibling(worker_env, tmp_path):
    """#1024 L1288: '/tmp/report ' must never attach '/tmp/report'."""
    from tools import kanban_tools as kt

    (tmp_path / "report").write_bytes(b"WRONG FILE")
    (tmp_path / "report ").write_bytes(b"requested")
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(tmp_path / "report ")}))
    assert out.get("ok") is True, out
    assert _stored(worker_env) == [b"requested"]


def test_trailing_space_path_that_does_not_exist_is_refused(worker_env, tmp_path):
    from tools import kanban_tools as kt

    (tmp_path / "report").write_bytes(b"WRONG FILE")
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(tmp_path / "report ")}))
    assert "error" in out and "not a regular file" in out["error"]
    assert _stored(worker_env) == []


WORKER_DIR = "/srv/worker-only"  # exists only inside the fake backend


@pytest.fixture
def remote(monkeypatch, tmp_path):
    """An ssh backend whose filesystem is not this host's: WORKER_DIR resolves only through its
    ``execute``. The real ``fetch_file`` shell command runs against it."""
    import subprocess
    from tools import terminal_tool
    from tools.builtin.files import tool as file_tools
    from terminal_backends.environment import BaseEnvironment

    root = tmp_path / "pool-host"
    root.mkdir()

    class PoolHost(BaseEnvironment):
        def cleanup(self):
            pass

        def execute(self, command, cwd="", **_kw):
            done = subprocess.run(
                ["bash", "-c", command.replace(WORKER_DIR, str(root))], text=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,  # merged, as the ssh backend does
                env={"PATH": "/usr/bin:/bin", "HOME": WORKER_DIR, **self.env})
            return {"output": done.stdout, "returncode": done.returncode}

    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(terminal_tool, "_active_environments", {"default": PoolHost(cwd="/", timeout=30)})
    monkeypatch.setattr(file_tools, "_file_ops_cache", {})
    return root


@pytest.mark.parametrize("prefix", [WORKER_DIR, "~"])
def test_remote_backend_path_is_read_where_the_worker_runs(worker_env, remote, prefix):
    """t_557cc7e2: 1,164 of 1,983 worker attach calls failed because the agent host was read."""
    from tools import kanban_tools as kt

    payload = bytes(range(256)) * 32
    (remote / "my report.bin").write_bytes(payload)
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{prefix}/my report.bin"}))
    assert out.get("ok") is True, out
    assert out["sha256"] == hashlib.sha256(payload).hexdigest()
    assert _stored(worker_env) == [payload]


def test_remote_backend_never_attaches_the_agent_hosts_file(worker_env, remote, tmp_path, monkeypatch):
    """#1024 L1331: the same path on the agent host may be a different file."""
    from tools import kanban_tools as kt

    host_dir = tmp_path / "shared-name"
    host_dir.mkdir()
    (host_dir / "artifact.txt").write_bytes(b"host bytes")
    monkeypatch.setitem(globals(), "WORKER_DIR", str(host_dir))
    (remote / "artifact.txt").write_bytes(b"worker bytes")
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(host_dir / "artifact.txt")}))
    assert out.get("ok") is True, out
    assert _stored(worker_env) == [b"worker bytes"]


def test_remote_backend_digest_is_checked_against_the_workers_bytes(worker_env, remote):
    from tools import kanban_tools as kt

    (remote / "a.txt").write_bytes(b"worker bytes")
    args = {"task_id": worker_env, "path": f"{WORKER_DIR}/a.txt"}
    out = json.loads(kt._handle_attach({**args, "expected_sha256": "0" * 64}))
    assert "does not match" in out.get("error", ""), out
    assert _stored(worker_env) == []
    out = json.loads(kt._handle_attach(
        {**args, "expected_sha256": hashlib.sha256(b"worker bytes").hexdigest()}))
    assert out.get("ok") is True, out


@pytest.mark.parametrize("path, reason", [
    (f"{WORKER_DIR}/missing.txt", "missing, not a regular file, or unreadable"),
    ("report.txt", "path must be absolute"),
])
def test_remote_backend_unreadable_path_says_where_it_looked(worker_env, remote, path, reason):
    from tools import kanban_tools as kt

    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": path}))
    assert reason in out.get("error", "") and "'ssh'" in out["error"], out
    assert _stored(worker_env) == []


def test_remote_backend_oversize_file_names_the_cap(worker_env, remote, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    monkeypatch.setattr(kb, "KANBAN_ATTACHMENT_MAX_BYTES", 1024 * 1024)
    (remote / "at-cap.bin").write_bytes(b"x" * (1024 * 1024))
    (remote / "over.bin").write_bytes(b"x" * (1024 * 1024 + 1))
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/over.bin"}))
    assert "exceeds the 1 MB" in out.get("error", "") and "nothing stored" in out["error"], out
    assert _stored(worker_env) == []
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/at-cap.bin"}))
    assert out.get("ok") is True, out


def test_remote_backend_that_cannot_start_never_falls_back_to_the_host(worker_env, tmp_path, monkeypatch):
    from tools import kanban_tools as kt
    from tools.builtin.files import tool as file_tools

    def down(_task_id="default"):
        raise RuntimeError("ssh: connect to host pool: timed out")

    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(file_tools, "_get_file_ops", down)
    src = tmp_path / "artifact.txt"
    src.write_bytes(b"host bytes")
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(src)}))
    assert "timed out" in out.get("error", ""), out
    assert _stored(worker_env) == []


def test_local_backend_path_needs_no_digest(worker_env, tmp_path):
    from tools import kanban_tools as kt

    src = tmp_path / "artifact.txt"
    src.write_bytes(b"x")
    assert json.loads(kt._handle_attach({"task_id": worker_env, "path": str(src)})).get("ok") is True


def test_config_selected_remote_backend_beats_stale_local_env(worker_env, remote, tmp_path, monkeypatch):
    """FleetReview #1362 (202955d7): config.yaml ``terminal.backend: docker``
    reaches TERMINAL_ENV only through the terminal's lazy bridge. The read must
    run that bridge, not trust a stale ``TERMINAL_ENV=local``."""
    import os
    from pathlib import Path
    from tools import kanban_tools as kt
    from tools import terminal_tool as tt

    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text("terminal:\n  backend: docker\n")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setattr(tt, "_terminal_config_bridge_attempted", False)
    (remote / "artifact.txt").write_bytes(b"worker bytes")
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/artifact.txt"}))
    assert out.get("ok") is True, out
    assert _stored(worker_env) == [b"worker bytes"]


def test_scoped_profile_backend_beats_the_launch_profiles_local_env(worker_env, remote, tmp_path, monkeypatch):
    """Prism 897adf217b4e: a routed ssh profile in a local-launched process must not read this host."""
    from tools import kanban_tools as kt
    from terminal_backends.terminal_scope import reset_terminal_scope, set_terminal_scope

    monkeypatch.setenv("TERMINAL_ENV", "local")
    host_dir = tmp_path / "same-path"
    host_dir.mkdir()
    (host_dir / "report.txt").write_bytes(b"host bytes")
    monkeypatch.setitem(globals(), "WORKER_DIR", str(host_dir))
    (remote / "report.txt").write_bytes(b"worker bytes")
    token = set_terminal_scope({"TERMINAL_ENV": "ssh"})
    try:
        out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(host_dir / "report.txt")}))
    finally:
        reset_terminal_scope(token)
    assert out.get("ok") is True, out
    assert _stored(worker_env) == [b"worker bytes"]


def test_refused_terminal_policy_never_reads_the_host(worker_env, tmp_path):
    from tools import kanban_tools as kt
    from terminal_backends.terminal_scope import TerminalPolicyRefusal, reset_terminal_scope, set_terminal_scope

    src = tmp_path / "artifact.txt"
    src.write_bytes(b"host bytes")
    token = set_terminal_scope(TerminalPolicyRefusal("policy unavailable"))
    try:
        out = json.loads(kt._handle_attach({"task_id": worker_env, "path": str(src)}))
    finally:
        reset_terminal_scope(token)
    assert "policy unavailable" in out.get("error", ""), out
    assert _stored(worker_env) == []


@pytest.mark.platforms("posix")
def test_remote_backend_permission_denied_is_not_an_empty_attachment(worker_env, remote):
    """Prism 6c1e275607c1: the pipeline's exit status hid a failed open."""
    import os
    from tools import kanban_tools as kt

    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    (remote / "secret.txt").write_bytes(b"x")
    (remote / "secret.txt").chmod(0)
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/secret.txt"}))
    assert "unreadable" in out.get("error", ""), out
    assert _stored(worker_env) == []


def test_remote_backend_stderr_never_lands_in_the_attachment(worker_env, remote):
    """Prism 2117c402419c: stderr is merged into the payload, and ``TERM`` is valid base64."""
    from tools import kanban_tools as kt, terminal_tool

    (remote / "report.txt").write_bytes(b"abc")
    terminal_tool._active_environments["default"].env = {
        "BASH_FUNC_head%%": "() { echo TERM >&2; command head \"$@\"; }"}
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/report.txt"}))
    assert out.get("ok") is True, out
    assert _stored(worker_env) == [b"abc"]


def test_remote_backend_read_error_midway_is_not_a_truncated_attachment(worker_env, remote):
    """Prism 2117c402419c: ``head`` failing after a prefix was hidden by ``base64``'s exit 0."""
    from tools import kanban_tools as kt, terminal_tool

    (remote / "report.bin").write_bytes(b"whole report")
    terminal_tool._active_environments["default"].env = {
        "BASH_FUNC_head%%": "() { command head -c 5; echo 'head: Input/output error' >&2; return 1; }"}
    out = json.loads(kt._handle_attach({"task_id": worker_env, "path": f"{WORKER_DIR}/report.bin"}))
    assert "could not read" in out.get("error", ""), out
    assert _stored(worker_env) == []
