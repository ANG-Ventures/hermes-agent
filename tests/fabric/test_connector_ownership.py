"""The holder gives each chat to one session host, keeps what it has not acknowledged, and refuses a stale one
(FAB-H3, card t_f9d70212; fabric spec v2.1 sections 4.3 and 4.6).

Session hosts are raw sockets here, so each test chooses what a host acknowledges, except where the real relay
adapter is the thing under test. Every timing rule runs on an injected clock.
"""

import asyncio
import json
import logging
import sqlite3
from types import SimpleNamespace

import aiohttp
import pytest
import pytest_asyncio

from fabric.connector import ownership
from fabric.connector.buffer import KEEP_S, Buffer
from fabric.connector.core import MAX_FRAME_BYTES, ConnectorServer
from fabric.connector.discord.inbound import discord_descriptor
from fabric.connector.holder import KeptShelf, open_buffer
from fabric.connector.ownership import (
    COORDINATOR_DOWN_LINE,
    FENCED,
    MAX_OFFERS,
    QUIET_CALL,
    QUIET_PATH,
    SET_DOWN_SPAN_S,
    TOO_LARGE_LINE,
    ChatOwnership,
)
from fabric.contracts import wire
from fabric.lease import HolderWord, LeaseClient
from gateway.config import PlatformConfig
from gateway.platform_registry import platform_registry
from gateway.relay import register_relay_adapter
from gateway.relay.adapter import RelayAdapter
from gateway.relay.auth import make_upgrade_token
from gateway.relay.descriptor import CONTRACT_VERSION, CapabilityDescriptor
from gateway.relay.holder_link import HOLDER_LOST_S, HolderLink, holder_link
from tests.fabric.test_connector_inbound import proven
from tests.waiting import async_wait_until

A, B, SECRET = "msa2-3", "msa2-4", "s" * 64
KEY_ID, KEY = "fleet-1", b"k" * 32
KEYS = {KEY_ID: KEY}
NOW_MS = 1_800_000_000_000
CHAT = {"scope_id": "1", "chat_id": "13"}
FABRIC_ON = {"placement": {"sessions": "fabric"}}


class Rig:
    """A holder on loopback: its platform, its coordinator and its clocks are the test's."""

    def __init__(self, home="", buffer=None, keys=KEYS, dead_letter=None, **options):
        self.clock, self.wall_ms, self.coordinator = 1000.0, NOW_MS, True
        self.sent, self.said, self.says, self.platform_result = [], [], True, {"success": True}
        self.server = ConnectorServer(lambda host: [SECRET] if host in (A, B) else [])
        self.server.front("999", discord_descriptor(2000, ["send", "edit", "typing"]))
        self.own = ChatOwnership(self.server, keys, self._send, say=self._say, coordinator_up=self._coordinator_up,
                                 home=home, buffer=buffer, dead_letter=dead_letter, clock=lambda: self.clock,
                                 wall_ms=lambda: self.wall_ms, **options)

    async def _send(self, _link, frame):
        self.sent.append(frame["action"])
        return dict(self.platform_result, message_id=f"m{len(self.sent)}")

    async def _say(self, event, line):
        self.said.append((event["source"]["chat_id"], line))
        return self.says

    async def _coordinator_up(self):
        if self.coordinator is None:
            raise ConnectionRefusedError("no route to the coordinator")
        return self.coordinator

    def grant(self, session_id, host, epoch, expires_in_ms=60_000, key_id=KEY_ID, key=KEY):
        return wire.sign_grant({"session_id": session_id, "host": host, "epoch": epoch,
                                "expires_at_ms": self.wall_ms + expires_in_ms, "coordinator_epoch": 1,
                                "held_until_ms": 0, "hold_reason": ""}, key_id, key)

    async def message(self, number, chat_id="13", session_key="1", **more):
        """One message from the platform, as the inbound adapter hands it over."""
        await self.own.take(SimpleNamespace(session_key=session_key, wire={
            "text": f"message {number}", "message_type": "text", "message_id": str(number),
            "source": {"platform": "discord", "chat_id": chat_id, "scope_id": "1"}}, **more))


class Host:
    """A session host on a raw socket."""

    def __init__(self, host_id, http, ws, seal):
        self.id, self._http, self._ws, self._seal = host_id, http, ws, seal
        self.inbound, self.described, self.idle_acked, self._results, self._calls = [], False, False, {}, 0
        self._reader = asyncio.ensure_future(self._read())

    @classmethod
    async def dial(cls, rig, host_id):
        http = aiohttp.ClientSession()
        ws = await http.ws_connect(f"{rig.server.public_url}/relay",
                                   headers={"Authorization": f"Bearer {make_upgrade_token(host_id, SECRET)}"})
        host = cls(host_id, http, ws, await proven(ws, host_id))
        await host._write({"type": "hello", "platform": "discord", "botId": "999"})
        await async_wait_until(lambda: host.described, what="the descriptor")
        return host

    async def _write(self, frame):
        await self._ws.send_str(self._seal.seal(json.dumps(frame)) + "\n")

    async def _read(self):
        async for message in self._ws:
            for frame in map(json.loads, map(self._seal.open, filter(str.strip, message.data.split("\n")))):
                if frame["type"] == "inbound":
                    self.inbound.append((frame["event"]["message_id"], frame["bufferId"]))
                elif frame["type"] == "outbound_result":
                    self._results.pop(frame["requestId"]).set_result(frame["result"])
                self.described |= frame["type"] == "descriptor"
                self.idle_acked |= frame["type"] == "going_idle_ack"

    async def call(self, **action):
        """One outbound action, and the holder's result. Frames the holder wrote before the result are in."""
        self._calls += 1
        request_id = f"{self.id}-{self._calls}"
        answer = self._results[request_id] = asyncio.get_running_loop().create_future()
        await self._write({"type": "outbound", "requestId": request_id, "action": action, "platform": "discord",
                           "botId": "999"})
        return await asyncio.wait_for(answer, 10)

    async def hold(self, *grants, chat=CHAT, release=()):
        result = await self.call(op="fabric_hold", holds=[{"grant": grant, "chat": chat} for grant in grants],
                                 release=list(release))
        return result["held"]

    async def say(self, session_id, epoch, content="the reply", op="send", row="row-1", part=0):
        return await self.call(op=op, chat_id="13", content=content, frame_header={
            "v": 1, "session_id": session_id, "epoch": epoch, "key": wire.frame_key(session_id, row, part)})

    async def ack(self, *buffer_ids):
        """Acknowledge, then wait until the holder has read it and everything it wrote before is in."""
        for buffer_id in buffer_ids:
            await self._write({"type": "inbound_ack", "bufferId": buffer_id})
        await self.call(op="fabric_hold")

    async def failed(self, buffer_id, error):
        """Say that the offer of *buffer_id* failed, then wait until the holder has read it."""
        await self._write({"type": "inbound_failed", "bufferId": buffer_id, "error": error})
        await self.call(op="fabric_hold")

    def messages(self):
        return [message_id for message_id, _ in self.inbound]

    async def close(self):
        await self._ws.close()
        await self._http.close()
        await asyncio.gather(self._reader, return_exceptions=True)


@pytest_asyncio.fixture
async def rig():
    made = Rig()
    await made.server.start("127.0.0.1", 0)
    yield made
    await made.server.stop()


@pytest_asyncio.fixture
async def dial_home():
    """A holder whose home is A, and how to dial it."""
    made, hosts = Rig(home=A), []
    await made.server.start("127.0.0.1", 0)

    async def dial_one(host_id):
        hosts.append(await Host.dial(made, host_id))
        return hosts[-1]
    yield made, dial_one
    for host in hosts:
        await host.close()
    await made.server.stop()


@pytest_asyncio.fixture
async def dial(rig):
    hosts = []

    async def dial_one(host_id):
        hosts.append(await Host.dial(rig, host_id))
        return hosts[-1]
    yield dial_one
    for host in hosts:
        await host.close()


# ---- the epoch check on outbound frames -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_frame_with_an_old_epoch_is_refused_and_logged(rig, dial, caplog):
    a, b = await dial(A), await dial(B)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert (await a.say("s1", 1))["success"]
    assert rig.sent == [{"op": "send", "chat_id": "13", "content": "the reply"}]  # the header stays at the holder

    assert await b.hold(rig.grant("s1", B, 2)) == {"s1": ""}
    with caplog.at_level(logging.WARNING, logger="fabric.connector.ownership"):
        refused = await a.say("s1", 1, "said by the stale computer", part=1)
    assert (refused["success"], refused["code"]) == (False, FENCED)
    assert refused["error"] == "stale epoch 1: the session is held at epoch 2"
    assert f"send frame from {A} refused: stale epoch 1" in caplog.text
    assert "said by the stale computer" not in caplog.text
    assert len(rig.sent) == 1
    assert (await a.hold(rig.grant("s1", A, 1)))["s1"] == "moved: the session is held at epoch 2"

    assert (await b.say("s1", 2, part=2))["success"]
    assert [action["content"] for action in rig.sent] == ["the reply", "the reply"]


