"""A chat turn on the session's pinned pool host (card t_8ce58cd5): the lease fence in the session process, and the
gateway as the chat's holder. The real lease client, the real holder check, an injected clock; no ssh."""
import asyncio
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from fabric.contracts import wire
from fabric.lease import STOP_AFTER_S, LeaseClient
from fabric.session import host as session_host
from fabric.session.host import Fence, SessionHost
from fabric.session.stub import SessionHosts
from fabric.sync import acked, granted
from gateway import fabric_turn, host_pin
from gateway.config import GatewayConfig, Platform
from gateway.relay.holder_link import HolderLink, framed
from gateway.session import SessionSource, SessionStore
from tests.waiting import async_wait_until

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


def test_a_delegate_child_spends_its_parents_lease_and_a_call_of_no_turn_needs_every_lease_here():
    """30f16ce2911d."""
    here, other = Computer(), Agent()
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    here.lease.adopt(grant("host-a", 1, "another"), here.lease.now())
    here.agent._active_children = [SimpleNamespace(session_id="a-child", _active_children=[
        SimpleNamespace(session_id="a-grandchild")])]
    here.fence.agents.update({SID: here.agent, "another": other})
    for child in ("a-child", "a-grandchild", "of-no-running-turn"):
        assert here.fence.before_tool_call(session_id=child) is None
    here.lease.stop(SID, "the session leaves this computer")
    del here.agent.interrupts[:]
    for child in ("a-child", "a-grandchild", "of-no-running-turn"):
        assert here.fence.before_tool_call(session_id=child)["action"] == "block"
    here.fence.before_model_call(session_id="a-grandchild")
    assert here.agent.interrupts and not other.interrupts, "the child's model call did not stop its parent's turn"
    assert here.fence.before_tool_call(session_id="another") is None        # the other session's own turn works on


def test_the_boards_tools_are_refused_in_a_session_process():
    """c0faf24aa6cc: the pool host's gate leaves ``kanban_*`` to the Studio's gate, which nothing forwards to here."""
    here = Computer()
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    here.fence.agents[SID] = here.agent
    assert here.fence.before_tool_call(session_id=SID, tool_name="terminal") is None
    assert "board" in here.fence.before_tool_call(session_id=SID, tool_name="kanban_create")["message"]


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


def waiting(hosts, turn, host="host-a", session_id=SID):
    hosts._turns[turn] = {"done": asyncio.get_running_loop().create_future(), "reply": "", "process": None,
                          "host": host, "session_id": session_id}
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
        late = waiting(hosts, "turn-2", host="host-b")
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


@pytest.mark.parametrize("moved", [False, True])
def test_a_pull_longer_than_the_lease_keeps_the_grant_renewed_and_the_turn_runs(tmp_path, monkeypatch, moved):
    """a0bcdb79a292: a chat of 4,000 messages takes 47 to 69 s to put in, and a session stops 45 s after its last
    renewal. The import here writes one message a step and 10 s pass between two; the lease thread's round goes on.
    Until it is in, the grants file and the holder see nothing of the new grant. A chat that moved meanwhile runs no turn."""
    from persistence.sqlite.admin import moved_import
    from persistence_assembly import open_persistence, open_profile_repair, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    there = tmp_path / "there"
    there.mkdir()
    with open_persistence(profile_scope(home=there)) as store:
        seed_session(store, SID, "cli")
        seed_messages(store, SID, *({"role": ("user", "assistant")[n % 2], "content": f"m{n}"} for n in range(10)))
    copy = open_profile_repair(profile_scope(home=there), read_only=True).export_session_for_move(SID)
    (tmp_path / "fabric" / "grants").mkdir(parents=True)
    (tmp_path / "fabric" / "grants" / "p1.json").write_text(json.dumps({SID: grant("host-a", 1)}))
    here, at, seen, renewed, ran = process(tmp_path), [100.0], [], [], []

    def coordinator(path, body):
        if path == "/session/renew":
            renewed.append(at[0])
            return {"v": 1, "coordinator_epoch": 1, "answers": [
                {"session_id": SID, "result": "moved", "epoch": 4} if moved else
                {"session_id": SID, "result": "renewed", "grant": shown} for shown in body["grants"]]}
        return {}

    def ten_seconds(_s):
        at[0] += 10
        here.lease_tick()
        here.tick(hold=True)
        seen.append((granted(tmp_path / "fabric" / "grants")(SID)["epoch"], here.lease.grant(SID)))

    def request(op, **fields):
        here.link.asked.append((op, fields))
        return {"success": True, "held": {hold["grant"]["session_id"]: "" for hold in fields.get("action", {}).get("holds", ())}}

    class Agent:
        def run_conversation(self, user_message, conversation_history):
            ran.append([row["content"] for row in conversation_history])
            return {"final_response": "hi", "completed": True}
    monkeypatch.setattr(here.lease, "_clock", lambda: at[0])
    monkeypatch.setattr(here.lease, "_renewed_at", at[0])
    monkeypatch.setattr(here.lease, "_post", coordinator)
    monkeypatch.setattr(here.holder, "_clock", lambda: at[0])
    monkeypatch.setattr(here.holder, "_answered_at", at[0])
    monkeypatch.setattr(here.link, "request", request)
    monkeypatch.setattr(here, "_central", lambda name, _sid: [] if name == "tails" else {**copy, "position": {"epoch": 2}})
    monkeypatch.setattr(here, "_agent", lambda *_a: Agent())
    monkeypatch.setattr(moved_import, "STEP_S", 0)
    monkeypatch.setattr(moved_import, "time", SimpleNamespace(
        monotonic=moved_import.time.monotonic, time=moved_import.time.time, sleep=ten_seconds))
    here.turn({"session_id": SID, "grant": grant("host-a", 3), "turn": "t1", "message": "hello", "chat": CHAT})
    assert at[0] - 100 > STOP_AFTER_S and renewed and seen == [(1, None)] * len(seen)
    done = here.link.asked[-1][1]["result"]
    assert granted(tmp_path / "fabric" / "grants")(SID)["epoch"] == 3
    if moved:
        assert done["failed"] and "did not take" in done["error"] and ran == []
    else:
        assert done.get("completed") is True, done
        assert ran == [[f"m{n}" for n in range(10)]]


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
    acked(here.home, SID, 10 ** 9)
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


def test_the_model_views_are_written_where_the_resolver_of_this_home_reads(tmp_path, monkeypatch):
    """072078d7a42a."""
    from hermes_cli.model_registry import registry_tier, slot_resolve
    home = tmp_path / "fabric" / "homes" / "p1"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    session_host.install_views({"slots": {"sol": "actual-model-id"}, "registry": "",
                                "meta": {"actual-model-id": {"tier": "flagship"}}})
    assert slot_resolve("sol") == ("actual-model-id", "sol")
    assert registry_tier("actual-model-id") == "flagship"
    # The root outlives a start: an empty table ends the ban of the one before it (Prism 9d1d2f2b5e86).
    session_host.install_views({"slots": {}, "registry": "", "meta": {}})
    assert json.loads(next(tmp_path.rglob("model-meta.json")).read_text(encoding="utf-8")) == {"models": {}}


def test_a_session_root_inside_the_computers_own_home_replaces_none_of_its_files(tmp_path, monkeypatch):
    """Prism e72793d64ea1."""
    own = tmp_path / ".hermes"
    home = own / "fabric" / "homes" / "p1"
    home.mkdir(parents=True)
    (own / "config").mkdir()
    (own / "config" / "model-meta.json").write_text("mine", encoding="utf-8")
    monkeypatch.setattr("hermes_constants._get_platform_default_hermes_home", lambda: own)
    monkeypatch.setenv("HERMES_HOME", str(home))
    with pytest.raises(SystemExit, match="fabric.session_host.root"):
        session_host.install_views({"slots": {}, "registry": "", "meta": {"m": {"tier": "flagship"}}})
    assert [p.name for p in (own / "config").iterdir()] == ["model-meta.json"]
    assert (own / "config" / "model-meta.json").read_text(encoding="utf-8") == "mine"


# ---- the gateway's side


class Runner:
    """What ``fabric_turn`` reads of the gateway's runner."""

    def __init__(self, store, hosts, model_choice=None, channel=None):
        self.session_store, self._fabric_session_hosts, self._choice = store, hosts, model_choice
        self._channel = channel

    def _get_system_prompt_for_channel(self, *_where, **_more):
        return getattr(self._channel, "system_prompt", "") or ""

    def _serving_channel_config(self, _source):
        return self._channel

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

    #: What the chat's adapter answers to a send (None: the chat has no adapter), and what it was sent.
    delivers = None
    #: Whether that adapter's send puts the text where a person reads it (``send_shows_text``).
    shows = True

    def _delivery_adapter_for(self, _source):
        async def send(chat_id, text, **_more):
            self.__dict__.setdefault("sent", []).append((chat_id, text))
            return SimpleNamespace(success=self.delivers, error=None)
        return SimpleNamespace(send=send, send_shows_text=self.shows) if self.delivers is not None else None

    @staticmethod
    def _thread_metadata_for_source(_source):
        return None


class Placed:
    def __init__(self, result):
        self.result, self.asked = result, []

    async def run(self, _config, _store, _key, **turn):
        self.asked.append(turn)
        return {"host": "host-a", "epoch": 1, **self.result}

    @staticmethod
    def gateway_only(_home, _session_id, has_history, _grew=None):
        return has_history


def off_host(tmp_path, monkeypatch, placed, history=(), model_choice=None, channel=None, config=None, pin="host-a",
             **turn):
    import gateway.run
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: {"placement": {"sessions": "fabric"}, **(config or {})})
    monkeypatch.setattr(gateway.run, "_get_channel_override", lambda found, *_a, **_k: found)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        assert not pin or host_pin.set_session_pin(store, key, pin)
        return key, await fabric_turn.run_off_host(
            Runner(store, placed, model_choice, channel), history=list(history), event_message_id=None,
            scheduled_heartbeat=False, message="hello", source=ALICE, session_id=SID,
            session_key=key, run_generation=1, **{"context_prompt": "", **turn})
    return asyncio.run(run())


def test_a_failed_turn_on_the_host_is_not_a_normal_reply_here(tmp_path, monkeypatch):
    """33665a4cf483."""
    placed = Placed({"final_response": "the request is too large", "failed": True, "completed": False, "error": "budget"})
    _key, result = off_host(tmp_path, monkeypatch, placed)
    assert result["failed"] is True and result["completed"] is False and result["error"] == "budget"
    _key, silent = off_host(tmp_path, monkeypatch, Placed({"final_response": "", "error": "RuntimeError: no"}))
    assert silent["failed"] is True and "RuntimeError: no" in silent["final_response"]


