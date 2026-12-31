"""Paths of a chat's placement that the independent read of hermes-agent#1772 found (card t_f608c341, round 5),
each replayed on the gateway's stub and, where the far side matters, on the real session host, lease client and
holder link. The model is skill ``verify-session-placement``; a test names its configuration."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from fabric.lease import STOP_AFTER_S
from fabric.session import host as session_host
from fabric.session import stub
from gateway import fabric_turn, host_pin, slash_host
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from tests.fabric.test_session_host import ALICE, CHAT, REFUSED, SID, Connection, Rig, Runner, holder, pinned, process
from tests.waiting import async_wait_until


class RealFar(Connection):
    """The real ``SessionHost`` (its lease client and holder link) behind the gateway's connection object. Its asks
    go through ``SessionHosts._answer`` on a thread, as the connection's reader does. The clock is the rig's."""

    def __init__(self, rig, tmp, host):
        super().__init__("boot-" + host)
        self.host, self.rig, self.runs, self.pull = host, rig, [], None
        self.far = process(tmp / ("far-" + host), name=host)
        self.far.boot = self.boot
        self.far.link = SimpleNamespace(request=self._request, closed=False)
        clock = lambda: rig.now[0]
        self.far.lease._clock, self.far.lease._renewed_at = clock, clock()
        self.far.holder._clock, self.far.holder._answered_at = clock, clock()
        self.far.lease._post = self._post
        self.far._agent = lambda *_a: SimpleNamespace(run_conversation=self._run, interrupt=lambda *_a, **_k: None)
        self.far._history = lambda _sid: []
        self.far._copied = lambda _sid: True

    def _run(self, user_message, conversation_history):
        self.runs.append(user_message)
        return {"final_response": "ok from " + self.host, "completed": True}

    def _request(self, op, **fields):
        return self.rig.hosts._answer(self, {"op": op, **fields})

    def _post(self, path, body):
        row = self.rig.coord.row
        if path == "/session/renew":
            answers = []
            for held in body["grants"]:
                if (row["host"], row["epoch"]) == (held["host"], held["epoch"]) and not row.get("released"):
                    row["at"] = self.rig.now[0]
                    answers.append({"session_id": held["session_id"], "result": "renewed", "grant": held})
                else:
                    answers.append({"session_id": held["session_id"], "result": "moved", "epoch": row["epoch"]})
            return {"v": 1, "coordinator_epoch": 1, "answers": answers}
        if path == "/session/release":
            row["released"] = True
            return {"released": [held["session_id"] for held in body["grants"]]}
        return {}

    def send(self, message):
        self.sent.append(message)
        self.far.on_message(json.loads(json.dumps(message)))

    async def seconds(self, count):
        """*count* seconds of the far process's two loops."""
        for second in range(count):
            self.rig.now[0] += 1
            await asyncio.to_thread(self.far.lease_tick)
            await asyncio.to_thread(self.far.tick, second % 5 == 0)

    def asked_to_leave(self):
        return [message for message in self.sent if message["op"] == "end"]


def real(rig, tmp, monkeypatch, host="host-b"):
    far = rig.conns[host] = RealFar(rig, tmp, host)

    def arrive(*_a, **_k):
        if far.pull is not None:
            assert far.pull.wait(30)
        return False
    monkeypatch.setattr(session_host, "arrive", arrive)
    return far


async def slow_first_turn(rig, far, **more):
    """A message pinned to *far*'s computer, whose process takes 50 s to start (90 are allowed): the grant is too
    old to work under by then, the turn is answered "did not start", and the process keeps the lease."""
    start = rig.hosts._process

    async def slow(*found):
        process = await start(*found)
        rig.now[0] += 50
        return process
    rig.hosts._process = slow
    first = await rig.message(far.host, **more)
    rig.hosts._process = start
    assert first["failed"] and far.runs == []


