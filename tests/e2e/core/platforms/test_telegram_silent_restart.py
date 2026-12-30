"""With ``platforms.telegram.gateway_restart_notification: false`` a restart says nothing to a person who writes
during it: a message in the drain and one in the start get no reply until the new process answers them.
REAL ``hermes gateway run`` twice on one home, against the Telegram stand-in.
"""

from __future__ import annotations

import signal
import sys
import threading

import pytest

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.skipif(sys.platform == "win32", reason="SIGUSR1 restart"),
              pytest.mark.slow_test(240, reason="boots a real gateway twice")]


class _HeldDirector(Director):
    """The model call for ``[in:long]`` waits for ``finish``: the running turn keeps the drain open."""

    def __init__(self) -> None:
        super().__init__()
        self.finish = threading.Event()

    def __call__(self, record):
        response = super().__call__(record)
        if "[in:long]" in str(record["body"]["messages"]):
            self.finish.wait(120)
        return response


@pytest.mark.parametrize("notices", [False, True], ids=["notices-off", "default"])
def test_a_person_who_writes_during_a_restart(tmp_path, notices):
    drv, director = TelegramDriver(), _HeldDirector()
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    quiet = {} if notices else {"gateway_restart_notification": False}
    gw = GatewayUnderTest(
        tmp_path / "rig", llm_base_url=llm.base_url, ready=drv.connected,
        config=merge(drv.gateway_config(), {
            "platforms": {"telegram": quiet},
            "agent": {"restart_drain_timeout": 5, "restart_after_turn_timeout": 5, "resume_interrupted_turns": "always"}}),
        env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()})
    log = gw.hermes_home / "logs" / "gateway.log"

    def seen(needle: str) -> int:
        return log.read_text(encoding="utf-8", errors="replace").count(needle)

    def texts(chat: str) -> list[str]:
        return [v.text for v in drv.visible(chat)]

    drain_chat, start_chat = drv.stream_users[:2]
    try:
        gw.start()
        drv.dm("think hard [in:long]")
        wait_until(lambda: director.turns.get("long"), "the turn reached the model", timeout=60, on_timeout=gw.tail)
        gw.proc.send_signal(signal.SIGUSR1)
        wait_until(lambda: seen("PHASE=restart_requested"), "the drain", timeout=30, on_timeout=gw.tail)
        drv.dm("in the drain [in:drain]", user_id=drain_chat)
        wait_until(lambda: seen("PHASE=restart_followup_spooled") or texts(drain_chat), "the message was handled",
                   timeout=30, on_timeout=gw.tail)
        gw.proc.wait(timeout=90)
        told = [t for t in texts(drain_chat) if "not accepting new work" in t]
        assert len(told) == (1 if notices else 0), texts(drain_chat)

        director.finish.set()
        # Telegram hands this over at the first poll, seconds before the startup gate opens.
        drv.dm("in the start [in:start]", user_id=start_chat)
        gw.start(timeout=120)
        assert seen("Queued inbound message during gateway startup restore") == (1 if notices else 2), gw.tail()
        wait_until(lambda: any("reply to start" in t for t in texts(start_chat)), "the answer", timeout=60,
                   on_timeout=gw.tail)
        if notices:
            assert any("Still starting up" in t for t in texts(start_chat)), texts(start_chat)
        else:
            wait_until(lambda: any("reply to drain" in t for t in texts(drain_chat)), "the carried answer", timeout=60,
                       on_timeout=gw.tail)
            assert [len(texts(c)) for c in (drain_chat, start_chat)] == [1, 1], (texts(drain_chat), texts(start_chat))
            assert director.turns["drain"] == director.turns["start"] == 1
    finally:
        director.finish.set()
        gw.stop()
        llm.stop()
        drv.stop()
