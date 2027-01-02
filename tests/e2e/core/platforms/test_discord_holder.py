"""``platforms.discord.connection: holder``: the gateway answers Discord through ``python -m fabric.connector``, a
process with a home of its own. REAL gateway, holder, adapter and discord.py against the Discord stand-in.
"""

from __future__ import annotations

import json
import signal
import threading
import time

import pytest

from tests.e2e.core.platforms import _contract as C
from tests.e2e.core.platforms._holder_rig import running
from tests.e2e.core.platforms.test_discord_sender_recorded import _stored_records
from tests.fakes.fake_llm_provider import Text, ToolCall
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.platforms("posix"),
              pytest.mark.slow_test(240, reason="boots a real gateway and a real holder")]

@pytest.fixture
def rig(tmp_path):
    with running(tmp_path) as r:
        yield r


def test_the_gateway_answers_through_the_holder_and_loses_nothing_while_either_is_down(rig):
    drv = rig.drv
    dm = drv.dm("hello [in:dm]")
    chat = dm.chat_id
    rig.wait_answer(chat, "dm")
    channel = drv.group("hello [in:channel]", mention=True)
    rig.wait_answer(channel.chat_id, "channel")
    for token, one in (("dm", dm), ("channel", channel)):   # the holder's record of the sender is on the gateway's row
        wait_until(lambda: one.message_id in _stored_records(rig.gw), f"the row of {token}", timeout=30, on_timeout=rig.tail)
        record = _stored_records(rig.gw)[one.message_id]
        assert (record.get("from_id"), record.get("chat_id"), record.get("message_id"), record.get("text")) == (
            drv.user_id, one.chat_id, one.message_id, f"hello [in:{token}]")
    assert not any("inbound_record" in json.dumps(body) or "from_id" in json.dumps(body["messages"])
                   for bodies in rig.director.requests.values() for body in bodies)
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


def _home(rig) -> list[str]:
    return [shown.text for shown in rig.drv.visible(rig.drv.home_channel)]


def test_a_gateway_started_before_its_holder_links_in_seconds_and_tells_its_home_of_each_stop_and_start(tmp_path):
    """The run of 12-29, seen and not explained. (1) The first link came 111 s after the holder was up, on the
    reconnect watcher's 30, 60, 120 s. (2) In holder mode the home channel was told of no stop, and so of no
    start after it: the notice looked for Discord's own adapter, and there is none. (3) The eyes reaction was
    not seen by the reader of the page: it is put on the message and taken off again."""
    with running(tmp_path, gateway_first=True) as rig:
        drv = rig.drv
        assert drv.standin.sessions() == 0 and not rig.status()
        rig.start_holder()
        up_at = time.monotonic()
        wait_until(lambda: rig.status().get("gateway_connected"), "the first link", timeout=60, on_timeout=rig.tail)
        linked_after = time.monotonic() - up_at
        chat = drv.dm("hello [in:dm]")
        rig.wait_answer(chat.chat_id, "dm")
        wait_until(lambda: [call.params["emoji"] for call in drv.standin.calls_of("add_reaction", "remove_reaction")
                            if call.params["message_id"] == chat.message_id][:2] == ["\N{EYES}", "\N{EYES}"],
                   "the eyes put on the message, and taken off", timeout=30, on_timeout=rig.tail)
        rig.gw.stop()
        assert len(_home(rig)) == 1 and "shutting down" in _home(rig)[0], rig.tail()
        rig.gw.start()
        wait_until(lambda: len(_home(rig)) == 2, "the start told to the home channel", timeout=60, on_timeout=rig.tail)
        assert "online" in _home(rig)[1].lower(), rig.tail()
        rig.gw.stop()
        assert len(_home(rig)) == 3 and "shutting down" in _home(rig)[2], rig.tail()
        assert drv.standin.sessions() == 1, "the gateway connected to Discord too"
        assert linked_after < 20, f"the first link came {linked_after:.1f} s after the holder was on Discord"