@pytest.mark.parametrize("before", ["its first message", "a move from host-a"])
def test_a_computer_that_kept_the_lease_of_a_turn_it_refused_is_the_place_and_is_asked_to_leave(
        tmp_path, monkeypatch, before):
    """The read's finding 1; model `hold-not-recorded`. The process lives on, renews, and its hold is accepted. With
    nothing recording it as the place, no message asked it to leave and host-c was never granted: each message
    waited 600 s and failed."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        if before != "its first message":
            rig.computer("host-a")
            await rig.turn("host-a")
            rig.answers = True
        there = real(rig, tmp_path, monkeypatch)
        await slow_first_turn(rig, there, has_history=before != "its first message")
        await there.seconds(30)                                     # it renews, and shows its hold
        assert rig.hosts.where(SID, tmp_path) == "host-b" and stub.was_placed(tmp_path) == {SID: "host-b"}
        assert "Running on host-b" in rig.command("")
        rig.computer("host-c")
        assert (await rig.turn("host-c"))["final_response"] == "ok" and there.asked_to_leave()
    asyncio.run(run())


def test_a_new_session_of_the_chat_asks_the_computer_that_kept_the_earlier_ones_lease_to_leave(tmp_path, monkeypatch):
    """The read: "`/new` does not help". The chat's new session, pinned to host-c, was refused by the holder for as
    long as host-b lived: host-b held the chat for the earlier session, and nothing asked it to leave."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = real(rig, tmp_path, monkeypatch)
        await slow_first_turn(rig, there)
        await there.seconds(30)
        elsewhere = rig.computer("host-c")
        waiting = asyncio.ensure_future(rig.message("host-c", session_id="20261226_020000_0a0b0c0d"))   # after /new
        await async_wait_until(lambda: elsewhere.sent or waiting.done())
        assert elsewhere.sent and there.asked_to_leave() and stub.was_placed(tmp_path)[SID] == stub.LEFT
        waiting.cancel()
    asyncio.run(run())


def test_a_turn_stopped_while_it_pulled_and_sent_again_leaves_no_computer_that_holds_the_chat_unknown(
        tmp_path, monkeypatch):
    """The read's second trigger: the owner stops a slow first turn and sends the message again before host-b
    answered. The second is answered "busy" and takes the first one's record with it; the first then holds."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = real(rig, tmp_path, monkeypatch)
        there.pull = threading.Event()
        first = asyncio.ensure_future(rig.message("host-b"))
        await async_wait_until(lambda: there.sent)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await async_wait_until(lambda: len(there.sent) == 2)        # the stop went out
        assert "busy" in (await rig.message("host-b"))["error"]
        there.pull.set()
        await async_wait_until(lambda: SID not in there.far.turns)
        await there.seconds(10)
        assert there.runs == [] and rig.hosts.where(SID, tmp_path) == "host-b"
        rig.computer("host-c")
        assert (await rig.turn("host-c"))["final_response"] == "ok" and there.asked_to_leave()
    asyncio.run(run())


def test_a_computer_that_shows_a_hold_for_a_chat_that_ran_here_since_is_told_to_leave(tmp_path, monkeypatch):
    """Model `holder-kept-while-here`: after the refused first turn the pin is cleared and the chat runs in the
    gateway, before host-b's first hold. Written down as the place, host-b would get the chat's next pinned
    message without what ran here; left alone, it would hold the chat and its lease for as long as it lives."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = real(rig, tmp_path, monkeypatch)
        await slow_first_turn(rig, there)
        assert await rig.message("") is None and stub.was_placed(tmp_path) == {SID: stub.RAN_HERE}
        await there.seconds(30)
        await async_wait_until(lambda: rig.coord.row.get("released"))
        assert there.asked_to_leave() and rig.hosts.where(SID, tmp_path) is None
        assert "will be refused" in rig.command("host-b")           # and `/host` says what that pin will do
    asyncio.run(run())


def test_a_line_stays_owed_of_a_computer_that_says_left_after_another_one_was_granted(tmp_path, monkeypatch):
    """Found by the model in this round (`left-clears-after-a-grant`): host-a did not answer, so its line is owed.
    host-b was granted, pulled, and did not start. host-a then says "left, every row copied", which took the line
    away: but host-b pulled before those rows were copied, and under the same grant it does not pull again."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-a")
        await rig.turn("host-a")
        rig.computer("host-b")
        monkeypatch.setattr(stub, "LEAVE_WAIT_S", 0.05)
        rig.now[0] += 1000
        assert (await rig.turn("host-b", reply="", result=REFUSED))["failed"]
        assert stub.left_silent(tmp_path, SID) == ["host-a"] and rig.hosts.where(SID, tmp_path) == "host-a"
        monkeypatch.setattr(stub, "LEAVE_WAIT_S", 90.0)
        rig.answers = True                                          # host-a answers now: left, every row copied
        assert (await rig.turn("host-b"))["left_silent"] == "host-a"
    asyncio.run(run())


# ---- a turn that never ran is not history (the read's finding 2)


async def persisted(store, key, session_id, result):
    """*result* written by the gateway's own transcript writer; the transcript after it."""
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import AsyncSessionStore
    runner = object.__new__(GatewayRunner)
    runner.session_store, runner._session_db = store, store._db
    runner._async_session_store = AsyncSessionStore(store)

    async def nothing(*_a, **_k):
        return None
    runner._refresh_agent_cache_message_count = nothing
    runner._take_steer_before_eviction = runner._evict_cached_agent = runner._queue_steer_after_eviction = (
        lambda *_a, **_k: None)
    prepared = SimpleNamespace(history=[], persist_user_message=None, message_text="hello", persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner=None)
    entry = store.entry_for(key)
    early, hidden, overflow = runner._hmwa_classify_turn_failure(result, [], entry)
    await runner._hmwa_persist_turn_transcript(
        event=MessageEvent(text="hello", source=ALICE, message_id="m1"), source=ALICE, session_entry=entry,
        session_key=key, agent_result=result, agent_messages=result.get("messages") or [], prepared=prepared,
        response=result["final_response"], agent_failed_early=early, hidden_reasoning_incomplete=hidden,
        is_context_overflow_failure=overflow)
    return store.load_transcript(session_id)


