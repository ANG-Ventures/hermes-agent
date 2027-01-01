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
from tests.fabric.test_placed_turn_record import answered, chat, sent_to, users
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
            assert both["final_response"] == "host-b answers: and a coffee"
            assert [row for row in there.rows() if row.startswith(("buy", "and"))] == ["buy one ticket", "and a coffee"]
        finally:
            stack.close()
    asyncio.run(run())


def test_a_message_sent_again_after_a_kill_carries_the_id_of_its_first_send_and_its_refusal_is_delivered(
        tmp_path, monkeypatch):
    """The gateway is killed between the send and the row of the sent message (here: the wait is cancelled while
    the row's write has not begun, and never writes; the waiting file is as a kill leaves it). The restart's turn
    names the message by the same id, and the computer's "already ran" is the message's delivery: a row of the
    record, waiting no more."""
    write, writing = fabric_turn._write_held, threading.Event()

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "_write_held", lambda *_a: writing.set())
        first = turn("buy one ticket", [])
        before = (await sent_to(rig, first))["deliveries"]
        await async_wait_until(writing.is_set, what="the write of the sent message's row to begin")
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        monkeypatch.setattr(fabric_turn, "_write_held", write)
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["buy one ticket"]
        assert users(store.load_transcript(session_id)) == []

        rig.conns["host-b"].sent.clear()
        resumed = turn("and a coffee", [], message_id="m2")
        sent = await sent_to(rig, resumed)
        assert [d["message"] for d in sent["deliveries"]] == ["buy one ticket", "and a coffee"]
        assert sent["deliveries"][0] == before[0]
        refused = await answered(rig, resumed, reply="", result={"already_ran": True})
        assert "not run a second time" in refused["final_response"] and refused["failed"] is True
        await persisted(store, key, session_id, refused)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket", "and a coffee"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)
