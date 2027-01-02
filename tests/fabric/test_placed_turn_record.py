"""The gateway's own record of a turn that ran on a pool computer (card t_0147a99f, fault F-A).

Seen on real hosts: a gateway that was killed, or stopped, while a turn was on a pool computer had no row of that
message. The pool computer had it and answered it with the next one; once the chat ran in the gateway again
(`/host clear`), the message was not in what the model was sent. A turn the gateway runs itself has its message in
the transcript from the start of the turn (the agent writes it); a turn sent to a pool computer had it only when the
turn's result came back."""
import asyncio
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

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
        runner = rig.runner = Runner(store, rig.hosts)
        rig.computer("host-b")

        def turn(text, history, message_id="m1", persist=None, pictures=()):
            runner.pictures = pictures
            return asyncio.ensure_future(fabric_turn.run_off_host(
                runner, history=history, event_message_id=None, scheduled_heartbeat=False, message=text, persist=persist,
                inbound_message_id=message_id, source=ALICE, session_id=entry.session_id,
                session_key=entry.session_key, run_generation=1, context_prompt=""))
        await steps(rig, store, entry.session_key, entry.session_id, turn)
    asyncio.run(run())


async def sent_to(rig, waiting, count=1, host="host-b"):
    there = rig.conns[host]
    await async_wait_until(lambda: waiting.done() or sum(m["op"] == "turn" for m in there.sent) >= count)
    assert not waiting.done(), waiting.result()
    return [m for m in there.sent if m["op"] == "turn"][-1]


def began(rig):
    """host-b says that the last turn it was sent began: until then its messages wait, also when their rows are there."""
    there = rig.conns["host-b"]
    rig.hosts._answer(there, {"op": "began", "turn": [m for m in there.sent if m["op"] == "turn"][-1]["turn"]})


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
    writing, stopped, write = threading.Event(), threading.Event(), fabric_turn._write_held

    def held_open(*args):
        writing.set()
        stopped.wait(30)    # a hang guard: the test sets it
        return write(*args)
    monkeypatch.setattr(fabric_turn, "_write_held", held_open)

    async def steps(rig, store, _key, session_id, turn):
        waiting = turn("the code word is BANANA", [])
        await sent_to(rig, waiting)
        await async_wait_until(writing.is_set, what="the write of the sent message's row to begin")
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert users(store.load_transcript(session_id)) == []
        stopped.set()       # written by a thread the stop does not end
        history = await async_wait_until(lambda: users(store.load_transcript(session_id)) and store.load_transcript(session_id))
        assert users(history) == ["the code word is BANANA"]
        assert [row.get("message_id") for row in history if row.get("role") == "user"] == ["m1"]
    chat(tmp_path, monkeypatch, steps)


async def stopped_while_its_send_returns(rig, turn, stop=lambda: None):
    """host-b has the message "pay the invoice once" and its send returns after the turn was stopped."""
    returns, there = threading.Event(), rig.conns["host-b"]
    send = there.send

    def late(message):
        send(message)
        if message["op"] == "turn":
            returns.wait(30)    # a hang guard: set below
    there.send = late
    waiting = turn("pay the invoice once", [])
    await sent_to(rig, waiting)
    stop()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    returns.set()


def test_a_turn_the_user_stops_while_its_send_returns_is_in_the_gateways_record(tmp_path, monkeypatch):
    """Card t_e2cd020c. The row's write was begun only by the turn's own task, which the stop ends, and `/stop` lets
    the waiting copy go: host-b had the message and the gateway had it nowhere."""
    async def steps(rig, store, _key, session_id, turn):
        current = [True]
        monkeypatch.setattr(Runner, "_run_still_current_fn", lambda *_a: lambda: current[0])
        await stopped_while_its_send_returns(rig, turn, lambda: current.__setitem__(0, False))
        await async_wait_until(lambda: users(store.load_transcript(session_id)), what="the sent message's row")
        assert users(store.load_transcript(session_id)) == ["pay the invoice once"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_late_row_that_cannot_be_written_leaves_the_waiting_copy(tmp_path, monkeypatch):
    """The gateway's stop ended the turn, so no end of it writes the row: the copy on disk is the only one."""
    def fails(*_args):
        raise OSError("the disk is full")

    async def steps(rig, _store, _key, session_id, turn):
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))      # what is asked last runs last
        monkeypatch.setattr(fabric_turn, "_write_held", fails)
        await stopped_while_its_send_returns(rig, turn)
        left = await asyncio.to_thread(fabric_turn.waiting, tmp_path, session_id)
        assert [entry["message"] for entry in left] == ["pay the invoice once"]
    chat(tmp_path, monkeypatch, steps)


def test_a_turn_goes_on_when_what_follows_its_send_fails(tmp_path, monkeypatch):
    """The row's write runs with the send: an OSError of it is not "the connection ended, nothing ran". Its message
    waits on until a row of it is seen."""
    def fails(*_args):
        raise OSError("the disk is full")

    async def steps(rig, _store, _key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "_write_held", fails)
        result = await answered(rig, turn("hello", []))
        assert result["final_response"] == "host-b answers" and result["user_row_written"] is False
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["hello"]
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
        # before the stop: one that lands between the send and the row's write leaves no row to wait for
        await async_wait_until(lambda: users(store.load_transcript(session_id)), what="the sent message's row")
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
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


# ---- round three (the independent read): P1-1, P1-2, P2-1


def spoken_rows(history):
    return [(row["role"], row["content"]) for row in history if row["role"] in ("user", "assistant")]


@pytest.mark.parametrize("verdict", [{"failed": True, "failure_reason": "content_policy_blocked"},
                                     {"failed": True, "compression_exhausted": True}],
                         ids=["the provider refused the message", "the conversation is too long"])
def test_a_message_the_provider_refused_is_not_sent_to_the_model_again(tmp_path, monkeypatch, verdict):
    """P1-1. The row written when the turn was sent stayed after a refusal: once the chat ran in the gateway again
    (`/host clear`) the refused text was sent with every later message, and each was refused. A turn the gateway
    runs itself leaves no such row (the refused turn is taken out, an overflow writes nothing)."""
    async def steps(rig, store, key, session_id, turn):
        first = await answered(rig, turn("hello", []))
        await persisted(store, key, session_id, first)
        refused = await answered(rig, turn("REFUSE this", store.load_transcript(session_id), message_id="m2"),
                                 reply="The provider refused that message.", result=verdict, count=2)
        history = await persisted(store, key, session_id, refused)
        assert spoken_rows(history) == [("user", "hello"), ("assistant", "host-b answers")]
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("result", [{"already_ran": True}, {"stopped": "its lease ended"}, {"failed": True, "error": "x"}],
                         ids=["it ran there before", "the lease stopped it", "it gave no reply"])
