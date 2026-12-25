"""Without a platform's SDK the rig skips, or fails in seconds: it does not wait out the connect timeout (t_ba8ecf08)."""

from __future__ import annotations

import sys
import time
from unittest.mock import MagicMock

import pytest

from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._drv_slack import SlackDriver
from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer

_DRIVERS = [(DiscordDriver, "discord", "discord.py"), (TelegramDriver, "telegram", "python-telegram-bot"),
            (SlackDriver, "slack_bolt", "slack-bolt")]


@pytest.mark.parametrize("loaded", [MagicMock(), None], ids=["conftest-stand-in", "absent"])
@pytest.mark.parametrize("driver, module, dist", _DRIVERS, ids=[d[1] for d in _DRIVERS])
def test_a_driver_skips_without_its_sdk_and_fails_in_the_job_that_owns_it(monkeypatch, driver, module, dist, loaded):
    monkeypatch.setitem(sys.modules, module, loaded)
    monkeypatch.delenv("HERMES_E2E_REQUIRE_TUI", raising=False)
    with pytest.raises(pytest.skip.Exception, match=f"{dist} not installed"):
        driver().start()
    monkeypatch.setenv("HERMES_E2E_REQUIRE_TUI", "1")
    with pytest.raises(ModuleNotFoundError):
        driver().start()


@pytest.mark.spawns_gateway_lookalike
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness")
@pytest.mark.slow_test(240, reason="boots a real gateway")
def test_a_gateway_that_refuses_its_platform_fails_the_boot_at_once(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text("import sys\nsys.modules['discord'] = None\n", encoding="utf-8")
    drv = DiscordDriver()  # not started: the gateway has to refuse before it dials anything
    with FakeLLMServer(Director()) as llm:
        gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=drv.gateway_config(),
                              env={**drv.gateway_env(), "HERMES_ALLOW_SHADOW_CWD": "1", "PYTHONPATH_PREPEND": str(shim)},
                              ready=lambda: False)
        began = time.monotonic()
        try:
            with pytest.raises(AssertionError, match="Platform 'Discord' requirements not met"):
                gw.start(timeout=150)
            assert time.monotonic() - began < 150, "it waited for the timeout"
        finally:
            gw.stop()
