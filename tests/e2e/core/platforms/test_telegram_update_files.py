"""``platforms.telegram.extra.keep_updates_until_answered``: a message Telegram has handed over is on disk until it
is answered, so a killed gateway loses none and the next one does not repeat a finished answer.
REAL ``hermes gateway run`` on one home, killed with SIGKILL, against the Telegram stand-in.
"""

from __future__ import annotations

import contextlib
import sys
import threading

import pytest

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL"),
              pytest.mark.slow_test(240, reason="boots a real gateway two or three times")]


class _HeldDirector(Director):
    """The model call for a token in ``held`` waits for ``finish``."""

    def __init__(self) -> None:
        super().__init__()
        self.finish = threading.Event()
        self.held = ["[in:long]"]

    def __call__(self, record):
        response = super().__call__(record)
        if any(token in str(record["body"]["messages"]) for token in self.held):
            self.finish.wait(120)
        return response


class _Rig:
    def __init__(self, root, notices: bool) -> None:
        self.drv, self.director = TelegramDriver(), _HeldDirector()
        self.drv.start()
        self.llm = FakeLLMServer(self.director)
        self.llm.start()
        self.gw = GatewayUnderTest(
            root, llm_base_url=self.llm.base_url, ready=self.drv.connected,
            config=merge(self.drv.gateway_config(), {
                "platforms": {"telegram": {"gateway_restart_notification": notices,
                                           "extra": {"keep_updates_until_answered": True}}},
                "display": {"busy_input_mode": "queue"}, "agent": {"resume_interrupted_turns": "always"}}),
            env={"HERMES_ALLOW_SHADOW_CWD": "1", **self.drv.gateway_env()})
        self.folder = self.gw.hermes_home / "gateway" / "unanswered_updates"

    def files(self) -> int:
        return len(list(self.folder.glob("*.json")))

    def replies(self, token: str, chat: str | None = None) -> int:
        return sum(f"reply to {token}" in v.text for v in self.drv.visible(chat or self.drv.user_id))

    def asked(self, token: str) -> bool:
        return any(f"[in:{token}]" in str(body["messages"]) for bodies in self.director.requests.values() for body in bodies)

    def wait(self, predicate, what: str, timeout: float = 90) -> None:
        wait_until(predicate, what, timeout=timeout, on_timeout=self.gw.tail)

    def kill(self) -> None:
        self.gw.proc.kill()
        self.gw.proc.wait(timeout=30)

    def release(self) -> None:
        self.director.held = []
        self.director.finish.set()


@contextlib.contextmanager
def _rig(tmp_path, notices: bool):
    rig = _Rig(tmp_path / "rig", notices)
    try:
        yield rig
    finally:
        rig.release()
        rig.gw.stop()
        rig.llm.stop()
        rig.drv.stop()


@pytest.mark.parametrize("notices", [True, False], ids=["default", "notices-off"])
def test_a_kill_loses_no_waiting_message_and_repeats_no_answer(tmp_path, notices):
    """One chat is answered. Another waits behind its own running turn, in memory only, when the process is killed."""
    with _rig(tmp_path, notices) as rig:
        done, busy = rig.drv.stream_users[0], rig.drv.user_id
        rig.gw.start()
        rig.drv.dm("hello [in:done]", user_id=done)
        rig.wait(lambda: rig.replies("done", done), "the first answer")
        rig.drv.dm("think hard [in:long]")
        rig.wait(lambda: rig.director.turns.get("long"), "the turn reached the model")
        rig.drv.dm("and this [in:next]")
        rig.wait(lambda: rig.files() == 2, "only the two open messages are on disk")
        rig.kill()
        assert not rig.asked("next")

        rig.release()
        rig.gw.start(timeout=120)
        rig.wait(lambda: rig.asked("next") and rig.files() == 0, "the waiting message is answered and its file gone")
        assert rig.replies("done", done) == 1 and rig.director.turns["done"] == 1
        assert rig.replies("next", busy) <= 1  # the two waiting messages may be joined into one turn


def test_a_message_to_a_chat_that_is_resumed_in_the_start_survives_a_kill(tmp_path):
    """The start resumes a cut turn. A message to that chat waits behind it in memory: a second kill must not lose it."""
    with _rig(tmp_path, False) as rig:
        rig.gw.start()
        rig.drv.dm("think hard [in:long]")
        rig.wait(lambda: rig.director.turns.get("long"), "the turn reached the model")
        rig.kill()

        booting = threading.Thread(target=_start, args=(rig.gw,))
        seen = sum(len(b) for b in rig.director.requests.values())
        booting.start()
        rig.wait(lambda: sum(len(b) for b in rig.director.requests.values()) > seen, "the resumed turn", 120)
        rig.drv.dm("in the start [in:start]")
        rig.wait(lambda: rig.files() >= 1, "it is on disk")
        assert not rig.asked("start")
        rig.kill()
        booting.join(timeout=120)

        rig.release()
        rig.gw.start(timeout=120)
        rig.wait(lambda: rig.asked("start") and rig.files() == 0, "its answer")


def _start(gw) -> None:
    with contextlib.suppress(AssertionError):  # it is killed while it starts
        gw.start(timeout=100)
