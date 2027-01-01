"""With ``platforms.telegram.gateway_restart_notification: false`` a restart says nothing to a person who writes
during it: a message in the drain and one in the start get no reply until the new process answers them.
REAL ``hermes gateway run`` twice on one home, against the Telegram stand-in.
"""

from __future__ import annotations

import contextlib
import re
import signal
import sys
import threading
import time

import pytest

from gateway.fork_ext import restart_followups as rf
from gateway.inbound_reply_context import MAYBE_ANSWERED
from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.skipif(sys.platform == "win32", reason="SIGUSR1 restart"),
              pytest.mark.slow_test(240, reason="boots a real gateway twice")]


class _HeldDirector(Director):
    """The model call for ``[in:long]`` waits for ``finish``: the running turn keeps the drain open. So does the
    one for ``[in:b1]`` in the test that kills the process at it."""

    def __init__(self) -> None:
        super().__init__()
        self.finish = threading.Event()
        self.held = ["[in:long]"]

    def __call__(self, record):
        response = super().__call__(record)
        if any(token in str(record["body"]["messages"]) for token in self.held):
            self.finish.wait(120)
        return response


def test_order_and_a_start_that_is_killed(tmp_path):
    """A busy chat through a restart whose new process is killed while it starts: every message is answered once,
    what was queued before the drain first."""
    drv, director = TelegramDriver(), _HeldDirector()
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    gw = GatewayUnderTest(
        tmp_path / "rig", llm_base_url=llm.base_url, ready=drv.connected,
        config=merge(drv.gateway_config(), {
            "platforms": {"telegram": {"gateway_restart_notification": False}}, "display": {"busy_input_mode": "queue"},
            "agent": {"restart_drain_timeout": 5, "restart_after_turn_timeout": 5, "resume_interrupted_turns": "always"}}),
        env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()})
    log, start_chat = gw.hermes_home / "logs" / "gateway.log", drv.stream_users[1]
    spool = gw.hermes_home / "gateway" / "restart_followups"

    def spooled(n: int) -> None:
        wait_until(lambda: len(list(spool.glob("*.json"))) >= n, f"{n} stored", timeout=60, on_timeout=gw.tail)

    def texts(chat: str) -> list[str]:
        return [v.text for v in drv.visible(chat)]

    def released() -> int:
        return log.read_text(encoding="utf-8", errors="replace").count("startup_restore_gate_flip state=released")

    def _start() -> None:
        with contextlib.suppress(AssertionError):  # it is killed while it starts
            gw.start(timeout=60)

    booting = threading.Thread(target=_start)
    try:
        gw.start()
        drv.dm("think hard [in:long]")
        wait_until(lambda: director.turns.get("long"), "the turn reached the model", timeout=60, on_timeout=gw.tail)
        drv.dm("before the drain [in:q0]")
        wait_until(lambda: "disposition=queued" in log.read_text(errors="replace"), "it is queued", timeout=30,
                   on_timeout=gw.tail)
        gw.proc.send_signal(signal.SIGUSR1)
        wait_until(lambda: "PHASE=restart_requested" in log.read_text(errors="replace"), "the drain", timeout=30,
                   on_timeout=gw.tail)
        for n in (1, 2):
            drv.dm(f"in the drain [in:b{n}]")
            spooled(n)
        gw.proc.wait(timeout=90)
        spooled(3)

        old, before = gw.proc.pid, released()
        drv.dm("in the start [in:start]", user_id=start_chat)
        booting.start()
        spooled(4)
        assert gw.proc.pid != old
        gw.proc.kill()
        gw.proc.wait(timeout=30)
        assert released() == before, "the start was over before the kill"
        assert texts(start_chat) == [] and not [t for t in texts(drv.user_id) if "estart" in t], texts(drv.user_id)
        booting.join(timeout=90)

        director.finish.set()
        gw.start(timeout=120)
        wait_until(lambda: any("reply to b2" in t for t in texts(drv.user_id))
                   and any("reply to start" in t for t in texts(start_chat)), "the answers", timeout=90, on_timeout=gw.tail)
        # Queue mode may join waiting messages into one turn: read what the model was asked, not the replies.
        asked = " ".join(director._text(m) for m in director.requests["b2"][-1]["messages"] if m["role"] == "user")
        assert re.findall(r"\[in:(q0|b\d)\]", asked) == ["q0", "b1", "b2"], asked
        assert texts(start_chat) == ["reply to start"]
        wait_until(lambda: not list(spool.glob("*.json")), "the deletion of what was answered", timeout=30, on_timeout=gw.tail)
    finally:
        director.finish.set()
        gw.stop()
        llm.stop()
        drv.stop()