@pytest.mark.asyncio
async def test_only_the_computer_whose_grant_was_shown_may_speak(rig, dial):
    a, b = await dial(A), await dial(B)
    await a.hold(rig.grant("s1", A, 1))
    refusals = [
        await a.call(op="send", chat_id="13", content="no header"),
        await a.say("s1", 2),            # an epoch no grant showed
        await a.say("s-unknown", 1),     # a session that showed no grant
        await b.say("s1", 1),            # the right epoch from another computer
        await a.call(op="edit", chat_id="13", message_id="m1", content="x", frame_header={"epoch": 1}),
    ]
    assert [(r["success"], r["code"]) for r in refusals] == [(False, FENCED)] * 5
    assert rig.sent == []
    assert (await a.call(op="get_chat_info", chat_id="13"))["success"]  # a read needs no header


@pytest.mark.asyncio
async def test_a_grant_that_is_forged_for_another_computer_or_run_out_takes_nothing(rig, dial):
    a = await dial(A)
    forged = dict(rig.grant("s1", A, 1), epoch=9)
    assert (await a.hold(forged))["s1"] == "grant refused: signature: does not match"
    assert (await a.hold(rig.grant("s1", B, 1)))["s1"] == f"the grant is for {B}"
    old = rig.grant("s2", A, 1, expires_in_ms=-wire.CALL_FRESH_MS - 1)
    assert (await a.hold(old))["s2"] == "the grant ran out: renew it first"
    assert rig.own.owner(("discord", "1", "13")) is None

    kept = rig.grant("s3", A, 1)
    assert await a.hold(kept) == {"s3": ""}
    rig.wall_ms += 10 * 60_000  # frozen: the computer that holds the session keeps showing the grant it has
    assert await a.hold(kept) == {"s3": ""}


# ---- one chat, one host ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_claimed_chat_goes_only_to_its_host_and_a_second_claim_is_refused(rig, dial):
    a, b = await dial(A), await dial(B)
    first = rig.grant("s1", A, 1)
    assert await a.hold(first) == {"s1": ""}
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": f"the chat is {A}'s"}
    assert await b.hold(rig.grant("s3", B, 1), chat={"scope_id": "1", "chat_id": "14"}) == {"s3": ""}

    await rig.message(1)
    await rig.message(2, chat_id="14")
    await async_wait_until(lambda: a.inbound and b.inbound, what="both deliveries")
    await a.ack(a.inbound[0][1])
    await b.ack()
    assert (a.messages(), b.messages()) == (["1"], ["2"])

    assert await a.hold(rig.grant("s9", A, 1)) == {"s9": ""}  # the same computer's next session in the chat
    await a.hold(release=[rig.grant("s9", A, 1)])
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": ""}  # released: the chat is free
    await rig.message(3)
    await async_wait_until(lambda: len(b.inbound) == 2, what="the released chat's message")
    await a.ack()
    assert (a.messages(), b.messages()) == (["1"], ["2", "3"])


@pytest.mark.asyncio
async def test_two_users_sessions_in_one_channel_can_be_on_two_computers(rig, dial):
    a, b = await dial(A), await dial(B)
    for host, session_id, user in ((a, "s1", "42"), (b, "s2", "43")):
        key = f"agent:main:discord:group:13:{user}"
        assert await host.hold(rig.grant(session_id, host.id, 1), chat={"scope_id": key, "chat_id": "13"}) == {
            session_id: ""}
    await rig.message(1, session_key="agent:main:discord:group:13:42")
    await rig.message(2, session_key="agent:main:discord:group:13:43")
    await async_wait_until(lambda: a.inbound and b.inbound, what="both deliveries")
    assert (a.messages(), b.messages()) == (["1"], ["2"])


@pytest.mark.asyncio
async def test_a_computer_the_holder_has_not_heard_for_45_s_no_longer_keeps_its_chat_from_another(rig, dial):
    """5212bda54c18 (card t_e9af36c8): a computer that went down never releases, and after /new the chat's next
    session, on another computer, was refused for good."""
    a, b = await dial(A), await dial(B)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    rig.clock += 44
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": f"the chat is {A}'s"}
    rig.clock += 1                          # a session whose holder is silent for 30 s has stopped itself by now
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": ""}
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": f"the chat is {B}'s"}     # back, and the chat has gone
    await rig.message(1)
    await async_wait_until(lambda: b.inbound, what="the chat's message at its new computer")
    assert a.inbound == []


@pytest.mark.asyncio
async def test_a_computer_that_lost_its_chat_to_another_cannot_speak_until_it_holds_a_chat_again(rig, dial):
    """cbbc07cf5ac3: the silent computer's session kept its host and epoch, so a late frame of it still went out
    into the chat the other computer now holds."""
    a, b = await dial(A), await dial(B)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert (await a.say("s1", 1, row="before"))["success"]
    rig.clock += 45
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": ""}
    late = await a.say("s1", 1, row="late")
    assert not late["success"] and late["code"] == "fenced" and len(rig.sent) == 1
    assert await a.hold(rig.grant("s1", A, 1), chat=None) == {"s1": ""}    # a hold that names no chat gives none back
    assert not (await a.say("s1", 1, row="late"))["success"]
    assert (await b.say("s2", 1))["success"]
    rig.clock += 45                                                         # B goes silent in turn: A takes it back
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert (await a.say("s1", 1, row="again"))["success"]


@pytest.mark.asyncio
async def test_a_newer_grant_that_names_no_chat_does_not_let_the_computer_that_lost_its_chat_speak(rig, dial):
    """6f636c3341a5: a hold of the session under a newer epoch, or from another computer, dropped the mark while
    the other computer's session still held the chat."""
    a, b = await dial(A), await dial(B)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    rig.clock += 45
    assert await b.hold(rig.grant("s2", B, 1)) == {"s2": ""}               # B takes the chat A went silent in
    assert await a.hold(rig.grant("s1", A, 2), chat=None) == {"s1": ""}    # A's session, a newer grant, no chat
    late = await a.say("s1", 2, row="late")
    assert not late["success"] and late["code"] == "fenced" and rig.sent == []
    assert await b.hold(rig.grant("s1", B, 3), chat=None) == {"s1": ""}    # the session moves, still in no chat
    assert not (await b.say("s1", 3, row="late"))["success"] and rig.sent == []
    rig.clock += 45
    assert await a.hold(rig.grant("s1", A, 4)) == {"s1": ""}               # it gets a chat again: it may speak
    assert (await a.say("s1", 4, row="again"))["success"]


@pytest.mark.asyncio
async def test_a_session_whose_chat_went_to_another_on_the_same_computer_cannot_speak_into_it(rig, dial):
    """28589b4cb4f5; model `same-computer-taker-unmarked` (card t_f608c341): only a taker on another computer
    marked the session that lost the chat, so after /new on one computer the earlier session's late frame went out,
    also once the newer session had released."""
    a = await dial(A)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert await a.hold(rig.grant("s1", A, 1), rig.grant("s2", A, 1)) == {"s1": "", "s2": ""}   # s2 takes the chat
    late = await a.say("s1", 1, row="late")
    assert not late["success"] and late["code"] == "fenced" and rig.sent == []
    assert await a.hold(rig.grant("s1", A, 1), chat=None, release=[rig.grant("s2", A, 1)]) == {"s1": ""}
    assert not (await a.say("s1", 1, row="late"))["success"] and rig.sent == []     # the chat is nobody's now


@pytest.mark.asyncio
async def test_a_release_does_not_let_the_session_speak_again_or_an_older_grant_return(rig, dial):
    """6a6c92e24d35; models `release-clears-fence` and `release-forgets-epoch`: a release dropped the session's
    record, and with it the mark and the epoch, so a hold that named no chat let it speak and a grant below the
    one it released was taken."""
    a, b = await dial(A), await dial(B)
    assert await a.hold(rig.grant("s1", A, 2)) == {"s1": ""}
    assert await a.hold(release=[rig.grant("s1", A, 2)]) == {}
    assert await a.hold(rig.grant("s1", A, 2), chat=None) == {"s1": ""}             # held again, in no chat
    assert not (await a.say("s1", 2, row="late"))["success"] and rig.sent == []
    assert await a.hold(release=[rig.grant("s1", A, 2)]) == {}
    assert "moved" in (await b.hold(rig.grant("s1", B, 1)))["s1"]                   # below what it released at
    assert await b.hold(rig.grant("s1", B, 3)) == {"s1": ""}                        # it gets the chat: it may speak
    assert (await b.say("s1", 3))["success"]