def test_a_message_a_pool_computer_was_sent_is_never_called_not_processed(tmp_path, monkeypatch, result):
    """The record closed such a turn with "Your request was not processed. Send it again", though its tools may have
    run on the computer: a model that reads the record once the chat runs here again is told to expect a repeat."""
    from agent.turn_failure_copy import PARTIAL_FAILED_TURN_NOTICE

    async def steps(rig, store, key, session_id, turn):
        ended = await answered(rig, turn("pay the invoice", []), reply="", result=result)
        history = await persisted(store, key, session_id, ended)
        assert spoken_rows(history) == [("user", "pay the invoice"), ("assistant", PARTIAL_FAILED_TURN_NOTICE)]
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_is_too_long_keeps_its_placeholder_in_the_gateways_record(tmp_path, monkeypatch):
    """Prism dc0eec10a9c2. The full text written at the send is taken back, and the row a turn that runs here
    leaves in its place (the placeholder, the text kept for display only) was skipped as "written already"."""
    from agent.message_metadata import OVERSIZED_USER_PROMPT, WITHHELD_PROMPT

    async def steps(rig, store, key, session_id, turn):
        refused = await answered(rig, turn("FAR TOO LONG", []), reply="That message is too long.",
                                 result={"failed": True, "failure_reason": "oversized_user_message"})
        history = await persisted(store, key, session_id, refused)
        rows = [row for row in history if row["role"] == "user"]
        assert [row["content"] for row in rows] == [OVERSIZED_USER_PROMPT]              # what the model is sent
        assert rows[0]["display_metadata"][WITHHELD_PROMPT] == "hello"                  # what the owner is shown
        assert "FAR TOO LONG" not in str([row["content"] for row in history])
    chat(tmp_path, monkeypatch, steps)


def test_a_refused_message_is_taken_out_of_the_session_it_was_sent_for(tmp_path, monkeypatch):
    """Prism d29b8c1cf770. "The conversation is too long" resets the chat to a new session before the turn is
    written, and the take-back looked for the row in the new one: the old conversation kept the refused text."""
    async def steps(rig, store, key, session_id, turn):
        await persisted(store, key, session_id, await answered(rig, turn("hello", [])))
        refused = await answered(rig, turn("REFUSE this", store.load_transcript(session_id), message_id="m2"),
                                 reply="Too long.", result={"failed": True, "compression_exhausted": True}, count=2)
        assert store.reset_session(key).session_id != session_id        # the auto-reset comes first
        history = await persisted(store, key, session_id, refused)
        assert spoken_rows(history) == [("user", "hello"), ("assistant", "host-b answers")]
    chat(tmp_path, monkeypatch, steps)


async def error_after(rig, store, key, turn, before_the_error=lambda: None):
    """A placed turn is answered, and the gateway raises before it writes the result."""
    from types import SimpleNamespace

    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import AsyncSessionStore
    from gateway.session_context import _SESSION_TURN_EVENT

    event = MessageEvent(text="buy one ticket", source=ALICE, message_id="m1")
    bound = _SESSION_TURN_EVENT.set(event)      # as the gateway binds the turn's event around its run
    try:
        await answered(rig, turn("buy one ticket", []))
    finally:
        _SESSION_TURN_EVENT.reset(bound)
    before_the_error()
    writer = object.__new__(GatewayRunner)
    writer.session_store, writer._session_db = store, store._db
    writer._async_session_store = AsyncSessionStore(store)

    async def nothing(*_a, **_k):
        return None
    writer._hmwa_stop_typing_for_turn = nothing
    prepared = SimpleNamespace(history=[], persist_user_message=None, message_text="buy one ticket",
                               persist_user_timestamp=None, persist_user_display_kind=None,
                               persistence_owner=None, persistence_session_id=None)
    await writer._hmwa_agent_error_reply(RuntimeError("between the result and its writing"), event, ALICE,
                                         store.entry_for(key), key, prepared)


def test_an_error_after_a_placed_turn_was_sent_writes_its_message_once(tmp_path, monkeypatch):
    """P2-1. The writer of a turn that ended in an error looks for the mark of the turn's input and writes the
    message when it finds none. The row written at the send had no mark: the message was in the record twice."""
    async def steps(rig, store, key, session_id, turn):
        await error_after(rig, store, key, turn)
        assert users(store.load_transcript(session_id)) == ["buy one ticket"]
    chat(tmp_path, monkeypatch, steps)


async def killed_while_it_waits(rig, store, session_id, turn, text="the code word is BANANA"):
    """A message whose turn waits for host-b's session process when the gateway dies (the wait is cancelled; a
    kill leaves the same on disk). host-b's process starts after it."""
    asked, start = asyncio.Event(), rig.hosts._process

    async def slow(*_where):
        asked.set()
        await asyncio.Event().wait()    # the process is still starting when the gateway dies
    rig.hosts._process = slow
    waiting = turn(text, [])
    await asyncio.wait_for(asked.wait(), 10)
    assert users(store.load_transcript(session_id)) == []       # sent nowhere: no transcript has it
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    rig.hosts._process = start


