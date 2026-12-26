"""A chat turn on the session's pinned pool host (card t_8ce58cd5): the lease fence in the session process, and the
gateway as the chat's holder. The real lease client, the real holder check, an injected clock; no ssh."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from fabric.contracts import wire
from fabric.lease import STOP_AFTER_S, LeaseClient
from fabric.session import host as session_host
from fabric.session.host import Fence, SessionHost
from fabric.session.stub import SessionHosts
from fabric.sync import granted
from gateway import fabric_turn, host_pin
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


# ---- the session process (review round 1 of hermes-agent#1688)


class Line:
    """The session process's connection, answered as a holder that takes every hold."""

    def __init__(self):
        self.asked = []

    def request(self, op, **fields):
        self.asked.append((op, fields))
        return {"success": True, "held": {}}


def process(tmp_path, profile="p1", name="host-a"):
    root = tmp_path / "fabric"
    home = root / "homes" / profile
    session_host.prepare(home)
    (root / "keys.json").write_text(json.dumps({"k1": KEY.hex()}))
    homes = [str(one) for one in (root / "homes").iterdir()]
    (root / "sync.json").write_text(json.dumps({
        "host": name, "receiver": "http://127.0.0.1:9", "keys": str(root / "keys.json"),
        "grants": str(root / "grants"), "homes": homes}))
    return SessionHost(Line(), {"profile": profile, "coordinator": {"url": "http://127.0.0.1:9"}}, root)


def test_the_grant_is_adopted_after_the_pull_so_the_loop_can_still_send_this_computers_unsent_rows(tmp_path, monkeypatch):
    """88ded65a24e4: the rows a returning computer has not sent go under the grant it held last, which the grants
    file names until the new one is adopted. Adopting first made the loop hold the session back for good."""
    (tmp_path / "fabric" / "grants").mkdir(parents=True)
    (tmp_path / "fabric" / "grants" / "p1.json").write_text(json.dumps({SID: grant("host-a", 1)}))
    here, seen = process(tmp_path), []

    def arrive(_home, session_id, _epoch, _read, **_options):
        seen.append((granted(tmp_path / "fabric" / "grants")(session_id)["epoch"], here.lease.grant(session_id)))
        raise RuntimeError("stop here")
    monkeypatch.setattr(session_host, "arrive", arrive)
    here.turn({"session_id": SID, "grant": grant("host-a", 3), "turn": "t1", "message": "hello"})
    assert seen == [(1, None)]
    assert here.link.asked[-1][0] == "done" and here.link.asked[-1][1]["result"]["failed"]


def test_two_profiles_session_processes_on_one_computer_keep_their_own_grants(tmp_path):
    """f8cc787b89d4."""
    session_host.prepare(tmp_path / "fabric" / "homes" / "p2")
    one, two = process(tmp_path, "p1"), process(tmp_path, "p2")
    one.lease.adopt(grant("host-a", 1, "session-of-p1"), one.lease.now())
    two.lease.adopt(grant("host-a", 4, "session-of-p2"), two.lease.now())
    leases = granted(tmp_path / "fabric" / "grants")
    assert leases("session-of-p1")["epoch"] == 1 and leases("session-of-p2")["epoch"] == 4
    again = process(tmp_path, "p1")                 # a restarted process keeps what the last one held
    again.lease.adopt(grant("host-a", 2, "another"), again.lease.now())
    assert leases("session-of-p1")["epoch"] == 1


def test_a_conversation_the_gateway_has_and_no_copy_has_is_refused_not_started_empty(tmp_path, monkeypatch):
    """a3e2a2980d9c, 8ac57f418eb0."""
    here = process(tmp_path)
    monkeypatch.setattr(here, "_central", lambda _name, _sid: None)
    assert here._pull(SID, False) is None                   # a new conversation: nothing to pull
    with pytest.raises(RuntimeError, match="would start empty"):
        here._pull(SID, True)


def test_a_copy_another_computer_pushed_does_not_say_this_computers_rows_are_copied(tmp_path, monkeypatch):
    """335c1f533abf: versions are one store's own."""
    here = process(tmp_path)
    here.lease.adopt(grant("host-a", 2), here.lease.now())
    position = {"host": "host-x", "epoch": 1, "version": 10 ** 9}
    monkeypatch.setattr(here, "_central", lambda _name, _sid: position)
    assert not here._copied(SID)
    position.update(host="host-a", epoch=2)
    assert here._copied(SID)