# ---- the buffer and its acknowledgements ----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_host_that_reconnects_gets_exactly_the_unacknowledged_tail_in_order(rig, dial):
    a = await dial(A)
    await a.hold(rig.grant("s1", A, 1))
    for number in (1, 2, 3):
        await rig.message(number)
    await async_wait_until(lambda: len(a.inbound) == 3, what="three live deliveries")
    await a.ack(a.inbound[0][1])
    await a.close()                       # it dies with 2 and 3 unacknowledged
    await async_wait_until(lambda: rig.server.link_for(A) is None, what="the link to go")
    await rig.message(4)                  # arrives while it is away

    again = await dial(A)
    await async_wait_until(lambda: len(again.inbound) == 3, what="the tail")
    await again.ack(*(buffer_id for _, buffer_id in again.inbound))
    assert again.messages() == ["2", "3", "4"]
    assert [buffer_id for _, buffer_id in again.inbound] == [buffer_id for _, buffer_id in a.inbound[1:]] + ["4"]
    await again.close()
    await async_wait_until(lambda: rig.server.link_for(A) is None, what="the link to go")

    third = await dial(A)
    await third.hold(rig.grant("s1", A, 1))
    await rig.message(5)
    await async_wait_until(lambda: third.inbound, what="the live delivery")
    await third.ack()
    assert third.messages() == ["5"]      # nothing acknowledged was sent again


@pytest.mark.asyncio
async def test_a_host_that_went_idle_gets_what_came_meanwhile_when_it_dials_again(rig, dial):
    a = await dial(A)
    await a.hold(rig.grant("s1", A, 1))
    await a._write({"type": "going_idle"})
    await async_wait_until(lambda: a.idle_acked, what="the idle ack")
    await rig.message(1)
    await a.ack()
    assert a.messages() == []             # buffered, not written to the link it is leaving
    await a.close()
    again = await dial(A)
    await async_wait_until(lambda: again.inbound, what="the buffered message")
    assert again.messages() == ["1"]


@pytest.mark.asyncio
async def test_the_unacknowledged_tail_follows_the_chat_to_its_new_host(rig, dial, caplog):
    a, b = await dial(A), await dial(B)
    await a.hold(rig.grant("s1", A, 1))
    await rig.message(1)
    await async_wait_until(lambda: a.inbound, what="the delivery to the first host")

    await b.hold(rig.grant("s1", B, 2))
    await async_wait_until(lambda: b.inbound, what="the tail on the new host")
    assert b.inbound == a.inbound
    await a.ack(a.inbound[0][1])     # the old host's late ack is not the chat's host's
    assert rig.own.buffer.get(a.inbound[0][1]) is not None
    assert "which is not its chat's" in caplog.text
    await b.ack(b.inbound[0][1])
    assert rig.own.buffer.get(b.inbound[0][1]) is None


@pytest.mark.asyncio
async def test_an_event_too_large_for_one_frame_is_dropped_and_what_follows_it_still_arrives(rig, dial, caplog):
    a = await dial(A)
    await a.hold(rig.grant("s1", A, 1))
    with caplog.at_level(logging.ERROR, logger="fabric.connector.ownership"):
        await rig.own.take(SimpleNamespace(session_key="1", wire={
            "text": "x" * (MAX_FRAME_BYTES + 1), "message_type": "text", "message_id": "1",
            "source": {"platform": "discord", "chat_id": "13", "scope_id": "1"}}))
        await rig.message(2)
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}   # the hold is still answered
    assert a.messages() == ["2"]
    assert rig.own.buffer.unacked({("discord", "1", "13")})[0].event["message_id"] == "2"
    assert "dropped" in caplog.text
    assert rig.said == [("13", TOO_LARGE_LINE)]


# ---- the home gateway, and what outlives the holder -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_home_gets_and_answers_every_chat_no_other_computer_holds(dial_home):
    rig, dial = dial_home
    home, b = await dial(A), await dial(B)
    await rig.message(1)
    await async_wait_until(lambda: home.messages() == ["1"], what="the home has the message")
    assert (await home.call(op="send", chat_id="13", content="no header"))["success"]
    assert (await b.call(op="send", chat_id="13", content="not the home"))["code"] == FENCED

    await b.hold(rig.grant("s1", B, 1))
    await rig.message(2)
    await async_wait_until(lambda: b.messages() == ["1", "2"], what="the new holder of the chat has its messages")
    assert (await home.call(op="send", chat_id="13", content="too late"))["code"] == FENCED
    assert (await home.call(op="send", chat_id="12", content="x", metadata={"thread_id": "13"}))["code"] == FENCED
    assert (await home.call(op="send", chat_id="14", content="another chat"))["success"]
    assert [sent["content"] for sent in rig.sent] == ["no header", "another chat"]


@pytest.mark.asyncio
async def test_a_chat_that_goes_to_another_computer_during_a_write_takes_the_rest_with_it(dial_home, monkeypatch):
    rig, dial = dial_home
    b = await dial(B)
    await rig.message(1)
    await rig.message(2)                  # both wait for the home
    deliver, written = rig.server.deliver, []

    async def slow(host, event, buffer_id):
        written.append((host, event["message_id"]))
        if len(written) == 1:
            await b.hold(rig.grant("s1", B, 1))
        return await deliver(host, event, buffer_id)
    monkeypatch.setattr(rig.server, "deliver", slow)
    home = await dial(A)
    await async_wait_until(lambda: b.messages() == ["1", "2"], what="the chat's new computer has both")
    await home.call(op="get_chat_info", chat_id="13")
    assert (home.messages(), [message for host, message in written if host == A]) == (["1"], ["1"])


async def offer_fails(rig, *failing, ack=(), error="OperationalError: database is locked"):
    """One link of the home A: it is written what waits, acknowledges *ack*, says of *failing* that their offer
    failed, and goes."""
    host = await Host.dial(rig, A)
    waiting = len(rig.own.buffer.unacked(rig.own.buffer.chats()))
    await async_wait_until(lambda: len(host.inbound) == waiting, what="what waits, on this link")
    await host.ack(*ack)
    for buffer_id in failing:
        await host.failed(buffer_id, error)
    await host.close()


@pytest.mark.asyncio
async def test_a_message_its_host_cannot_take_is_set_down_after_five_failed_offers(tmp_path):
    """The 16:3x ruling, point 2: the holder counts the offers of a message its host said it could not take, in
    its file. At the fifth, ten minutes after the first and with other messages taken meanwhile, the message goes
    to the dead-letter sink and is offered no more; nobody acknowledged it. The chat's later messages overtake it.
    A link that ends with no word of a message is no failed offer."""
    path, set_down = tmp_path / "holder.db", []

    async def holder(wall_ms=NOW_MS):
        rig = Rig(home=A, buffer=Buffer(path=path), dead_letter=set_down.append)
        rig.wall_ms = wall_ms
        await rig.server.start("127.0.0.1", 0)
        return rig

    rig = await holder()
    await rig.message(1)
    for _link in range(MAX_OFFERS + 1):                        # a host that restarts, and says nothing of it
        host = await Host.dial(rig, A)
        await async_wait_until(lambda: host.messages() == ["1"], what="the message, on every link")
        await host.close()
    assert (set_down, rig.own.buffer.get("1").tries) == ([], ())

    for offer in range(1, MAX_OFFERS):
        host = await Host.dial(rig, A)
        await async_wait_until(lambda: host.messages()[:1] == ["1"], what="the message again")
        await rig.message(1 + offer)                           # a later message of the chat is not held back
        await async_wait_until(lambda: len(host.inbound) == 2, what="the later message")
        await host.ack(host.inbound[1][1])
        await host.failed("1", f"RuntimeError: try {offer}")
        stranger = await Host.dial(rig, B)
        await stranger.failed("1", "not its chat's computer")  # counts for nothing
        await stranger.close()
        await host.close()
        rig.wall_ms += int(SET_DOWN_SPAN_S * 1000) // (MAX_OFFERS - 1)
        if offer == 2:                                         # the count outlives the holder
            await rig.server.stop()
            rig = await holder(rig.wall_ms)
    assert (set_down, len(rig.own.buffer.get("1").tries)) == ([], MAX_OFFERS - 1)

    host = await Host.dial(rig, A)
    await async_wait_until(lambda: host.messages() == ["1"], what="the fifth offer")
    await host.failed("1", "RuntimeError: try 5")
    entry, = set_down
    assert (entry.buffer_id, entry.event["text"]) == ("1", "message 1")
    assert [one["error"] for one in entry.tries] == [f"RuntimeError: try {offer}" for offer in range(1, 6)]
    assert rig.own.buffer.unacked(rig.own.buffer.chats()) == []
    await host.close()
    host = await Host.dial(rig, A)                             # offered no more, also after a restart
    await rig.message(9)
    await async_wait_until(lambda: host.messages() == ["9"], what="the next message alone")
    await host.close()
    await rig.server.stop()
    assert Buffer(path=path).unacked({("discord", "1", "13")})[0].event["text"] == "message 9"


