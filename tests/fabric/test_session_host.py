"""A chat turn on the session's pinned pool host (card t_8ce58cd5): the lease fence in the session process, and the
gateway as the chat's holder. The real lease client, the real holder check, an injected clock; no ssh."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from fabric.contracts import wire
from fabric.lease import STOP_AFTER_S, LeaseClient
from fabric.session.host import Fence
from fabric.session.stub import SessionHosts
from gateway import host_pin
from gateway.config import GatewayConfig, Platform
from gateway.relay.holder_link import HolderLink, framed
from gateway.session import SessionSource, SessionStore

KEY = b"k" * 32
SID = "20261226_010000_0a0b0c0d"
CHAT = {"scope_id": "", "chat_id": "123"}
ALICE = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type="group", user_id="alice")


def grant(host, epoch, session_id=SID):
    return wire.sign_grant({"session_id": session_id, "host": host, "epoch": epoch, "hold_reason": "",
                            "expires_at_ms": 1_900_000_000_000, "coordinator_epoch": 1, "held_until_ms": 0}, "k1", KEY)


class Agent:
    def __init__(self):
        self.interrupts = []

    def interrupt(self, reason, hard_cancel=False):
        self.interrupts.append((reason, hard_cancel))


class Computer:
    """A session host's lease and fence, with a coordinator it cannot reach and a clock the test moves."""

    def __init__(self, name="host-a"):
        self.at = 100.0

        def unreachable(_path, _body):
            raise ConnectionError("no coordinator")
        self.lease = LeaseClient(name, unreachable, clock=lambda: self.at, keys={"k1": KEY},
                                 on_stop=lambda sid, reason: self.fence.stop(sid, reason))
        self.fence, self.agent = Fence(self.lease), Agent()


# ---- the fence in the session process


def test_a_turn_whose_session_holds_no_grant_here_makes_no_model_call_and_no_tool_call():
    here = Computer()
    here.fence.agents[SID] = here.agent
    assert here.fence.before_tool_call(session_id=SID)["action"] == "block"
    here.fence.before_model_call(session_id=SID)
    assert here.agent.interrupts and all(hard for _reason, hard in here.agent.interrupts)


def test_a_granted_turn_works_until_45_s_pass_without_a_renewal_then_stops():
    here = Computer()
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    here.fence.agents[SID] = here.agent
    here.at += STOP_AFTER_S - 1
    assert here.fence.before_tool_call(session_id=SID) is None
    here.fence.before_model_call(session_id=SID)
    assert here.agent.interrupts == []

    here.at += 1
    here.fence.before_model_call(session_id=SID)
    assert here.agent.interrupts, "the model call went on after the lease ran out"
    assert here.fence.before_tool_call(session_id=SID)["action"] == "block"
    here.at += 600                      # it does not work again on this grant
    assert here.fence.before_tool_call(session_id=SID)["action"] == "block"


def test_a_stop_from_the_lease_ends_the_running_turn_and_other_sessions_are_not_fenced():
    here = Computer()
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    here.fence.agents[SID] = here.agent
    here.lease.stop(SID, "the session leaves this computer")
    assert here.agent.interrupts == [("fabric lease: the session leaves this computer", True)]
    assert here.fence.before_tool_call(session_id=SID)["action"] == "block"
    # A delegate child or a title call runs under another session id: the fence has nothing to say about it.
    assert here.fence.before_tool_call(session_id="a-child-session") is None


# ---- the gateway as the chat's holder


class Far:
    """What a session process on *host* sends over its connection: holds and framed actions, to ``offer``."""

    def __init__(self, hosts, host):
        self.hosts, self.host, self.grants = hosts, host, {}
        self.holder_link = HolderLink(self._send, self._frame_of)

    async def _send(self, action):
        return await self.hosts.offer(self.host, "api_server", action)

    def _frame_of(self, action):
        held = self.grants.get(action["session_id"])
        return (action["session_id"], held["epoch"], action["message_uid"], action["part"]) if held else None

    async def hold(self, held):
        self.grants[SID] = held
        return await self.holder_link.hold([{"grant": held, "chat": CHAT}])

    async def reply(self, turn, text):
        action = {"op": "send", "session_id": SID, "message_uid": turn, "part": 0, "chat_id": "123", "content": text}
        return await self.hosts.offer(self.host, "api_server", framed(self, action))


def holder(tmp_path):
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps({"k1": KEY.hex()}))
    hosts = SessionHosts(asyncio.get_running_loop(), spawn=lambda *_a, **_k: pytest.fail("a process was started"))
    hosts._holder({"fabric": {"central_copy": {"keys": str(keys)}}})
    return hosts


def waiting(hosts, turn):
    hosts._turns[turn] = {"done": asyncio.get_running_loop().create_future(), "reply": "", "process": None}
    return hosts._turns[turn]


def test_the_reply_is_the_frame_the_holder_let_through_and_a_frame_after_the_move_is_refused(tmp_path):
    async def run():
        hosts = holder(tmp_path)
        a, b = Far(hosts, "host-a"), Far(hosts, "host-b")
        shown = await a.hold(grant("host-a", 1))
        assert shown["success"] and shown["held"][SID] == ""
        first = waiting(hosts, "turn-1")
        assert (await a.reply("turn-1", "from host-a"))["success"] and first["reply"] == "from host-a"

        shown = await b.hold(grant("host-b", 2))
        assert shown["success"] and shown["held"][SID] == ""
        late = waiting(hosts, "turn-2")
        refused = await a.reply("turn-2", "host-a, after the session moved")
        assert not refused["success"] and refused["code"] == "fenced" and late["reply"] == ""
        assert (await b.reply("turn-2", "from host-b"))["success"] and late["reply"] == "from host-b"
    asyncio.run(run())


def test_a_frame_of_a_session_that_showed_no_grant_or_that_no_turn_waits_for_is_not_a_reply(tmp_path):
    async def run():
        hosts = holder(tmp_path)
        a = Far(hosts, "host-a")
        a.grants[SID] = grant("host-a", 1)          # it holds a grant, and never showed it
        unseen = waiting(hosts, "turn-1")
        refused = await a.reply("turn-1", "unshown")
        assert not refused["success"] and refused["code"] == "fenced" and unseen["reply"] == ""

        await a.hold(grant("host-a", 1))
        assert not (await a.reply("no-such-turn", "nobody asked"))["success"]
        assert unseen["reply"] == ""
    asyncio.run(run())


# ---- off


@pytest.mark.parametrize("config", [{}, {"placement": {"sessions": "local"}}, {"placement": {"sessions": "fabric"}}])
def test_a_turn_with_the_switch_off_or_no_pin_is_not_placed(tmp_path, config):
    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        assert host_pin.resolve(store, key, config).host is None
        hosts = SessionHosts(asyncio.get_running_loop(), spawn=lambda *_a, **_k: pytest.fail("a process was started"),
                             ssh_argv=lambda *_a: pytest.fail("a connection was asked for"))
        assert await hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID,
                               message="hello", chat=CHAT) is None
        assert hosts.where(SID) is None and hosts._ownership is None
    asyncio.run(run())
