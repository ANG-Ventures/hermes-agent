"""A message sent to a pool computer runs there once (card t_4b652613, reviewer finding 9fbd1cc49104).

A gateway that is killed after it sent a turn, and before it wrote so, finds the message still waiting on disk
when it comes back and sends it again (with the next message, or alone when the platform delivers it again). The
pool computer had run it: its tools ran twice. ``tests/fabric/kill_rig.py`` shows it with real processes and a
real kill; these are the two halves on the real ``SessionHost`` and the real turn path."""
import asyncio
import threading

from fabric.session import host as session_host
from gateway import fabric_turn
from tests.fabric.handoff_rig import Computer, Stack
from tests.fabric.test_placed_turn_record import answered, chat, sent_to, spoken_rows, users
from tests.fabric.test_session_host import SID
from tests.fabric.test_session_placement_paths import persisted
from tests.waiting import async_wait_until

A = {"id": "placed-a", "message": "buy one ticket"}
B = {"id": "placed-b", "message": "and a coffee"}


def test_a_message_the_pool_computer_began_before_is_not_run_again_there(tmp_path, monkeypatch):
    """Also by the next session process on that computer (the first one ends with its gateway, or was killed),
    and a message beside it that is new still runs."""
    monkeypatch.setattr(session_host, "COPIED_WAIT_S", 0.0)

    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            first = await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            assert first["final_response"] == "host-b answers: buy one ticket"
            there.procs[-1].cut()                   # the gateway died: its session process with it
            stack.restarted(stack.hosts)
            again = await stack.say("host-b", A["message"], deliveries=[A])
            assert again["already_ran"] is True and again["final_response"] == ""
            both = await stack.say("host-b", "buy one ticket\n\nand a coffee", deliveries=[A, B])
            assert both["final_response"] == "host-b answers: and a coffee" and both["left_out"] == ["placed-a"]
            assert [row for row in there.rows() if row.startswith(("buy", "and"))] == ["buy one ticket", "and a coffee"]
        finally:
            stack.close()
    asyncio.run(run())