@pytest.mark.asyncio
async def test_one_outage_sets_nothing_down_however_many_links_it_drops(tmp_path):
    """The fifth reader's H2: a store that fails at once for ten seconds while the link drops six times gave every
    waiting message five failed offers. Five failures close together are one outage's, and so are five over any
    time in which the host took nothing: the messages stay held. The one that still fails when the others are
    taken is set down, and it alone."""
    set_down = []
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=set_down.append)
    await rig.server.start("127.0.0.1", 0)
    for number in (1, 2, 3):
        await rig.message(number)
    for _drop in range(MAX_OFFERS + 1):
        await offer_fails(rig, "1", "2", "3")
        rig.wall_ms += 1000
    held = rig.own.buffer.unacked(rig.own.buffer.chats())
    assert (set_down, [len(entry.tries) for entry in held]) == ([], [MAX_OFFERS] * 3)   # the first and the latest

    rig.wall_ms += int(SET_DOWN_SPAN_S * 1000)                 # an outage of ten minutes: its host took nothing
    await offer_fails(rig, "1", "2", "3")
    assert (set_down, len(rig.own.buffer.unacked(rig.own.buffer.chats()))) == ([], 3)

    await offer_fails(rig, "1", ack=("2", "3"))                # the store is back, and message 1 still fails
    assert [entry.buffer_id for entry in set_down] == ["1"]
    assert rig.own.buffer.unacked(rig.own.buffer.chats()) == []
    await rig.server.stop()


@pytest.mark.asyncio
async def test_five_failures_close_together_set_nothing_down_though_the_host_takes_others(tmp_path):
    """The other half of the rule: a host that restarts six times in six seconds on one message, and takes the
    others, has not shown that the message fails every time. Ten minutes after its first failure it has."""
    set_down = []
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=set_down.append)
    await rig.server.start("127.0.0.1", 0)
    await rig.message(1)
    for drop in range(MAX_OFFERS + 1):
        await rig.message(2 + drop)
        await offer_fails(rig, "1", ack=(str(2 + drop),))
        rig.wall_ms += 1000
    assert (set_down, len(rig.own.buffer.get("1").tries)) == ([], MAX_OFFERS)
    rig.wall_ms += int(SET_DOWN_SPAN_S * 1000)
    await offer_fails(rig, "1")
    assert [entry.buffer_id for entry in set_down] == ["1"]
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_failed_offer_counts_once_and_only_on_the_link_it_was_made_on(tmp_path):
    """The fifth reader's H1: a report says nothing of an offer but the one made on its own link. Said again, it
    is the same failure; said of a message this link was not written, it is of an offer on a link that went."""
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=lambda _entry: None)
    await rig.server.start("127.0.0.1", 0)
    await rig.message(1)
    host = await Host.dial(rig, A)
    await async_wait_until(lambda: host.messages() == ["1"], what="the offer")
    for _again in range(MAX_OFFERS + 1):
        await host.failed("1", "RuntimeError: the one offer")
    assert len(rig.own.buffer.get("1").tries) == 1

    await host._write({"type": "going_idle"})                  # what comes now waits for this host's next link
    await async_wait_until(lambda: host.idle_acked, what="the idle acknowledgement")
    await rig.message(2)
    await host.failed("2", "RuntimeError: of an offer on a link that went")
    assert (host.messages(), rig.own.buffer.get("2").tries) == (["1"], ())
    await host.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_set_down_stays(tmp_path):
    """A dead-letter line that is not written leaves the message in the buffer: its next failed offer tries again."""
    refusing, set_down = [OSError("disk full")], []

    def sink(entry):
        if refusing:
            raise refusing.pop()
        set_down.append(entry.buffer_id)
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=sink)
    await rig.server.start("127.0.0.1", 0)
    await rig.message(1)
    await rig.message(2)
    await offer_fails(rig, "1", ack=("2",))
    for _offer in range(1, MAX_OFFERS):
        rig.wall_ms += int(SET_DOWN_SPAN_S * 1000) // (MAX_OFFERS - 1)
        await offer_fails(rig, "1")
    assert (set_down, refusing, rig.own.buffer.get("1") is not None) == ([], [], True)
    await offer_fails(rig, "1")
    assert (set_down, rig.own.buffer.get("1")) == (["1"], None)
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_holder_that_restarts_keeps_a_held_chat_for_the_computer_that_held_it(tmp_path):
    """Prism ea12c2c5de1b: the home is back before the chat's computer, and the chat is not the home's."""
    async def started():
        rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"))
        await rig.server.start("127.0.0.1", 0)
        return rig
    rig = await started()
    b = await Host.dial(rig, B)
    assert await b.hold(rig.grant("s1", B, 1)) == {"s1": ""}
    assert await b.hold(rig.grant("s2", B, 1), chat={"scope_id": "1", "chat_id": "14"}) == {"s2": ""}
    assert await b.hold(chat=None, release=[rig.grant("s2", B, 1)]) == {}
    await b.close()
    await rig.server.stop()

    rig = await started()
    home = await Host.dial(rig, A)
    assert (await home.call(op="send", chat_id="13", content="no header"))["code"] == FENCED
    assert (await home.call(op="send", chat_id="14", content="released before the restart"))["success"]
    await rig.message(1)
    b = await Host.dial(rig, B)
    await async_wait_until(lambda: b.messages() == ["1"], what="the chat's computer has its message")
    assert (await b.say("s1", 1))["success"]            # under the grant it showed the holder before this one
    assert "the chat is msa2-4's" in (await home.hold(rig.grant("s9", A, 1)))["s9"]
    assert (home.messages(), [sent["content"] for sent in rig.sent]) == (
        [], ["released before the restart", "the reply"])
    for host in (home, b):
        await host.close()
    await rig.server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [{"fleet-2": b"n" * 32}, {KEY_ID: b"n" * 32, "fleet-2": b"n" * 32}],
                         ids=["key-removed", "key-replaced"])