def test_a_turn_refused_before_it_ran_is_recorded_as_failed_and_the_chat_still_gets_the_line(tmp_path, monkeypatch):
    """8c63cfe5a6a8; model `refusal-recorded-completed`: a refusal went back as an ordinary reply, so the admission
    settled `completed` with the refusal as the turn's output although no model ran."""
    from fabric.session.stub import HostUnavailable
    from gateway.session_results import execution_result

    class Refuses(Placed):
        async def run(self, *_a, **_k):
            raise HostUnavailable("host-a has not confirmed that it stopped this chat. Nothing ran.")

    def recorded(**how):
        captured = {}
        token = execution_result.set(captured)
        try:
            _key, result = off_host(tmp_path, monkeypatch, **how)
        finally:
            execution_result.reset(token)
        assert captured["result"]["failed"] is True and captured["result"]["completed"] is False
        assert captured["result"]["error"] == result["final_response"]
        return result["final_response"]
    assert "Nothing ran" in recorded(placed=Refuses({}))
    assert "`/model`" in recorded(placed=Placed({}), model_choice={"model": "b", "provider": "x"})
    assert "terminal backend" in recorded(placed=Placed({}), config={"terminal": {"backend": "docker"}})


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

        async def leave(session_id, _key=None):
            left.append(session_id)
            return "left"

        def not_followed(*_a, **_k):                                # the turn is not followed further
            raise host_pin.PinnedHostUnavailable("host-b")
        monkeypatch.setattr(hosts, "_leave", leave)
        monkeypatch.setattr(host_pin, "admit", not_followed)
        config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID,
                            message="hello", chat=CHAT)
        assert left == ["the-old-session"] and hosts.where("the-old-session") is None
    asyncio.run(run())


@pytest.mark.parametrize("answer", ["left", "silent"])
def test_a_leave_confirmed_at_new_is_kept_for_the_sessions_return(tmp_path, monkeypatch, answer):
    """b105508b187d; model `new-forgets-leave`: the chat's earlier session left host-a for a new session, this gateway
    forgot the process, and the placed file still named host-a. Resumed with no pin, the earlier session was refused
    as on a silent computer although this gateway had its word. A leave it did not confirm still refuses."""
    from fabric.session import stub

    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        host_pin.set_session_pin(store, key, "host-b")
        hosts, old = holder(tmp_path), "the-old-session"
        hosts._in_chat[key], hosts._where[old] = old, (str(tmp_path), "host-a")
        stub.note_placed(tmp_path, old, "host-a")

        async def leave(_session_id, _key=None):
            return answer

        def not_followed(*_a, **_k):                                # the new session's turn is not followed further
            raise host_pin.PinnedHostUnavailable("host-b")
        monkeypatch.setattr(hosts, "_leave", leave)
        monkeypatch.setattr(host_pin, "admit", not_followed)
        config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        with pytest.raises(host_pin.PinnedHostUnavailable):         # /new, and a message
            await hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID, message="hello",
                            chat=CHAT)
        monkeypatch.undo()                                          # from here the real `_leave`
        resumed = lambda: hosts.run(config, store, key, home=tmp_path, profile="default", session_id=old,
                                    message="hello", chat=CHAT, pin="")
        if answer == "left":
            assert hosts.where(old, tmp_path) == stub.LEFT          # on no computer, and `/host` says so
            assert await resumed() is None and stub.was_placed(tmp_path)[old] == stub.RAN_HERE
        else:
            assert hosts.where(old, tmp_path) == "host-a"
            with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
                await resumed()
    asyncio.run(run())


def test_a_leave_confirmed_in_a_move_is_kept_when_the_new_computer_never_starts(tmp_path, monkeypatch):
    """b1f11d1aa0f6; model `move-forgets-leave`: host-a confirmed that the chat left it for host-b, host-b's grant
    never came, and the gateway restarted. The placed file still named host-a, so a cleared chat was refused as on a
    silent computer although host-a had given its word."""
    from fabric.session import stub

    async def run():
        hosts = holder(tmp_path)
        hosts._where[SID] = (str(tmp_path), "host-a")
        stub.note_placed(tmp_path, SID, "host-a")

        async def leave(_session_id, _key=None):
            return "left"
        monkeypatch.setattr(hosts, "_leave", leave)
        move = pinned(tmp_path, monkeypatch, hosts, "host-b", Connection())

        def no_grant(*_a, **_k):
            raise host_pin.PinnedHostUnavailable("host-b")
        monkeypatch.setattr(host_pin, "admit", no_grant)
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await move()
        assert hosts.where(SID, tmp_path) == stub.LEFT and stub.was_placed(tmp_path)[SID] == stub.LEFT
        again = holder(tmp_path)                                    # the gateway restarts; `/host clear`; a message
        assert await pinned(tmp_path, monkeypatch, again, "", Connection())() is None
        assert stub.was_placed(tmp_path)[SID] == stub.RAN_HERE
    asyncio.run(run())


def test_a_session_that_did_not_leave_at_new_is_asked_again_when_it_is_resumed(tmp_path, monkeypatch):
    """b5fca8a996e8; model `new-forgets-runner`: at /new the earlier session's computer answered that its rows were
    not copied yet, and this gateway forgot the process. Resumed with no pin, the session was refused on every
    message and host-a was never asked again, also after its rows were copied."""
    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        host_pin.set_session_pin(store, key, "host-b")
        hosts, old, there = holder(tmp_path), "the-old-session", Connection()
        hosts._in_chat[key], hosts._where[old] = old, (str(tmp_path), "host-a")
        hosts._processes[str(tmp_path), "host-a"], hosts._ran[old] = there, ("host-a", "boot-1")

        async def behind(_session_id, _key=None):
            return "behind"

        def not_followed(*_a, **_k):                                # the new session's turn is not followed further
            raise host_pin.PinnedHostUnavailable("host-b")
        monkeypatch.setattr(hosts, "_leave", behind)
        monkeypatch.setattr(host_pin, "admit", not_followed)
        config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        with pytest.raises(host_pin.PinnedHostUnavailable):         # /new, and a message
            await hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID, message="hello",
                            chat=CHAT)
        monkeypatch.undo()                                          # from here the real `_leave`
        resumed = asyncio.ensure_future(hosts.run(config, store, key, home=tmp_path, profile="default",
                                                  session_id=old, message="hello", chat=CHAT, pin=""))
        await async_wait_until(lambda: there.sent or resumed.done())
        assert there.sent == [{"op": "end", "session_id": old}]     # the process that ran it is asked again
        hosts._released("host-a", {"session_id": old, "released": True, "copied": True, "boot": "boot-1"})
        assert await resumed is None                                # its rows are copied now: it runs here
    asyncio.run(run())


def test_the_computer_a_chat_returns_to_does_not_say_that_its_own_messages_may_be_missing(tmp_path, monkeypatch):
    """e140527b8173; model `warning-names-itself`: host-a did not answer when the chat left it for host-b, host-b's
    grant never came, and the chat was pinned back to host-a. Its reply said "host-a did not answer when this chat
    left it: its last messages may be missing", of the computer that holds them all."""
    from fabric.session import stub

    async def run():
        hosts, there = holder(tmp_path), Connection()
        hosts._where[SID] = (str(tmp_path), "host-a")

        async def silent(_session_id, _key=None):
            return "silent"
        monkeypatch.setattr(hosts, "_leave", silent)
        move = pinned(tmp_path, monkeypatch, hosts, "host-b", Connection())

        def no_grant(*_a, **_k):
            raise host_pin.PinnedHostUnavailable("host-b")
        monkeypatch.setattr(host_pin, "admit", no_grant)
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await move()
        assert stub.left_silent(tmp_path, SID) == ["host-a"] and hosts.where(SID) == "host-a"
        back = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", there)())     # `/host host-a`
        await async_wait_until(lambda: there.sent)
        hosts._turns[there.sent[0]["turn"]]["reply"] = "from host-a"
        hosts._done({"turn": there.sent[0]["turn"], "result": {}})
        # Not said by host-a, and not taken out by its reply either: a read deletes nothing. It is owed until a
        # reply of another computer carried it, or host-a says the chat left it with every row copied.
        assert (await back)["left_silent"] == "" and stub.left_silent(tmp_path, SID) == ["host-a"]
    asyncio.run(run())


def test_a_second_silent_leave_does_not_take_the_first_ones_line_away(tmp_path, monkeypatch):
    """Model `warning-replaced` (card t_f608c341): host-a did not answer when the chat left it for host-b; the turn
    on host-b got no answer; the chat was pinned back, host-b did not answer either, and the grant on host-a never
    came. The one line owed then named host-b, so host-b's next reply said nothing of host-a's messages."""
    from fabric.session import stub

    async def run():
        hosts, there = holder(tmp_path), Connection()
        there.host = "host-b"
        hosts._where[SID] = (str(tmp_path), "host-a")

        async def silent(_session_id, _key=None):
            return "silent"
        monkeypatch.setattr(hosts, "_leave", silent)
        first = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", there)())
        await async_wait_until(lambda: there.sent)
        await shown(hosts, there)                                   # host-b held the session, and then
        hosts._ended(there)                                         # no answer came of the turn on host-b
        assert (await first)["failed"] is True and hosts.where(SID) == "host-b"
        back = pinned(tmp_path, monkeypatch, hosts, "host-a", Connection())      # `/host host-a`

        def no_grant(*_a, **_k):
            raise host_pin.PinnedHostUnavailable("host-a")
        monkeypatch.setattr(host_pin, "admit", no_grant)
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await back()
        assert stub.left_silent(tmp_path, SID) == ["host-a", "host-b"]
        again = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", there)())    # `/host host-b`
        await async_wait_until(lambda: len(there.sent) == 2)
        hosts._turns[there.sent[1]["turn"]]["reply"] = "from host-b"
        hosts._done({"turn": there.sent[1]["turn"], "result": {}})
        said = await again
        assert said["left_silent"] == "host-a" and stub.left_silent(tmp_path, SID) == ["host-a", "host-b"]
        stub.said(tmp_path, SID, said["owed"])            # the reply that carried it was delivered
        assert stub.left_silent(tmp_path, SID) == ["host-b"]        # what that reply did not carry stays owed
    asyncio.run(run())


@pytest.mark.parametrize("how", ["refused", "lost", "held"])
def test_a_computer_that_never_held_the_session_is_not_its_place(tmp_path, monkeypatch, how):
    """a6de03011722, e9783212f2bf; models `refusal-recorded-placed`, `unheld-stays-placed`: host-a's process answered that the first turn of a
    fresh chat did not start (its pull failed before it took the grant), and the placed file named host-a all the
    same. Every message after `/host clear` was refused: host-a had not confirmed a stop of a session it never ran.
    The same holds for a turn whose connection ended before host-a showed a hold: a session process runs a turn only
    after it heard, over that connection, that this holder took its hold. Held and then lost, host-a is its place."""
    from fabric.session import stub

    async def run():
        hosts, there = holder(tmp_path), Connection()
        first = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", there)())
        await async_wait_until(lambda: there.sent)
        if how == "refused":
            hosts._done({"turn": there.sent[0]["turn"], "result": {"failed": True, "error": "OSError: no copy"}})
        else:
            if how == "held":
                await shown(hosts, there)
            hosts._ended(there)
        assert (await first)["failed"] is True
        local = pinned(tmp_path, monkeypatch, hosts, "", there)     # `/host clear`, and a message
        if how != "held":
            assert hosts.where(SID, tmp_path) is None and SID not in stub.was_placed(tmp_path)
            assert await local() is None
        else:
            assert hosts.where(SID, tmp_path) == "host-a" and stub.was_placed(tmp_path)[SID] == "host-a"
            with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
                await local()
    asyncio.run(run())


