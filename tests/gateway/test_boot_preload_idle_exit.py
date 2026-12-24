"""The boot preload is for the long-lived gateway service, not for the daemon a local client starts on demand."""

import pytest

from gateway import run as gateway_run
from tests.fork_canaries.test_fork_canary_gateway_boot_preload import boot  # noqa: F401 - fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_exit, steps", [(False, ["preload", "mcp", "runner.start"]), (True, ["mcp", "runner.start"])])
async def test_only_a_client_started_gateway_skips_the_preload(boot, idle_exit, steps):  # noqa: F811
    assert await gateway_run.start_gateway(idle_exit=idle_exit) is True
    assert boot == steps
