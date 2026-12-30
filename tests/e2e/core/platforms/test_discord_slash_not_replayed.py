"""Discord's session gives a slash command to the gateway once: ``gateway/typed_restart_approval.py`` records no use of
one that came on the gateway's own connection, and rests on this. REAL gateway, adapter and discord.py against the
Discord stand-in; ``tests/gateway/test_gateway_restart_typed_approve.py`` has the adapter's history sweeps.
"""

from __future__ import annotations

import json
import os
import signal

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


def _slash(drv: DiscordDriver, name: str) -> None:
    standin, user = drv.standin, drv.standin.user(drv.user_id)
    channel = standin.dm_channel(drv.user_id)
    inter = {"id": standin.snowflake(), "application_id": APP_ID, "type": 2, "token": f"itoken-{standin.snowflake()}",
             "version": 1, "channel_id": channel["id"], "channel": channel, "locale": "en-US", "entitlements": [],
             "app_permissions": "0", "authorizing_integration_owners": {"1": drv.user_id}, "context": 1,
             "attachment_size_limit": 1 << 20, "user": {k: v for k, v in user.items() if not k.startswith("_")},
             "data": {"id": standin.snowflake(), "name": name, "type": 1, "options": []}}
    standin.interactions[inter["token"]] = {**inter, "_user": inter["user"]}
    assert standin.dispatch("INTERACTION_CREATE", inter) == 1


def test_a_lost_connection_resumes_after_the_command_and_a_new_process_opens_a_new_session(tmp_path):
    require_sdk("discord")
    drv, llm = DiscordDriver(), FakeLLMServer(Director())
    drv.start()
    llm.start()
    sent: list[int] = []
    send = drv.standin._send_dispatch

    async def noting(sock, event, data):
        await send(sock, event, data)
        if event == "INTERACTION_CREATE":
            sent.append(sock["seq"])
    drv.standin._send_dispatch = noting
    gw = GatewayUnderTest(tmp_path, llm_base_url=llm.base_url, config=drv.gateway_config(),
                          env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()}, ready=drv.connected)
    resumed, identified = (lambda: drv.standin.calls_of("gw_resume")), (lambda: drv.standin.calls_of("gw_identify"))
    try:
        gw.start()
        _slash(drv, "approve")
        wait_until(lambda: "slash '/approve' invoked" in _log(gw), "the command at the adapter", timeout=30,
                   on_timeout=gw.tail)
        drv.standin.drop_sessions()
        wait_until(resumed, "the client resumes", timeout=60, on_timeout=gw.tail)
        assert resumed()[0].params["seq"] >= sent[0], json.dumps(resumed()[0].params)
        wait_until(drv.connected, "connected again", timeout=60, on_timeout=gw.tail)

        before = len(resumed()), len(identified())
        os.killpg(gw.proc.pid, signal.SIGKILL)
        gw.proc.wait(timeout=30)
        wait_until(lambda: not drv.standin.sessions(), "the old connection is gone", timeout=30)
        gw.start()
        assert (len(resumed()), len(identified())) == (before[0], before[1] + 1)
        assert _log(gw).count("slash '/approve' invoked") == 1
    finally:
        gw.stop()
        llm.stop()
        drv.stop()


def _log(gw: GatewayUnderTest) -> str:
    return (gw.hermes_home / "logs" / "gateway.log").read_text(encoding="utf-8", errors="replace")