# ---- review round 2 of hermes-agent#1688, and the operator's list


def test_a_hold_that_never_returns_does_not_keep_the_lease_from_stopping_the_session(tmp_path):
    """The operator's list, 1b: a network that hangs without closing blocked renewals and the self-stop alike."""
    import threading
    here, at, answered = process(tmp_path), [100.0], threading.Event()
    asked = here.link.request

    def request(op, **fields):
        if op == "hold":
            answered.wait(30)
        return asked(op, **fields)
    here.link.request = request
    here.lease._clock = lambda: at[0]
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    agent = here.fence.agents[SID] = Agent()
    serving = threading.Thread(target=here.tick, kwargs={"hold": True}, daemon=True)
    serving.start()
    try:
        at[0] += STOP_AFTER_S + 1
        here.lease_tick()
        assert agent.interrupts and here.fence.stopped[SID] == "lease"
        assert serving.is_alive(), "the hold was meant to be still waiting"
    finally:
        answered.set()
        serving.join(30)


def test_a_session_whose_rows_are_not_in_the_copy_keeps_its_lease_when_it_leaves(tmp_path, monkeypatch):
    """e40193ab0855: the computer it moves to would pull a conversation without them."""
    here, posted = process(tmp_path), []
    here.lease._post = lambda path, body: posted.append(path) or {"released": [SID]}
    here.lease.adopt(grant("host-a", 2), here.lease.now())
    position = {"host": "host-x", "epoch": 1, "version": 10 ** 9}
    monkeypatch.setattr(here, "_central", lambda _name, _sid: position)
    assert here.leave(SID, wait_s=0.0) == {"session_id": SID, "released": False, "copied": False, "boot": ""}
    assert posted == [] and here.lease.grant(SID) is not None
    position.update(host="host-a", epoch=2)
    acked(here.home, SID, 10 ** 9)
    assert here.leave(SID, wait_s=0.0) == {"session_id": SID, "released": True, "copied": True, "boot": ""}
    assert here.leave("never-ran-here", wait_s=0.0)["copied"] is True      # no grant: nothing of it is missing


def test_one_profiles_grants_file_that_is_not_json_does_not_hide_the_other_profiles_grants(tmp_path):
    """The operator's list, 8."""
    (tmp_path / "bad.json").write_text("{")
    (tmp_path / "good.json").write_text(json.dumps({SID: grant("host-a", 5)}))
    assert granted(tmp_path)(SID)["epoch"] == 5


class Connection:
    """A started session process, as ``SessionHosts`` holds it."""
    host, alive, refusal = "host-a", True, ""

    def __init__(self, boot="boot-1"):
        self.sent, self.boot = [], boot

    def send(self, message):
        self.sent.append(message)


def chat_key(tmp_path):
    """The session key of ALICE's chat, as `pinned` and the `/host` command name it."""
    store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
    store._db = None
    return store.get_or_create_session(ALICE).session_key


def pinned(tmp_path, monkeypatch, hosts, pin, connection):
    """A store whose chat is pinned to *pin*, and ``hosts`` with the grant and the process given, not asked for."""
    store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
    store._db = None
    key = store.get_or_create_session(ALICE).session_key
    if pin:
        host_pin.set_session_pin(store, key, pin)
    else:
        host_pin.clear(store, key)
    monkeypatch.setattr(host_pin, "admit", lambda *_a, **_k: {"host": pin, "grant": grant(pin, 1)})

    async def started(*_a, **_k):
        hosts._processes[str(tmp_path), pin] = connection      # as `_process` does: a hold names its home by it
        return connection
    monkeypatch.setattr(hosts, "_process", started)
    config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
    return lambda **more: hosts.run(config, store, key, home=tmp_path, profile="default", session_id=SID,
                                    message="hello", chat=CHAT, **more)


def test_a_move_whose_old_computer_still_has_uncopied_rows_is_refused_and_a_silent_one_is_said(tmp_path, monkeypatch):
    """e40193ab0855; the operator's list, 5."""
    from fabric.session.stub import HostUnavailable

    async def run():
        hosts, connection, answers = holder(tmp_path), Connection(), ["behind", "silent"]
        hosts._where[SID] = (str(tmp_path), "host-a")

        async def leave(_session_id, _key=None):
            return answers.pop(0)
        monkeypatch.setattr(hosts, "_leave", leave)
        turn = pinned(tmp_path, monkeypatch, hosts, "host-b", connection)
        with pytest.raises(HostUnavailable, match="have not reached the central copy"):
            await turn()
        assert connection.sent == [] and hosts.where(SID) == "host-a"
        waiting = asyncio.ensure_future(turn())
        await async_wait_until(lambda: connection.sent)
        hosts._done({"turn": connection.sent[0]["turn"], "result": {}})
        assert (await waiting)["left_silent"] == "host-a"
    asyncio.run(run())


def test_a_cleared_pin_ends_the_session_on_its_computer_and_it_is_not_placed_again(tmp_path, monkeypatch):
    """The operator's list, 1a and 4 (c737c90b5a9a): the turns that then run in the gateway are in no copy."""
    from fabric.session.stub import HostUnavailable

    async def run():
        hosts, connection, left = holder(tmp_path), Connection(), []

        async def leave(session_id, _key=None):
            left.append(session_id)
            return "left"
        monkeypatch.setattr(hosts, "_leave", leave)
        waiting = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", connection)())
        await async_wait_until(lambda: connection.sent)
        await shown(hosts, connection)
        hosts._done({"turn": connection.sent[0]["turn"], "result": {}})
        await waiting
        assert await pinned(tmp_path, monkeypatch, hosts, "", connection)() is None     # /host clear: it runs here
        assert left == [SID] and hosts.where(SID) is None
        with pytest.raises(HostUnavailable, match="ran in the gateway since"):
            await pinned(tmp_path, monkeypatch, hosts, "host-a", connection)()
        assert len(connection.sent) == 1
        # Another gateway process (a restart) reads the same file.
        with pytest.raises(HostUnavailable, match="ran in the gateway since"):
            await pinned(tmp_path, monkeypatch, holder(tmp_path), "host-a", connection)()
    asyncio.run(run())


def shown(hosts, connection, epoch=1):
    """*connection*'s process shows the holder the session's grant, as a turn does before it spends anything."""
    return hosts._held(connection, {"platform": "api_server", "action": {
        "op": "fabric_hold", "holds": [{"grant": grant(connection.host, epoch), "chat": CHAT}], "release": []}})


def test_a_switch_to_local_runs_nothing_here_until_the_pool_computer_confirms_it_stopped(tmp_path, monkeypatch):
    """7b537d986aa8: with the pool computer silent or behind, the turn ran here and the route was dropped, so one
    conversation could run on two computers."""
    from fabric.session import stub

    async def run():
        hosts, connection = holder(tmp_path), Connection()
        waiting = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", connection)())
        await async_wait_until(lambda: connection.sent)
        hosts._processes[str(tmp_path), "host-a"] = connection
        assert (await shown(hosts, connection))["held"] == {SID: ""}
        hosts._done({"turn": connection.sent[0]["turn"], "result": {}})
        await waiting
        local = pinned(tmp_path, monkeypatch, hosts, "", connection)

        behind = asyncio.ensure_future(local())
        await async_wait_until(lambda: len(connection.sent) == 2)
        hosts._released("host-a", {"session_id": SID, "released": False, "copied": False, "boot": "boot-1"})
        with pytest.raises(stub.HostUnavailable, match="has not confirmed that it stopped") as refused:
            await behind
        assert "Nothing ran" in str(refused.value) and "`/host clear --force`" in str(refused.value)
        assert hosts.where(SID) == "host-a" and stub.was_placed(tmp_path)[SID] == "host-a"

        confirmed = asyncio.ensure_future(local())
        await async_wait_until(lambda: len(connection.sent) == 3)
        assert connection.sent[1:] == [{"op": "end", "session_id": SID}] * 2
        hosts._released("host-a", {"session_id": SID, "released": True, "copied": True, "boot": "boot-1"})
        assert await confirmed is None                              # it left: this message runs here
        assert hosts.where(SID) is None and stub.was_placed(tmp_path)[SID] == stub.RAN_HERE
    asyncio.run(run())


def test_only_the_process_that_ran_the_session_can_say_that_it_left(tmp_path, monkeypatch):
    """f07ab776ba38, 8811cef9abac; model `any-process-confirms`: the connection drops, another chat of the profile
    starts a new process on that computer, and that one, which holds no grant of this session, answered "copied":
    the turn ran here at once, or moved with no word that messages may be missing."""
    from fabric.session import stub

    async def run():
        hosts, first = holder(tmp_path), Connection()
        waiting = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", first)())
        await async_wait_until(lambda: first.sent)
        hosts._processes[str(tmp_path), "host-a"] = first
        await shown(hosts, first)
        hosts._ended(first)                                         # the connection drops mid-turn
        assert (await waiting)["failed"] is True
        second = hosts._processes[str(tmp_path), "host-a"] = Connection("boot-2")      # another chat's process
        local = pinned(tmp_path, monkeypatch, hosts, "", second)
        for _message in range(2):                                   # every message is refused; it is never asked
            with pytest.raises(stub.HostUnavailable, match="has not confirmed that it stopped"):
                await local()
        assert second.sent == [] and hosts.where(SID) == "host-a"

        there = Connection()
        there.host = "host-b"
        moved = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", there)())
        await async_wait_until(lambda: there.sent)
        hosts._turns[there.sent[0]["turn"]]["reply"] = "from host-b"
        hosts._done({"turn": there.sent[0]["turn"], "result": {}})
        assert (await moved)["left_silent"] == "host-a" and second.sent == []
    asyncio.run(run())


def test_a_gateway_that_restarted_runs_a_placed_chat_here_only_by_force_and_45_s_later(tmp_path, monkeypatch):
    """Model `restart-forgets` (card t_f608c341): the new gateway had forgotten the pool computer, and a cleared
    chat ran here while the process there could work for 30 s more."""
    from fabric.session import stub

    async def run():
        stub.note_placed(tmp_path, SID, "host-a")                   # what the gateway before this one wrote
        hosts, now = SessionHosts(asyncio.get_running_loop(), spawn=lambda *_a, **_k: pytest.fail("started")), [500.0]
        hosts._clock, hosts._started = (lambda: now[0]), now[0]
        local = pinned(tmp_path, monkeypatch, hosts, "", Connection())
        with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed that it stopped"):
            await local()
        assert stub.was_placed(tmp_path)[SID] == "host-a"
        # bd64609c0f16: `/host` names the computer the hand-over refuses for, not this gateway's
        assert hosts.where(SID) is None and hosts.where(SID, tmp_path) == "host-a"
        assert hosts.force_local(chat_key(tmp_path), SID, tmp_path) == "host-a"
        now[0] += STOP_AFTER_S - 1
        with pytest.raises(stub.HostUnavailable, match="again in 1 s"):
            await local()
        now[0] += 1
        assert await local() is None and stub.was_placed(tmp_path)[SID] == stub.RAN_HERE
        assert hosts.where(SID, tmp_path) is None
    asyncio.run(run())