@pytest.mark.parametrize("next_message", ["", "and the next one"], ids=["the restart resumes", "the user writes again"])
def test_a_message_that_waited_for_its_computer_when_the_gateway_died_is_sent_once(tmp_path, monkeypatch, next_message):
    """P1-2. Nothing held the message until its turn was sent, and the wait for the computer takes up to minutes:
    a gateway killed in it lost the message, and the turn its restart resumed sent the computer an empty one."""
    async def steps(rig, store, key, session_id, turn):
        await killed_while_it_waits(rig, store, session_id, turn)
        resumed = turn(next_message, [], message_id="m2" if next_message else None)
        sent = await sent_to(rig, resumed)
        want = ["the code word is BANANA", next_message] if next_message else ["the code word is BANANA"]
        assert sent["message"] == "\n\n".join(want)
        history = await persisted(store, key, session_id, await answered(rig, resumed, reply="BANANA it is"))
        # each message a row of its own (read as stored: a reader for the model joins two user rows in a row)
        assert spoken_rows(store.load_transcript(session_id, repair_alternation=False)) == [
            *(("user", text) for text in want), ("assistant", "BANANA it is")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
        again = turn("one more", history, message_id="m3")
        assert (await sent_to(rig, again, count=2))["message"] == "one more"    # recovered once
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_was_refused_before_it_was_sent_waits_no_more(tmp_path, monkeypatch):
    """The chat was told that nothing ran: the message is not kept for a later turn to send."""
    async def steps(rig, store, _key, session_id, turn):
        del rig.conns["host-b"]
        assert "did not start" in (await turn("hello", []))["final_response"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_waited_is_in_the_gateways_record_when_the_chat_runs_here_again(tmp_path, monkeypatch):
    """`/host clear` after the kill: the next turn runs in the gateway, whose record is the chat's from then on."""
    async def steps(rig, store, key, session_id, turn):
        await killed_while_it_waits(rig, store, session_id, turn)
        host_pin.clear(store, key)
        history = []                                                    # read before the turn, as the gateway reads it
        assert await turn("and here", history, message_id="m2") is None      # it runs here
        assert users(store.load_transcript(session_id)) == ["the code word is BANANA"]
        # Prism f94754b0bed1: the turn that runs here now is handed the message, not the history read before it
        assert users(history) == ["the code word is BANANA"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_message_the_user_stopped_while_it_waited_is_not_sent_with_the_next_one(tmp_path, monkeypatch):
    """Prism 62d5d6af6b1c: `/stop` cancels the turn's task after it made the run no longer current; the message
    stayed on disk and went out joined to the next message."""
    async def steps(rig, store, _key, session_id, turn):
        current = [True]
        monkeypatch.setattr(Runner, "_run_still_current_fn", lambda *_a: lambda: current[0])
        asked = asyncio.Event()

        async def slow(*_where):
            asked.set()
            await asyncio.Event().wait()
        start, rig.hosts._process = rig.hosts._process, slow
        waiting = turn("stop me", [])
        await asyncio.wait_for(asked.wait(), 10)
        current[0] = False
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert fabric_turn.waiting(tmp_path, session_id) == []
        current[0], rig.hosts._process = True, start
        again = turn("the next one", [], message_id="m2")
        assert (await sent_to(rig, again))["message"] == "the next one"
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_line_a_kill_cut_short_does_not_take_the_next_message_with_it(tmp_path):
    """Prism 26fadc4b6943: the next message was appended to the damaged line and both were read as nothing."""
    first = fabric_turn._entry("s1", "one", "m1", None)
    fabric_turn.hold(tmp_path, "s1", first)
    with open(fabric_turn._waiting_file(tmp_path, "s1"), "a", encoding="utf-8") as torn:
        torn.write('{"owner":')
    second = fabric_turn._entry("s1", "two", "m2", None)
    assert [entry["message"] for entry in fabric_turn.hold(tmp_path, "s1", second)] == ["one", "two"]
    fabric_turn.release(tmp_path, "s1", {first["owner"]})
    assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, "s1")] == ["two"]


@pytest.mark.parametrize("next_message", ["", "and the next one"], ids=["the restart resumes", "the user writes again"])
def test_a_message_that_ran_is_sent_by_its_name_and_is_one_row_after_a_kill(tmp_path, monkeypatch, next_message):
    """Half of Prism 9fbd1cc49104: a gateway killed after the sent message began and before it took the waiting line
    away. It cannot tell that from a kill before the begin, so the computer is asked by the message's name."""
    async def steps(rig, store, key, session_id, turn):
        # the kill comes before the line is removed, and before the end of the turn is noted in it
        release, over = fabric_turn.release, fabric_turn._over
        fabric_turn.release = fabric_turn._over = lambda *_a: None
        try:
            history = await persisted(store, key, session_id, await answered(rig, turn("pay the invoice once", [])))
        finally:
            fabric_turn.release, fabric_turn._over = release, over
        # what that kill leaves: the message's row in the record, and its line still in the waiting file
        assert users(history) == ["pay the invoice once"]
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["pay the invoice once"]
        [waited] = fabric_turn.waiting(tmp_path, session_id)
        resumed = turn(next_message, history, message_id="m2" if next_message else None)
        sent = (await sent_to(rig, resumed, count=2))["deliveries"]
        assert sent[0]["id"] == waited["owner"] and [d["message"] for d in sent[1:]] == [next_message] * bool(next_message)
        rig.hosts._answer(rig.conns["host-b"], {"op": "began", "turn": rig.conns["host-b"].sent[-1]["turn"]})
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [])
        assert users(store.load_transcript(session_id, repair_alternation=False)) == [
            "pay the invoice once", *([next_message] if next_message else [])]
        resumed.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_new_says_that_a_message_of_the_conversation_it_ends_was_never_sent(tmp_path):
    """The second read: the turn a restart resumes did not run and the user typed `/new`; the message stayed in
    the ended conversation's waiting file and the reply of `/new` said nothing of it."""
    assert fabric_turn.with_owed_on_leaving("reset", "s1", tmp_path) == "reset"
    assert not (tmp_path / fabric_turn.WAITING_DIR).exists()                    # a profile with no such file: one look
    fabric_turn.hold(tmp_path, "s1", fabric_turn._entry("s1", "the code word is BANANA", "m1", None))
    assert fabric_turn.with_owed_on_leaving("reset", "s2", tmp_path) == "reset"     # another conversation's
    said = fabric_turn.with_owed_on_leaving("reset", "s1", tmp_path)
    assert said.startswith("reset\n\n(One message of the conversation that just ended had not reached")
    assert "Send it again" in said and fabric_turn.waiting(tmp_path, "s1") == []
    assert fabric_turn.with_owed_on_leaving("reset", "s1", tmp_path) == "reset"     # said once


def test_a_coordinator_that_refuses_the_gateways_token_is_said_at_once(tmp_path, monkeypatch):
    """Seen on the rig (round four): the profile had no FABRIC_COORDINATOR_TOKEN, the coordinator answered 403 to
    every ask, and the chat waited the whole pin wait (600 s) with nothing said."""
    import io
    import urllib.error

    async def steps(rig, _store, _key, session_id, turn):
        def refuses(path, _body):
            raise urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(b'{"error": "consumer token mismatch"}'))
        rig.coord.post = refuses
        said = (await asyncio.wait_for(turn("hello", []), 20))["final_response"]
        assert "FABRIC_COORDINATOR_TOKEN" in said and "HTTP 403" in said and "Nothing ran" in said
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_the_coordinator_is_sent_the_token_of_the_file_the_profile_names(tmp_path, monkeypatch):
    """Card t_5c01f9c7: the token had to be a line of the profile's `.env`, a file no reviewed writer changes on
    the coordinator's computer. A profile names the coordinator's own minted file instead; its own secret, when
    set, still wins, and a file that is not there sends no token."""
    from fabric.session import stub
    sent = []

    async def steps(rig, _store, _key, _session_id, turn):
        minted = tmp_path / "session-lease"
        minted.write_text("of-the-minted-file\n")
        rig.config["fabric"]["coordinator"]["token_file"] = str(minted)
        monkeypatch.setattr(stub, "http_post", lambda _url, token: sent.append(token) or rig.coord.post)
        assert (await answered(rig, turn("hello", [])))["final_response"] == "host-b answers"
        assert sent == ["of-the-minted-file"]
        monkeypatch.setenv(fabric_turn.TOKEN_NAME, "of-the-profile")
        assert fabric_turn.coordinator_token(rig.config) == "of-the-profile"
        monkeypatch.delenv(fabric_turn.TOKEN_NAME)
        minted.write_text("of-the-minted-file\nand a second line\n")     # Prism 221d45466d29: not one token
        assert fabric_turn.coordinator_token(rig.config) == ""
        minted.unlink()
        assert fabric_turn.coordinator_token(rig.config) == ""
        os.mkfifo(minted)       # no writer: a read of it would hold the turn with nothing said
        assert fabric_turn.coordinator_token(rig.config) == ""
    chat(tmp_path, monkeypatch, steps)