async def test_a_hold_kept_over_a_restart_is_worth_nothing_once_its_key_is_gone(tmp_path, keys):
    """Prism f67f6f8bf209: the holder restarts with a keyring that no longer accepts the grant a session showed,
    and its computer can still dial. The chat stays kept from the home, and that computer gets no message and sends
    no frame until it shows a grant the keyring accepts. Nor does its ACK take a message it was never given off
    the holder's hands (Prism 26c600d8f1e8)."""
    async def started(keys):
        rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), keys=keys)
        await rig.server.start("127.0.0.1", 0)
        return rig
    rig = await started(KEYS)
    b = await Host.dial(rig, B)
    assert await b.hold(rig.grant("s1", B, 1)) == {"s1": ""}
    await b.close()
    await rig.server.stop()

    rig = await started(keys)
    await rig.message(1)
    home, b = await Host.dial(rig, A), await Host.dial(rig, B)
    assert (await b.say("s1", 1))["code"] == FENCED
    await b.ack(*(entry.buffer_id for entry in rig.own.buffer.unacked(rig.own.buffer.chats())))
    assert await b.hold(rig.grant("s1", B, 1)) != {"s1": ""}     # the old grant is no grant here
    assert (await b.say("s1", 1))["code"] == FENCED
    assert (await home.call(op="send", chat_id="13", content="no header"))["code"] == FENCED
    assert (b.messages(), home.messages(), rig.sent) == ([], [], [])
    assert await b.hold(rig.grant("s1", B, 1, key_id="fleet-2", key=b"n" * 32)) == {"s1": ""}
    await async_wait_until(lambda: b.messages() == ["1"], what="the chat's computer has its message")
    assert (await b.say("s1", 1))["success"]
    for host in (home, b):
        await host.close()
    await rig.server.stop()

    rig = await started(keys)                                    # and the grant kept now is the one that verifies
    b = await Host.dial(rig, B)
    assert (await b.say("s1", 1, row="row-2"))["success"]
    await b.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_takeover_the_file_did_not_take_whole_leaves_the_chat_with_the_session_that_had_it(tmp_path):
    """Prism 9c80768e23af and 90d2c22a0ec9: the file gets a takeover's two rows together or neither, and a
    write that fails changes nothing in memory, so the chat is never left with no session over a restart."""
    path = tmp_path / "holder.db"

    async def started():
        rig = Rig(home=A, buffer=Buffer(path=path))
        await rig.server.start("127.0.0.1", 0)
        return rig
    rig = await started()
    b = await Host.dial(rig, B)
    assert await b.hold(rig.grant("s1", B, 1)) == {"s1": ""}
    file = sqlite3.connect(path)
    with file:  # the file takes the first row of what comes next and fails on the second
        file.execute("CREATE TRIGGER full BEFORE INSERT ON held WHEN NEW.session_id = 's3' "
                     "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        file.execute("CREATE TRIGGER stuck BEFORE INSERT ON held WHEN NEW.host IS NULL "
                     "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    takeover = {"op": "fabric_hold", "holds": [{"grant": rig.grant("s3", B, 1), "chat": CHAT}]}
    # The reader's F2: the hold the file refused gets no answer, and the one after it in the same call is heard.
    takeover["holds"].append({"grant": rig.grant("s2", B, 1), "chat": {"scope_id": "1", "chat_id": "14"}})
    assert (await b.call(**takeover))["held"] == {"s2": ""}
    assert rig.own.owner(("discord", "1", "13")) == B and (await b.say("s1", 1))["success"]
    assert rig.own.owner(("discord", "1", "14")) == B
    released = await b.call(op="fabric_hold", release=[rig.grant("s1", B, 1)],
                            holds=[{"grant": rig.grant("s2", B, 1), "chat": None}])
    assert released["held"] == {"s2": ""}
    assert rig.own.owner(("discord", "1", "13")) == B
    await b.close()
    await rig.server.stop()

    rig = await started()
    home = await Host.dial(rig, A)
    assert (await home.call(op="send", chat_id="13", content="no header"))["code"] == FENCED
    await rig.message(1)
    with file:
        file.execute("DROP TRIGGER full")
    file.close()
    b = await Host.dial(rig, B)
    assert await b.hold(rig.grant("s3", B, 1)) == {"s3": ""}  # the same hold again is written this time
    await async_wait_until(lambda: b.messages() == ["1"], what="the chat's computer has its message")
    assert home.messages() == [] and sorted(row[0] for row in rig.own.buffer.held() if row[3]) == ["s2", "s3"]
    for host in (home, b):
        await host.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_holder_that_restarts_still_refuses_a_session_that_lost_its_chat_and_a_grant_below_a_release(
        tmp_path):
    """The checked model's two marks (FAST-1d, skill verify-session-placement) are in the holder's file: a
    restart between the loss of a chat and the session's next frame, or between a release at an epoch and a hold
    below it, must not reopen what they close."""
    async def stopped(rig, *hosts):
        for host in hosts:
            await host.close()
        await rig.server.stop()

    async def restarted(*before):
        if before:
            await stopped(*before)
        rig = Rig(buffer=Buffer(path=tmp_path / "holder.db"))
        await rig.server.start("127.0.0.1", 0)
        return rig, await Host.dial(rig, A), await Host.dial(rig, B)
    rig, a, b = await restarted()
    assert await a.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert await a.hold(rig.grant("s1", A, 1), rig.grant("s2", A, 1)) == {"s1": "", "s2": ""}   # s2 takes the chat
    assert await b.hold(rig.grant("s3", B, 2), chat={"scope_id": "1", "chat_id": "14"}) == {"s3": ""}
    assert await b.hold(release=[rig.grant("s3", B, 2)]) == {}

    rig, a, b = await restarted(rig, a, b)
    late = await a.say("s1", 1, row="late")             # still held at its epoch, and still without its chat
    assert not late["success"] and late["code"] == FENCED and rig.sent == []
    assert "moved" in (await a.hold(rig.grant("s3", A, 1), chat=None))["s3"]        # below what it released at
    assert await b.hold(rig.grant("s3", B, 2), chat=None) == {"s3": ""}             # held again, in no chat
    assert not (await b.say("s3", 2, row="late"))["success"] and rig.sent == []

    rig, a, b = await restarted(rig, a, b)                    # the mark of a session held again is in the file too
    assert not (await b.say("s3", 2, row="late"))["success"] and rig.sent == []
    assert await b.hold(rig.grant("s3", B, 2), chat={"scope_id": "1", "chat_id": "14"}) == {"s3": ""}
    assert (await b.say("s3", 2))["success"]            # only a chat of its own lifts it
    await stopped(rig, a, b)


@pytest.mark.asyncio
async def test_a_hold_that_leaves_its_chat_out_is_refused(rig, dial):
    a = await dial(A)
    held = await a.call(op="fabric_hold", holds=[{"grant": rig.grant("s1", A, 1)}])
    assert "name the session's chat" in held["held"]["s1"]
    assert rig.own.owner(("discord", "1", "13")) is None


def test_what_nobody_acknowledged_outlives_the_holder(tmp_path):
    chat, path = ("discord", "1", "13"), tmp_path / "holder.db"
    before = Buffer(path=path)
    before.ack(before.add(chat, {"text": "taken"}, ["1", "2"]).buffer_id)
    owed = before.add(chat, {"text": "owed"}, ["3"])
    before.note_file("abc", "/cache/notes.txt")

    after = Buffer(path=path)
    assert [(entry.buffer_id, entry.event) for entry in after.unacked({chat})] == [(owed.buffer_id, {"text": "owed"})]
    assert [after.has_taken(message_id) for message_id in ("1", "2", "3", "4")] == [True, True, True, False]
    assert (after.file("abc"), after.file("abd")) == ("/cache/notes.txt", None)
    assert after.add(chat, {"text": "new"}).buffer_id != owed.buffer_id
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_waiting_event_keeps_its_files_and_the_rest_is_forgotten_while_the_holder_runs(tmp_path, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("fabric.connector.buffer.time", SimpleNamespace(time=lambda: now[0]))
    note, buffer = tmp_path / "notes.txt", Buffer(path=tmp_path / "holder.db")
    note.touch()
    media_id = KeptShelf(buffer).put(note)
    KeptShelf(buffer).put(note)                      # named by no event
    chat = ("discord", "key", "13")
    waiting = buffer.add(chat, {"media_urls": [f"http://127.0.0.1/relay/media/{media_id}"]}, ["1"])

    now[0] += KEEP_S + 1
    assert KeptShelf(buffer).get(media_id) == note   # the holder stayed up
    buffer = Buffer(path=tmp_path / "holder.db")     # and after a restart
    assert KeptShelf(buffer).get(media_id) == note
    assert buffer._db.execute("SELECT count(*) FROM file").fetchone() == (1,)

    buffer.ack(waiting.buffer_id)
    buffer.add(chat, {"text": "the next message"}, ["2"])
    assert KeptShelf(buffer).get(media_id) is None
    assert (buffer.has_taken("1"), buffer.has_taken("2")) == (False, True)


@pytest.mark.platforms("posix")
def test_a_file_others_could_read_is_closed_to_them(tmp_path):
    path = tmp_path / "holder.db"
    path.touch()
    path.chmod(0o644)
    Buffer(path=path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_another_bot_in_the_same_home_gets_nothing_of_the_first(tmp_path):
    chat = ("discord", "", "13")
    open_buffer(tmp_path, "1").add(chat, {"text": "to the first bot"})
    assert open_buffer(tmp_path, "2").chats() == set()
    assert open_buffer(tmp_path, "1").chats() == {chat}


# ---- the key on outbound frames -------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_final_reply_sent_twice_with_one_key_appears_once(rig, dial):
    a, b = await dial(A), await dial(B)
    await a.hold(rig.grant("s1", A, 1))
    first = await a.say("s1", 1, "the final reply")
    await b.hold(rig.grant("s1", B, 2))   # the session continues on another computer, which sends the reply again
    again = await b.say("s1", 2, "the final reply")
    assert (again["success"], again["message_id"], again["repeat"]) == (True, first["message_id"], True)
    assert [action["content"] for action in rig.sent] == ["the final reply"]

    assert (await b.say("s1", 2, "its second part", part=1))["message_id"] == "m2"
    for text in ("edit 1", "edit 2"):     # an edit is not a new message: the key does not drop it
        assert "repeat" not in await b.say("s1", 2, text, op="edit")
    assert [action["content"] for action in rig.sent] == ["the final reply", "its second part", "edit 1", "edit 2"]


@pytest.mark.asyncio
async def test_a_send_the_platform_refused_may_be_sent_again(rig, dial):
    a = await dial(A)
    await a.hold(rig.grant("s1", A, 1))
    rig.platform_result = {"success": False, "error": "rate limited"}
    assert not (await a.say("s1", 1))["success"]
    rig.platform_result = {"success": True}
    assert "repeat" not in await a.say("s1", 1)
    assert len(rig.sent) == 2


# ---- the coordinator is unreachable ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_the_coordinator_unreachable_hosts_keep_what_they_have_and_a_new_chat_gets_one_line(rig, dial):
    a = await dial(A)
    grant = rig.grant("s1", A, 1)
    assert (await a.call(op="fabric_hold", holds=[{"grant": grant, "chat": CHAT}]))["word"] == "nothing"

    for answer in (False, None):          # the probe says no, or cannot ask
        rig.coordinator = answer
        assert not await rig.own.check_coordinator()
        held = await a.call(op="fabric_hold", holds=[{"grant": grant, "chat": CHAT}])
        assert (held["word"], held["held"]) == ("coordinator_unreachable", {"s1": ""})

    await rig.message(1)                  # a placed chat goes on
    await rig.message(2, chat_id="20")    # a chat with no session
    await rig.message(3, chat_id="20")
    await async_wait_until(lambda: a.inbound, what="the placed chat's message")
    assert a.messages() == ["1"]
    assert rig.said == [("20", COORDINATOR_DOWN_LINE)]
    assert COORDINATOR_DOWN_LINE == ("The coordinator is down. Conversations already running continue; "
                                     "this one waits.")

    rig.coordinator = True
    assert await rig.own.check_coordinator()
    assert (await a.call(op="fabric_hold", holds=[{"grant": grant, "chat": CHAT}]))["word"] == "nothing"
    await rig.message(4, chat_id="20")    # reachable again: the chat waits for its placement, with no line
    assert len(rig.said) == 1


# ---- the coordinator's question: how long since you last heard that computer ----------------------------------------

@pytest.mark.asyncio
async def test_the_holder_answers_how_long_since_it_heard_a_computer(rig, dial):
    async def ask(session_id, host, credential=None, call=QUIET_CALL):
        body = json.dumps({"v": 1, "session_id": session_id, "host": host}).encode()
        credential = credential or wire.sign_call(call, body, rig.wall_ms, KEY_ID, KEY)
        async with aiohttp.ClientSession() as http:
            async with http.post(rig.server.public_url + QUIET_PATH, data=body,
                                 headers={wire.CALL_HEADER: credential}) as answer:
                return answer.status, await answer.json()

    rig.clock += 50                       # never heard: counted from the holder's start
    assert await ask("s1", A) == (200, {"v": 1, "session_id": "s1", "host": A, "quiet_s": 50.0})
    a = await dial(A)
    await a.hold(rig.grant("s1", A, 1))
    assert (await ask("s1", A))[1]["quiet_s"] == 0.0
    rig.clock += 20
    assert (await ask("s1", A))[1]["quiet_s"] == 20.0
    await a.say("s1", 1)                  # a frame is heard as a hold is
    rig.clock += 44
    assert (await ask("s1", A))[1]["quiet_s"] == 44.0
    assert (await ask("s1", B))[1]["quiet_s"] == 114.0   # the computer asked about, not whoever spoke last
    await a.hold(rig.grant("s2", A, 1), chat=None)
    assert (await ask("s1", A))[1]["quiet_s"] == 44.0    # another session of that computer is not this one

    assert (await ask("s1", A, credential="forged 1 " + "0" * 64))[0] == 401
    assert (await ask("s1", A, call="push"))[0] == 401
    rig.wall_ms += wire.CALL_FRESH_MS + 1
    stale = wire.sign_call(QUIET_CALL, json.dumps({"v": 1, "session_id": "s1", "host": A}).encode(),
                           rig.wall_ms - wire.CALL_FRESH_MS - 1, KEY_ID, KEY)
    assert (await ask("s1", A, credential=stale))[0] == 401


# ---- the session host's side: the real relay adapter ----------------------------------------------------------------

@pytest_asyncio.fixture
async def relay_host(rig, monkeypatch):
    """A session host as the gateway makes it: the registered relay adapter, dialled from its environment."""
    for name, value in {"URL": rig.server.public_url, "PLATFORMS": "discord", "ID": A, "SECRET": SECRET,
                        "BOT_IDS": json.dumps({"discord": {"botId": "999"}})}.items():
        monkeypatch.setenv(f"GATEWAY_RELAY_{name}", value)
    assert register_relay_adapter(force=True)
    host = platform_registry.create_adapter("relay", PlatformConfig(enabled=True))
    host._transport._connect_timeout_s = 1
    host._transport._to_holder = True  # as platforms.discord.connection: holder makes it
    assert await host.connect()
    yield host
    await host.disconnect()


def link_for(host, rig, session_id, epoch=1):
    """The holder link the lease wiring gives the adapter: every frame is the session's, part after part."""
    parts = iter(range(1000))
    return holder_link(FABRIC_ON, lambda action: host._transport.send_outbound(action, platform="discord"),
                       lambda _action: (session_id, epoch, "row-1", next(parts)), clock=lambda: rig.clock)


@pytest.mark.asyncio
async def test_a_computer_that_keeps_answering_through_its_holder_keeps_its_chat(rig, relay_host, dial):
    """The model check's path (skill verify-session-lease, LiveVoiceKept), step for step on the code: the
    coordinator is cut off from the computer and from the holder for longer than the 75 s, then the cut heals."""
    grant, stops, coordinator = rig.grant("s1", A, 1), [], {"up": True}

    def post(path, body):
        if not coordinator["up"]:
            raise ConnectionRefusedError("no route to the coordinator")
        return {"v": 1, "coordinator_epoch": 1, "answers": [
            {"session_id": shown["session_id"], "result": "renewed", "grant": shown} for shown in body["grants"]]}

    relay_host.holder_link = link = link_for(relay_host, rig, "s1")
    lease = LeaseClient(A, post, clock=lambda: rig.clock, holder_word=link.word,
                        on_stop=lambda session_id, reason: stops.append(reason))
    lease.adopt(grant, rig.clock)
    assert (await link.hold([{"grant": grant, "chat": CHAT}]))["held"] == {"s1": ""}
    assert link.word("s1") is HolderWord.NOTHING

    coordinator["up"] = rig.coordinator = False      # Links: hc and ch go down, hh stays up
    for _tick in range(6):                           # 90 s: past the 45 s stop and the 75 s grant
        rig.clock += 15
        await rig.own.check_coordinator()
        lease.confirm({"s1": None})
        lease.renew_once()                           # Call: no answer from the coordinator
        await link.hold([{"grant": grant, "chat": CHAT}])
        assert link.word("s1") is HolderWord.COORDINATOR_UNREACHABLE
        assert lease.may_work("s1")                  # frozen: it keeps what it has
        assert (await relay_host.send("13", "still answering")).success
        assert rig.own.quiet_s("s1", A) < 45         # what the holder answers the coordinator: no grant elsewhere
    assert (stops, len(rig.sent)) == ([], 6)

    coordinator["up"] = rig.coordinator = True       # the cut heals; the coordinator asks before it grants
    await rig.own.check_coordinator()
    assert rig.own.quiet_s("s1", A) < 45
    lease.renew_once()
    await link.hold([{"grant": grant, "chat": CHAT}])
    assert (link.word("s1"), lease.sessions()["s1"]["frozen"], lease.may_work("s1")) == (
        HolderWord.NOTHING, False, True)

    # The other way round: the computer falls silent. The holder's answer then lets the chat go, and a frame the
    # old computer sends after the new grant is refused.
    rig.clock += 45
    assert rig.own.quiet_s("s1", A) >= 45
    assert link.word("s1") is HolderWord.LOST        # 30 s without the holder: the session stops and releases
    b = await dial(B)
    await b.hold(rig.grant("s1", B, 2))
    late = await relay_host.send("13", "from the computer that lost the chat")
    assert (late.success, late.error) == (False, "stale epoch 1: the session is held at epoch 2")
    assert len(rig.sent) == 6


@pytest.mark.asyncio
async def test_a_session_in_no_chat_is_not_told_to_keep_what_it_has_and_stops_at_45_s(rig, relay_host):
    """The coordinator asks the holder only before it takes a session that is in a chat; a session in no chat it
    gives to another computer after the 75 s alone. So "coordinator unreachable" must not keep that one working."""
    grants, stops = {"chat": rig.grant("chat", A, 1), "none": rig.grant("none", A, 1),
                     "refused": rig.grant("refused", B, 1)}, []

    def post(path, body):
        raise ConnectionRefusedError("no route to the coordinator")

    relay_host.holder_link = link = link_for(relay_host, rig, "chat")
    lease = LeaseClient(A, post, clock=lambda: rig.clock, holder_word=link.word,
                        on_stop=lambda session_id, reason: stops.append((session_id, reason)))
    lease.adopt(grants["chat"], rig.clock)
    lease.adopt(grants["none"], rig.clock)
    holds = [{"grant": grants["chat"], "chat": CHAT}, {"grant": grants["none"], "chat": None},
             {"grant": grants["refused"], "chat": {"scope_id": "1", "chat_id": "20"}}]

    rig.coordinator = False                          # the computer and the holder are both cut from the coordinator
    for _tick in range(3):
        rig.clock += 15
        await rig.own.check_coordinator()
        lease.confirm({"chat": None, "none": None})
        lease.renew_once()
        held = await link.hold(holds)
        assert (held["word"], held["held"]["chat"], held["held"]["none"]) == ("coordinator_unreachable", "", "")
        lease.tick()
    assert (link.word("chat"), link.word("none")) == (HolderWord.COORDINATOR_UNREACHABLE, HolderWord.NOTHING)
    assert link.word("refused") is HolderWord.LOST   # a chat was named, the holder refused the hold
    assert link.word("never shown") is HolderWord.NOTHING
    assert (lease.may_work("chat"), lease.may_work("none")) == (True, False)
    assert stops == [("none", "lease")]              # 45 s: before the 75 s at which another computer may get it

    await link.hold([{"grant": grants["chat"], "chat": None}])   # the hold in force no longer names the chat
    assert link.word("chat") is HolderWord.NOTHING


def test_the_holder_is_lost_after_30_s_without_an_answer_or_when_it_refuses_the_hold():
    clock, answers = [0.0], []

    async def send(action):
        return answers.pop(0)
    link = HolderLink(send, lambda _action: None, clock=lambda: clock[0])
    answers += [{"success": True, "word": "coordinator_unreachable", "held": {"s1": "", "s2": "the chat is msa2-4's"}},
                {"success": False, "error": "relay transport not connected"}]
    holds = [{"grant": {"session_id": session_id}, "chat": CHAT} for session_id in ("s1", "s2")]
    asyncio.run(link.hold(holds))
    assert (link.word("s1"), link.word("s2")) == (HolderWord.COORDINATOR_UNREACHABLE, HolderWord.LOST)
    clock[0] = HOLDER_LOST_S - 1
    asyncio.run(link.hold(holds))         # no answer: the last word stands and the 30 s keep counting
    assert link.word("s1") is HolderWord.COORDINATOR_UNREACHABLE
    clock[0] = HOLDER_LOST_S
    assert link.word("s1") is HolderWord.LOST


# ---- the switch -----------------------------------------------------------------------------------------------------

#: What the relay adapter wrote for `battery` at the base commit (1ff020d33ac), recorded there.
BASE_FRAMES = json.loads("""[
 {"action": {"chat_id": "13", "content": "the reply", "metadata": {"thread_id": "13"}, "op": "send",
             "reply_to": "5000"}, "platform": null},
 {"action": {"chat_id": "13", "content": "edited", "message_id": "m1", "metadata": {}, "op": "edit"},
  "platform": null},
 {"action": {"chat_id": "13", "metadata": {}, "op": "typing"}, "platform": null},
 {"action": {"chat_id": "13", "message_id": "m1", "metadata": {}, "op": "delete"}, "platform": null},
 {"action": {"chat_id": "13", "content": "scheduled", "metadata": {}, "op": "send", "reply_to": null},
  "platform": "discord"},
 {"action": {"content": "done", "kind": "discord.interaction_token", "metadata": {}, "op": "follow_up",
             "session_key": "agent:main:discord:thread:13:13"}, "platform": "discord"}]""")


class Capture:
    def __init__(self):
        self.frames, self._identities = [], [("discord", "999")]

    def set_inbound_handler(self, handler):
        pass

    async def send_outbound(self, action, *, platform=None):
        self.frames.append({"action": action, "platform": platform})
        return {"success": True, "message_id": "m1"}

    send_follow_up = send_outbound


async def battery(link):
    """Each way the relay adapter writes an outbound frame."""
    transport = Capture()
    adapter = RelayAdapter(PlatformConfig(), CapabilityDescriptor(
        contract_version=CONTRACT_VERSION, platform="discord", label="Discord", max_message_length=2000,
        supports_draft_streaming=False, supports_edit=True, supports_threads=True, markdown_dialect="discord",
        len_unit="chars", emoji="x", supported_ops=("send", "edit", "typing", "delete", "follow_up")),
        transport=transport)
    if link is not None:
        adapter.holder_link = link
    await adapter.send("13", "the reply", reply_to="5000", metadata={"thread_id": "13"})
    await adapter.edit_message("13", "m1", "edited")
    await adapter.send_typing("13")
    await adapter.delete_message("13", "m1")
    await adapter.send_for_platform("discord", "13", "scheduled")
    await adapter.send_follow_up("agent:main:discord:thread:13:13", "discord.interaction_token", "done")
    return transport.frames


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [{}, {"placement": {"sessions": "local"}}, {"placement": {"sessions": "on"}}])
async def test_with_the_switch_off_frames_leave_as_at_the_base_commit_and_the_holder_is_asked_nothing(config):
    asked = []
    link = holder_link(config, asked.append, asked.append)
    assert link is None
    assert await battery(link) == BASE_FRAMES
    assert asked == []


@pytest.mark.asyncio
async def test_with_the_switch_on_every_frame_carries_session_epoch_and_key():
    parts = iter(range(100))
    link = holder_link(FABRIC_ON, None, lambda _action: ("s1", 3, "row-1", next(parts)))
    frames = await battery(link)
    headers = [frame["action"].pop("frame_header") for frame in frames]
    assert frames == BASE_FRAMES
    assert [wire.validate("frame_header", header) for header in headers] == [[]] * len(BASE_FRAMES)
    assert [(header["session_id"], header["epoch"]) for header in headers] == [("s1", 3)] * len(BASE_FRAMES)
    assert [header["key"] for header in headers] == [wire.frame_key("s1", "row-1", part) for part in range(6)]


# ---- the sixth reader's faults (reader-holder-r6.md, card t_17a5d7b8) -----------------------------------------------

@pytest.mark.asyncio
async def test_a_failed_offer_is_made_again_on_a_link_that_stays_up_and_then_set_down(tmp_path, caplog):
    """The sixth reader's f: a message whose admission raises was tried once per link. On a link that stays up
    it was never offered again, so it never reached the five failed offers that set it down: held without end,
    and the holder logged nothing. It is offered again on the same link, each failed offer is logged with its
    chat, and the fifth sets it down."""
    set_down = []
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=set_down.append, offer_again_s=(0.01,))
    await rig.server.start("127.0.0.1", 0)
    host = await Host.dial(rig, A)
    await rig.message(1)
    await rig.message(2)
    await async_wait_until(lambda: host.messages() == ["1", "2"], what="both, on the one link")
    await host.ack(host.inbound[1][1])
    with caplog.at_level(logging.WARNING, logger="fabric.connector.ownership"):
        for offer in range(1, MAX_OFFERS + 1):
            await async_wait_until(lambda: host.messages().count("1") == offer, what=f"offer {offer} on the same link")
            assert set_down == []
            rig.wall_ms += int(SET_DOWN_SPAN_S * 1000) // (MAX_OFFERS - 1)
            await host.failed("1", f"RuntimeError: try {offer}")
            if offer == 1:                                       # the host takes another message meanwhile
                await rig.message(3)
                await async_wait_until(lambda: "3" in host.messages(), what="a later message")
                await host.ack(next(buffer_id for number, buffer_id in host.inbound if number == "3"))
    entry, = set_down
    assert [one["error"] for one in entry.tries] == [f"RuntimeError: try {offer}" for offer in range(1, 6)]
    assert rig.own.buffer.unacked(rig.own.buffer.chats()) == []
    said = [record.getMessage() for record in caplog.records if "could not take message 1" in record.getMessage()]
    assert len(said) == MAX_OFFERS and all("'13'" in line for line in said)
    await host.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_set_down_whose_line_cannot_be_written_is_offered_again_on_the_same_link(tmp_path):
    """The reader of PR 2381, B4: at the fifth failed offer the dead-letter line could not be written (disk full,
    or the file at its bound). The error left before the next offer was set, so on a link that stayed up the
    message was never offered again. It is, and the next failed offer sets it down."""
    written, refusals = [], [OSError("disk full")]

    def dead_letter(entry):
        if refusals:
            raise refusals.pop()
        written.append(entry)
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=dead_letter, offer_again_s=(0.01,))
    await rig.server.start("127.0.0.1", 0)
    host = await Host.dial(rig, A)
    await rig.message(1)
    await rig.message(2)
    await async_wait_until(lambda: host.messages() == ["1", "2"], what="both, on the one link")
    await host.ack(host.inbound[1][1])
    for offer in range(1, MAX_OFFERS + 2):
        await async_wait_until(lambda: host.messages().count("1") == offer, what=f"offer {offer} on the same link")
        rig.wall_ms += int(SET_DOWN_SPAN_S * 1000) // (MAX_OFFERS - 1)
        await host.failed("1", f"RuntimeError: try {offer}")
        if offer == 1:                                           # the host takes another message meanwhile
            await rig.message(3)
            await async_wait_until(lambda: "3" in host.messages(), what="a later message")
            await host.ack(next(buffer_id for number, buffer_id in host.inbound if number == "3"))
    assert len(written) == 1 and refusals == []
    await host.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_failed_offer_on_the_next_link_is_made_again_though_the_last_links_wait_still_runs(tmp_path):
    """Prism 1c7ec5be9281: the wait before the next offer was kept by message alone. A link that replaced the
    failed one within that wait, and failed the message too, got no wait of its own; the old one then ended
    without an offer (its link was gone), and the message was held without end on a link that stayed up."""
    rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), dead_letter=lambda _entry: None, offer_again_s=(0.5,))
    await rig.server.start("127.0.0.1", 0)
    first = await Host.dial(rig, A)
    await rig.message(1)
    await async_wait_until(lambda: first.messages() == ["1"], what="the offer on the first link")
    await first.failed("1", "RuntimeError: on the first link")
    await first.close()
    second = await Host.dial(rig, A)
    await async_wait_until(lambda: second.messages() == ["1"], what="the offer on the second link")
    await second.failed("1", "RuntimeError: on the second link")   # inside the first link's wait
    await async_wait_until(lambda: second.messages() == ["1", "1"], timeout=5, what="the next offer on the second link")
    await second.close()
    await rig.server.stop()