def test_a_force_is_for_the_computer_and_the_handoff_it_was_given_for(tmp_path, monkeypatch):
    """05db8b6e4fb4, df5f74bc36e6, f545e206f414; model `force-names-nothing`: the force was a mark on the session
    id that only a local run removed, so it outlived a `/host` command and a move, and later let a plain
    `/host clear` leave another computer without its word."""
    from fabric.session import stub
    from gateway import slash_host

    async def run():
        hosts, answers = holder(tmp_path), []
        monkeypatch.setattr(hosts, "quiet_s", lambda _session_id, _host: STOP_AFTER_S + 60)

        async def leave(_session_id, _key=None):
            return answers.pop(0)
        monkeypatch.setattr(hosts, "_leave", leave)
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        command = lambda args: slash_host.run(
            args, store=store, session_key=key, host_id=lambda name: (True, name),
            force=lambda chat: hosts.force_local(chat, SID, tmp_path), unforce=hosts.unforce)
        hosts._where[SID] = (str(tmp_path), "host-a")
        stub.note_placed(tmp_path, SID, "host-a")

        assert "host-a" in command("clear --force") and hosts._forced == {key: (SID, "host-a")}
        command("host-a")                                           # any /host command after it ends the force
        assert hosts._forced == {}
        answers.append("silent")
        with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
            await pinned(tmp_path, monkeypatch, hosts, "", Connection())()

        assert "host-a" in command("clear --force")
        there, answers[:] = Connection(), ["left"]                  # repinned: it moves to host-b and runs there
        there.host = "host-b"
        moved = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", there)())
        await async_wait_until(lambda: there.sent)
        await shown(hosts, there)
        hosts._done({"turn": there.sent[0]["turn"], "result": {}})
        await moved
        assert hosts.where(SID) == "host-b" and hosts._forced == {}
        answers.append("silent")                                    # host-b goes silent; a plain clear, no force
        with pytest.raises(stub.HostUnavailable, match="host-b has not confirmed"):
            await pinned(tmp_path, monkeypatch, hosts, "", there)()
        assert hosts.where(SID) == "host-b" and stub.was_placed(tmp_path)[SID] == "host-b"
    asyncio.run(run())


@pytest.mark.parametrize("later", ["clear", ""])
def test_a_plain_host_command_after_a_forced_clear_withdraws_the_force(tmp_path, monkeypatch, later):
    """e120a2d43a7e, 4186b24ddc35; model `force-names-nothing` through `PinClear` with no pin: host-a holds rows that
    are not copied and is silent; `/host clear --force`, then a plain `/host clear` (or a bare `/host`). The
    message sent once host-a was quiet for 45 s is refused: the force is gone."""
    from fabric.session import stub
    from gateway import slash_host

    async def run():
        hosts = holder(tmp_path)
        monkeypatch.setattr(hosts, "quiet_s", lambda _session_id, _host: STOP_AFTER_S + 60)
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        command = lambda args: slash_host.run(
            args, store=store, session_key=key, host_id=lambda name: (True, name),
            force=lambda chat: hosts.force_local(chat, SID, tmp_path), unforce=hosts.unforce)
        hosts._where[SID] = (str(tmp_path), "host-a")               # it ran on host-a, whose connection is gone
        stub.note_placed(tmp_path, SID, "host-a")

        assert "Forced" in command("clear --force") and hosts._forced == {key: (SID, "host-a")}
        said = command(later)
        assert hosts._forced == {} and ("withdrawn" in said or later == "clear")
        with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
            await pinned(tmp_path, monkeypatch, hosts, "", Connection())()
        assert hosts.where(SID) == "host-a" and stub.was_placed(tmp_path)[SID] == "host-a"
        assert "withdrawn" not in command("")                       # said once
    asyncio.run(run())


def test_the_grant_is_asked_for_the_pin_the_handoff_was_decided_for(tmp_path, monkeypatch):
    """f30bf2ec8744; model `pin-read-twice`: the pin was read again for the grant, so one cleared meanwhile ended
    the message in KeyError('pin') and one changed meanwhile asked for a computer no leave was decided for."""
    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        host_pin.clear(store, key)                                  # `/host clear` landed after the gateway looked
        config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        with pytest.raises(host_pin.PinnedHostUnavailable) as waited:
            await holder(tmp_path).run(config, store, key, home=tmp_path, profile="default", session_id=SID,
                                       message="hello", chat=CHAT, pin="host-b", wait_s=0.0)
        assert waited.value.host == "host-b"
    asyncio.run(run())


def test_the_word_that_messages_may_be_missing_is_owed_until_a_reply_carried_it(tmp_path, monkeypatch):
    """Model `warning-forgotten` (card t_f608c341): the line was said only by the turn that asked the old computer
    to leave. When that turn did not answer, the next one saw "already there" and said nothing."""
    from fabric.session import stub

    async def run():
        hosts, there = holder(tmp_path), Connection()
        there.host = "host-b"
        hosts._where[SID] = (str(tmp_path), "host-a")               # it ran on host-a, whose process is gone
        first = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", there)())
        await async_wait_until(lambda: there.sent)
        hosts._done({"turn": there.sent[0]["turn"], "result": {"failed": True}})    # no reply came of it
        assert (await first)["final_response"] == ""

        again = holder(tmp_path)                                    # the gateway restarts in between
        second = asyncio.ensure_future(pinned(tmp_path, monkeypatch, again, "host-b", there)())
        await async_wait_until(lambda: len(there.sent) == 2)
        again._turns[there.sent[1]["turn"]]["reply"] = "from host-b"
        again._done({"turn": there.sent[1]["turn"], "result": {}})
        said = await second
        assert said["left_silent"] == "host-a"
        stub.said(tmp_path, SID, said["owed"])            # the reply that carried it was delivered

        third = asyncio.ensure_future(pinned(tmp_path, monkeypatch, again, "host-b", there)())
        await async_wait_until(lambda: len(there.sent) == 3)
        again._done({"turn": there.sent[2]["turn"], "result": {}})
        assert (await third)["left_silent"] == ""                   # said once
    asyncio.run(run())


def test_a_read_only_action_is_not_a_turns_reply(tmp_path):
    """fb09f8603fe3; model `reads-fill-reply`: a read carries no frame header and passes no fence, and its text
    became the reply of the turn it named."""
    async def run():
        hosts = holder(tmp_path)
        turn = waiting(hosts, "turn-1")
        read = {"op": "get_chat_info", "session_id": SID, "message_uid": "turn-1", "content": "from no grant"}
        assert not (await hosts.offer("host-a", "api_server", read))["success"] and turn["reply"] == ""
    asyncio.run(run())


def test_a_second_process_on_a_home_neither_runs_the_session_nor_says_it_left_while_the_first_is_in_its_turn(
        tmp_path):
    """Model `two-processes-one-home` (card t_f608c341): after a dropped connection the first process works on
    until it notices, and a message sent again started the same conversation in a second one."""
    here = process(tmp_path)
    first = here._turn_lock(SID)                                    # the earlier process, in its turn
    assert first is not None
    here.turn({"session_id": SID, "grant": grant("host-a", 1), "turn": "t1", "message": "hello"})
    op, said = here.link.asked[-1]
    assert op == "done" and said["result"]["failed"] and "earlier session process" in said["result"]["error"]
    assert here.lease.grant(SID) is None                            # nothing was adopted, pulled or shown
    assert here.leave(SID, wait_s=0.0)["copied"] is False
    first.close()                                                   # its turn is over
    assert here.leave(SID, wait_s=0.0)["copied"] is True


def test_a_process_that_holds_no_grant_does_not_say_copied_for_rows_an_earlier_one_left(tmp_path):
    """8811cef9abac, the pool computer's side: "no grant here" was read as "nothing of this stay is missing"."""
    from tests.fixtures.storage_seed import seed_messages, seed_session
    here = process(tmp_path)
    seed_session(home_store(here), SID, "cli")
    seed_messages(home_store(here), SID, {"role": "user", "content": "written by the process before this one"})
    assert here.lease.grant(SID) is None and here.leave(SID, wait_s=0.0)["copied"] is False
    acked(here.home, SID, 10 ** 15)                                 # the loop sent them since
    assert here.leave(SID, wait_s=0.0)["copied"] is True


def test_a_forced_local_run_waits_until_the_pool_computer_was_quiet_for_as_long_as_its_lease_lets_it_work(
        tmp_path, monkeypatch):
    """7b537d986aa8: only `/host clear --force` runs a chat here that its pool computer did not give back, and
    not before that computer has stopped itself."""
    from fabric.session import stub
    from gateway import slash_host

    async def run():
        hosts, quiet = holder(tmp_path), [STOP_AFTER_S - 5]
        monkeypatch.setattr(hosts, "quiet_s", lambda _session_id, _host: quiet[0])
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        force = lambda chat: hosts.force_local(chat, SID, tmp_path)     # what the gateway's handler passes
        said = slash_host.run("clear --force", store=store, session_key=key, force=force)
        assert "nothing to force" in said and hosts._forced == {}           # it is on no pool computer
        hosts._where[SID] = (str(tmp_path), "host-a")   # it ran on host-a, whose connection is gone
        stub.note_placed(tmp_path, SID, "host-a")
        local = pinned(tmp_path, monkeypatch, hosts, "", Connection())
        quiet[0] = STOP_AFTER_S + 60
        with pytest.raises(stub.HostUnavailable, match="has not confirmed"):     # quiet, and nobody forced it
            await local()
        quiet[0] = STOP_AFTER_S - 5
        assert "host-a" in slash_host.run("clear --force", store=store, session_key=key, force=force)
        with pytest.raises(stub.HostUnavailable, match="again in 5 s"):         # forced, and heard 40 s ago
            await local()
        assert hosts.where(SID) == "host-a"
        quiet[0] = STOP_AFTER_S
        assert await local() is None and hosts.where(SID) is None
        assert stub.was_placed(tmp_path)[SID] == stub.RAN_HERE and hosts._forced == {}
    asyncio.run(run())


@pytest.mark.parametrize("how", ["the run is no longer current", "the wait is cancelled"])
def test_a_turn_the_user_stops_is_stopped_on_its_computer(tmp_path, monkeypatch, how):
    """The operator's list, 1a: /stop ended the gateway's wait and the far turn went on."""
    async def run():
        hosts, connection, stopped = holder(tmp_path), Connection(), []
        turn = pinned(tmp_path, monkeypatch, hosts, "host-a", connection)
        waiting = asyncio.ensure_future(turn(cancelled=lambda: bool(stopped)))
        await async_wait_until(lambda: connection.sent)
        if how == "the wait is cancelled":
            waiting.cancel()
        else:
            stopped.append(True)
        await async_wait_until(lambda: len(connection.sent) == 2, timeout=10)
        assert connection.sent[1] == {"op": "stop", "turn": connection.sent[0]["turn"], "session_id": SID}
        if how != "the wait is cancelled":
            hosts._done({"turn": connection.sent[0]["turn"], "result": {"interrupted": True}})
            assert (await waiting)["interrupted"] is True and len(connection.sent) == 2
    asyncio.run(run())


