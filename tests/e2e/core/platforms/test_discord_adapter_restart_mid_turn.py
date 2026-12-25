"""A config edit that restarts the Discord adapter while a turn runs loses nothing: the turn's answer reaches
the chat through the new adapter, also when it ends while neither adapter is connected, and the next message
is handled instead of waiting 30 minutes for the detached turn's lease and being refused (t_f92448df).
REAL gateway + adapter against the Discord stand-in.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import pytest
import hermes_yaml as yaml

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.e2e.core.platforms._sdk import require_sdk
from tests.fakes.fake_llm_provider import FakeLLMServer, Text
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              # as test_discord_contract.py: the general suite (it has discord.py), not the OS-only jobs
              pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness"),
              pytest.mark.slow_test(240, reason="boots a real gateway and waits for its config watcher")]

_LEASE_WAIT = 5  # the 30 minutes a message waits for another turn's lease before it is refused
_PLUGIN = f"""
def register(ctx):
    import agent.turn_facade_lease as lease
    lease.LEASE_WAIT_SECONDS = {_LEASE_WAIT}.0
"""


class _PacedBy(float):
    """A chunk delay the fake model asks for before every chunk: one second each until ``finish`` is set."""

    finish: threading.Event

    def __bool__(self) -> bool:
        self.finish.wait(1)
        return False


class _GatedDirector(Director):
    """The model answers ``[in:long]`` (a retry of it too) only once ``finish`` is set; with ``streams`` it
    writes a slow first part until then."""

    def __init__(self, streams: bool = False) -> None:
        super().__init__()
        self.finish, self.streams = threading.Event(), streams

    def __call__(self, record):
        response = super().__call__(record)
        if response.text != "reply to long":
            return response
        if self.streams:
            pace = _PacedBy()
            pace.finish = self.finish
            return Text("working on it, " * 100 + "the long answer is complete", delay_per_chunk=pace)
        self.finish.wait(180)
        return Text("the long answer is complete")


class _Rig:
    def __init__(self, tmp_path, config: dict) -> None:
        streams = config.get("streaming", {}).get("enabled", False)
        self.drv, self.director = DiscordDriver(), _GatedDirector(streams)
        self.drv.start()
        self.llm = FakeLLMServer(self.director)
        self.llm.start()
        cfg = merge(self.drv.gateway_config(), {
            "agent": {"restart_drain_timeout": 1}, "streaming": {"enabled": False},
            "display": {"busy_input_mode": "queue"}, "plugins": {"enabled": ["shortlease"]}, **config})
        self.gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=self.llm.base_url, config=cfg,
                                   env={"HERMES_ALLOW_SHADOW_CWD": "1", **self.drv.gateway_env()},
                                   ready=self.drv.connected)
        plugin = self.gw.hermes_home / "plugins" / "shortlease"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text("name: shortlease\nversion: 0.0.1\ndescription: test probe\n")
        (plugin / "__init__.py").write_text(_PLUGIN)

    def close(self) -> None:
        self.director.finish.set()
        self.gw.stop()
        self.llm.stop()
        self.drv.stop()

    def log(self) -> str:
        return (self.gw.hermes_home / "logs" / "gateway.log").read_text(encoding="utf-8", errors="replace")

    def start_long_turn(self, channel: bool = False) -> None:
        text = "think hard [in:long]"
        self.chat = (self.drv.group(text, mention=True) if channel else self.drv.dm(text)).chat_id
        wait_until(lambda: self.director.turns.get("long"), "the turn reached the model", timeout=60,
                   on_timeout=self.gw.tail)

    def edit_discord_config(self) -> None:
        """A setting the adapter caches when built, so the reconcile rebuilds it."""
        path = self.gw.hermes_home / "config.yaml"
        config = merge(yaml.safe_load(path.read_text(encoding="utf-8")),
                       {"platforms": {"discord": {"extra": {"reply_to_mode": "all"}}}})
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    def wait_log(self, needle: str, count: int = 1) -> None:
        wait_until(lambda: self.log().count(needle) >= count, f"{count}x {needle!r} in gateway.log", timeout=90,
                   on_timeout=lambda: self.gw.tail(12000))

    def texts(self) -> list[str]:
        return [v.text for v in self.drv.visible(self.chat) if not v.deleted]

    def answers(self) -> dict[str, int]:
        shown = {a: sum(a in t for t in self.texts()) for a in ("the long answer is complete", "reply to next")}
        return {a: n for a, n in shown.items() if n}

    def settle(self) -> None:
        # health: allow HX013 -- absence proof: a second run starts within one lease wait of the first one's end
        time.sleep(2 * _LEASE_WAIT + 5)
        self.gw.wait_idle()

    def wait_shown(self, needle: str) -> None:
        wait_until(lambda: any(needle in t for t in self.texts()), f"{needle!r} in the chat", timeout=60,
                   on_timeout=lambda: f"{self.texts()}\n{self.gw.tail(12000)}")


@pytest.fixture
def rig(tmp_path, request):
    require_sdk("discord")
    r = _Rig(tmp_path, getattr(request, "param", {}))
    try:
        r.gw.start()
        yield r
    finally:
        r.close()


def test_the_turn_is_answered_through_the_new_adapter_and_the_next_message_is_not_refused(rig):
    rig.start_long_turn()
    rig.edit_discord_config()
    rig.wait_log("✓ discord connected", count=2)
    rig.drv.dm("and then? [in:next]")
    # health: allow HX013 -- absence proof: the refusal lands within the (shortened) lease wait
    time.sleep(_LEASE_WAIT + 5)
    assert not [t for t in rig.texts() if "kept this session busy" in t], rig.texts()
    rig.director.finish.set()
    rig.wait_shown("the long answer is complete")
    rig.wait_shown("reply to next")
    assert sum("the long answer is complete" in t for t in rig.texts()) == 1, rig.texts()
    assert rig.director.turns == {"long": 1, "next": 1}, rig.director.turns


def test_an_answer_that_ends_while_discord_is_down_is_sent_once_it_is_back(rig):
    reconnect, on_frame = threading.Event(), rig.drv.standin._on_gateway_frame

    async def held_identify(sock, msg):
        if msg.get("op") == 2:
            await asyncio.to_thread(reconnect.wait, 120)
        await on_frame(sock, msg)

    rig.start_long_turn()
    rig.drv.standin._on_gateway_frame = held_identify
    rig.edit_discord_config()
    rig.wait_log("[Discord] Disconnected")
    rig.director.finish.set()
    try:
        rig.wait_log("Failed to deliver response after")
    finally:
        reconnect.set()
    rig.wait_shown("the long answer is complete")
    assert sum("the long answer is complete" in t for t in rig.texts()) == 1, rig.texts()


def _backfilled(rig) -> None:
    """The new adapter's history sweep ended: what it re-injected is admitted or refused by now."""
    rig.wait_log("✓ discord connected", count=2)
    rig.wait_log("PHASE=restart_backfill")