@pytest.mark.asyncio
async def test_a_message_no_link_can_carry_is_answered_at_once_also_with_its_host_away(dial_home, caplog):
    """The sixth reader's i: the size was looked at only when a link was there to write to, so with the gateway
    away the sender got the notice when it was back. And the message is not read again from the history."""
    rig, _dial = dial_home
    with caplog.at_level(logging.ERROR, logger="fabric.connector.ownership"):
        await rig.own.take(SimpleNamespace(session_key="1", message_ids=["77"], wire={
            "text": "x" * (MAX_FRAME_BYTES + 1), "message_type": "text", "message_id": "77",
            "source": {"platform": "discord", "chat_id": "13", "scope_id": "1"}}))
    assert rig.said == [("13", TOO_LARGE_LINE)]
    assert (rig.own.buffer.chats(), rig.own.buffer.has_taken("77")) == (set(), True)
    assert "('discord', '1', '13')" in caplog.text


@pytest.mark.asyncio
async def test_a_message_the_full_buffer_drops_is_said_in_its_chat_and_the_log_names_the_chat(caplog):
    """The sixth reader's i: the buffer's own bound dropped the oldest message with a line that named no chat,
    and the sender was told nothing."""
    from fabric.connector.ownership import DROPPED_LINE

    rig = Rig(home=A, buffer=Buffer(max_entries=2))
    with caplog.at_level(logging.ERROR, logger="fabric.connector.buffer"):
        await rig.message(1, chat_id="13")
        await rig.message(2, chat_id="14")
        await rig.message(3, chat_id="14")
    assert rig.said == [("13", DROPPED_LINE)]
    assert "('discord', '1', '13')" in caplog.text
    assert [entry.event["message_id"] for entry in rig.own.buffer.unacked(rig.own.buffer.chats())] == ["2", "3"]