def test_the_session_process_stops_the_turn_the_gateway_names(tmp_path):
    here = process(tmp_path)
    agent = here.fence.agents[SID] = Agent()
    here.on_message({"op": "stop", "session_id": SID, "turn": "t1"})
    assert agent.interrupts == [] and not here.stops        # no turn of it runs: nothing to stop, nothing kept
    here.turns[SID] = object()
    here.on_message({"op": "stop", "session_id": SID, "turn": "t1"})
    assert agent.interrupts == [("stopped by the user", False)] and here.stops == {"t1"}
    assert here.fence.stopped == {}                         # the user's stop is not the lease's


def test_a_process_that_refuses_to_start_says_why(tmp_path):
    """The operator's list, 8: an old grants FILE gave only 'did not start'."""
    from fabric.session.stub import HostUnavailable, _Process

    async def run():
        hosts = holder(tmp_path)
        connection = SimpleNamespace(ready=SimpleNamespace(wait=lambda _s: True, set=lambda: None), alive=True, host="host-a", refusal="",
                                     close=lambda: None)
        hosts._processes[str(tmp_path), "host-a"] = connection
        hosts._answer(connection, {"op": "hello", "error": "grants must be a directory"})
        with pytest.raises(HostUnavailable, match="did not start: grants must be a directory"):
            await hosts._process(tmp_path, "default", "host-a", {}, "")
        assert not hosts._processes and _Process is not None
    asyncio.run(run())


def test_a_turn_the_lease_stopped_is_said_and_a_turn_the_user_stopped_records_no_empty_reply(tmp_path, monkeypatch):
    """The operator's list, 3."""
    _key, result = off_host(tmp_path, monkeypatch, Placed({"final_response": "", "interrupted": True, "stopped": "lease"}))
    assert result["failed"] is True and "was stopped" in result["final_response"] and result["messages"] == []
    assert "Tools may already have run" in result["final_response"]
    _key, result = off_host(tmp_path, monkeypatch, Placed({"final_response": "", "interrupted": True}))
    assert result["interrupted"] is True and result["messages"] == [] and result["final_response"] == ""
    _key, result = off_host(tmp_path, monkeypatch, Placed({"final_response": "", "error": "the connection to host-a ended"}))
    assert "Tools may already have run" in result["final_response"]


def test_a_channel_with_a_model_of_its_own_is_refused(tmp_path, monkeypatch):
    """The operator's list, 7."""
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed, channel=SimpleNamespace(model="b", provider=""))
    assert placed.asked == [] and "channel's override" in result["final_response"]
    _key, result = off_host(tmp_path, monkeypatch, placed)
    assert len(placed.asked) == 1 and result["final_response"] == "ok"


# ---- the findings left open on hermes-agent#1688 (card t_e9af36c8)


def home_store(here):
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=here.home))


def test_a_profile_with_hooks_of_its_own_is_refused(tmp_path, monkeypatch):
    """e40193ab0855: the session process runs behind the pool host's gate only."""
    placed = Placed({"final_response": "ok"})
    hooks = {"hooks": {"pre_tool_call": [{"command": "/usr/local/bin/guard", "fail_closed": True}]}}
    _key, result = off_host(tmp_path, monkeypatch, placed, config=hooks)
    assert placed.asked == [] and "`hooks`" in result["final_response"] and "`/host clear`" in result["final_response"]
    _key, result = off_host(tmp_path, monkeypatch, placed, config={"terminal": {"backend": "local"}, "hooks": {}})
    assert len(placed.asked) == 1 and result["final_response"] == "ok"


def _gate(script, **more):
    return {"command": f"/usr/bin/python3 {script}", "matcher": "terminal|write_file", "timeout": 10, "fail_closed": True,
            **more}


@pytest.mark.parametrize("where", ["hooks-installed/current/hooks/gate.py", "the pool host's"])
def test_a_profile_whose_only_hook_is_the_fleets_gate_is_placed(tmp_path, monkeypatch, where):
    """The operator's ruling on card t_0147a99f (B1): the pool host's gate replaces the fleet's own, as for a
    worker loop (``kanban_loop_stub.derive_config``), so that hook does not keep a profile's chats off pool
    computers. The Studio's `daedalus-fable` carries exactly the first of these."""
    from hermes_cli.kanban_loop_stub import HOST_GATE, derive_config
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path / "root")
    gate = _gate(HOST_GATE) if "pool" in where else _gate(tmp_path / "root" / where)
    if "pool" in where:
        gate["command"] = f"/usr/bin/python3 -I {HOST_GATE}"
    release = tmp_path / "root" / "hooks-installed" / "d-a394fdc25b88" / "hooks"
    release.mkdir(parents=True)
    (release / "gate.py").write_text("")
    (release.parent.parent / "current").symlink_to("d-a394fdc25b88")     # as the installed tree is
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed, config={"hooks": {"pre_tool_call": [gate], "post_tool_call": []}})
    assert len(placed.asked) == 1 and result["final_response"] == "ok"
    sent = derive_config({"hooks": {"pre_tool_call": [gate]}})["hooks"]["pre_tool_call"]
    assert [hook["command"] for hook in sent] == [f"/usr/bin/python3 -I {HOST_GATE}"] and sent[0]["fail_closed"] is True


@pytest.mark.parametrize("hooks", [
    lambda gate: {"pre_tool_call": [gate, {"command": "/usr/local/bin/guard"}]},        # a second gate of its own
    lambda gate: {"pre_tool_call": [gate], "post_tool_call": [{"command": "/usr/bin/python3 /x/hooks/ledger.py"}]},
    lambda gate: {"pre_tool_call": [gate], "on_session_start": [gate]},                 # the gate, on another event
    lambda gate: {"pre_tool_call": [{**gate, "command": "/usr/bin/python3 /elsewhere/hooks/gate.py"}]},
    lambda gate: {"pre_tool_call": [{**gate, "command": gate["command"] + " /usr/local/bin/guard"}]},
    lambda gate: {"pre_tool_call": [{**gate, "command": gate["command"].replace("/hooks/gate.py", "/hooks/../x/hooks/gate.py")}]},
    lambda gate: {"pre_tool_call": [{**gate, "command": "/bin/sh " + gate["command"].split()[-1]}]},
    lambda gate: {"pre_tool_call": [{**gate, "command": "/usr/bin/python3 'unclosed"}]},
    lambda gate: {"post_tool_call": [gate]},
], ids=["and a second hook", "and a post_tool_call hook", "and on another event", "a gate.py outside the root",
        "two scripts in one command", "a path with ..", "not run by python", "a command that cannot be read",
        "only on another event"])
def test_a_profile_with_any_hook_but_the_fleets_gate_is_still_refused(tmp_path, monkeypatch, hooks):
    """B1, the other half of the ruling: any other hook still refuses. Nothing of it would run on a pool computer."""
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path / "root")
    placed = Placed({"final_response": "ok"})
    config = {"hooks": hooks(_gate(tmp_path / "root" / "hooks-installed/current/hooks/gate.py"))}
    _key, result = off_host(tmp_path, monkeypatch, placed, config=config)
    assert placed.asked == [] and "other than the fleet's tool gate" in result["final_response"]


@pytest.mark.parametrize("terminal, named", [
    ({"backend": "docker"}, "`docker`"),
    ({"env_type": "docker"}, "`docker`"),           # the legacy key, read when `backend` is absent
    ({"backend": "LOCAL "}, None),                  # the tool lowers and strips it too
    ({"backend": "podmanx"}, "`podmanx`"),          # a name no backend has is not the local shell
    ({"backend": ""}, "``"),
    ({"backend": ["docker"]}, "['docker']")])
def test_a_backend_named_in_the_profiles_config_is_refused_unless_it_is_local(tmp_path, monkeypatch, terminal, named):
    """f06bf3a95349, 9ac40c68f9a5: the session process runs its shell as the pool login, in no sandbox."""
    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed, config={"terminal": terminal})
    if named is None:
        assert len(placed.asked) == 1 and result["final_response"] == "ok"
    else:
        assert placed.asked == [] and named in result["final_response"] and "`/host clear`" in result["final_response"]


def test_a_backend_named_only_in_the_gateways_environment_is_refused(tmp_path, monkeypatch):
    """9ac40c68f9a5: with no terminal scope bound the tool reads TERMINAL_ENV of the process (the profile's `.env`,
    systemd, a launcher), and the config names nothing."""
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    placed = Placed({"final_response": "ok"})
    _key, result = off_host(tmp_path, monkeypatch, placed)
    assert placed.asked == [] and "`ssh`" in result["final_response"]
    monkeypatch.setenv("TERMINAL_ENV", "local")
    assert off_host(tmp_path, monkeypatch, placed)[1]["final_response"] == "ok"


def scoped_profile(tmp_path, config_yaml="", dotenv=""):
    home = tmp_path / "profiles" / "work"
    home.mkdir(parents=True)
    if config_yaml:
        (home / "config.yaml").write_text(config_yaml, encoding="utf-8")
    if dotenv:
        (home / ".env").write_text(dotenv, encoding="utf-8")
    return home


@pytest.mark.parametrize("way, named", [
    ("nothing", None),
    ("dotenv", "`docker`"), ("launch_env", "`ssh`"), ("config_backend", "`modal`"), ("config_env_type", "`daytona`"),
    ("managed", "`docker`"), ("unreadable", "cannot be read")])
def test_each_way_a_bound_terminal_policy_gets_its_backend_is_refused(tmp_path, monkeypatch, way, named):
    """9ac40c68f9a5: a gateway that serves several profiles binds each turn's terminal policy
    (``build_profile_terminal_scope``): the code default, the profile's `.env`, the launch environment, the profile's
    config (`backend`, else `env_type`), then the managed config. A policy that cannot be read is no local shell."""
    from terminal_backends import terminal_scope
    from hermes_cli import managed_scope
    monkeypatch.setenv("TERMINAL_ENV", "local")     # a bound policy never reads the process's
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "managed"))
    (tmp_path / "managed").mkdir()
    if way == "managed":
        (tmp_path / "managed" / "config.yaml").write_text("terminal:\n  backend: docker\n", encoding="utf-8")
    managed_scope.invalidate_managed_cache()
    home = scoped_profile(
        tmp_path, dotenv="TERMINAL_ENV=docker\n" if way == "dotenv" else "",
        config_yaml={"config_backend": "terminal:\n  backend: modal\n", "config_env_type": "terminal:\n  env_type: daytona\n",
                     "unreadable": "terminal: [unclosed\n"}.get(way, ""))
    policy = terminal_scope.prepare_profile_terminal_scope(
        home, env_overlay={"TERMINAL_ENV": "ssh"} if way == "launch_env" else None)
    token = terminal_scope.set_terminal_scope(policy)
    placed = Placed({"final_response": "ok"})
    try:
        _key, result = off_host(tmp_path, monkeypatch, placed)
    finally:
        terminal_scope.reset_terminal_scope(token)
        managed_scope.invalidate_managed_cache()
    if named is None:
        assert len(placed.asked) == 1 and result["final_response"] == "ok"
    else:
        assert placed.asked == [] and named in result["final_response"] and "`/host clear`" in result["final_response"]


