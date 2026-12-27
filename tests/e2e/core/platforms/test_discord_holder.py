"""``platforms.discord.connection: holder``: the gateway answers Discord through ``python -m fabric.connector``, a
process with a home of its own. REAL gateway, holder, adapter and discord.py against the Discord stand-in.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import urllib.request
from typing import Any

import pytest
import hermes_yaml as yaml

from tests import rig_parent_watch
from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest, hermetic_env
from tests.e2e.core.platforms._sdk import require_sdk
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until
from tests.fakes.platforms.discord_standin import BOT_ID

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.platforms("posix"),
              pytest.mark.slow_test(240, reason="boots a real gateway and a real holder")]

SECRET = "holder-e2e-" + "s" * 32


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Rig:
    def __init__(self, root) -> None:
        self.drv, self.director = DiscordDriver(), Director()
        self.drv.start()
        self.llm = FakeLLMServer(self.director)
        self.llm.start()
        self.url = f"http://127.0.0.1:{_free_port()}"
        discord = merge(self.drv.gateway_config(), {"platforms": {"discord": {
            "connection": "holder", "holder": {"url": self.url, "bot_id": BOT_ID, "gateway_id": "apollo"}}}})
        env = {"HERMES_ALLOW_SHADOW_CWD": "1", "GATEWAY_RELAY_SECRET": SECRET, **self.drv.gateway_env()}
        self.gw = GatewayUnderTest(root / "gateway", llm_base_url=self.llm.base_url, env=env, config=merge(
            discord, {"streaming": {"enabled": False}}), ready=lambda: self.status().get("gateway_connected", False))
        self.home, self.log_path, self._env = root / "holder", root / "holder.log", env
        (self.home / ".hermes").mkdir(parents=True)
        (self.home / ".hermes" / "config.yaml").write_text(yaml.safe_dump(discord), encoding="utf-8")
        self.holder: Any = None

    def status(self) -> dict:
        try:
            with urllib.request.urlopen(f"{self.url}/fabric/holder", timeout=5) as answer:
                return json.load(answer)
        except OSError:
            return {}

    def start_holder(self) -> None:
        with open(self.log_path, "a", encoding="utf-8") as log:
            self.holder = subprocess.Popen(
                [sys.executable, "-m", "fabric.connector"], cwd=self.home, env=hermetic_env(self.home, dict(self._env)),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        rig_parent_watch.track(self.holder.pid)
        wait_until(lambda: self.status().get("discord_ready") or self.holder.poll() is not None, "holder on Discord",
                   timeout=60, on_timeout=self.tail)
        assert self.holder.poll() is None, self.tail()

    def stop_holder(self, how: int = signal.SIGTERM) -> int:
        if self.holder.poll() is None:
            os.killpg(self.holder.pid, how)
        code = self.holder.wait(timeout=30)
        rig_parent_watch.untrack(self.holder.pid)
        return code

    def tail(self) -> str:
        return f"--- holder\n{self.log_path.read_text(errors='replace')[-6000:]}\n{self.gw.tail()}"

    def answers(self, chat: str, token: str) -> int:
        return sum(f"reply to {token}" in shown.text for shown in self.drv.visible(chat))

    def wait_answer(self, chat: str, token: str) -> None:
        wait_until(lambda: self.answers(chat, token), f"the answer to {token}", timeout=90, on_timeout=self.tail)

    def close(self) -> None:
        self.gw.stop()
        if self.holder is not None:
            self.stop_holder(signal.SIGKILL)
        self.llm.stop()
        self.drv.stop()


@pytest.fixture
def rig(tmp_path):
    require_sdk("discord")
    r = _Rig(tmp_path)
    try:
        r.start_holder()
        r.gw.start()
        yield r
    finally:
        r.close()


def test_the_gateway_answers_through_the_holder_and_loses_nothing_while_either_is_down(rig):
    drv = rig.drv
    chat = drv.dm("hello [in:dm]").chat_id
    rig.wait_answer(chat, "dm")
    rig.wait_answer(drv.group("hello [in:channel]", mention=True).chat_id, "channel")
    assert drv.standin.sessions() == 1, "the gateway connected to Discord too"

    # A script or cron job of this profile sends with the bot's own token, as before.
    sent = rig.gw.run_cli("send", "--to", f"discord:{drv.home_channel}", "from a script")
    assert sent.returncode == 0, sent.stdout + sent.stderr
    assert [shown.text for shown in drv.visible(drv.home_channel) if "from a script" in shown.text]

    # The gateway is down, and the holder dies with the message in hand.
    rig.gw.stop()
    drv.dm("are you there? [in:gateway-down]")
    wait_until(lambda: rig.status().get("held") == 1, "the message is held", timeout=30, on_timeout=rig.tail)
    rig.stop_holder(signal.SIGKILL)
    rig.start_holder()
    assert rig.status()["held"] == 1
    rig.gw.start()
    rig.wait_answer(chat, "gateway-down")

    # The holder is down: Discord's history has the message.
    assert rig.stop_holder() == 0, rig.tail()
    drv.dm("and now? [in:holder-down]")
    rig.start_holder()
    rig.wait_answer(chat, "holder-down")
    wait_until(lambda: rig.status().get("held") == 0, "everything taken", timeout=30, on_timeout=rig.tail)
    assert rig.director.turns == dict.fromkeys(("dm", "channel", "gateway-down", "holder-down"), 1), rig.tail()
    assert [rig.answers(chat, token) for token in ("dm", "gateway-down", "holder-down")] == [1, 1, 1]


def test_a_message_no_link_can_carry_gets_a_notice(rig):
    chat = rig.drv.dm("x" * (1 << 20)).chat_id
    wait_until(lambda: any("too large to hand on" in shown.text for shown in rig.drv.visible(chat)), "the notice",
               timeout=30, on_timeout=rig.tail)
    rig.drv.dm("shorter [in:after]")
    rig.wait_answer(chat, "after")
