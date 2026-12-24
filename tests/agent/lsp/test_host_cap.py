"""Language servers are lazy, reaped when idle, and capped per host (``lsp.max_servers_per_host``).

Each ``LSPService`` stands in for one agent process (a kanban worker); the cap is shared across
them through flock'd slot files in the per-test gateway lock dir.
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.lsp import eventlog, host_slots
from agent.lsp.manager import DEFAULT_MAX_SERVERS_PER_HOST, LSPService
from agent.lsp.servers import SERVERS, ServerDef, SpawnSpec
from tests.agent.lsp.test_service import check_edit

MOCK_SERVER = str(Path(__file__).parent / "_mock_lsp_server.py")


@pytest.fixture
def repo(monkeypatch, tmp_path):
    """A git workspace whose ``.py`` files route to a mock server; ``spawns`` counts process starts."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / "pyproject.toml").write_text("")
    (root / "x.py").write_text("print('hi')\n")
    monkeypatch.chdir(str(root))
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    eventlog.reset_announce_caches()
    spawns = []

    def _spawn(ws: str, ctx) -> SpawnSpec:
        spawns.append(ws)
        return SpawnSpec(command=[sys.executable, MOCK_SERVER], workspace_root=ws, cwd=ws,
                         env={"MOCK_LSP_SCRIPT": "errors"}, initialization_options={})

    index = next(i for i, s in enumerate(SERVERS) if s.server_id == "pyright")
    original = SERVERS[index]
    SERVERS[index] = ServerDef(
        server_id="pyright", extensions=original.extensions, resolve_root=lambda fp, ws: ws,
        build_spawn=_spawn, description="mock pyright")
    yield SimpleNamespace(path=root, spawns=spawns)
    SERVERS[index] = original


def _service(**kw) -> LSPService:
    # "auto": no command probe before the spawn, so ``spawns`` counts process starts; "ty" off: .py files route to
    # the mock "pyright" on a box that has ty installed too.
    return LSPService(enabled=True, wait_mode="document", wait_timeout=3.0, install_strategy="auto",
                      disabled_servers=["ty"], **kw)


def _wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_no_server_until_first_edit(repo):
    svc = _service(max_servers_per_host=6)
    try:
        f = str(repo.path / "x.py")
        assert svc.resolve_server(f).runnable  # deciding which checker runs must not spawn either
        assert repo.spawns == [] and host_slots.held_count(6) == 0
        check_edit(svc, f)  # what write_file/patch call after a write
        assert len(repo.spawns) == 1 and host_slots.held_count(6) == 1
    finally:
        svc.shutdown()
    assert host_slots.held_count(6) == 0


def test_idle_server_is_stopped_and_frees_its_slot(repo):
    svc = _service(max_servers_per_host=6, idle_timeout=0.5)
    try:
        check_edit(svc, str(repo.path / "x.py"))
        assert svc.get_status()["clients"] and host_slots.held_count(6) == 1
        assert _wait_until(lambda: not svc.get_status()["clients"]), "idle server was never reaped"
        # The slot is released only after the reaped server's shutdown
        # completes (#30), so it frees shortly after the client is gone.
        assert _wait_until(lambda: host_slots.held_count(6) == 0), "slot never freed"
    finally:
        svc.shutdown()


def test_cap_refuses_the_seventh_server_until_a_slot_frees(repo, caplog):
    f = str(repo.path / "x.py")
    workers = [_service(max_servers_per_host=6) for _ in range(7)]
    try:
        for svc in workers[:6]:
            check_edit(svc, f)
        assert len(repo.spawns) == 6 and host_slots.held_count(6) == 6

        seventh = workers[6]
        with caplog.at_level(logging.INFO, logger="hermes.lint.lsp"):
            assert seventh.resolve_server(f).reason == "host cap"  # not runnable: the shell linter runs instead
            check_edit(seventh, f)
            assert check_edit(seventh, f) is None
        assert len(repo.spawns) == 6
        cap_lines = [r for r in caplog.records if "max_servers_per_host" in r.getMessage() and r.levelno == logging.INFO]
        assert len(cap_lines) == 1
        assert seventh.get_status()["broken"] == []  # over-cap is not broken: it retries later

        workers[0].shutdown()
        assert seventh.resolve_server(f).runnable
        check_edit(seventh, f)
        assert len(repo.spawns) == 7 and host_slots.held_count(6) == 6
    finally:
        for svc in workers:
            svc.shutdown()
    assert host_slots.held_count(6) == 0