def test_a_pin_set_after_the_gateway_looked_does_not_place_the_turn_unchecked(tmp_path, monkeypatch):
    """b363e8b41d78: the gateway checked the profile against its own reading of the pin and the stub read the pin
    again; a pin set between the two placed a turn that no check had seen."""
    import gateway.run
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: {"placement": {"sessions": "fabric"}})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        hosts = holder(tmp_path)
        real = host_pin.resolve

        def resolve(*found):
            answer = real(*found)
            host_pin.set_session_pin(store, key, "host-a")      # `/host host-a` lands right after the gateway looked
            return answer
        monkeypatch.setattr(host_pin, "resolve", resolve)
        monkeypatch.setattr(host_pin, "admit", lambda *_a, **_k: pytest.fail("the turn was placed"))
        return await fabric_turn.run_off_host(
            Runner(store, hosts), history=[], event_message_id=None, scheduled_heartbeat=False, message="hello",
            source=ALICE, session_id=SID, session_key=key, run_generation=1, context_prompt="")
    assert asyncio.run(run()) is None


def test_a_refusal_by_the_provider_on_the_pool_computer_is_a_refusal_here_too(tmp_path, monkeypatch):
    """9a3c55174287: the gateway's own record of the turn is written by what the result says; without the reason
    the refused message became an active row here, replayed to the model after `/host clear`."""
    placed = Placed({"final_response": "I can't help with that.", "failed": True, "completed": False,
                     "failure_reason": "content_policy_blocked"})
    _key, result = off_host(tmp_path, monkeypatch, placed)
    assert result["failure_reason"] == "content_policy_blocked" and result["agent_persisted"] is False
    assert "failure_reason" not in off_host(tmp_path, monkeypatch, Placed({"final_response": "ok"}))[1]


class NotPlaced:
    def __init__(self):
        self.asked = []

    async def run(self, config, _store, _key, **turn):
        self.asked.append(config)


def test_a_turn_that_runs_here_while_the_switch_is_off_is_known_when_the_switch_is_on_again(tmp_path, monkeypatch):
    """e8619d4f130d: `placement: {sessions: local}` and back, with the pin still set, resumed on the pool computer
    without the turns the gateway ran meanwhile."""
    from fabric.session import stub
    local = {"placement": {"sessions": "local"}}
    asked = NotPlaced()
    assert off_host(tmp_path, monkeypatch, asked, config=local)[1] is None
    assert asked.asked == [], "a profile that never placed a chat asks nothing while the switch is off"
    stub.note_placed(tmp_path, SID, "host-a")
    assert off_host(tmp_path, monkeypatch, asked, config=local)[1] is None and len(asked.asked) == 1

    async def run():
        hosts, left = holder(tmp_path), []
        hosts._where[SID] = (str(tmp_path), "host-a")

        async def leave(session_id, _key=None):
            left.append(session_id)
            return "left"
        monkeypatch.setattr(hosts, "_leave", leave)
        store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        store._db = None
        key = store.get_or_create_session(ALICE).session_key
        host_pin.set_session_pin(store, key, "host-a")
        turn = dict(home=tmp_path, profile="default", session_id=SID, message="hello", chat=CHAT)
        assert await hosts.run(local, store, key, **turn) is None
        assert left == [SID] and hosts.where(SID) is None and stub.was_placed(tmp_path)[SID] == stub.RAN_HERE
        fabric = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        with pytest.raises(stub.HostUnavailable, match="ran in the gateway since"):
            await hosts.run(fabric, store, key, **turn)
    asyncio.run(run())


def test_the_channels_system_instructions_reach_a_placed_turn(tmp_path, monkeypatch):
    """eeac28b5a3f0: the placed turn got the platform context only."""
    placed = Placed({"final_response": "ok"})
    off_host(tmp_path, monkeypatch, placed, channel=SimpleNamespace(model="", provider="", system_prompt="the channel's own"),
             context_prompt="platform context", channel_prompt=" the yaml hint ")
    assert placed.asked[0]["context_prompt"] == "platform context\n\nthe yaml hint\n\nthe channel's own"
    off_host(tmp_path, monkeypatch, placed, context_prompt="platform context")
    assert placed.asked[1]["context_prompt"] == "platform context"


def test_a_computer_whose_connection_dropped_did_not_leave_it_is_silent(tmp_path, monkeypatch):
    """62b49898744b: its last messages may be missing, and the reply did not say so."""
    async def run():
        hosts, connection = holder(tmp_path), Connection()
        assert await hosts._leave(SID) == "left"                    # this gateway never ran it anywhere
        hosts._where[SID] = (str(tmp_path), "host-a")               # it ran on host-a, whose process is gone
        assert await hosts._leave(SID) == "silent"
        waiting = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-b", connection)())
        await async_wait_until(lambda: connection.sent)
        hosts._done({"turn": connection.sent[0]["turn"], "result": {}})
        assert (await waiting)["left_silent"] == "host-a"
    asyncio.run(run())


def test_a_session_that_wrote_no_row_here_can_leave(tmp_path, monkeypatch):
    """cbed17af2c92: a first turn that failed before it wrote left a lease no move could take back."""
    from tests.fixtures.storage_seed import seed_messages, seed_session
    here = process(tmp_path)
    here.lease._post = lambda _path, _body: {"released": [SID]}
    here.lease.adopt(grant("host-a", 1), here.lease.now())
    monkeypatch.setattr(here, "_central", lambda _name, _sid: None)
    assert here._copied(SID)
    seed_session(home_store(here), SID, "cli")
    seed_messages(home_store(here), SID, {"role": "user", "content": "written here, in no copy"})
    assert not here._copied(SID)
    assert here.leave(SID, wait_s=0.0) == {"session_id": SID, "released": False, "copied": False, "boot": ""}


def test_rows_the_loop_has_not_acknowledged_with_their_summary_tree_are_not_copied(tmp_path, monkeypatch):
    """c737c90b5a9a: the receiver's position counts rows; the loop withholds its acknowledgement while the tree is
    owed (tests/fabric/test_sync_loop.py), and a session does not leave before it."""
    here = process(tmp_path)
    here.lease.adopt(grant("host-a", 2), here.lease.now())
    monkeypatch.setattr(here, "_central", lambda _name, _sid: {"host": "host-a", "epoch": 2, "version": 7})
    assert not here._copied(SID)
    acked(here.home, SID, 7)
    assert here._copied(SID)


def test_a_chat_with_messages_only_the_gateway_has_is_not_placed(tmp_path, monkeypatch):
    """982b1970ddee: a copy that lags the gateway's own messages passed for the conversation. Nothing copies a
    gateway-run chat yet, so one that was never placed and has messages is refused."""
    from fabric.session.stub import HostUnavailable

    async def run():
        hosts, connection = holder(tmp_path), Connection()
        with pytest.raises(HostUnavailable, match="before it was pinned"):
            await pinned(tmp_path, monkeypatch, hosts, "host-a", connection)(has_history=True)
        assert connection.sent == []
        waiting = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", connection)())
        await async_wait_until(lambda: connection.sent)
        await shown(hosts, connection)
        hosts._done({"turn": connection.sent[0]["turn"], "result": {}})
        await waiting
        again = asyncio.ensure_future(pinned(tmp_path, monkeypatch, hosts, "host-a", connection)(has_history=True))
        await async_wait_until(lambda: len(connection.sent) == 2)     # placed before: its messages are in the copy
        hosts._done({"turn": connection.sent[1]["turn"], "result": {}})
        await again
    asyncio.run(run())


def test_two_chats_placed_in_the_same_instant_are_both_noted(tmp_path, monkeypatch):
    """36c6f5f86068: read, then replace, from two threads."""
    import threading
    from fabric.session import stub
    read, second = stub.was_placed, []

    def slow_read(home, *name):
        held = read(home, *name)
        if not second:
            second.append(threading.Thread(target=stub.note_placed, args=(tmp_path, "the-other", "host-b")))
            second[0].start()
            second[0].join(0.5)      # without the lock it writes now, and the write below loses it
        return held
    monkeypatch.setattr(stub, "was_placed", slow_read)
    stub.note_placed(tmp_path, SID, "host-a")
    second[0].join(30)
    assert read(tmp_path) == {SID: "host-a", "the-other": "host-b"}


def test_a_frame_is_the_reply_of_its_own_sessions_turn_on_its_own_computer_only(tmp_path):
    """e45251ce1919: the turn id alone bound a frame to the turn that waits."""
    async def run():
        hosts = holder(tmp_path)
        a = Far(hosts, "host-a")
        await a.hold(grant("host-a", 1))
        other = waiting(hosts, "turn-of-another", session_id="another-session")
        refused = await a.reply("turn-of-another", "not this session's")
        assert not refused["success"] and other["reply"] == ""
        action = {"op": "send", "session_id": SID, "message_uid": "turn-of-another", "part": 0, "chat_id": "123"}
        forged = {**framed(a, action), "session_id": "another-session", "content": "under another session's name"}
        refused = await hosts.offer("host-a", "api_server", forged)
        assert not refused["success"] and refused["code"] == "fenced" and other["reply"] == ""
        elsewhere = waiting(hosts, "turn-on-host-b", host="host-b")
        assert not (await a.reply("turn-on-host-b", "from the wrong computer"))["success"] and elsewhere["reply"] == ""
        mine = waiting(hosts, "turn-1")
        assert (await a.reply("turn-1", "its own"))["success"] and mine["reply"] == "its own"
    asyncio.run(run())


def test_a_model_call_no_lease_here_covers_stops_the_agent_that_makes_it(monkeypatch):
    """7aca01fa82e0: a delegate child that outlived its turn made model calls after every lease here was released;
    with a lease of another session here that ran out, only that session's turn was looked for."""
    from agent.subagents import registry
    here, orphan = Computer(), Agent()
    orphan.session_id = "a-child"
    monkeypatch.setitem(registry._active_subagents, "sub-1", {"subagent_id": "sub-1", "agent": orphan})
    here.fence.before_model_call(session_id="a-child")
    assert orphan.interrupts and orphan.interrupts[0][1] is True, "no lease is held here and the call went on"
    del orphan.interrupts[:]
    here.lease.adopt(grant("host-a", 1, "another"), here.lease.now())
    here.fence.before_model_call(session_id="a-child")
    assert orphan.interrupts == []                          # every lease held here allows work
    here.lease.stop("another", "the session leaves this computer")
    here.fence.before_model_call(session_id="a-child")
    assert orphan.interrupts