@pytest.mark.asyncio
async def test_the_homes_own_session_whose_grant_no_longer_verifies_does_not_speak_without_a_header(tmp_path):
    """Prism cc0e1540668c (open at #1842): a session of the HOME computer, kept over a restart under a grant the
    keyring no longer accepts. Its chat was the home's by its host, so the home's headerless send was posted."""
    async def started(keys):
        rig = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"), keys=keys)
        await rig.server.start("127.0.0.1", 0)
        return rig
    rig = await started(KEYS)
    home = await Host.dial(rig, A)
    assert await home.hold(rig.grant("s1", A, 1)) == {"s1": ""}
    assert (await home.call(op="send", chat_id="13", content="no header"))["success"]
    await home.close()
    await rig.server.stop()

    rig = await started({"fleet-2": b"n" * 32})
    home = await Host.dial(rig, A)
    assert (await home.call(op="send", chat_id="13", content="no header"))["code"] == FENCED
    assert (await home.call(op="send", chat_id="14", content="another chat"))["success"]
    assert [action["chat_id"] for action in rig.sent] == ["14"]
    assert await home.hold(rig.grant("s1", A, 1, key_id="fleet-2", key=b"n" * 32)) == {"s1": ""}
    assert (await home.call(op="send", chat_id="13", content="no header"))["success"]
    await home.close()
    await rig.server.stop()


