"""Fork canary: ``start_gateway`` runs the boot preload, before MCP discovery and the runner.

The preload (#1476, 2026-09-29) keeps a gateway on one code version when its checkout is moved under
it. The 2026-10-03 parity sync took upstream's ``gateway/run.py`` and dropped the call; the module and
its tests stayed green because they call it directly. On 2026-12-21 the unprotected gateway refused
every automatic kanban claim on one board for 5 h 50 min. These tests drive the real ``start_gateway``.

RED: in ``gateway/run_bootstrap.py::start_gateway`` delete the ``run_boot_preload`` try block (what upstream's
copy of the file looks like), or move it below ``_discover_gateway_mcp_tools``.

Turns wait for the preload (t_3d23aaf7): ``hold_turns()`` before ``initialize_gateway_runtime``, ``release_turns()``
after the preload and in the ``finally``. RED: delete ``hold_turns()``, move ``release_turns()`` above the preload or
below MCP discovery, or delete the one in the ``finally``.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import boot_preload, code_skew
from gateway import run as gateway_run

BOOT, MOVED = "a" * 10, "b" * 10
REAL_PRELOAD = boot_preload.preload_first_party_modules


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Everything around the preload stubbed; returns the ordered list of boot steps that ran."""
    events: list[str] = []

    class _Runner:
        should_exit_cleanly, exit_reason, exit_code, adapters = True, None, None, {}

        def __init__(self, config):
            self.config = config

        async def start(self):
            events.append("runner.start")
            return True

        async def stop(self):
            return None

    async def _mcp(_config):
        events.append("mcp")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv(boot_preload.PRELOAD_ENV, raising=False)
    monkeypatch.setattr("gateway.run._host_attach_or_none", AsyncMock(return_value=None))
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr("hermes_logging.setup_logging", lambda hermes_home, mode: tmp_path)
    monkeypatch.setattr("hermes_logging._add_rotating_handler", lambda *a, **k: None)
    monkeypatch.setattr(gateway_run, "GatewayRunner", _Runner)
    # The stub runner has no store, so the profile authorities (upstream v0.23.0) are not built here.
    monkeypatch.setattr("gateway.run_runtime.initialize_gateway_runtime", AsyncMock(return_value=None))
    monkeypatch.setattr("gateway.run_runtime_listener.start_gateway_runtime_api", AsyncMock(return_value=None))
    monkeypatch.setattr("gateway.run_bootstrap._start_gateway_start_control_socket",
                        AsyncMock(return_value=SimpleNamespace(stop=AsyncMock(), cleanup_files=lambda: None)))
    monkeypatch.setattr(gateway_run, "_discover_gateway_mcp_tools", _mcp)
    monkeypatch.setattr(boot_preload, "preload_first_party_modules", lambda: events.append(
        # On the main thread tui_gateway.entry would replace the gateway's signal handlers.
        "preload" if threading.current_thread() is not threading.main_thread() else "preload on the main thread"))
    monkeypatch.setattr(code_skew, "_boot_fingerprint", None)
    monkeypatch.setattr(code_skew, "_fingerprint", lambda: f"git:refs/heads/main:{BOOT}")
    yield events
    from gateway import host_rendezvous as hr

    hr.release_host_lock(hr.ROLE_GATEWAY)
    hr.clear_record(hr.ROLE_GATEWAY)


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and "PHASE=boot_preload" in r.getMessage()]