def test_a_turn_the_provider_refused_is_taken_out_of_what_the_next_turn_sends(tmp_path, monkeypatch):
    """fa7f57c5be47: the agent wrote the user row before the refusal, the owner of the transcript takes the turn
    out again, and the session process did not: every later turn on the computer was refused with it."""
    from tests.fixtures.storage_seed import seed_messages, seed_session
    here = process(tmp_path)
    store = home_store(here)
    seed_session(store, SID, "cli")
    seed_messages(store, SID, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"})

    class Refused:
        def run_conversation(self, user_message, conversation_history):
            row = seed_messages(store, SID, {"role": "user", "content": user_message})[0]
            return {"final_response": "I can't help with that.", "failed": True, "completed": False,
                    "failure_reason": "content_policy_blocked", "refused_turn_boundary_row_id": row}
    monkeypatch.setattr(session_host, "arrive", lambda *_a, **_k: False)
    monkeypatch.setattr(here, "_agent", lambda *_a: Refused())
    here.link.request = lambda op, **fields: here.link.asked.append((op, fields)) or {"success": True, "held": {SID: ""}}
    here.turn({"session_id": SID, "grant": grant("host-a", 1), "turn": "t1", "message": "the refused message"})
    asked = dict(here.link.asked)
    assert asked["frame"]["action"]["content"] == "I can't help with that." and asked["done"]["result"]["failed"] is True
    assert [row["content"] for row in here._history(SID)] == ["u1", "a1"]
    assert asked["done"]["result"]["failure_reason"] == "content_policy_blocked"     # 9a3c55174287


@pytest.mark.parametrize("boundary", [None, 10 ** 9])
def test_a_refused_turn_whose_row_was_never_written_takes_no_earlier_turn_out(tmp_path, monkeypatch, boundary):
    """6cb9a31469d7, 8c7099803ad2: the turn's first write can fail and the model is still asked. With no row of
    the refused turn the newest user turn is an earlier, answered one, and it was rewound."""
    from tests.fixtures.storage_seed import seed_messages, seed_session
    here = process(tmp_path)
    store = home_store(here)
    seed_session(store, SID, "cli")
    seed_messages(store, SID, {"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"})

    class Refused:
        def run_conversation(self, user_message, conversation_history):
            return {"final_response": "I can't help with that.", "failed": True, "completed": False,
                    "failure_reason": "content_policy_blocked", "refused_turn_boundary_row_id": boundary}
    monkeypatch.setattr(session_host, "arrive", lambda *_a, **_k: False)
    monkeypatch.setattr(here, "_agent", lambda *_a: Refused())
    here.link.request = lambda op, **fields: here.link.asked.append((op, fields)) or {"success": True, "held": {SID: ""}}
    here.turn({"session_id": SID, "grant": grant("host-a", 1), "turn": "t1", "message": "the refused message"})
    assert [row["content"] for row in here._history(SID)] == ["u1", "a1"]


# ---- the operator's send-back of hermes-agent#1772 at b8a9ceca7031, and the reader's probes (card t_f608c341)


class Coordinator:
    """The grant rule of hermes-home ``scripts/allocd.py`` ``SessionLeases.grant`` and ``release``, on the test's
    clock: another computer gets the session when its holder released it, or 75 s after the holder's last renewal
    with ``holder_quiet_s`` >= 45 in the ask. A refusal names the holder, as the coordinator's 409 does."""

    def __init__(self, now):
        self.now, self.row, self.asked = now, None, []

    def post(self, _path, body):
        self.asked.append(dict(body))
        row, at, host, quiet = self.row, self.now[0], body["host"], body.get("holder_quiet_s")
        if row is None:
            row = {"host": host, "epoch": 1}
        elif row["host"] != host:
            if not row.get("released") and (at - row["at"] < 75 or quiet is None or quiet < 45):
                said = json.dumps({"refused": True, "holder": row["host"], "epoch": row["epoch"]}).encode()
                raise urllib.error.HTTPError("u", 409, "refused", {}, io.BytesIO(said))
            row = {"host": host, "epoch": row["epoch"] + 1}
        self.row = {"host": row["host"], "epoch": row["epoch"], "at": at}
        return {"grant": grant(host, row["epoch"])}


class Rig:
    """A gateway's ``SessionHosts`` with a coordinator, a clock the test moves, and a connection per computer that
    was given one. A computer without one does not start."""

    def __init__(self, tmp_path, monkeypatch, hosts=None):
        from fabric.session import stub
        self.tmp, self.now, self.conns, self.answers = tmp_path, [1000.0], {}, False
        self.hosts = hosts or holder(tmp_path)
        self.restarted(self.hosts)
        self.coord = Coordinator(self.now)
        monkeypatch.setattr(stub, "http_post", lambda *_a: self.coord.post)
        self.store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path)
        self.store._db = None
        self.key = self.store.get_or_create_session(ALICE).session_key
        self.config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
        self.monkeypatch = monkeypatch

    def restarted(self, hosts):
        """*hosts* is the gateway from now on: its clock is the rig's, and it starts now."""
        from fabric.session import stub
        self.hosts = hosts
        hosts._clock = hosts._ownership._clock = lambda: self.now[0]
        hosts._started = hosts._ownership._started = self.now[0]

        async def start(_home, _profile, host, *_a):
            connection = self.conns.get(host)
            if connection is None:
                raise stub.HostUnavailable(f"The session process on {host} did not start. Nothing ran.")
            hosts._processes[str(self.tmp), host] = connection
            return connection
        hosts._process = start

    def computer(self, host):
        """*host* has a session process. With ``answers`` set it answers "the session leaves" at once: stopped,
        every row copied, the lease given back if it has it."""
        connection = self.conns[host] = Connection("boot-" + host)
        connection.host, sent = host, connection.send

        def send(message):
            sent(message)
            if message["op"] == "end" and self.answers:
                if self.coord.row["host"] == host:
                    self.coord.row["released"] = True
                self.hosts._loop.call_soon_threadsafe(self.hosts._released, host, {
                    "session_id": message["session_id"], "released": True, "copied": True, "boot": connection.boot})
        connection.send = send
        return connection

    def message(self, pin, session_id=SID, **more):
        """One message of the chat, pinned to *pin* ("" for none): the pin is stored, then the turn."""
        if pin:
            host_pin.set_session_pin(self.store, self.key, pin)
        else:
            host_pin.clear(self.store, self.key)
        return self.hosts.run(self.config, self.store, self.key, home=self.tmp, profile="default",
                              session_id=session_id, message="hello", chat=CHAT, pin=pin, wait_s=0.0, **more)

    async def turn(self, host, reply="ok", result=None):
        """A message pinned to *host* whose turn is sent, held there unless *result* says it failed, and done."""
        connection = self.conns[host]
        before = len(connection.sent)
        waiting = asyncio.ensure_future(self.message(host))
        await async_wait_until(lambda: waiting.done() or any(m["op"] == "turn" for m in connection.sent[before:]))
        if waiting.done():
            return await waiting
        sent = connection.sent[-1]
        if result is None:
            assert (await shown(self.hosts, connection, self.coord.row["epoch"]))["held"] == {SID: ""}
        self.hosts._turns[sent["turn"]]["reply"] = reply
        self.hosts._done({"turn": sent["turn"], "result": result or {}})
        return await waiting

    async def placed_after(self, host, messages=3):
        """Messages pinned to *host*, 1000 s apart, until one is granted; fails after *messages*."""
        for _message in range(messages):
            self.now[0] += 1000
            try:
                return await self.turn(host)
            except host_pin.PinnedHostUnavailable:
                continue
        pytest.fail(f"{host} was never granted; the last ask: {self.coord.asked[-1]}, the row: {self.coord.row}")

    def command(self, args, session_id=SID, has_history=False):
        from gateway import slash_host
        return slash_host.run(
            args, store=self.store, session_key=self.key, config=self.config,
            host_id=lambda name: (True, name if name.startswith("host-") else None),
            running_on=lambda _key: self.hosts.where(session_id, self.tmp) or "the-gateway",
            force=lambda key: self.hosts.force_local(key, session_id, self.tmp), unforce=self.hosts.unforce,
            outlook=lambda _key: slash_host.outlook_of(self.hosts, session_id, self.tmp, has_history))


REFUSED = {"failed": True, "error": "UnpushedRows"}     # the process's own word that the turn did not start


@pytest.mark.parametrize("then", ["host-c", "host-b"])
def test_a_first_turn_its_computer_refused_does_not_keep_the_chat_from_another_computer(tmp_path, monkeypatch, then):
    """The send-back's 1; model `quiet-of-the-place-only`: host-b took the grant and refused the turn before it held
    the session. The gateway rightly did not record host-b as the session's place, and so sent no quiet time with
    the next ask: the coordinator, which had host-b as holder, granted no other computer, ever."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-b"), rig.computer("host-c")
        assert (await rig.turn("host-b", reply="", result=REFUSED))["failed"] is True
        rig.answers = True
        assert (await rig.placed_after(then))["final_response"] == "ok"
        assert rig.hosts.where(SID, tmp_path) == then
    asyncio.run(run())


@pytest.mark.parametrize("old", ["left", "silent", "kept its lease"])
@pytest.mark.parametrize("then", ["host-c", "host-a"])
def test_a_move_whose_new_computer_never_ran_the_chat_can_go_on_to_any_computer(tmp_path, monkeypatch, old, then):
    """The send-back's 1, the other rows of the reader's table: the chat left host-a (which said so, did not
    answer, or said so while its call that gives the lease back failed) for host-b, and host-b never started or
    refused the turn. Pinned to a third computer, or back to host-a, it was never granted."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a"), rig.computer("host-c")
        await rig.turn("host-a")
        if old == "silent":
            del rig.hosts._processes[str(tmp_path), "host-a"]      # its connection is gone
            rig.now[0] += 1000
            with pytest.raises(stub.HostUnavailable, match="host-b did not start"):
                await rig.message("host-b")
        else:
            moving = asyncio.ensure_future(rig.message("host-b"))
            await async_wait_until(lambda: rig.conns["host-a"].sent[-1]["op"] == "end")
            rig.coord.row["released"] = old == "left"
            rig.hosts._released("host-a", {"session_id": SID, "released": old == "left", "copied": True,
                                           "boot": "boot-host-a"})
            with pytest.raises((stub.HostUnavailable, host_pin.PinnedHostUnavailable)):
                await moving
            assert rig.hosts.where(SID, tmp_path) == stub.LEFT
        rig.answers = True
        assert (await rig.placed_after(then))["final_response"] == "ok"
    asyncio.run(run())


@pytest.mark.parametrize("old", ["left", "silent"])
def test_a_chat_goes_back_after_the_new_computer_refused_it(tmp_path, monkeypatch, old):
    """The send-back's 1: host-b took the grant of the move and refused the turn (rows of an earlier stay are not
    copied yet). Pinned back to host-a, the chat was never granted: nothing told the coordinator about host-b."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a"), rig.computer("host-b")
        await rig.turn("host-a")
        rig.answers = True
        if old == "silent":
            del rig.hosts._processes[str(tmp_path), "host-a"]
            rig.now[0] += 1000
        assert (await rig.turn("host-b", reply="", result=REFUSED))["failed"] is True
        assert rig.hosts.where(SID, tmp_path) != "host-b"
        assert (await rig.placed_after("host-a"))["final_response"] == "ok"
    asyncio.run(run())


def test_a_gateway_that_restarted_learns_the_sessions_holder_from_the_refusal(tmp_path, monkeypatch):
    """Model `quiet-of-the-place-only`, over a restart: the new gateway remembers no grant. The coordinator's
    refusal names the holder, and the next ask says how long this gateway has not heard that one."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-b"), rig.computer("host-c")
        assert (await rig.turn("host-b", reply="", result=REFUSED))["failed"] is True
        rig.restarted(holder(tmp_path))
        rig.now[0] += 1000
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await rig.turn("host-c")
        assert "holder_quiet_s" not in rig.coord.asked[-1]
        assert (await rig.turn("host-c"))["final_response"] == "ok"
        assert rig.coord.asked[-1]["holder_quiet_s"] >= 45
    asyncio.run(run())