def test_a_waiting_line_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    """Prism 5e190caf409b: a write that takes half the line and an fsync that succeeds left half an entry, which
    no reader takes for one: the message was not recovered and nobody was told."""
    import os
    whole = os.write
    monkeypatch.setattr(fabric_turn.os, "write", lambda fd, data: whole(fd, data[:max(1, len(data) // 2)]))
    entry = waiting_entry("the code word is BANANA", "o1")
    assert fabric_turn.hold(tmp_path, "s1", entry) == [entry]
    monkeypatch.setattr(fabric_turn.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError):
        fabric_turn.hold(tmp_path, "s1", waiting_entry("two", "o2"))


def waiting_entry(text, owner):
    return {"owner": owner, "message": text, "row": {"role": "user", "content": text}}


def test_an_event_that_is_delivered_again_is_one_message(tmp_path, monkeypatch):
    """Prism d6977551b198: the gateway died while `m1` waited for its computer, and the platform, which had no
    answer, delivered `m1` again before the restart's own turn ran. It was sent as two messages."""
    async def steps(rig, store, key, session_id, turn):
        await killed_while_it_waits(rig, store, session_id, turn)
        again = turn("the code word is BANANA", [], message_id="m1")
        assert (await sent_to(rig, again))["message"] == "the code word is BANANA"
        await persisted(store, key, session_id, await answered(rig, again, reply="BANANA it is"))
        assert spoken_rows(store.load_transcript(session_id, repair_alternation=False)) == [
            ("user", "the code word is BANANA"), ("assistant", "BANANA it is")]
    chat(tmp_path, monkeypatch, steps)
    # one message by the platform's id of it, in its session; a message with no id is its own
    assert (fabric_turn._entry("s1", "a", "m1", None)["owner"] == fabric_turn._entry("s1", "a", "m1", None)["owner"]
            != fabric_turn._entry("s2", "a", "m1", None)["owner"])
    assert fabric_turn._entry("s1", "a", None, None)["owner"] != fabric_turn._entry("s1", "a", None, None)["owner"]


def test_a_message_whose_row_was_not_written_keeps_waiting(tmp_path):
    """Prism e7283f4d5b49: every waiting message was released when the write of one failed, and the waiting file
    was the only copy the gateway had of the ones that were not written."""
    one, two = waiting_entry("one", "o1"), waiting_entry("two", "o2")
    fabric_turn.hold(tmp_path, "s1", one)
    fabric_turn.hold(tmp_path, "s1", two)

    class Store:
        rows: list = []

        def append_input_once(self, _session_id, row, spooled=None):
            if row["content"] == "two":
                raise RuntimeError("the store is gone")
            self.rows.append(row)
            return True, True
    with pytest.raises(RuntimeError):
        let_go = fabric_turn._LetGo(tmp_path, "s1")
        let_go.began()
        fabric_turn._write_held(Store(), "s1", [one, two], let_go.written)
    assert [row["content"] for row in Store.rows] == ["one"]
    assert fabric_turn.waiting(tmp_path, "s1") == [two]


# ---- card t_928061bf (Prism 792a7ae3d92c): a row that only reached the store's retry queue is not written


def locked(monkeypatch):
    """Every write of a transcript row fails as on a locked database, until the answer is called."""
    write, still = SessionStore._append_transcript_message, [True]

    def append(self, session_id, message):
        if still:
            raise sqlite3.OperationalError("database is locked")
        write(self, session_id, message)
    monkeypatch.setattr(SessionStore, "_append_transcript_message", append)
    return still.clear


def queued(store):
    return [row["content"] for rows in list(store._dirty_transcripts.values()) for row in rows]


def restarted(rig, tmp_path):
    """The gateway's process ends here with what its store held in memory, and another one starts."""
    fabric_turn._PROCESS = os.urandom(8).hex()
    store = rig.runner.session_store = SessionStore(tmp_path / "sessions", GatewayConfig())
    return store


def stored(store, session_id):
    return spoken_rows(store.load_transcript(session_id, repair_alternation=False))


@pytest.mark.parametrize("next_message", ["", "and the next one"], ids=["the restart resumes", "the user writes again"])
@pytest.mark.parametrize("restart", [True, False], ids=["the gateway restarts", "the gateway goes on"])
@pytest.mark.parametrize("user_stop", [True, False], ids=["the user stops it", "the gateway stops"])
def test_a_sent_message_whose_row_only_reached_the_retry_queue_is_written_once(
        tmp_path, monkeypatch, next_message, restart, user_stop):
    """host-b has the message and the write of its row fails. The copy on disk was let go though the row was only in
    the store's memory: a gateway that ended then had neither. It is sent again unless the user stopped it, as its turn
    was not seen to end: the same message by its id, which host-b leaves out if it ran it."""
    async def steps(rig, store, _key, session_id, turn):
        current, unlock = [True], locked(monkeypatch)
        monkeypatch.setattr(Runner, "_run_still_current_fn", lambda *_a: lambda: current[0])
        await stopped_while_its_send_returns(rig, turn, lambda: current.__setitem__(0, not user_stop))
        await async_wait_until(lambda: queued(store) == ["pay the invoice once"], what="the row's failed write")
        await async_wait_until(lambda: [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == [
            "pay the invoice once"], what="the copy on disk")
        assert stored(store, session_id) == []
        unlock()
        current[0] = True
        if restart:
            store = restarted(rig, tmp_path)
        resumed = turn(next_message, [], message_id="m2" if next_message else None)
        again = ["pay the invoice once"] if not user_stop else []
        assert (await sent_to(rig, resumed, count=2))["message"] == "\n\n".join(filter(None, [*again, next_message]))
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [], what="the rows of both")
        assert stored(store, session_id) == [
            ("user", text) for text in ("pay the invoice once", next_message) if text]
        assert queued(store) == []
        resumed.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_sent_message_without_its_row_is_read_by_the_next_turn_that_runs_here(tmp_path, monkeypatch):
    """`/host clear` after the restart: the turn that runs here has the message in the history it is handed."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        await stopped_while_its_send_returns(rig, turn)
        await async_wait_until(lambda: queued(store), what="the row's failed write")
        await async_wait_until(lambda: any(entry.get("sent") for entry in fabric_turn.waiting(tmp_path, session_id)))
        unlock()
        store = restarted(rig, tmp_path)
        host_pin.clear(store, key)

        async def left(*_where):
            return "left"
        rig.hosts._leave = left
        history = []
        assert await turn("and here", history, message_id="m2") is None
        assert users(history) == ["pay the invoice once"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("lasts", ["until the turn ends", "past the turn"])
def test_an_answered_turn_whose_row_was_queued_is_in_the_gateways_record_once(tmp_path, monkeypatch, lasts):
    """The store writes its queue before the next row: the turn's end must not add the message a second time."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        waiting = turn("pay the invoice once", [])
        await sent_to(rig, waiting)
        await async_wait_until(lambda: queued(store), what="the row's failed write")
        began(rig)
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1      # the queue is no row
        if lasts == "until the turn ends":
            unlock()
        result = await answered(rig, waiting, reply="paid")
        assert bool(fabric_turn.waiting(tmp_path, session_id)) is (lasts == "past the turn")
        await persisted(store, key, session_id, result)
        assert fabric_turn.with_owed_on_leaving("reset", session_id, tmp_path) == "reset"   # it was sent, and answered
        unlock()
        again = turn("one more", store.load_transcript(session_id), message_id="m2")
        assert (await sent_to(rig, again, count=2))["message"] == "one more"
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [], what="the next row")
        assert stored(store, session_id) == [("user", "pay the invoice once"), ("assistant", "paid"), ("user", "one more")]
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("restart", [True, False], ids=["the gateway restarts", "the gateway goes on"])
def test_a_queued_row_the_store_moved_to_its_spool_is_written_once(tmp_path, monkeypatch, restart):
    """After three failed writes the store moves its queue to files that a start reads back: the copy on disk
    and the file are one message."""
    from gateway.shutdown_flush import recover_gateway_pending
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    session_id, unlock = store.get_or_create_session(ALICE).session_id, locked(monkeypatch)
    entry = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)
    fabric_turn.hold(tmp_path, session_id, entry)
    for _ in range(3):
        fabric_turn._write_held(store, session_id, [entry], fabric_turn._rows_there(tmp_path, session_id))
    assert queued(store) == [] and len(list((tmp_path / "pending_messages").glob("pending-*.json"))) == 1
    assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
    if restart:
        from types import SimpleNamespace
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        recover_gateway_pending(SimpleNamespace(session_store=store, config=store.config))
    unlock()
    fabric_turn._write_held(store, session_id, [entry], fabric_turn._rows_there(tmp_path, session_id))
    assert stored(store, session_id) == [("user", "pay the invoice once")]
    assert fabric_turn.waiting(tmp_path, session_id) == []


def test_an_error_after_a_placed_turn_whose_row_was_queued_writes_its_message_once(tmp_path, monkeypatch):
    """The writer of a turn that ended in an error looks for the mark in the store: a queued row has it too."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        await error_after(rig, store, key, turn, before_the_error=unlock)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket"]
    chat(tmp_path, monkeypatch, steps)


def test_a_row_written_after_the_repair_of_the_search_index_is_written_once(tmp_path, monkeypatch):
    """The store repaired its index, wrote the row, and then wrote it again as the head of an empty queue."""
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    session_id, unlock = store.get_or_create_session(ALICE).session_id, locked(monkeypatch)
    monkeypatch.setattr(store, "_is_fts_corruption_error", lambda _error: True)
    monkeypatch.setattr(store, "_rebuild_fts_once", lambda: unlock() or True)
    assert store.append_to_transcript(session_id, {"role": "user", "content": "one"}) is True
    assert stored(store, session_id) == [("user", "one")]


def test_append_to_transcript_says_whether_the_row_is_in_the_store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    session_id, unlock = store.get_or_create_session(ALICE).session_id, locked(monkeypatch)
    assert store.append_to_transcript(session_id, {"role": "user", "content": "one"}) is False
    unlock()
    assert store.append_to_transcript(session_id, {"role": "user", "content": "two"}) is True
    assert users(store.load_transcript(session_id, repair_alternation=False)) == ["one", "two"]


def refuses_rows(monkeypatch, times):
    """The next *times* sent messages that are given to the store are not taken: it has them nowhere, not in its retry
    queue. The writer of the turn's result has the store itself."""
    give, left = fabric_turn._write_held, [None] * times

    def write(*args):
        if left:
            left.pop()
            raise RuntimeError("the store is gone")
        return give(*args)
    monkeypatch.setattr(fabric_turn, "_write_held", write)
    return left.clear


@pytest.mark.parametrize("ends", ["before the turn is written", "after it", "in an error"])
@pytest.mark.parametrize("times", [1, 2, 99], ids=["once", "twice", "past the turn"])
def test_a_sent_message_the_store_did_not_take_waits_until_its_row_is_there(tmp_path, monkeypatch, times, ends):
    """Prism 04232d978bbb. The turn's end let the copy on disk go before anything had written the row: a gateway
    that ended between the two lost the message. Whoever writes the row writes it under the message's mark, so the
    copy that waits on is not a second row. Prism 316d73161d71 (twice): a third try wrote the row after the turn's
    result was told that there is none, and the result added it again."""
    async def steps(rig, store, key, session_id, turn):
        works, want = refuses_rows(monkeypatch, times), [("user", "buy one ticket")]
        if ends == "in an error":
            await error_after(rig, store, key, turn)
            want = stored(store, session_id)
            assert [text for role, text in want if role == "user"] == ["buy one ticket"]
        else:
            result = await answered(rig, turn("buy one ticket", []), reply="bought")
            if ends == "after it":
                await persisted(store, key, session_id, result)
                want.append(("assistant", "bought"))
                assert stored(store, session_id) == want
        works()
        store = restarted(rig, tmp_path)
        again = turn("one more", store.load_transcript(session_id), message_id="m2")
        assert (await sent_to(rig, again, count=2))["message"] == "one more"
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [], what="the next row")
        assert stored(store, session_id) == [*want, ("user", "one more")]
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_new_keeps_a_message_that_is_sent_while_it_looks(tmp_path, monkeypatch):
    """Prism 0b08c53dd61b. `/new` read the message as unsent, its send returned and its row was not written, and
    `/new` then removed the only copy."""
    entry, read, sends = fabric_turn._entry("s1", "pay the invoice once", "m1", None), fabric_turn.waiting, []
    fabric_turn.hold(tmp_path, "s1", entry)

    def looks(home, session_id):
        found = read(home, session_id)
        if not sends:
            sends.append(threading.Thread(target=fabric_turn._keep_sent, args=(home, session_id, [entry])))
            sends[0].start()
            sends[0].join(0.5)      # done by now, unless `/new` holds the lock until it has removed what it read
        return found
    monkeypatch.setattr(fabric_turn, "waiting", looks)
    fabric_turn.unsent_on_leaving(tmp_path, "s1")
    sends[0].join(30)
    assert read(tmp_path, "s1") == [{**entry, "sent": True, "session": "s1", "open": ""}]


def sent_before(rig, tmp_path, session_id, text="pay the invoice once", message_id="m1"):
    """What a gateway leaves that ended after host-b had the message and before its row was written."""
    entry = fabric_turn._entry(session_id, text, message_id, None)
    fabric_turn.hold(tmp_path, session_id, entry)
    fabric_turn._keep_sent(tmp_path, session_id, [entry])
    return restarted(rig, tmp_path)


@pytest.mark.parametrize("fails", ["the read that counts", "the write before the turn"])
def test_a_late_row_is_never_written_after_a_newer_one(tmp_path, monkeypatch, fails):
    """Prism 04232d978bbb, second round. One failed read, made only to count, skipped the older message's write; the
    turn's own row was written at its send, and the older one after it at the turn's end."""
    from gateway.session_transcript import TranscriptReadError

    async def steps(rig, _store, _key, session_id, turn):
        store = sent_before(rig, tmp_path, session_id)
        read, late, fail = SessionStore.load_transcript, fabric_turn._write_late, [False]

        def load(self, *args, **kwargs):
            if fail == [True]:
                fail.clear()
                raise TranscriptReadError(session_id)
            return read(self, *args, **kwargs)

        def first_read_fails(*args):
            fail[:] = [True] if fail else []
            return late(*args)
        if fails == "the read that counts":
            monkeypatch.setattr(SessionStore, "load_transcript", load)
            monkeypatch.setattr(fabric_turn, "_write_late", first_read_fails)
        else:
            refuses_rows(monkeypatch, 1)
        result = await answered(rig, turn("and the next one", [], message_id="m2"))
        assert result["final_response"] == "host-b answers" and bool(fail) is (fails != "the read that counts")
        assert stored(store, session_id) == [("user", "pay the invoice once"), ("user", "and the next one")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("next_turn", ["on the computer", "here"])
@pytest.mark.parametrize("restart", [True, False], ids=["the gateway restarts", "the gateway goes on"])
def test_a_sent_message_of_a_conversation_that_new_ended_gets_its_row(tmp_path, monkeypatch, restart, next_turn):
    """Prism 0b08c53dd61b, second round. `/new` kept the copy, under the ended conversation's id, and no later turn
    looked there."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        await stopped_while_its_send_returns(rig, turn)
        await async_wait_until(lambda: queued(store), what="the row's failed write")
        unlock()
        fresh = store.reset_session(key).session_id
        assert fabric_turn.with_owed_on_leaving("reset", session_id, tmp_path) == "reset"
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
        if restart:
            store = restarted(rig, tmp_path)
        if next_turn == "on the computer":
            host_pin.set_session_pin(store, key, "host-b")
        waiting = asyncio.ensure_future(fabric_turn.run_off_host(
            rig.runner, history=[], event_message_id=None, scheduled_heartbeat=False, message="hello", persist=None,
            inbound_message_id="m2", source=ALICE, session_id=fresh, session_key=key, run_generation=1,
            context_prompt=""))
        if next_turn == "here":
            assert await waiting is None
        else:
            await answered(rig, waiting, result={"completed": True}, count=2)
            assert stored(store, fresh) == [("user", "hello")]
        assert stored(store, session_id) == [("user", "pay the invoice once")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_another_chats_sent_message_is_left_to_its_own_turns(tmp_path, monkeypatch):
    async def steps(rig, store, _key, session_id, _turn):
        store = sent_before(rig, tmp_path, session_id)
        fabric_turn._write_ended(store, tmp_path)
        assert stored(store, session_id) == [] and len(fabric_turn.waiting(tmp_path, session_id)) == 1
    chat(tmp_path, monkeypatch, steps)


def test_a_spool_that_cannot_be_made_does_not_stop_the_write_of_a_row(tmp_path, monkeypatch):
    """Prism e3b0923d6cf5. The look whether the spool has the message made its folder, and failed where it could not."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "pending_messages").write_text("no folder")
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    session_id = store.get_or_create_session(ALICE).session_id
    entry = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)
    fabric_turn.hold(tmp_path, session_id, entry)
    fabric_turn._write_held(store, session_id, [entry], fabric_turn._rows_there(tmp_path, session_id))
    assert stored(store, session_id) == [("user", "pay the invoice once")]
    assert fabric_turn.waiting(tmp_path, session_id) == []


@pytest.mark.parametrize("mark", ["of-the-admission", None], ids=["its row has a mark", "its row had none"])
@pytest.mark.parametrize("dies", [True, False], ids=["the gateway dies before its row", "it wrote its row"])
def test_a_sent_message_that_runs_here_after_all_waits_for_the_row_of_that_turn(tmp_path, monkeypatch, dies, mark):
    """Prism 1c4b21314735. The message is delivered again and its turn runs in the gateway: its copy on disk was let
    go before that turn had written the row."""
    async def steps(rig, _store, _key, session_id, turn):
        store = sent_before(rig, tmp_path, session_id)
        run = rig.hosts.run

        async def here(*_a, **_k):
            return None
        rig.hosts.run = here
        persist = {"display_metadata": {"gateway_input_owner": mark} if mark else None}
        assert await turn("pay the invoice once", [], persist=persist) is None
        assert stored(store, session_id) == []          # the turn that runs here writes it
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
        if not dies:
            assert store.append_to_transcript(session_id, {
                "role": "user", "content": "pay the invoice once", "display_metadata": persist["display_metadata"]})
        store, rig.hosts.run = restarted(rig, tmp_path), run
        again = turn("one more", store.load_transcript(session_id), message_id="m2")
        assert (await sent_to(rig, again))["message"] == "one more"
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [], what="the next row")
        assert stored(store, session_id) == [("user", "pay the invoice once"), ("user", "one more")]
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_new_does_not_call_a_message_unsent_whose_row_is_being_written(tmp_path, monkeypatch):
    """Prism 09dc230b9818. The message was marked as sent after the write of its row: while that was held up, `/new`
    removed the copy on disk and told the user to send it again."""
    writing, write, give = threading.Event(), threading.Event(), SessionStore.append_input_once

    def held_up(self, session_id, row, **how):
        writing.set()
        write.wait(30)      # a hang guard: set below
        return give(self, session_id, row, **how)
    monkeypatch.setattr(SessionStore, "append_input_once", held_up)

    async def steps(rig, store, _key, session_id, turn):
        waiting = turn("pay the invoice once", [])
        await sent_to(rig, waiting)
        await async_wait_until(writing.is_set, what="the write of the sent message's row to begin")
        try:
            assert fabric_turn.with_owed_on_leaving("reset", session_id, tmp_path) == "reset"
            assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["pay the invoice once"]
        finally:
            write.set()
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [], what="the row")
        assert stored(store, session_id) == [("user", "pay the invoice once")]
        waiting.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_sent_message_that_comes_again_is_still_sent_unless_it_has_something_new(tmp_path):
    """Merged with card t_7891cf7e: the new delivery takes the place of the one that waits. Prism 5c18767ba6d4: not of
    one that was sent, when it has something new: that one's copy can be the only one of its row, and `/new` removes
    what was not sent."""
    def entry(*parts):
        return {**waiting_entry("look", "+".join(parts)), "deliveries": [
            {"id": "+".join(parts), "message": "look", "parts": [{"id": part, "what": "a part"} for part in parts]}]}
    fabric_turn._keep_sent(tmp_path, "s1", [entry("text", "one")])
    same = fabric_turn.hold(tmp_path, "s1", entry("text", "one"))
    assert [(held["owner"], held.get("sent")) for held in same] == [("text+one", True)]
    more = fabric_turn.hold(tmp_path, "s1", entry("text", "one", "two"))
    assert [(held["owner"], held.get("sent")) for held in more] == [("text+one", True), ("text+one+two", None)]
    assert "One message" in fabric_turn.unsent_on_leaving(tmp_path, "s1")
    assert [(held["owner"], held.get("sent")) for held in fabric_turn.waiting(tmp_path, "s1")] == [("text+one", True)]


