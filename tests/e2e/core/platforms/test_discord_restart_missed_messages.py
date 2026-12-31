"""A gateway that is killed and started again answers what was typed while it was away, once.

Before, the restart sweep read 50 messages of a chat from a point in time, only chats it had marked active, and
never a DM it had not written in: a mention behind 50 lines of other people's talk, a person's first DM and the
first message in a channel were lost with no word (38 of 105 typed messages in a 13-kill run). REAL gateway +
adapter + discord.py against the Discord stand-in, ``kill -9``.
"""

from __future__ import annotations

import json
import os
import signal
import sys

import pytest

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.e2e.core.platforms._sdk import require_sdk
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until
from tests.fakes.platforms.discord_standin import BOT_ID, DiscordStandin

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              # as test_discord_contract.py: the general suite (it has discord.py), not the OS-only jobs
              pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness"),
              pytest.mark.slow_test(300, reason="boots a real gateway twice")]

FRESH_CHANNEL = "1300000000000000077"


@pytest.fixture
def rig(tmp_path):
    require_sdk("discord")
    drv, director = DiscordDriver(), Director()
    drv.standin.add_text_channel(FRESH_CHANNEL, "fresh")
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url,
                          config=merge(drv.gateway_config(), {"streaming": {"enabled": False}}),
                          env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()},
                          ready=drv.connected)
    try:
        gw.start()
        yield drv, director, gw
    finally:
        gw.stop()
        llm.stop()
        drv.stop()


def _mention(drv, channel: str, text: str) -> None:
    drv.standin.inbound_message(channel, drv.user_id, f"<@{BOT_ID}> {text}", mentions=[BOT_ID])


def _state_on_disk(gw, chat: str) -> bool:
    """The gateway's restart-recovery file names ``chat``: a kill from here on finds its state."""
    for path in gw.hermes_home.rglob("discord_restart_recovery.json"):
        try:
            return chat in json.loads(path.read_text(encoding="utf-8")).get("active_channels", {})
        except ValueError:  # read while it is being replaced
            return False
    return False


def test_messages_typed_while_the_gateway_was_killed_are_answered_once(rig):
    drv, director, gw = rig
    drv.dm("hello [in:hello]")
    drv.group("hi [in:hi]", mention=True)
    wait_until(lambda: director.turns.get("hello") and director.turns.get("hi"), "both chats answered", timeout=90,
               on_timeout=gw.tail)
    for n in range(60):  # other people talking: more than one page of 50 after any point in time
        drv.standin.inbound_message(drv.group_chat_id, drv.other_user_id, f"people talking {n}")
    wait_until(lambda: _state_on_disk(gw, drv.group_chat_id), "the recovery state is on disk", timeout=60,
               on_timeout=gw.tail)

    os.killpg(gw.proc.pid, signal.SIGKILL)
    gw.proc.wait(timeout=60)
    typed = {"busy": lambda t: _mention(drv, drv.group_chat_id, t),
             "known-dm": lambda t: drv.dm(t),
             "first-dm": lambda t: drv.dm(t, user_id=drv.stream_users[0]),
             "first-in-channel": lambda t: _mention(drv, FRESH_CHANNEL, t)}
    for token, say in typed.items():
        say(f"typed while it was down [in:{token}]")
    gw.start()

    wait_until(lambda: all(director.turns.get(token) for token in typed), "every message reached the model",
               timeout=120, on_timeout=lambda: f"{director.turns}\n{gw.tail(12000)}")
    gw.wait_idle()
    assert {token: director.turns[token] for token in typed} == dict.fromkeys(typed, 1), director.turns


def test_the_stand_in_pages_forward_like_discord():
    """``after`` gives the messages directly after the id, newest first in the array: discord.py's forward paging
    takes the newest id of a page as the next ``after``, and a stand-in that gave the newest 50 hid this class."""
    standin = DiscordStandin()
    channel = standin.add_text_channel("1300000000000000088", "paging")["id"]
    ids = [standin.inbound_message(channel, "200000000000000111", f"m{n}", dispatch=False)["id"] for n in range(120)]

    status, page = standin._r_history({"channel_id": channel, "after": ids[9], "limit": 50})
    assert (status, [m["id"] for m in page]) == (200, ids[10:60][::-1])
    _status, newest = standin._r_history({"channel_id": channel, "limit": 50})
    assert [m["id"] for m in newest] == ids[-50:][::-1]
    _status, before = standin._r_history({"channel_id": channel, "before": ids[100], "limit": 50})
    assert [m["id"] for m in before] == ids[50:100][::-1]