@pytest.mark.parametrize("how", ["the computer refused the turn", "the process did not start", "the chat's model choice"])
def test_a_first_message_that_was_refused_before_it_ran_does_not_bar_the_chat_from_pool_computers(
        tmp_path, monkeypatch, how):
    """The gateway writes the refused message and its refusal into its transcript, so the next pinned message "had
    history" and was refused for good: "ran in the gateway before it was pinned". Only `/new` helped."""
    import gateway.run
    rigs = []
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: rigs[0].config)
    monkeypatch.setattr(gateway.run, "_get_channel_override", lambda found, *_a, **_k: found)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rigs.append(rig)
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        entry = store.get_or_create_session(ALICE)
        key, session_id = entry.session_key, entry.session_id
        host_pin.set_session_pin(store, key, "host-b")
        runner = Runner(store, rig.hosts, model_choice={"model": "x"} if "model" in how else None)
        if "refused" in how:
            rig.computer("host-b")

        def turn(history):
            return fabric_turn.run_off_host(
                runner, history=history, event_message_id=None, scheduled_heartbeat=False, message="hello",
                source=ALICE, session_id=session_id, session_key=key, run_generation=1, context_prompt="")
        waiting = asyncio.ensure_future(turn([]))
        if "refused" in how:
            there = rig.conns["host-b"]
            await async_wait_until(lambda: there.sent)
            rig.hosts._done({"turn": there.sent[0]["turn"], "result": REFUSED})
        history = await persisted(store, key, session_id, await waiting)
        assert any(row.get("role") == "user" for row in history)    # the transcript does hold the refused message
        runner._choice = None
        there = rig.computer("host-b")                              # host-b is healthy now
        waiting = asyncio.ensure_future(turn(history))
        await async_wait_until(lambda: waiting.done() or there.sent)
        assert there.sent and there.sent[0]["has_history"] is False, waiting.done() and waiting.result()
        waiting.cancel()
    asyncio.run(run())


# ---- `/host` says what the next message will do (the read's R3)


class Gateway(Runner, slash_host.GatewayHostCommandMixin):
    def __init__(self, store, hosts=None):
        super().__init__(store, hosts)

        async def get(source):
            return store.get_or_create_session(source)
        self.async_session_store = SimpleNamespace(get_or_create_session=get)

    def _check_slash_access(self, *_a):
        return None

    def _session_key_for_source(self, source):
        return self.session_store.get_or_create_session(source).session_key


def test_host_says_that_a_chat_with_messages_of_its_own_will_be_refused_when_it_is_pinned(tmp_path, monkeypatch):
    """`/host host-b` said "It applies from the next message" in a chat that already had messages, and the next
    message was refused: the command read only the placed file, which has no entry for a chat never placed."""
    import gateway.run
    config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: config)
    monkeypatch.setattr(slash_host, "fleet_host_id", lambda name: (True, name))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        entry = store.get_or_create_session(ALICE)
        gateway_, command = Gateway(store), lambda args: SimpleNamespace(source=ALICE, get_command_args=lambda: args)
        fresh = await gateway_._handle_host_command(command("host-b"))
        assert "applies from the next message" in fresh             # no message yet: the pin can move it
        store.append_to_transcript(entry.session_id, {"role": "user", "content": "hi"})
        store.append_to_transcript(entry.session_id, {"role": "assistant", "content": "hello"})
        said = await gateway_._handle_host_command(command("host-b"))
        assert "will be refused" in said and "applies from the next message" not in said
        assert "will be refused" in await gateway_._handle_host_command(command(""))
        with pytest.raises(stub.HostUnavailable, match="before it was pinned"):
            await holder(tmp_path).run(config, store, entry.session_key, home=tmp_path, profile="default",
                                       session_id=entry.session_id, message="hi", chat=CHAT, has_history=True)
    asyncio.run(run())