@pytest.mark.parametrize("earlier", ["never given to the store", "in the retry queue", "in the retry queue all the turn",
                                     "never sent"])
def test_a_message_that_comes_again_once_its_chat_runs_here_is_one_row(tmp_path, monkeypatch, earlier):
    """Prism 78e015bd4525. `/host clear`, then the platform delivers the message again: the turn that runs here had it
    in the history it was handed and as its own message, and the record got a second row."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        if earlier == "never sent":
            await killed_while_it_waits(rig, store, session_id, turn, "pay the invoice once")
        else:
            await stopped_while_its_send_returns(rig, turn)
            await async_wait_until(lambda: queued(store), what="the row's failed write")
        if earlier != "in the retry queue all the turn":
            unlock()
        if earlier == "never given to the store":
            store = restarted(rig, tmp_path)
        host_pin.clear(store, key)

        async def left(*_where):
            return "left"
        rig.hosts._leave = left
        history, persist = [], {"display_metadata": {"gateway_input_owner": "of-the-admission"}}
        assert await turn("pay the invoice once", history, persist=persist) is None
        assert users(history) == []         # the turn that runs here has it as its own message
        unlock()
        store._append_transcript_message(session_id, {      # as that turn's agent writes it: past the retry queue
            "role": "user", "content": "pay the invoice once", "display_metadata": persist["display_metadata"]})
        store.append_to_transcript(session_id, {"role": "assistant", "content": "paid"})
        history = []
        assert await turn("one more", history, message_id="m2") is None
        assert spoken_rows(store.load_transcript(session_id, repair_alternation=False)) == [
            ("user", "pay the invoice once"), ("assistant", "paid")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_the_row_of_an_ended_conversation_goes_to_the_database_of_its_profile(tmp_path, monkeypatch):
    """Prism f0b7adabe930. A gateway that serves two profiles looked for an ended conversation of the second one in the
    first one's database, and wrote its row there."""
    from dataclasses import replace

    from persistence_assembly import open_persistence, profile_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    work = root / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))

    def gateway():
        return SessionStore(root / "sessions", GatewayConfig(multiplex_profiles=True))
    store = gateway()
    chat_of_work = store.get_or_create_session(replace(ALICE, profile="work"))
    assert chat_of_work.session_key.startswith("agent:work:")
    session_id = chat_of_work.session_id
    entry = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)
    fabric_turn.hold(work, session_id, entry)
    fabric_turn._keep_sent(work, session_id, [entry])
    store.reset_session(chat_of_work.session_key)
    store.close_all_db_handles()
    store, scope = gateway(), set_hermes_home_override(str(work))      # the gateway restarts, and runs a turn of work
    try:
        fabric_turn._write_ended(store, work)
        assert fabric_turn.waiting(work, session_id) == []
        assert queued(store) == [] and not list(work.glob("pending_messages/*.json"))
    finally:
        reset_hermes_home_override(scope)
        store.close_all_db_handles()
    its = open_persistence(profile_scope(home=work), eager=True)
    try:
        assert its.messages.has_gateway_input_owner(session_id, entry["owner"])
    finally:
        its.close()


