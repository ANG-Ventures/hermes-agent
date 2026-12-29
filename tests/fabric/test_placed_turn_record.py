"""The gateway's own record of a turn that ran on a pool computer (card t_0147a99f, fault F-A).

Seen on real hosts: a gateway that was killed, or stopped, while a turn was on a pool computer had no row of that
message. The pool computer had it and answered it with the next one; once the chat ran in the gateway again
(`/host clear`), the message was not in what the model was sent. A turn the gateway runs itself has its message in
the transcript from the start of the turn (the agent writes it); a turn sent to a pool computer had it only when the
turn's result came back."""
import asyncio

import pytest

from gateway import fabric_turn, host_pin
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from tests.fabric.test_session_host import ALICE, Rig, Runner, async_wait_until, shown
from tests.fabric.test_session_placement_paths import persisted


def users(history):
    return [row.get("content") for row in history if row.get("role") == "user"]


def chat(tmp_path, monkeypatch, steps):
    """*steps*(rig, store, key, session_id, turn): a chat pinned to host-b, and ``turn(text, history)``, the turn path
    a message takes (``fabric_turn.run_off_host``)."""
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
        host_pin.set_session_pin(store, entry.session_key, "host-b")
        runner = Runner(store, rig.hosts)
        rig.computer("host-b")

        def turn(text, history, message_id="m1"):
            return asyncio.ensure_future(fabric_turn.run_off_host(
                runner, history=history, event_message_id=None, scheduled_heartbeat=False, message=text,
                inbound_message_id=message_id, source=ALICE, session_id=entry.session_id,
                session_key=entry.session_key, run_generation=1, context_prompt=""))
        await steps(rig, store, entry.session_key, entry.session_id, turn)
    asyncio.run(run())


async def sent_to(rig, waiting, count=1):
    there = rig.conns["host-b"]
    await async_wait_until(lambda: waiting.done() or sum(m["op"] == "turn" for m in there.sent) >= count)
    assert not waiting.done(), waiting.result()
    return [m for m in there.sent if m["op"] == "turn"][-1]


async def answered(rig, waiting, reply="host-b answers", result=None, count=1):
    sent = await sent_to(rig, waiting, count)
    if result is None:
        await shown(rig.hosts, rig.conns["host-b"], rig.coord.row["epoch"])
    rig.hosts._turns[sent["turn"]]["reply"] = reply
    rig.hosts._done({"turn": sent["turn"], "result": result or {}})
    return await waiting


def test_a_message_sent_to_a_pool_computer_is_in_the_gateways_record_before_its_turn_ends(tmp_path, monkeypatch):
    """F-A. The gateway dies while the turn is on host-b (here: the wait is cancelled, as a stop of the gateway
    does it; a kill leaves the same state). Its record must hold the message: host-b has it."""
    async def steps(rig, store, _key, session_id, turn):
        waiting = turn("the code word is BANANA", [])
        await sent_to(rig, waiting)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        # written by a thread the stop does not end
        history = await async_wait_until(lambda: users(store.load_transcript(session_id)) and store.load_transcript(session_id))
        assert users(history) == ["the code word is BANANA"]
        assert [row.get("message_id") for row in history if row.get("role") == "user"] == ["m1"]
    chat(tmp_path, monkeypatch, steps)


def test_a_turn_that_was_answered_is_in_the_gateways_record_once(tmp_path, monkeypatch):
    """The row written when the turn was sent is the turn's own: its end writes the reply and no second copy."""
    async def steps(rig, store, key, session_id, turn):
        result = await answered(rig, turn("hello", []))
        history = await persisted(store, key, session_id, result)
        assert [(row["role"], row["content"]) for row in history if row["role"] in ("user", "assistant")] == [
            ("user", "hello"), ("assistant", "host-b answers")]
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("result", [{"failed": True, "error": "RuntimeError: the model call failed"}, {}],
                         ids=["the turn failed there", "the turn gave no reply"])
def test_a_turn_that_failed_on_the_pool_computer_is_in_the_gateways_record_once(tmp_path, monkeypatch, result):
    """The gateway's writer adds the message of a failed turn itself, for a turn it ran: not a second time here."""
    async def steps(rig, store, key, session_id, turn):
        failed = await answered(rig, turn("hello", []), reply="", result=result)
        assert failed["failed"] is True
        assert users(await persisted(store, key, session_id, failed)) == ["hello"]
    chat(tmp_path, monkeypatch, steps)


def test_the_turn_a_restart_resumes_adds_no_empty_message_to_the_gateways_record(tmp_path, monkeypatch):
    """F-A as the kill showed it: the gateway resumes the interrupted turn with an empty message (the message is the
    transcript's last row, where the turn runs). Its record had ``user: ''`` in the place of the message."""
    async def steps(rig, store, key, session_id, turn):
        waiting = turn("the code word is BANANA", [])
        await sent_to(rig, waiting)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await async_wait_until(lambda: users(store.load_transcript(session_id)))
        rig.conns["host-b"].sent.clear()
        resumed = await answered(rig, turn("", store.load_transcript(session_id), message_id=None),
                                 reply="host-b answers: BANANA")
        history = await persisted(store, key, session_id, resumed)
        assert [(row["role"], row["content"]) for row in history if row["role"] in ("user", "assistant")] == [
            ("user", "the code word is BANANA"), ("assistant", "host-b answers: BANANA")]
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_was_not_sent_is_not_in_the_gateways_record(tmp_path, monkeypatch):
    """A turn refused before it was sent ran nowhere: the row is written only for a turn a computer was sent."""
    async def steps(rig, store, _key, session_id, turn):
        del rig.conns["host-b"]         # the session process does not start
        refused = await turn("hello", [])
        assert "did not start" in refused["final_response"]
        assert users(store.load_transcript(session_id)) == []
    chat(tmp_path, monkeypatch, steps)