def test_a_turn_that_failed_before_the_agent_was_asked_began_nothing(tmp_path, monkeypatch):
    """Prism 1375ef0f2710: the id was kept before the conversation was read, and a read that failed left the
    message refused as "already ran" though no agent ever had it."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            Computer(stack, "host-b")
            read = session_host.SessionHost._history
            monkeypatch.setattr(session_host.SessionHost, "_history", lambda *_a: (_ for _ in ()).throw(OSError("disk")))
            failed = await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            assert failed["failed"] and not failed["final_response"]
            monkeypatch.setattr(session_host.SessionHost, "_history", read)
            again = await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            assert again["final_response"] == "host-b answers: buy one ticket"
        finally:
            stack.close()
    asyncio.run(run())


async def killed_after_the_send(rig, monkeypatch, turn, text="buy one ticket"):
    """The gateway is killed between the send and the row of the sent message (here: the wait is cancelled while
    the row's write has not begun, and never writes; the waiting file is as a kill leaves it). What was sent."""
    write, writing = fabric_turn._write_held, threading.Event()
    monkeypatch.setattr(fabric_turn, "_write_held", lambda *_a: writing.set())
    first = turn(text, [])
    sent = await sent_to(rig, first)
    await async_wait_until(writing.is_set, what="the write of the sent message's row to begin")
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    monkeypatch.setattr(fabric_turn, "_write_held", write)
    rig.conns["host-b"].sent.clear()
    return sent["deliveries"]


def test_a_refusal_of_the_new_message_leaves_the_one_that_ran_before_in_the_gateways_record(tmp_path, monkeypatch):
    """Prism c040b7ac5098: the refused turn's cleanup took every message the turn named out of the record, also
    the one the computer had left out of it. And Prism e8445b52b5fb: an edit of a message is another delivery."""
    async def steps(rig, store, key, session_id, turn):
        before = await killed_after_the_send(rig, monkeypatch, turn)
        resumed = turn("REFUSE this", [], message_id="m2")
        await sent_to(rig, resumed)
        refused = await answered(rig, resumed, reply="Too long.", result={
            "failed": True, "compression_exhausted": True, "left_out": [before[0]["id"]]})
        await persisted(store, key, session_id, refused)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket"]

        entry = {"owner": "placed-m2", "message": "REFUSE this"}
        assert fabric_turn._delivery(entry) == fabric_turn._delivery(dict(entry))
        assert fabric_turn._delivery({**entry, "message": "REFUSE this, edited"})["id"] != fabric_turn._delivery(entry)["id"]
    chat(tmp_path, monkeypatch, steps)


def test_a_message_sent_again_after_a_kill_carries_the_id_of_its_first_send_and_its_refusal_is_delivered(
        tmp_path, monkeypatch):
    """The restart's turn names the message by the same id, and the computer's "already ran" is the message's
    delivery: a row of the record, waiting no more, and no "send it again" after it (``already_ran``)."""
    async def steps(rig, store, key, session_id, turn):
        before = await killed_after_the_send(rig, monkeypatch, turn)
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["buy one ticket"]
        assert users(store.load_transcript(session_id)) == []

        resumed = turn("and a coffee", [], message_id="m2")
        sent = await sent_to(rig, resumed)
        assert [d["message"] for d in sent["deliveries"]] == ["buy one ticket", "and a coffee"]
        assert sent["deliveries"][0] == before[0]
        refused = await answered(rig, resumed, reply="", result={
            "already_ran": True, "left_out": [d["id"] for d in sent["deliveries"]]})
        assert "not run a second time" in refused["final_response"] and refused["already_ran"] is True
        await persisted(store, key, session_id, refused)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket", "and a coffee"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_an_edit_of_a_message_is_a_message_of_its_own_here_and_on_the_pool_computer(tmp_path, monkeypatch):
    """Prism 6bbdd43a4b42: an edit waited, was written and was cleaned up under the mark of the message it
    edits, so its refusal took the first message's exchange out of the record. Prism 14d978643d31: an edit back
    to an earlier text had that text's id, and the computer answered "already ran"."""
    from gateway.platforms.event import MessageEvent
    from gateway.session_context import _SESSION_TURN_EVENT
    from tests.fabric.test_session_host import ALICE

    async def steps(rig, store, key, session_id, turn):
        def edited(text, revision):
            _SESSION_TURN_EVENT.set(MessageEvent(text=text, source=ALICE, message_id="m1", edit_revision=revision))
            return turn(text, store.load_transcript(session_id))

        first = turn("Use draft A", [])
        draft_a = (await sent_to(rig, first))["deliveries"][0]["id"]
        await persisted(store, key, session_id, await answered(rig, first))

        refused = await answered(rig, edited("REFUSE draft B", "u2"), reply="The provider refused that message.",
                                 result={"failed": True, "failure_reason": "content_policy_blocked"}, count=2)
        history = await persisted(store, key, session_id, refused)
        assert spoken_rows(history) == [("user", "Use draft A"), ("assistant", "host-b answers")]

        back = edited("Use draft A", "u3")
        sent = (await sent_to(rig, back, count=3))["deliveries"]
        assert [d["message"] for d in sent] == ["Use draft A"] and sent[0]["id"] != draft_a
        history = await persisted(store, key, session_id, await answered(rig, back, count=3))
        assert users(history) == ["Use draft A", "Use draft A"]

        again = edited("Use draft A", "u3")       # the platform delivers that edit again
        assert (await sent_to(rig, again, count=4))["deliveries"] == sent
        await answered(rig, again, reply="", result={"already_ran": True, "left_out": [sent[0]["id"]]}, count=4)
    chat(tmp_path, monkeypatch, steps)