def test_host_says_sent_not_confirmed_of_a_turn_in_flight_and_what_a_clear_then_does(tmp_path, monkeypatch):
    """Model `status-names-unconfirmed`: with a first turn sent to host-b and not yet held, `/host` said "Running
    on host-b", and `/host clear` said the chat runs on any host; the next message was refused for host-b."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there = rig.computer("host-b")
        first = asyncio.ensure_future(rig.message("host-b"))
        await async_wait_until(lambda: there.sent)
        said = rig.command("")
        assert "A turn was sent to host-b, which has not confirmed" in said and "Running on" not in said
        cleared = rig.command("clear")
        assert "asks host-b to stop" in cleared and "until then it is refused" in cleared
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(stub.HostUnavailable, match="host-b has not confirmed"):
            await rig.message("")
    asyncio.run(run())


def test_host_says_that_the_next_message_waits_after_a_placed_file_was_lost(tmp_path, monkeypatch):
    """Model `status-hides-the-wait`: `/host` said "Running on (the gateway)" and the message was refused for 45 s."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.restarted(rig.hosts)                                    # the gateway started just now
        (tmp_path / stub.PLACED_FILE).write_text("{not json", encoding="utf-8")
        said = rig.command("")
        assert "refused for another 45 s" in said and "after that it runs on the-gateway" in said
        assert "refused for another 45 s" in rig.command("clear")
        with pytest.raises(stub.HostUnavailable, match="again in 45 s"):
            await rig.message("")
        rig.now[0] += STOP_AFTER_S
        assert "Running on the-gateway" in rig.command("") and await rig.message("") is None
    asyncio.run(run())


# ---- switched off, `/host` answers whatever the hand-over's own state is (the sixth read's finding 7)

LOCAL_NOTE = " `placement.sessions` is `local` for this profile, so a pin does nothing yet."


def _unreadable_transcript(store, _home):
    def load(_session_id):
        raise OSError("the transcript cannot be read")
    store.load_transcript = load


def _unopenable_placed_file(_store, home):
    placed = home / stub.PLACED_FILE
    placed.write_text("{}", encoding="utf-8")
    placed.chmod(0)
    try:
        placed.read_text(encoding="utf-8")
    except PermissionError:
        return
    pytest.skip("this user opens a file of mode 0")


def _host_gateway(tmp_path, monkeypatch, config):
    import gateway.run
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: config)
    monkeypatch.setattr(slash_host, "fleet_host_id", lambda name: (True, name))
    monkeypatch.setattr(slash_host, "this_host", lambda _key="": "the-gateway")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    store.get_or_create_session(ALICE)
    return store, Gateway(store), lambda args: SimpleNamespace(source=ALICE, get_command_args=lambda: args)


@pytest.mark.parametrize("config", [{}, {"placement": {"sessions": "local"}}])
@pytest.mark.parametrize("broken", [_unreadable_transcript, _unopenable_placed_file])
def test_switched_off_host_and_host_clear_answer_when_the_hand_overs_state_cannot_be_read(
        tmp_path, monkeypatch, broken, config):
    """Switched off, `/host`, `/host clear` and `/host clear --force` raised when the transcript could not be read
    or the placed file could not be opened: both were read for the reply's outlook, which only a profile switched
    on has. Before the hand-over they answered."""
    async def run():
        store, gateway_, command = _host_gateway(tmp_path, monkeypatch, config)
        broken(store, tmp_path)
        assert await gateway_._handle_host_command(command("")) == "No host pin. Running on the-gateway." + LOCAL_NOTE
        cleared = "Host pin cleared. This chat runs on any host. It applies from the next message; a running turn " \
                  "is not moved."
        assert await gateway_._handle_host_command(command("clear")) == cleared
        assert await gateway_._handle_host_command(command("clear --force")) == (
            cleared + " This conversation is on no pool computer of this gateway, so there is nothing to force.")
        assert await gateway_._handle_host_command(command("")) == (
            "No host pin: cleared for this chat. Running on the-gateway." + LOCAL_NOTE)
    asyncio.run(run())


ON = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}


def test_a_host_clear_that_fails_has_not_stored_the_clear(tmp_path, monkeypatch):
    """`/host clear` stored the clear and then read the outlook for its reply: when that read failed, the owner saw
    an error for a command that had worked."""
    async def run():
        store, gateway_, command = _host_gateway(tmp_path, monkeypatch, ON)
        assert "Pinned this conversation to host-b" in await gateway_._handle_host_command(command("host-b"))
        _unopenable_placed_file(store, tmp_path)
        with pytest.raises(OSError):
            await gateway_._handle_host_command(command("clear"))
        key = gateway_._session_key_for_source(ALICE)
        assert host_pin.resolve(store, key, ON) == host_pin.Pin("host-b", host_pin.SESSION)
    asyncio.run(run())