def test_the_gate_of_the_home_is_registered_and_a_home_without_one_runs_no_turn(tmp_path, monkeypatch):
    """bc21d04e0b24, c0faf24aa6cc."""
    from hermes_cli.kanban_loop_stub import derive_config
    from hermes_cli.plugins import get_plugin_manager
    import yaml
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with pytest.raises(SystemExit, match="gate"):
        session_host.register_gate()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(derive_config({})))
    session_host.register_gate()
    assert get_plugin_manager()._hooks.get("pre_tool_call")


def test_the_model_slots_are_written_where_the_resolver_of_this_home_reads(tmp_path, monkeypatch):
    """072078d7a42a."""
    from hermes_cli.model_registry import slot_resolve
    home = tmp_path / "fabric" / "homes" / "p1"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    session_host.install_views({"slots": {"sol": "actual-model-id"}, "registry": ""})
    assert slot_resolve("sol") == ("actual-model-id", "sol")


# ---- the gateway's side


class Runner:
    """What ``fabric_turn`` reads of the gateway's runner."""

    def __init__(self, store, hosts, model_choice=None):
        self.session_store, self._fabric_session_hosts, self._choice = store, hosts, model_choice

    def _run_still_current_fn(self, _key, _generation):
        return lambda: True

    @staticmethod
    def _proxy_error_result(text):
        return {"final_response": text, "messages": [], "api_calls": 0, "tools": []}

    def _session_model_override(self, _key):
        return self._choice

    def _persisted_session_route_identity(self, _key):
        return SimpleNamespace(state="absent")

    def _get_proxy_url(self):
        return ""


class Placed:
    def __init__(self, result):
        self.result, self.asked = result, []

    async def run(self, _config, _store, _key, **turn):
        self.asked.append(turn)
        return {"host": "host-a", "epoch": 1, **self.result}


def off_host(tmp_path, monkeypatch, placed, history=(), model_choice=None):
    import gateway.run
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: {"placement": {"sessions": "fabric"}})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        assert host_pin.set_session_pin(store, key, "host-a")
        return key, await fabric_turn.run_off_host(
            Runner(store, placed, model_choice), history=list(history), event_message_id=None,
            scheduled_heartbeat=False, message="hello", context_prompt="", source=ALICE, session_id=SID,
            session_key=key, run_generation=1)
    return asyncio.run(run())


def test_a_failed_turn_on_the_host_is_not_a_normal_reply_here(tmp_path, monkeypatch):
    """33665a4cf483."""
    placed = Placed({"final_response": "the request is too large", "failed": True, "completed": False, "error": "budget"})
    _key, result = off_host(tmp_path, monkeypatch, placed)
    assert result["failed"] is True and result["completed"] is False and result["error"] == "budget"
    _key, silent = off_host(tmp_path, monkeypatch, Placed({"final_response": "", "error": "RuntimeError: no"}))
    assert silent["failed"] is True and "RuntimeError: no" in silent["final_response"]


def test_the_host_hears_whether_the_gateway_has_history_and_the_chat_is_the_session_key(tmp_path, monkeypatch):
    """a3e2a2980d9c; 141742b4fd86: a topic or a group's user is its own session in one chat id."""
    placed = Placed({"final_response": "ok"})
    key, _result = off_host(tmp_path, monkeypatch, placed, history=[{"role": "user", "content": "earlier"}])
    assert placed.asked[0]["has_history"] is True and placed.asked[0]["chat"] == {"scope_id": key, "chat_id": "123"}
    off_host(tmp_path, monkeypatch, placed, history=[{"role": "session_meta"}])
    assert placed.asked[1]["has_history"] is False


def test_a_chat_with_a_model_choice_of_its_own_is_refused_not_answered_by_the_profiles_model(tmp_path, monkeypatch):
    """c3df4d44040f."""
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed, model_choice={"model": "b", "provider": "x"})
    assert placed.asked == [] and "`/model`" in result["final_response"]


def test_the_chats_earlier_session_leaves_its_computer_before_a_new_session_is_placed(tmp_path, monkeypatch):
    """141742b4fd86: after /new the old session still held the chat on its computer."""
    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        host_pin.set_session_pin(store, key, "host-b")
        hosts, left = holder(tmp_path), []
        hosts._in_chat[key], hosts._where["the-old-session"] = "the-old-session", (str(tmp_path), "host-a")

        async def leave(session_id):
            left.append(session_id)
        monkeypatch.setattr(hosts, "_leave", leave)
        monkeypatch.setattr(host_pin, "place", lambda *_a, **_k: None)      # the turn is not followed further
        config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        assert await hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID,
                               message="hello", chat=CHAT) is None
        assert left == ["the-old-session"] and hosts.where("the-old-session") is None
    asyncio.run(run())