# ---- the reader's finding H4: a file that refuses the write (card t_d639a3d8) --------------------------------------

@pytest_asyncio.fixture
async def locked(tmp_path):
    """A holder on a file that another process has locked, as a backup or an open ``sqlite3`` shell does."""
    made = Rig(home=A, buffer=Buffer(path=tmp_path / "holder.db"))
    other = sqlite3.connect(tmp_path / "holder.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    yield made, other
    other.close()


@pytest.mark.asyncio
async def test_a_message_waits_for_a_locked_file_and_is_kept_in_the_order_it_came(locked):
    rig, other = locked
    first, second = asyncio.ensure_future(rig.message(1)), asyncio.ensure_future(rig.message(2))
    done, _ = await asyncio.wait({first, second}, timeout=1.5)
    assert not done, "dropped, or the loop was held, while the file was locked"
    other.execute("ROLLBACK")
    await asyncio.gather(first, second)
    assert [entry.event["message_id"] for entry in rig.own.buffer.unacked(rig.own.buffer.chats())] == ["1", "2"]
    assert rig.said == []


@pytest.mark.asyncio
async def test_a_file_locked_past_the_stated_time_costs_the_message_and_its_sender_is_told(locked):
    rig, _other = locked
    taking = asyncio.ensure_future(rig.message(1))
    done, _ = await asyncio.wait({taking}, timeout=1.5)
    assert not done
    rig.clock += ownership.KEEP_WAIT_S
    with pytest.raises(sqlite3.OperationalError):
        await taking
    assert rig.said == [("13", ownership.NOT_KEPT_LINE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("told", [True, False])
async def test_a_message_its_sender_was_told_to_send_again_is_not_run_by_the_next_holder(locked, tmp_path, told):
    """The second reader's N3: the next start found it in the chat's history and ran it; whoever had sent it again
    got it run twice. When the line was not posted nobody sends it again, and the next start does run it."""
    rig, other = locked
    rig.says = told
    taking = asyncio.ensure_future(rig.message(1, message_ids=["1"]))
    await asyncio.wait({taking}, timeout=1.0)
    rig.clock += ownership.KEEP_WAIT_S
    with pytest.raises(sqlite3.OperationalError):
        await taking
    assert rig.own.buffer.has_taken("1") is told
    other.execute("ROLLBACK")                      # the lock outlives this holder: it never wrote to the file
    for _ in range(2):                             # and the start after the next
        assert Buffer(path=tmp_path / "holder.db").has_taken("1") is told
    assert sorted(one.name for one in tmp_path.glob("holder.db*")) == ["holder.db", "holder.db.settled"]
    assert (tmp_path / "holder.db.settled").read_bytes().strip() == b""  # only the room kept for the next notes


@pytest.mark.asyncio
async def test_a_gateway_that_dials_while_its_link_is_open_is_told_to_whoever_listens(rig, dial):
    """M8. Two gateways with one identity swap the link back and forth; nothing said so."""
    replaced = []
    rig.server.on_link_replaced = lambda older, newer: replaced.append((older.generation, newer.generation))
    await dial(A)
    await dial(A)
    await dial(B)
    assert replaced == [(1, 2)]