def test_a_computer_that_then_says_the_chat_left_it_is_owed_no_line(tmp_path, monkeypatch):
    """The send-back's 2; model `late-left-keeps-warning`: host-a answered too late on the first try and host-b got
    no grant. On the next message host-a said that the chat left with every row copied, and host-b's reply still
    said that host-a's last messages may be missing."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a")
        await rig.turn("host-a")
        monkeypatch.setattr(stub, "LEAVE_WAIT_S", 0.05)
        with pytest.raises(host_pin.PinnedHostUnavailable):
            await rig.message("host-b")
        assert stub.left_silent(tmp_path, SID) == ["host-a"]
        monkeypatch.setattr(stub, "LEAVE_WAIT_S", 90.0)
        rig.computer("host-b")
        rig.answers = True                                          # host-a answers now
        assert (await rig.placed_after("host-b"))["left_silent"] == "" and stub.left_silent(tmp_path, SID) == []
    asyncio.run(run())


@pytest.mark.parametrize("command", ["", "clear", "host-a", "typo-host", "--force", "clear now", "host-a extra",
                                     "bad!name"])
def test_every_host_command_ends_a_force_a_refused_one_too(tmp_path, monkeypatch, command):
    """The send-back's 3 (rule R1); model `rejected-keeps-force`: a `/host` command that was refused (a name that
    is no fleet host, a word too many, an unknown flag) returned before the force was withdrawn, and the next
    message ran here by a force given for a handoff that was no longer asked for."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a")
        await rig.turn("host-a")
        del rig.hosts._processes[str(tmp_path), "host-a"]
        assert "Forced" in rig.command("clear --force")
        assert "withdrawn" in rig.command(command) or command == "clear"
        assert rig.hosts._forced == {}
        rig.now[0] += 100
        with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
            await rig.message("")
    asyncio.run(run())


def test_a_force_ends_when_the_chat_went_on_in_another_session(tmp_path, monkeypatch):
    """The send-back's 3; model `force-outlives-new`: the force was kept by session id, so `/new`, `/host` commands
    in the new session and `/resume` of the first left it armed. It is the chat's: a `/host` command in any
    session of the chat ends it, and so does a turn of another session."""
    from fabric.session import stub

    async def run():
        for between in ("command", "turn"):
            (tmp_path / between).mkdir()
            rig = Rig(tmp_path / between, monkeypatch)
            rig.computer("host-a")
            await rig.turn("host-a")
            del rig.hosts._processes[str(rig.tmp), "host-a"]
            assert "Forced" in rig.command("clear --force")
            if between == "turn":                                   # /new, and a message of the new session
                assert await rig.message("", session_id="the-new-session") is None
            else:                                                   # /new, and `/host` there
                rig.command("", session_id="the-new-session")
            rig.now[0] += 100
            with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
                await rig.message("")                               # /resume of the first, and a message
    asyncio.run(run())


def test_a_turn_that_was_sent_is_not_said_to_have_run_nothing(tmp_path, monkeypatch):
    """The send-back's 4: the owner stopped a turn that ran on host-b while the connection was already broken. The
    failed `stop` was reported as "ended before the turn was sent. Nothing ran."; tools may have run."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = rig.computer("host-b")
        sent = there.send

        def send(message):
            if message["op"] == "stop":
                raise BrokenPipeError()
            sent(message)
        there.send = send
        result = await rig.message("host-b", cancelled=lambda: bool(there.sent))    # stopped once it was sent
        assert result["failed"] is True and "the connection to host-b ended" in result["error"]
    asyncio.run(run())


@pytest.mark.parametrize("how", ["the send fails", "the wait is stopped"])
def test_a_turn_that_was_never_held_leaves_the_chat_where_it_was(tmp_path, monkeypatch, how):
    """The send-back's 5 and 7 (rules R6, R4); model `unheld-stays-placed`: the placed file names the new computer
    from the moment the turn is sent. A send that failed, or a wait the owner stopped before the computer answered
    that the turn did not start, left it there for good, and an earlier "it left" was lost: the next `/host clear`
    was refused until forced. What the file said before is put back once the computer cannot have run it."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = rig.computer("host-b")
        stub.note_placed(tmp_path, SID, stub.LEFT)                  # it left a computer before, and said so
        if how == "the send fails":
            def broken(_message):
                raise BrokenPipeError()
            there.send = broken
            with pytest.raises(stub.HostUnavailable, match="Nothing ran"):
                await rig.message("host-b")
        else:
            waiting = asyncio.ensure_future(rig.message("host-b"))
            await async_wait_until(lambda: there.sent)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert rig.hosts.where(SID) == "host-b"                 # it may still start there: nothing said no
            rig.hosts._done({"turn": there.sent[0]["turn"], "result": REFUSED})    # and now it did
        assert stub.was_placed(tmp_path)[SID] == stub.LEFT and rig.hosts.where(SID) is None
        assert await rig.message("") is None                        # `/host clear`: it runs here, unforced
    asyncio.run(run())


def test_host_says_on_no_computer_and_promises_no_move_the_next_message_refuses(tmp_path, monkeypatch):
    """The send-back's 6 (rule R2); models `status-says-gateway-for-left` and `pin-promises-a-refused-move`: of a
    chat that left its computer `/host` said "Running on <the gateway>", and `/host <name>` said "It applies from
    the next message" of a chat that ran in the gateway since, whose next pinned message is refused."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        stub.note_placed(tmp_path, SID, stub.LEFT)
        said = rig.command("")
        assert "On no computer" in said and "the-gateway" not in said
        assert "applies from the next message" in rig.command("host-b")
        assert await rig.message("") is None                        # a turn in the gateway
        said = rig.command("host-b")
        assert "will be refused" in said and "applies from the next message" not in said
        with pytest.raises(stub.HostUnavailable, match="ran in the gateway since"):
            await rig.message("host-b")
    asyncio.run(run())


def test_the_switch_set_back_to_local_lets_a_placed_chat_leave_before_the_gateway_restarts(tmp_path, monkeypatch):
    """The send-back's 8: the stated undo was "`local`, then restart", and after the restart no process is left that
    can say the chat stopped, so every chat last on a pool computer was refused until someone forced it. The undo
    that works: set `local` while the gateway runs. The chat's next message asks its computer to leave, and runs
    here. A chat that was not messaged before the restart needs `/host clear --force`, 45 s after it."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a")
        await rig.turn("host-a")
        rig.config["placement"]["sessions"], rig.answers = "local", True
        ran = rig.hosts.run(rig.config, rig.store, rig.key, home=tmp_path, profile="default", session_id=SID,
                            message="hello", chat=CHAT)             # the pin is still stored, and is not read
        assert await ran is None and stub.was_placed(tmp_path)[SID] == stub.RAN_HERE
        assert rig.conns["host-a"].sent[-1] == {"op": "end", "session_id": SID}

        stub.note_placed(tmp_path, "another-chat", "host-a")        # one that got no message before the restart
        rig.restarted(holder(tmp_path))
        another = lambda: rig.hosts.run(rig.config, rig.store, rig.key, home=tmp_path, profile="default",
                                        session_id="another-chat", message="hello", chat=CHAT)
        with pytest.raises(stub.HostUnavailable, match="host-a has not confirmed"):
            await another()
        assert rig.hosts.force_local(rig.key, "another-chat", tmp_path) == "host-a"
        rig.now[0] += STOP_AFTER_S
        assert await another() is None
    asyncio.run(run())


def test_a_placed_file_that_cannot_be_read_is_moved_aside_and_breaks_no_turn(tmp_path, monkeypatch):
    """The send-back's 9; model `damaged-file-runs-at-once`: a placed file that was not JSON raised out of every
    turn of the profile, also with the switch off, and `/host` blamed the stored pin. It is moved aside and read
    as empty. A chat this gateway does not remember then runs here once the gateway has been up for 45 s: until
    then a pool computer could still be in a turn of it."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a")
        await rig.turn("host-a")                                    # a chat this gateway remembers
        (tmp_path / stub.PLACED_FILE).write_text("{not json", encoding="utf-8")
        assert stub.was_placed(tmp_path) == {} and (tmp_path / host_pin.PLACED_DAMAGED).read_text() == "{not json"
        assert host_pin.placed_once(tmp_path) and "cannot be read" not in rig.command("")
        assert (await rig.turn("host-a"))["final_response"] == "ok"     # it goes on where it is
        rig.config["placement"]["sessions"] = "local"               # also off
        unknown = lambda: rig.hosts.run(rig.config, rig.store, rig.key, home=tmp_path, profile="default",
                                        session_id="a-chat-it-does-not-remember", message="hello", chat=CHAT)
        with pytest.raises(stub.HostUnavailable, match="again in 45 s"):
            await unknown()
        rig.now[0] += STOP_AFTER_S
        assert await unknown() is None
    asyncio.run(run())


@pytest.mark.parametrize("was_there", ["this gateway held it there", "the placed file says so", "never"])
def test_a_line_is_owed_of_a_computer_the_chat_was_on_and_not_of_one_a_turn_was_only_sent_to(
        tmp_path, monkeypatch, was_there):
    """Model `in-flight-computer-warned`, and the design's own breaks on two earlier versions of this rule (card
    t_f608c341; 1 fault, 20 steps, and 2 faults, 21 steps): host-a ran the chat and holds rows that are not copied;
    its process is replaced, or the gateway restarts; a turn sent to host-a is stopped before it held the session;
    the chat moves to host-b. "A turn was only sent there" must not hide what was written there before, whether
    this gateway remembers it or only the placed file does: host-b's reply says that host-a's last messages may be
    missing. Of a computer that never held the chat it says nothing."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a"), rig.computer("host-b")
        if was_there == "this gateway held it there":
            await rig.turn("host-a")
            rig.computer("host-a").boot = "boot-2"                  # another process there since
        elif was_there == "the placed file says so":
            stub.note_placed(tmp_path, SID, "host-a")               # written by the gateway before this one
        sent = rig.conns["host-a"].sent
        waiting = asyncio.ensure_future(rig.message("host-a"))
        await async_wait_until(lambda: sent)
        waiting.cancel()                                            # the owner stops it before host-a held it
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert rig.hosts.where(SID, tmp_path) == "host-a"
        assert (await rig.placed_after("host-b"))["left_silent"] == ("" if was_there == "never" else "host-a")
    asyncio.run(run())


def test_a_turn_that_was_never_held_puts_nothing_back_once_the_chat_went_on(tmp_path, monkeypatch):
    """Card t_f608c341: a turn sent to host-b was stopped before host-b held the chat, and host-b said nothing. The
    chat then ran on host-c. When host-b's connection ended later, what the placed file said before the turn to
    host-b must not come back: the chat is on host-c."""
    from fabric.session import stub

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = rig.computer("host-b")
        rig.computer("host-c")
        waiting = asyncio.ensure_future(rig.message("host-b"))
        await async_wait_until(lambda: there.sent)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert (await rig.placed_after("host-c"))["final_response"] == "ok"
        rig.hosts._ended(there)
        await async_wait_until(lambda: (str(tmp_path), "host-b") not in rig.hosts._processes)
        assert rig.hosts.where(SID, tmp_path) == "host-c" and stub.was_placed(tmp_path)[SID] == "host-c"
    asyncio.run(run())