def test_a_channel_message_queued_before_the_restart_runs_once(rig):
    """The history sweep of the new adapter finds a message the old one still holds: it is not in the transcript
    yet, and without the old adapter's seen ids it ran and was answered twice."""
    rig.start_long_turn(channel=True)
    rig.drv.group("and then? [in:next]", mention=True)
    # health: allow HX013 -- the queued message must be admitted by the OLD adapter before it is replaced
    time.sleep(3)
    rig.edit_discord_config()
    _backfilled(rig)
    rig.director.finish.set()
    rig.wait_shown("the long answer is complete")
    rig.wait_shown("reply to next")
    rig.settle()
    assert rig.director.turns == {"long": 1, "next": 1}, rig.director.turns
    assert rig.answers() == {"the long answer is complete": 1, "reply to next": 1}, rig.texts()


@pytest.mark.parametrize("rig", [{"streaming": {"enabled": True}}], indirect=True)
def test_a_streaming_request_does_not_run_again_after_the_restart(rig):
    """The request that is still running when the adapter is replaced must not run a second time once it ended."""
    rig.start_long_turn()
    rig.wait_shown("working on it")  # the sweep reads only channels the bot has written in
    rig.edit_discord_config()
    _backfilled(rig)
    assert "the long answer is complete" not in str(rig.texts()), "the request ended before the restart"
    rig.director.finish.set()
    rig.wait_shown("the long answer is complete")
    rig.settle()
    assert rig.director.turns == {"long": 1}, rig.director.turns
    assert rig.answers() == {"the long answer is complete": 1}, rig.texts()