def test_host_clear_does_not_read_the_transcript(tmp_path, monkeypatch):
    """Switched on, a transcript that could not be read made `/host clear` raise, though its reply says nothing
    the transcript decides: the owner could not clear the pin of exactly the chat that was in trouble. The bare
    `/host` of a pinned chat does say it, and still fails."""
    async def run():
        store, gateway_, command = _host_gateway(tmp_path, monkeypatch, ON)
        assert "Pinned this conversation to host-b" in await gateway_._handle_host_command(command("host-b"))
        (tmp_path / stub.PLACED_FILE).write_text("{}", encoding="utf-8")       # the profile placed a chat once
        _unreadable_transcript(store, tmp_path)
        with pytest.raises(OSError):
            await gateway_._handle_host_command(command(""))
        assert (await gateway_._handle_host_command(command("clear"))).startswith("Host pin cleared.")
        key = gateway_._session_key_for_source(ALICE)
        assert host_pin.resolve(store, key, ON).cleared
    asyncio.run(run())


# ---- the stop, the force and the damaged file


def test_a_stop_that_lands_while_the_process_starts_sends_no_turn(tmp_path, monkeypatch):
    """The stop was looked for only while the grant was waited for and after the turn was sent: a message stopped
    while its computer's process started was sent all the same, and ran."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        there, stopped, start = rig.computer("host-b"), [], rig.hosts._process

        async def starts(*found):
            stopped.append(True)                                    # /stop, while ssh and the imports run
            return await start(*found)
        rig.hosts._process = starts
        with pytest.raises(host_pin.PinWaitCancelled):
            await rig.message("host-b", cancelled=lambda: bool(stopped))
        assert there.sent == [] and rig.hosts.where(SID, tmp_path) is None and stub.was_placed(tmp_path) == {}
    asyncio.run(run())


def test_a_force_counts_the_quiet_of_a_computer_it_never_heard_from_the_turn_it_sent_there(tmp_path, monkeypatch):
    """A computer this gateway never heard counted as quiet since the gateway's start, so a force given 1 s after a
    turn was sent there ran the chat here at once, with that turn perhaps still on its way."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.now[0] += 1000                                          # the gateway has been up for long
        there = rig.computer("host-b")
        first = asyncio.ensure_future(rig.message("host-b"))
        await async_wait_until(lambda: there.sent)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert rig.hosts.force_local(rig.key, SID, tmp_path) == "host-b"       # `/host clear --force`
        rig.now[0] += 1
        with pytest.raises(stub.HostUnavailable, match="send the message again in 44 s"):
            await rig.message("")
        rig.now[0] += 44
        assert await rig.message("") is None
    asyncio.run(run())


def test_the_wait_after_a_lost_placed_file_counts_from_the_gateways_start_not_from_its_first_placed_use(
        tmp_path, monkeypatch):
    """The wait was counted from when the gateway made its ``SessionHosts``, at the first turn that needs it: a
    gateway ten hours up, switch off, still refused that chat's first message for 45 s, after every restart."""
    monkeypatch.setattr(psutil.Process, "create_time", lambda _self: time.time() - 36000)
    (tmp_path / stub.PLACED_FILE).write_text("{not json", encoding="utf-8")

    async def run():
        hosts = holder(tmp_path)
        assert await pinned(tmp_path, monkeypatch, hosts, "", Connection())() is None
    asyncio.run(run())


def test_a_good_placed_file_written_meanwhile_is_not_moved_aside_as_the_damaged_one(tmp_path, monkeypatch):
    """Two readers of a damaged file: the second moved aside the good file the first one's turn had written."""
    (tmp_path / stub.PLACED_FILE).write_text("{bad", encoding="utf-8")
    read, seen = stub._read_noted, []

    def reads(path):
        found = read(path)
        if not seen:                # this reader saw the damaged file; another turn moves it and notes its chat
            seen.append(found)
            path.replace(tmp_path / host_pin.PLACED_DAMAGED)
            stub.note_placed(tmp_path, SID, "host-a")
        return found
    monkeypatch.setattr(stub, "_read_noted", reads)
    assert seen == [] and stub.was_placed(tmp_path) == {SID: "host-a"} and seen == [None]
    assert (tmp_path / host_pin.PLACED_DAMAGED).read_text(encoding="utf-8") == "{bad"
