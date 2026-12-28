"""The boot preload is for the long-lived gateway service, not for the daemon a local client starts on demand."""

import threading

import pytest

from gateway import run as gateway_run
from tests.fork_canaries.test_fork_canary_gateway_boot_preload import boot  # noqa: F401 - fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_exit, steps", [(False, ["preload", "mcp", "runner.start"]), (True, ["mcp", "runner.start"])])
async def test_only_a_client_started_gateway_skips_the_preload(boot, idle_exit, steps):  # noqa: F811
    assert await gateway_run.start_gateway(idle_exit=idle_exit) is True
    assert boot == steps


@pytest.mark.asyncio
async def test_the_tls_anchors_are_built_off_the_loop_before_an_adapter_dials(boot, monkeypatch):  # health: allow F811 -- the parameter is the imported pytest fixture
    loop_thread = threading.get_ident()
    monkeypatch.setattr("agent.ssl_verify.warm_platform_anchors",
                        lambda: boot.append("warm on loop" if threading.get_ident() == loop_thread else "warm"))
    assert await gateway_run.start_gateway() is True
    assert boot == ["preload", "warm", "mcp", "runner.start"]