def test_an_ended_conversation_gets_its_row_also_when_the_next_turn_is_refused(tmp_path, monkeypatch):
    """Prism 0b08c53dd61b, third round. Only the end of a turn that ran looked for the messages of conversations that
    `/new` ended: with the chat's computer away they kept waiting."""
    async def steps(rig, store, key, session_id, turn):
        unlock = locked(monkeypatch)
        await stopped_while_its_send_returns(rig, turn)
        await async_wait_until(lambda: queued(store), what="the row's failed write")
        unlock()
        fresh = store.reset_session(key).session_id
        store = restarted(rig, tmp_path)
        host_pin.set_session_pin(store, key, "host-b")
        rig.hosts._processes.clear()
        rig.conns.clear()
        refused = await fabric_turn.run_off_host(
            rig.runner, history=[], event_message_id=None, scheduled_heartbeat=False, message="hello", persist=None,
            inbound_message_id="m2", source=ALICE, session_id=fresh, session_key=key, run_generation=1,
            context_prompt="")
        assert refused is not None and refused["api_calls"] == 0 and "user_row_written" not in refused
        assert stored(store, session_id) == [("user", "pay the invoice once")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("refused_first", [False, True], ids=["the next turn runs", "the next turn is refused"])
def test_a_message_noted_as_sent_by_a_gateway_that_died_is_sent_again(tmp_path, monkeypatch, refused_first):
    """The kill rig: a gateway killed after it noted the send and before the row, with the session process that had not
    begun the turn, left a message that no turn ever ran. Only the computer knows that, so it is sent again, as the
    same message; a turn that is refused before it was sent leaves it to the next one."""
    async def steps(rig, _store, key, session_id, turn):
        entry = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)
        fabric_turn.hold(tmp_path, session_id, entry)
        fabric_turn._keep_sent(tmp_path, session_id, [entry], fabric_turn._PROCESS)
        store = restarted(rig, tmp_path)
        if refused_first:
            away = rig.conns.pop("host-b")
            assert "did not start" in (await turn("are you there", [], message_id="m0"))["final_response"]
            assert stored(store, session_id) == []
            rig.conns["host-b"] = away
        again = turn("one more", [], message_id="m2")
        sent = await sent_to(rig, again)
        assert sent["message"] == "pay the invoice once\n\none more"
        assert [delivery["id"] for delivery in sent["deliveries"]][0] == entry["owner"]
        await answered(rig, again, result={"completed": True})
        assert stored(store, session_id) == [("user", "pay the invoice once"), ("user", "one more")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


# ---- a look that fails: the row waits in the store's retry queue, which looks again before it writes


def looks_fail(monkeypatch, times):
    """The next *times* looks for a message's mark in the database fail; the answer lets the rest of them work."""
    from gateway.session_transcript import TranscriptReadError
    look, left = SessionStore.has_input_owner, [None] * times

    def fails(self, session_id, owner, **how):
        if left:
            left.pop()
            raise TranscriptReadError(session_id)
        return look(self, session_id, owner, **how)
    monkeypatch.setattr(SessionStore, "has_input_owner", fails)
    return left.clear


def test_an_error_reply_that_cannot_look_adds_no_second_row(tmp_path, monkeypatch):
    """The row was written at the send, and the error reply's one look failed: it was taken for "no row"."""
    async def steps(rig, store, key, session_id, turn):
        await error_after(rig, store, key, turn, before_the_error=lambda: looks_fail(monkeypatch, 1))
        assert [text for role, text in stored(store, session_id) if role == "user"] == ["buy one ticket"]
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("times", [1, 99], ids=["one look", "every look of that turn"])
def test_a_later_turn_that_cannot_look_adds_no_second_row(tmp_path, monkeypatch, times):
    """The reply's write took the queued row with it, and the copy on disk still waits when the next turn looks."""
    async def steps(rig, store, key, session_id, turn):
        unlock, paid = locked(monkeypatch), [("user", "pay the invoice once"), ("assistant", "paid")]
        waiting = turn("pay the invoice once", [])
        await sent_to(rig, waiting)
        await async_wait_until(lambda: queued(store), what="the row's failed write")
        result = await answered(rig, waiting, reply="paid")
        unlock()
        await persisted(store, key, session_id, result)
        assert stored(store, session_id) == paid and len(fabric_turn.waiting(tmp_path, session_id)) == 1
        works = looks_fail(monkeypatch, times)
        again = await answered(rig, turn("one more", store.load_transcript(session_id), message_id="m2"), count=2,
                               result={"completed": True})
        if times == 99:
            assert stored(store, session_id) == paid and len(fabric_turn.waiting(tmp_path, session_id)) == 2
        works()
        fabric_turn._write_late(store, tmp_path, session_id)
        assert again["final_response"] == "host-b answers"
        assert stored(store, session_id) == [*paid, ("user", "one more")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("times", [1, 99], ids=["the next look works", "no look works"])
def test_a_message_with_no_copy_on_disk_is_written_once_after_failed_looks(tmp_path, monkeypatch, times):
    """The disk took no copy and the database cannot be read: the turn is answered, and its message waits in the
    store's retry queue, before its reply."""
    async def steps(rig, store, key, session_id, turn):
        (tmp_path / fabric_turn.WAITING_DIR).write_text("no folder")
        works = looks_fail(monkeypatch, times)
        result = await answered(rig, turn("buy one ticket", []), reply="bought")
        assert result["final_response"] == "bought"
        await persisted(store, key, session_id, result)
        works()
        store.append_to_transcript(session_id, {"role": "assistant", "content": "and a later row"})
        assert stored(store, session_id) == [("user", "buy one ticket"), ("assistant", "bought"),
                                             ("assistant", "and a later row")]
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("boot", [True, False], ids=["at the start", "before the next row"])
def test_the_replay_of_the_spool_adds_no_second_row(tmp_path, monkeypatch, boot):
    """The row was written and the process ended before it removed the spool's file."""
    from types import SimpleNamespace

    from gateway.shutdown_flush import recover_gateway_pending, spool_dropped_transcript_message
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    session_id = store.get_or_create_session(ALICE).session_id
    row = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)["row"]
    assert store.append_to_transcript(session_id, row)
    spool_dropped_transcript_message(session_id, row)
    if boot:
        recover_gateway_pending(SimpleNamespace(session_store=store, config=store.config))
    else:
        store.mark_spooled_drop_sessions([session_id])
    store.append_to_transcript(session_id, {"role": "assistant", "content": "paid"})
    assert stored(store, session_id) == [("user", "pay the invoice once"), ("assistant", "paid")]
    assert not list((tmp_path / "pending_messages").glob("pending-*.json"))


def test_new_after_a_kill_says_that_a_sent_message_may_not_have_been_answered(tmp_path, monkeypatch):
    """A gateway killed between the note of the send and the row: nobody knows whether host-b began the turn. `/new`
    said nothing, the next turn wrote the row, and the message was never sent again."""
    async def steps(rig, store, key, session_id, _turn):
        entry = fabric_turn._entry(session_id, "pay the invoice once", "m1", None)
        fabric_turn.hold(tmp_path, session_id, entry)
        fabric_turn._keep_sent(tmp_path, session_id, [entry], fabric_turn._PROCESS)
        assert fabric_turn.unsent_on_leaving(tmp_path, session_id) == ""    # its own turn, which the user ends
        store = restarted(rig, tmp_path)
        unsent = fabric_turn._entry(session_id, "and call me", "m2", None)
        fabric_turn.hold(tmp_path, session_id, unsent)
        store.reset_session(key)
        line = fabric_turn.with_owed_on_leaving("reset", session_id, tmp_path)
        assert "One message" in line and "may not have been answered" in line and "was never answered" in line
        # told once: the user sends it again, so a `/resume` of the conversation does not
        assert fabric_turn.with_owed_on_leaving("reset", session_id, tmp_path) == "reset"
        left = fabric_turn.waiting(tmp_path, session_id)
        assert [held["message"] for held in left] == ["pay the invoice once"]
        assert fabric_turn._not_sent_elsewhere(store, tmp_path, session_id, left, None, "host-b") == []
        fabric_turn._write_ended(store, tmp_path)
        assert stored(store, session_id) == [("user", "pay the invoice once")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_sent_message_of_a_deleted_conversation_waits_no_more(tmp_path, monkeypatch, caplog):
    """No row of it can be written: it was tried again at the start of every turn of every chat of the profile."""
    async def steps(rig, store, key, session_id, _turn):
        store = sent_before(rig, tmp_path, session_id)
        store.reset_session(key)
        assert store.persistence.sessions.delete(session_id, media_root=str(tmp_path))
        for _ in range(3):
            fabric_turn._write_ended(store, tmp_path)
        assert fabric_turn.waiting(tmp_path, session_id) == [] and queued(store) == []
        assert not list(tmp_path.glob("pending_messages/pending-*.json"))
        assert caplog.text.count("no longer exists") == 1
    chat(tmp_path, monkeypatch, steps)


def test_a_conversation_that_cannot_be_looked_up_is_not_taken_for_a_deleted_one(tmp_path, monkeypatch):
    async def steps(rig, store, key, session_id, _turn):
        store = sent_before(rig, tmp_path, session_id)
        store.reset_session(key)
        unlock = locked(monkeypatch)

        def unreadable(_self, _session_id):
            raise sqlite3.OperationalError("database is locked")
        with monkeypatch.context() as broken:
            broken.setattr(type(store.persistence.sessions), "get", unreadable)
            fabric_turn._write_ended(store, tmp_path)
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
        unlock()
        fabric_turn._write_ended(store, tmp_path)
        assert stored(store, session_id) == [("user", "pay the invoice once")]
    chat(tmp_path, monkeypatch, steps)


def test_a_provider_block_raised_after_a_placed_turn_takes_its_one_row_back(tmp_path, monkeypatch):
    """The writer of an escaped refusal looked for the mark of a turn that runs here only: a second row, and the
    first one stayed in what the model is sent."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr("gateway.run_turn_context_overflow.is_content_policy_exception", lambda *_a: True)
        await error_after(rig, store, key, turn)
        assert stored(store, session_id) == []
        rows = store.persistence.messages.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL))
        assert [str(row.role) for row in rows].count("user") == 1, rows
    chat(tmp_path, monkeypatch, steps)