@pytest.mark.asyncio
async def test_start_gateway_preloads_before_mcp_discovery_and_the_runner(boot, caplog):
    assert await gateway_run.start_gateway() is True
    assert boot == ["preload", "mcp", "runner.start"]
    assert not _errors(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0", "false", "off"])
async def test_the_off_switch_skips_the_preload_and_nothing_else(boot, monkeypatch, value):
    monkeypatch.setenv(boot_preload.PRELOAD_ENV, value)
    assert await gateway_run.start_gateway() is True
    assert boot == ["mcp", "runner.start"]


@pytest.mark.asyncio
async def test_the_gateway_starts_when_the_whole_preload_raises(boot, monkeypatch, caplog):
    def _boom():
        raise RuntimeError("walk exploded")

    monkeypatch.setattr(boot_preload, "preload_first_party_modules", _boom)
    assert await gateway_run.start_gateway() is True
    assert boot == ["mcp", "runner.start"]
    assert any("Boot preload failed" in m and "walk exploded" in m for m in caplog.messages)


@pytest.mark.asyncio
async def test_a_module_that_will_not_import_is_counted_and_the_gateway_starts(boot, monkeypatch, tmp_path, caplog):
    pkg = "bootpre_canary_pkg"
    (tmp_path / pkg).mkdir()
    (tmp_path / pkg / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / pkg / "boom.py").write_text("raise RuntimeError('no')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(boot_preload, "PRELOAD_PACKAGES", (pkg,))
    monkeypatch.setattr(boot_preload, "preload_first_party_modules", partial(REAL_PRELOAD, tmp_path))
    try:
        with caplog.at_level(logging.INFO, logger="gateway.boot_preload"):
            assert await gateway_run.start_gateway() is True
    finally:
        for name in [m for m in sys.modules if m.startswith(pkg)]:
            del sys.modules[name]
    assert boot == ["mcp", "runner.start"]
    assert any(m.startswith("PHASE=boot_preload modules=1 failed=1 ") for m in caplog.messages)


@pytest.mark.asyncio
async def test_a_checkout_that_moves_during_boot_is_one_error_line_naming_both_commits(boot, monkeypatch, caplog):
    def _preload():
        boot.append("preload")
        monkeypatch.setattr(code_skew, "_fingerprint", lambda: f"git:refs/heads/main:{MOVED}")

    monkeypatch.setattr(boot_preload, "preload_first_party_modules", _preload)
    assert await gateway_run.start_gateway() is True
    assert boot == ["preload", "mcp", "runner.start"]
    (line,) = _errors(caplog)
    assert BOOT in line and MOVED in line


@pytest.fixture
def recovered_turn(boot, monkeypatch):
    """The session authority schedules a recovered turn while it is built; ``boot`` records when that turn starts."""
    started, state = threading.Event(), SimpleNamespace(error=None, task=None)

    async def _turn():
        await boot_preload.wait_for_turns()
        started.set()
        boot.append("turn")

    async def _let_a_free_turn_start():
        for _ in range(5):
            await asyncio.sleep(0)

    async def _initialize(_runner):
        state.task = asyncio.create_task(_turn())
        await _let_a_free_turn_start()
        boot.append("runtime")
        if state.error:
            raise state.error

    def _preload():
        started.wait(0.3)  # only a turn that is not held starts in here
        boot.append("preload")

    async def _mcp(_config):
        await _let_a_free_turn_start()
        boot.append("mcp")

    monkeypatch.setattr("gateway.run_runtime.initialize_gateway_runtime", _initialize)
    monkeypatch.setattr(boot_preload, "preload_first_party_modules", _preload)
    monkeypatch.setattr(gateway_run, "_discover_gateway_mcp_tools", _mcp)
    yield state
    boot_preload.release_turns()


@pytest.mark.asyncio
async def test_a_turn_recovered_at_boot_starts_after_the_preload_and_before_mcp_discovery(boot, recovered_turn):
    assert await gateway_run.start_gateway() is True
    assert boot == ["runtime", "preload", "turn", "mcp", "runner.start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["raises", "off"])
async def test_held_turns_start_when_the_preload_raises_or_is_off(boot, recovered_turn, monkeypatch, how):
    if how == "off":
        monkeypatch.setenv(boot_preload.PRELOAD_ENV, "0")
    else:
        monkeypatch.setattr(boot_preload, "preload_first_party_modules", lambda: 1 / 0)
    assert await gateway_run.start_gateway() is True
    assert boot == ["runtime", "turn", "mcp", "runner.start"]


@pytest.mark.asyncio
async def test_held_turns_are_let_go_when_the_runtime_does_not_initialize(boot, recovered_turn):
    recovered_turn.error = RuntimeError("no authority")
    with pytest.raises(RuntimeError, match="no authority"):
        await gateway_run.start_gateway()
    await asyncio.wait_for(recovered_turn.task, 5)
    assert boot == ["runtime", "turn"]