@pytest.mark.parametrize("away_s", [0, 8])
def test_a_reply_discord_has_when_the_holder_dies_is_not_posted_again_by_the_next_try(rig, away_s):
    """The sixth reader's e: Discord has the reply, the holder is killed before it can tell the gateway, and
    is started again. The gateway's plain-text fallback sent the reply once more ("reply to dup", then
    "(Response formatting failed, plain text:) reply to dup"); with the holder away for longer than that
    fallback waits, the delivery ledger did ("Recovered reply ... may be a duplicate"). Every try of one reply
    carries one key, the holder gives it to Discord as the message's nonce, and Discord posts a nonce once; a
    try that got no answer is made again under its key when the link is back, and by nobody else."""
    drv = rig.drv
    chat = drv.dm("hello [in:first]").chat_id
    rig.wait_answer(chat, "first")
    held = drv.standin.answer_held["create_message"] = threading.Event()
    try:
        drv.dm("again [in:dup]")
        rig.wait_answer(chat, "dup")                     # Discord has it; the holder waits for Discord's answer
        rig.stop_holder(signal.SIGKILL)
    finally:
        del drv.standin.answer_held["create_message"]
        held.set()
    down_at = time.monotonic()
    wait_until(lambda: time.monotonic() - down_at >= away_s, f"{away_s} s without a holder", timeout=away_s + 30)
    rig.start_holder()
    wait_until(lambda: rig.status().get("gateway_connected"), "the link again", timeout=60, on_timeout=rig.tail)
    wait_until(lambda: len([call for call in drv.standin.calls_of("create_message") if "reply to dup" in str(
        call.params.get("content"))]) >= 2, "the gateway's next try of the reply", timeout=60, on_timeout=rig.tail)
    drv.dm("and then [in:after]")
    rig.wait_answer(chat, "after")
    shown = [one.text for one in drv.visible(chat) if "reply to dup" in one.text]
    assert shown == ["reply to dup"], rig.tail()
    assert rig.director.turns == dict.fromkeys(("first", "dup", "after"), 1), rig.tail()


_STREAMING = {"streaming": {"enabled": True, "edit_interval": 0.3},
              "display": {"platforms": {"discord": {"streaming": True}, "relay": {"streaming": True}}},
              "platform_toolsets": {"discord": ["file", "terminal", "clarify"], "relay": ["file", "terminal", "clarify"]}}


def test_stop_mid_answer_a_streamed_reply_an_approval_card_and_an_ask_back_work_through_the_holder(tmp_path):
    """Rows 3 to 6 of section 4 of the switch-on sheet, never run before: with a model that streams and asks, the
    person stops an answer half-way, reads a streamed reply once, approves a command on its card, and answers a
    question the model asked back. Each over the holder; the gateway holds no Discord connection."""
    with running(tmp_path, config=_STREAMING) as r:
        drv = r.drv
        rig = C.Rig(gw=r.gw, drv=drv, director=r.director, llm=r.llm)
        assert drv.standin.sessions() == 1

        # Row 4: a streamed reply is shown once, whole.
        C.streamed_reply_shown_once(rig, "h4")
        edits = [call for call in drv.standin.calls_of("edit_message") if "A-st-h4" in str(call.params.get("content"))]
        assert edits, "the reply was not streamed: no edit of it reached Discord\n" + r.tail()

        # Row 3: /stop half-way through an answer. What was shown stays cut, and the chat goes on.
        body = " ".join(f"k{i:03d}" for i in range(400))
        r.director.script("stop", Text(f"{C.head('A-stop')} {body} {C.foot('A-stop')}", chunk_chars=12, delay_per_chunk=0.25))
        chat = drv.dm("a long one [in:stop]").chat_id
        wait_until(lambda: any(C.head("A-stop") in C.norm(v.text) for v in drv.visible(chat)), "the answer begins",
                   timeout=60, on_timeout=r.tail)
        drv.dm("/stop")
        wait_until(lambda: any("stop" in v.text.lower() and C.head("A-stop") not in C.norm(v.text) for v in drv.visible(chat)),
                   "the word that it stopped", timeout=60, on_timeout=r.tail)
        r.gw.wait_idle()
        drv.dm("and on [in:after-stop]")
        r.wait_answer(chat, "after-stop")
        assert not any(C.foot("A-stop") in C.norm(v.text) for v in drv.visible(chat)), "the stopped answer ran on\n" + r.tail()

        # Row 5: the approval card. A stranger's click is refused, the owner's runs the command.
        C.approval_click_by_allowlisted_user_runs_command(rig, "h5", tmp_path / "victim")

        # Row 6: the model asks back, the person answers on the card, and the model gets that answer.
        r.gw.wait_idle()
        r.director.script("ask", ToolCall("clarify", {"questions": [{"question": "Which colour?", "choices": ["red", "blue"]}]}),
                          C.answer("A-ask", "picked"))
        chat = drv.dm("pick one [in:ask]").chat_id
        wait_until(lambda: any("Which colour?" in v.text or "Which colour?" in json.dumps(v.extra, default=str)
                               for v in drv.visible(chat)), "the question", timeout=60, on_timeout=r.tail)
        drv.click(chat, C._button(rig, chat, r"blue"))
        C.wait_reply(rig, chat, "A-ask", "the turn went on after the answer", timeout=60)
        told = [m for m in r.director.requests["ask"][-1]["messages"] if m.get("role") == "tool"]
        assert told and "blue" in str(told[-1].get("content")), r.tail()
        assert r.director.turns["ask"] == 1
        assert drv.standin.sessions() == 1, "the gateway connected to Discord too"