@pytest.mark.parametrize("delay, mode", [(0, "interrupt"), (0.5, "queue"), (1, "steer")])
def test_a_kill_after_the_hand_over_loses_nothing(tmp_path, delay, mode):
    """The new process has taken three stored messages and is killed: it is at work on the first of a chat's two,
    the second waits behind it, and another chat's only one has just begun. The next process answers all three."""
    drv, director = TelegramDriver(), _HeldDirector()
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    gw = GatewayUnderTest(
        tmp_path / "rig", llm_base_url=llm.base_url, ready=drv.connected,
        config=merge(drv.gateway_config(), {
            "platforms": {"telegram": {"gateway_restart_notification": False}}, "display": {"busy_input_mode": mode},
            "agent": {"restart_drain_timeout": 5, "restart_after_turn_timeout": 5, "resume_interrupted_turns": "always"}}),
        env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()})
    log, spool = gw.hermes_home / "logs" / "gateway.log", gw.hermes_home / "gateway" / "restart_followups"
    pair, single = drv.stream_users[:2]

    def seen(needle: str) -> int:
        return log.read_text(encoding="utf-8", errors="replace").count(needle)

    def answered(token: str, chat: str) -> bool:
        return any(f"reply to {token}" in v.text for v in drv.visible(chat))

    try:
        gw.start()
        drv.dm("think hard [in:long]")
        wait_until(lambda: director.turns.get("long"), "the turn reached the model", timeout=60, on_timeout=gw.tail)
        gw.proc.send_signal(signal.SIGUSR1)
        wait_until(lambda: seen("PHASE=restart_requested"), "the drain", timeout=30, on_timeout=gw.tail)
        for n, (token, chat) in enumerate((("b1", pair), ("b2", pair), ("c1", single)), 1):
            drv.dm(f"in the drain [in:{token}]", user_id=chat)
            wait_until(lambda n=n: len(list(spool.glob("*.json"))) >= n, f"{n} stored", timeout=60, on_timeout=gw.tail)
        gw.proc.wait(timeout=90)

        director.held = ["[in:long]", "[in:b1]"]
        gw.start(timeout=120)
        wait_until(lambda: seen("PHASE=startup_restore_replay_exit") >= 3, "the hand-over", timeout=60, on_timeout=gw.tail)
        time.sleep(delay)  # health: allow HX013 -- the moment of the kill is what is tested
        gw.proc.kill()
        gw.proc.wait(timeout=30)
        assert not answered("b1", pair) and not answered("b2", pair)

        director.held = []
        director.finish.set()
        gw.start(timeout=120)
        # A busy chat may join its two messages into one turn: read what the model was asked, not the replies.
        wait_until(lambda: answered("c1", single) and (answered("b2", pair) or answered("b1", pair)) and not list(spool.glob("*.json")),
                   "the answers", timeout=120, on_timeout=gw.tail)
        asked = " ".join(str(body["messages"]) for bodies in director.requests.values() for body in bodies)
        assert "[in:b2]" in asked and MAYBE_ANSWERED[:40] in asked
        assert seen("PHASE=restart_followups_offered_again") == 1
    finally:
        director.finish.set()
        gw.stop()
        llm.stop()
        drv.stop()


@pytest.mark.parametrize("notices", [True, False], ids=["default", "notices-off"])
def test_a_kill_after_the_answers_repeats_none(tmp_path, notices):
    """A wake and two messages of one chat were replayed and answered, and the chat is at work on a new job when the
    process is killed. The next one resumes the job and answers nothing again. With notices on this is what a
    gateway without the silent restart does: there a stored message's file goes as soon as the adapter has it."""
    drv, director = TelegramDriver(), _HeldDirector()
    drv.start()
    llm = FakeLLMServer(director)
    llm.start()
    gw = GatewayUnderTest(
        tmp_path / "rig", llm_base_url=llm.base_url, ready=drv.connected,
        config=merge(drv.gateway_config(), {
            "platforms": {"telegram": {"gateway_restart_notification": notices}}, "display": {"busy_input_mode": "queue"},
            "agent": {"restart_drain_timeout": 5, "restart_after_turn_timeout": 5, "resume_interrupted_turns": "always"}}),
        env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()})
    chat, spool = drv.user_id, rf.spool_dir(gw.hermes_home)
    source = {"platform": "telegram", "chat_id": chat, "chat_type": "dm", "user_id": chat}

    def replies(token: str) -> int:
        return sum(f"reply to {token}" in v.text for v in drv.visible(chat))

    def asked() -> int:
        return sum(len(bodies) for bodies in director.requests.values())

    try:
        for n, token in enumerate(("wake", "p1", "p2")):
            wake = token == "wake"
            assert rf.spool_followup(
                f"agent:main:telegram:dm:{chat}", f"stored [in:{token}]", source, home=gw.hermes_home,
                **({} if notices else {"kept": True}), now=time.time() - 60 + n, event={"internal": wake, "message_id": None if wake else str(900 + n)})
        gw.start(timeout=120)
        wait_until(lambda: replies("p2"), "the answers", timeout=90, on_timeout=gw.tail)
        director.held = ["[in:job]"]
        drv.dm("think hard [in:job]")
        wait_until(lambda: director.turns.get("job"), "the job reached the model", timeout=60, on_timeout=gw.tail)
        assert not notices or not list(spool.glob("*.json"))
        gw.proc.kill()
        gw.proc.wait(timeout=30)

        turns, said, before = dict(director.turns), [replies(t) for t in ("wake", "p1", "p2")], asked()
        director.held = []
        director.finish.set()
        gw.start(timeout=120)
        wait_until(lambda: asked() > before and not list(spool.glob("*.json")), "the job goes on", timeout=90, on_timeout=gw.tail)
        time.sleep(5)  # health: allow HX013 -- a second answer would come right after the start
        assert [replies(t) for t in ("wake", "p1", "p2")] == said
        assert {t: director.turns.get(t) for t in ("wake", "p1", "p2")} == {t: turns.get(t) for t in ("wake", "p1", "p2")}
    finally:
        director.finish.set()
        gw.stop()
        llm.stop()
        drv.stop()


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
        # The chat whose turn the restart cut.
        assert any("Restarted at" in t for t in texts(drv.user_id)) == notices, texts(drv.user_id)
    finally:
        director.finish.set()
        gw.stop()
        llm.stop()
        drv.stop()