def test_unwritable_slot_dir_skips_lsp_instead_of_raising(repo, monkeypatch, tmp_path):
    """Slot-file I/O errors must not escape resolve_server() into write_file (#1019 C4)."""
    not_a_dir = tmp_path / "lock-dir-is-a-file"
    not_a_dir.write_text("")
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(not_a_dir))  # mkdir(<file>/lsp-slots) -> OSError
    f = str(repo.path / "x.py")
    svc = _service(max_servers_per_host=3)
    try:
        assert svc.resolve_server(f).runnable is False
        check_edit(svc, f)  # the write path must not raise either
        assert repo.spawns == []
    finally:
        svc.shutdown()


def test_config_default_cap_reaches_the_service(repo):
    """The shipped default is the value a worker with no ``lsp.max_servers_per_host`` key runs under."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    svc = LSPService.create_from_config()
    try:
        assert svc is not None
        default = DEFAULT_CONFIG["lsp"]["max_servers_per_host"]
        assert default == DEFAULT_MAX_SERVERS_PER_HOST
        assert svc.get_status()["max_servers_per_host"] == default
    finally:
        svc.shutdown()


def test_dead_server_gives_back_its_slot_to_a_replacement(repo):
    """C5 #48 (PR #1019): a server that died keeps no host slot; at the cap the
    next edit must spawn a replacement instead of running without LSP."""
    f = str(repo.path / "x.py")
    svc = _service(max_servers_per_host=1, crash_backoff_seconds=())  # backoff: test_crash_backoff.py
    try:
        check_edit(svc, f)
        assert len(repo.spawns) == 1 and host_slots.held_count(1) == 1
        [client] = list(svc._clients.values())
        client._proc.kill()
        assert _wait_until(lambda: not client.is_running), "mock server did not die"
        assert svc.resolve_server(f).runnable
        check_edit(svc, f)
        assert len(repo.spawns) == 2 and host_slots.held_count(1) == 1
    finally:
        svc.shutdown()
    assert host_slots.held_count(1) == 0


def test_idle_reap_keeps_the_slot_until_the_server_is_shut_down(repo):
    """FleetReview #30: the reaper released the host slot BEFORE awaiting
    client.shutdown(), so a replacement could spawn while the old server was
    still alive (cap + 1 live servers). The slot must be held during shutdown."""
    svc = _service(max_servers_per_host=6, idle_timeout=0.5)
    held_at_shutdown = []
    try:
        check_edit(svc, str(repo.path / "x.py"))
        (client,) = list(svc._clients.values())
        real = client.shutdown

        async def watched():
            held_at_shutdown.append(host_slots.held_count(6))
            return await real()

        client.shutdown = watched
        assert _wait_until(lambda: held_at_shutdown), "idle server was never reaped"
        assert held_at_shutdown == [1]
        assert _wait_until(lambda: host_slots.held_count(6) == 0)
    finally:
        svc.shutdown()


def test_spawn_logs_root_uri_and_config_once_per_process(repo, caplog):
    """One INFO line per server start names its pid, rootUri and config file, so a pyright that indexes
    the wrong tree is visible from the log (t_9cba3363)."""
    caplog.set_level(logging.INFO, logger="hermes.lint.lsp")
    svc = _service(max_servers_per_host=6)
    try:
        check_edit(svc, str(repo.path / "x.py"))
        check_edit(svc, str(repo.path / "x.py"))
    finally:
        svc.shutdown()
    spawned = [r.getMessage() for r in caplog.records if "spawned pid=" in r.getMessage()]
    assert len(spawned) == 1, spawned
    assert f"rootUri={repo.path.as_uri()}" in spawned[0]
    assert spawned[0].endswith("config=none")  # the mock spec names no config file
