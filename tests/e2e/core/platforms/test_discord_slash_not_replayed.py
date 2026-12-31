"""Discord's session gives a slash command to the gateway once: ``gateway/typed_restart_approval.py`` records no use of
one that came on the gateway's own connection, and rests on this. REAL gateway, adapter and discord.py against the
Discord stand-in; ``tests/gateway/test_gateway_restart_typed_approve.py`` has the adapter's history sweeps.
"""

from __future__ import annotations

import os
import signal
from typing import Any

import pytest

from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.e2e.core.platforms._sdk import require_sdk
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until
from tests.fakes.platforms.discord_standin import APP_ID

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.platforms("posix"),
              pytest.mark.slow_test(240, reason="boots a real gateway twice")]


def _slash(drv: DiscordDriver, name: str) -> dict[str, Any]:
    standin, user = drv.standin, drv.standin.user(drv.user_id)
    channel = standin.dm_channel(drv.user_id)
    inter = {"id": standin.snowflake(), "application_id": APP_ID, "type": 2, "token": f"itoken-{standin.snowflake()}",
             "version": 1, "channel_id": channel["id"], "channel": channel, "locale": "en-US", "entitlements": [],
             "app_permissions": "0", "authorizing_integration_owners": {"1": drv.user_id}, "context": 1,
             "attachment_size_limit": 1 << 20, "user": {k: v for k, v in user.items() if not k.startswith("_")},
             "data": {"id": standin.snowflake(), "name": name, "type": 1, "options": []}}
    standin.interactions[inter["token"]] = {**inter, "_user": inter["user"]}
    return inter


def test_a_resumed_session_gives_each_command_once_and_a_new_process_opens_a_new_session(tmp_path):
    """The link drops after one command was read and while another is on its way: the session Discord resumes sends the
    second again, and the first not."""
    require_sdk("discord")
    drv, llm = DiscordDriver(), FakeLLMServer(Director())
    drv.start()
    llm.start()
    drv.standin.keep_sessions = True
    gw = GatewayUnderTest(tmp_path, llm_base_url=llm.base_url, config=drv.gateway_config(),
                          env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()}, ready=drv.connected)
    calls = lambda name: drv.standin.calls_of(f"gw_{name}")
    try:
        gw.start()
        assert drv.standin.dispatch("INTERACTION_CREATE", _slash(drv, "approve")) == 1
        wait_until(lambda: _invoked(gw, "approve") == 1, "the command at the adapter", timeout=30, on_timeout=gw.tail)
        drv.standin.drop_sessions(lost=("INTERACTION_CREATE", _slash(drv, "status")))
        wait_until(lambda: _invoked(gw, "status") == 1, "the lost command, sent again", timeout=60, on_timeout=gw.tail)
        assert [call.params["t"] for call in calls("replay")] == ["INTERACTION_CREATE"]
        assert (len(calls("resume")), len(calls("identify"))) == (1, 1)

        os.killpg(gw.proc.pid, signal.SIGKILL)
        gw.proc.wait(timeout=30)
        wait_until(lambda: not drv.standin.sessions(), "the old connection is gone", timeout=30)
        gw.start()
        assert (len(calls("resume")), len(calls("identify"))) == (1, 2)
        assert (_invoked(gw, "approve"), _invoked(gw, "status")) == (1, 1)
    finally:
        gw.stop()
        llm.stop()
        drv.stop()


def _invoked(gw: GatewayUnderTest, name: str) -> int:
    log = gw.hermes_home / "logs" / "gateway.log"
    return log.read_text(encoding="utf-8", errors="replace").count(f"slash '/{name}' invoked")
