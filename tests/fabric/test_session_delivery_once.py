"""A message sent to a pool computer runs there once (card t_4b652613, reviewer finding 9fbd1cc49104).

A gateway that is killed after it sent a turn, and before it wrote so, finds the message still waiting on disk
when it comes back and sends it again (with the next message, or alone when the platform delivers it again). The
pool computer had run it: its tools ran twice. ``tests/fabric/kill_rig.py`` shows it with real processes and a
real kill; these are the two halves on the real ``SessionHost`` and the real turn path."""
import asyncio
import sqlite3
import threading
from unittest.mock import MagicMock, patch

import pytest

from fabric.session import host as session_host
from fabric.session import stub
from gateway import fabric_turn, host_pin, inbound_record
from gateway.inbound_record import Sent
from gateway.platforms.base import merge_pending_message_event
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from run_agent import AIAgent
from tests.fabric.handoff_rig import Computer, Stack
from tests.fabric.test_placed_turn_record import answered, chat, killed_while_it_waits, sent_to, spoken_rows, users
from tests.fabric.test_session_host import ALICE, SID, Runner, grant
from tests.fabric.test_session_host import Computer as FencedComputer
from tests.fabric.test_session_placement_paths import persisted
from tests.run_agent._run_agent_helpers import _mock_response
from tests.waiting import async_wait_until
from hermes_constants import get_hermes_home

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
    monkeypatch.setattr(fabric_turn, "_write_held", lambda *_a: writing.set() or [])
    first = turn(text, [])
    sent = await sent_to(rig, first)
    await async_wait_until(writing.is_set, what="the write of the sent message's row to begin")
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    monkeypatch.setattr(fabric_turn, "_write_held", write)
    rig.conns["host-b"].sent.clear()
    return sent["deliveries"]


async def killed_before_it_began(rig, store, session_id, turn, text="buy one ticket", message_id="m1", host="host-b", rows=None):
    """The gateway is killed after it wrote the sent message's row (*rows*: all it wrote), and the computer never began
    it. What was sent."""
    first = turn(text, [], message_id=message_id)
    sent = await sent_to(rig, first, host=host)
    await async_wait_until(lambda: users(store.load_transcript(session_id, repair_alternation=False)) == (rows or [text]),
                           what="the message's row")
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    rig.conns[host].sent.clear()
    return sent["deliveries"]


@pytest.mark.parametrize("next_message", ["", "and a coffee", "buy one ticket"],
                         ids=["the restart resumes", "the user writes again", "the platform delivers it again"])
def test_a_message_that_never_began_is_sent_again_though_its_row_is_written(tmp_path, monkeypatch, next_message):
    """Card t_b2ef8857: the row let the message go, and a kill before the computer began it lost it. Its row is no
    earlier conversation either: a computer that has nothing of the chat would refuse the turn for it."""
    async def steps(rig, store, key, session_id, turn):
        before = await killed_before_it_began(rig, store, session_id, turn)
        new = [next_message] if next_message == "and a coffee" else []
        resumed = turn(next_message, store.load_transcript(session_id), message_id="m2" if new else "m1" if next_message else None)
        sent = await sent_to(rig, resumed)
        assert sent["deliveries"][0] == before[0] and [d["message"] for d in sent["deliveries"][1:]] == new
        assert sent["has_history"] is False
        await persisted(store, key, session_id, await answered(rig, resumed))
        rows = store.load_transcript(session_id, repair_alternation=False)
        assert users(rows) == ["buy one ticket", *new]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("draining", [False, True], ids=["the user stops it", "the gateway stops"])
def test_a_resumed_message_is_sent_again_only_when_it_was_not_the_user_who_stopped_it(tmp_path, monkeypatch, draining):
    """Prism cae71f714cea: the turn a restart resumes has no message of its own, so a stop of it let nothing go, and
    what the user had stopped went out with the next message."""
    async def steps(rig, store, key, session_id, turn):
        current = [True]
        monkeypatch.setattr(Runner, "_run_still_current_fn", lambda *_a: lambda: current[0])
        monkeypatch.setattr(Runner, "_draining", draining, raising=False)
        await killed_before_it_began(rig, store, session_id, turn)
        resumed = turn("", store.load_transcript(session_id), message_id=None)
        assert [d["message"] for d in (await sent_to(rig, resumed))["deliveries"]] == ["buy one ticket"]
        current[0] = False
        resumed.cancel()
        await asyncio.gather(resumed, return_exceptions=True)
        rig.conns["host-b"].sent.clear()
        current[0] = True
        following = turn("and a coffee", store.load_transcript(session_id), message_id="m2")
        sent = [d["message"] for d in (await sent_to(rig, following))["deliveries"]]
        assert sent == (["buy one ticket"] if draining else []) + ["and a coffee"]
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


def owed(home, session_id):
    return [(entry.id, entry.what) for entry in stub.all_owed(home, session_id) if entry.what.startswith(stub.DROPPED)]


def test_a_message_that_was_sent_to_another_computer_is_not_sent_to_this_one_and_the_chat_is_told(
        tmp_path, monkeypatch, caplog):
    """Only the computer it was sent to knows whether it ran. Nobody was told that it was let go. It is let go once the
    turn is out: one that is refused leaves it waiting, and a kill before it was released owes no second line."""
    async def steps(rig, store, key, session_id, turn):
        await killed_before_it_began(rig, store, session_id, turn)
        [waited] = fabric_turn.waiting(tmp_path, session_id)
        host_pin.set_session_pin(store, key, "host-c")
        rig.now[0] += 1000      # host-b's grant ran out
        refused = await turn("and a coffee", store.load_transcript(session_id), message_id="m2")
        assert "did not start" in refused["final_response"]
        assert fabric_turn.waiting(tmp_path, session_id) == [waited] and owed(tmp_path, session_id) == []

        rig.computer("host-c")
        release = fabric_turn.release
        monkeypatch.setattr(fabric_turn, "release", lambda *_a: None)       # the kill comes before it
        for count in (1, 2):
            following = turn("and a tea", store.load_transcript(session_id), message_id="m3")
            sent = await sent_to(rig, following, count=count, host="host-c")
            assert [delivery["message"] for delivery in sent["deliveries"]] == ["and a tea"]
            await async_wait_until(lambda: "and a tea" in users(store.load_transcript(session_id, repair_alternation=False)))
            assert owed(tmp_path, session_id) == [(waited["owner"], stub.DROPPED + "host-b")]
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
            monkeypatch.setattr(fabric_turn, "release", release)
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["and a tea"]
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket", "and a tea"]
        assert "1 message(s) that were sent to host-b before are not sent to host-c" in caplog.text
    chat(tmp_path, monkeypatch, steps)


def joined(turn, *texts):
    """A turn of the messages *texts*, each with an id of its own."""
    return turn("\n\n".join(texts), [], message_id=f"m {texts[-1]}",
                persist={"sent": tuple(Sent(f"m {text}", words=text) for text in texts)})


async def ran_on_host_b(rig, store, key, session_id, running):
    """The turn *running* began on host-b, its message waits no more, and the gateway is killed. The chat goes on on
    host-c."""
    sent = await sent_to(rig, running)
    await async_wait_until(lambda: users(store.load_transcript(session_id)))
    rig.hosts._answer(rig.conns["host-b"], {"op": "began", "turn": sent["turn"]})
    await async_wait_until(lambda: fabric_turn.waiting(get_hermes_home(), session_id) == [])
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    rig.computer("host-c")
    host_pin.set_session_pin(store, key, "host-c")
    rig.now[0] += 1000


@pytest.mark.parametrize("before, again, sent, told", [
    (["a ticket", "a coffee"], ["a ticket"], [], 0),
    (["a ticket"], ["a ticket", "a coffee"], ["a coffee"], 1),
    (["a ticket", "a coffee"], ["a coffee", "a tea", "a ticket"], ["a tea"], 1)],
    ids=["one of two", "one with a new one", "two about a new one"])
def test_messages_grouped_otherwise_after_a_move_run_only_where_they_were_sent(
        tmp_path, monkeypatch, before, again, sent, told):
    """Prism 0db5a21d2224, 9327246834ac: only the old computer knew the names, and the new one ran them again."""
    async def steps(rig, store, key, session_id, turn):
        await ran_on_host_b(rig, store, key, session_id, joined(turn, *before))
        following = joined(turn, *again)
        if not sent:
            refused = await following
            assert "had been sent to host-b before" in refused["final_response"] and refused["already_ran"] is True
            assert not [m for m in rig.conns["host-c"].sent if m["op"] == "turn"]
            await persisted(store, key, session_id, refused)
            assert users(store.load_transcript(session_id, repair_alternation=False)) == ["\n\n".join(before)]
        else:
            out = await sent_to(rig, following, host="host-c")
            assert [delivery["message"] for delivery in out["deliveries"]] == sent
            await async_wait_until(lambda: "\n\n".join(again) in users(
                store.load_transcript(session_id, repair_alternation=False)))
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
        assert [what for _id, what in owed(tmp_path, session_id)] == [stub.DROPPED + "host-b"] * told
        where = fabric_turn.sent_where(tmp_path, session_id)
        assert sorted(where.values()) == ["host-b"] * len(before) + ["host-c"] * len(sent)
    chat(tmp_path, monkeypatch, steps)


def with_files(folder, turn, *messages):
    """A turn of *messages*, each ``(text, file name or "")``, joined as the adapter joins what comes while a turn runs. The
    model is given a picture itself; the text names a document by its path, as the gateway's preparation writes it."""
    waiting, pictures = {}, []
    for text, name in messages:
        path, kind = str(folder / name), ("image/png", MessageType.PHOTO) if name.endswith(".png") else (
            "application/pdf", MessageType.DOCUMENT)
        if name:
            (folder / name).write_bytes(name.encode())
            pictures += [path] if name.endswith(".png") else []
        merge_pending_message_event(waiting, "chat", MessageEvent(
            text=text, source=ALICE, message_id=f"m {text or name}", message_type=kind[1] if name else MessageType.TEXT,
            media_urls=[path] if name else [], media_types=[kind[0]] if name else []), merge_text=True)
    event = waiting["chat"]
    return turn(GatewayRunner._prepend_inbound_document_notes(event, event.text), [], message_id=event.message_id,
                persist={"sent": inbound_record.sent(event)}, pictures=pictures)


TICKET, PHOTO, PLAN = ("book a ticket", ""), ("what is this?", "b.png"), ("sum this up", "c.pdf")


@pytest.mark.parametrize("before, again, sent", [
    ([TICKET], [TICKET, PHOTO], [("what is this?", ["b.png"])]),
    ([TICKET], [TICKET, PLAN], [("sum this up", ["c.pdf"])]),
    ([TICKET], [TICKET, ("", "b.png")], [("", ["b.png"])]),
    ([PHOTO], [PHOTO, TICKET], [("book a ticket", [])]),
    ([PLAN], [PLAN, TICKET], [("book a ticket", [])]),
    ([TICKET, PLAN], [PLAN, PHOTO, TICKET], [("what is this?", ["b.png"])])],
    ids=["a new picture", "a new document", "a new picture with no words", "an old picture", "an old document",
         "a new picture between two old ones"])
def test_a_joined_message_with_a_file_is_left_out_after_a_move_like_any_other(tmp_path, monkeypatch, before, again, sent):
    """Prism 0fc2145dcb5c, 67683b3c96d8: one file made all of the turn one delivery. The new computer was sent the old
    message too, with a note not to do it again, and the chat was told nothing."""
    async def steps(rig, store, key, session_id, turn):
        await ran_on_host_b(rig, store, key, session_id, with_files(tmp_path, turn, *before))
        following = with_files(tmp_path, turn, *again)
        out = (await sent_to(rig, following, host="host-c"))["deliveries"]
        assert [[item["name"] for item in one.get("media", ())] for one in out] == [files for _text, files in sent]
        for one, (text, _files) in zip(out, sent, strict=True):
            assert one["message"].endswith(text) and "Sent again" not in one["message"]
            assert not [old for old, _name in before if old in one["message"]]
        await async_wait_until(lambda: len(owed(tmp_path, session_id)) == 1, what="the line the chat is owed")
        assert owed(tmp_path, session_id)[0][1] == stub.DROPPED + "host-b"
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("before", [["a ticket"], ["a ticket", "a bun"]], ids=["sent alone", "sent with another"])
def test_a_message_that_waits_is_sent_though_the_one_that_came_again_is_not(tmp_path, monkeypatch, before):
    """Prism f3ba4dcd4537: the one that came again was a second row where its first row tells of another one too."""
    async def steps(rig, store, key, session_id, turn):
        await ran_on_host_b(rig, store, key, session_id, joined(turn, *before))
        fabric_turn.hold(tmp_path, session_id, fabric_turn._entry(session_id, "a coffee", "m2", None))
        following = joined(turn, "a ticket")
        sent = await sent_to(rig, following, host="host-c")
        assert [delivery["message"] for delivery in sent["deliveries"]] == ["a coffee"]
        await async_wait_until(lambda: len(owed(tmp_path, session_id)) == 1 and "a coffee" in users(
            store.load_transcript(session_id, repair_alternation=False)))
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["\n\n".join(before), "a coffee"]
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


def moved(rig, store, key, host="host-c"):
    """The chat goes on on *host*, and the grant of the computer it was on has run out."""
    rig.computer(host)
    host_pin.set_session_pin(store, key, host)
    rig.now[0] += 1000


def test_a_message_left_out_before_is_left_out_again_when_its_turn_is_sent_again(tmp_path, monkeypatch):
    """Its waiting line says host-c, which was sent only the other message of the turn."""
    async def steps(rig, store, key, session_id, turn):
        await ran_on_host_b(rig, store, key, session_id, joined(turn, "a ticket"))
        following = joined(turn, "a ticket", "a coffee")
        await sent_to(rig, following, host="host-c")
        await async_wait_until(lambda: len(users(store.load_transcript(session_id, repair_alternation=False))) == 2)
        following.cancel()
        await asyncio.gather(following, return_exceptions=True)
        rig.conns["host-c"].sent.clear()
        resumed = turn("", store.load_transcript(session_id), message_id=None)
        sent = await sent_to(rig, resumed, host="host-c")
        assert [delivery["message"] for delivery in sent["deliveries"]] == ["a coffee"]
        resumed.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_row_that_waits_for_the_database_is_written_once_when_its_message_comes_again_after_a_move(tmp_path, monkeypatch):
    """Prism fff77ddb7a29: the look found no row, and the second one was written whatever the first became."""
    async def steps(rig, store, key, session_id, turn):
        with monkeypatch.context() as patched:
            patched.setattr(type(store.persistence.messages), "append_unless_input_owner",
                            MagicMock(side_effect=sqlite3.OperationalError("database is locked")))
            first = turn("a ticket", [])
            await sent_to(rig, first)
            await async_wait_until(lambda: any(store._dirty_transcripts.values()), what="the row to wait")
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
        moved(rig, store, key)
        assert (await turn("a ticket", []))["already_ran"] is True
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["a ticket"]
    chat(tmp_path, monkeypatch, steps)


def test_a_file_that_could_not_be_sent_before_the_move_is_sent_after_it(tmp_path, monkeypatch):
    """It ran nowhere. The text that came with it was sent, and the model is told so."""
    note = tmp_path / "order.txt"
    note.write_text("one ticket")
    path, at_most = str(note), fabric_turn.MEDIA_MAX_BYTES

    def with_file(turn):
        return turn(f"read {path}", [], persist={"sent": (Sent("m1", words="read it", files=(path,)),)})

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 1)
        await ran_on_host_b(rig, store, key, session_id, with_file(turn))
        assert len(fabric_turn.sent_where(tmp_path, session_id)) == 1
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", at_most)
        following = with_file(turn)
        [delivery] = (await sent_to(rig, following, host="host-c"))["deliveries"]
        assert len(delivery["media"]) == 1 and "Do not do again what it asks" in delivery["message"]
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_send_its_waiting_line_could_not_say_is_known_after_a_move(tmp_path, monkeypatch):
    """The disk refused the rewrite of the waiting file. Where the message was sent was noted nowhere then, and the next
    computer was sent it too."""
    async def steps(rig, store, key, session_id, turn):
        note_sent, refused = fabric_turn._note_sent, threading.Event()

        def refuse(*_a):
            refused.set()
            raise OSError("disk")
        monkeypatch.setattr(fabric_turn, "_note_sent", refuse)
        first = turn("buy one ticket", [])
        await sent_to(rig, first)
        await async_wait_until(refused.is_set, what="the note in the waiting file to be refused")
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        monkeypatch.setattr(fabric_turn, "_note_sent", note_sent)
        [waited] = fabric_turn.waiting(tmp_path, session_id)
        assert "to" not in waited
        assert fabric_turn.sent_where(tmp_path, session_id) == {waited["owner"]: "host-b"}

        rig.computer("host-c")
        host_pin.set_session_pin(store, key, "host-c")
        rig.now[0] += 1000      # host-b's grant ran out
        following = turn("and a coffee", store.load_transcript(session_id), message_id="m2")
        sent = await sent_to(rig, following, host="host-c")
        assert [delivery["message"] for delivery in sent["deliveries"]] == ["and a coffee"]
        await async_wait_until(lambda: owed(tmp_path, session_id) == [(waited["owner"], stub.DROPPED + "host-b")])
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("then", ["it can be sent", "it cannot", "the gateway has it"])
def test_a_file_that_was_not_sent_with_a_message_that_still_waits_is_no_sent_one(tmp_path, monkeypatch, then):
    """Prism c8186d5c0891: the waiting line named the computer, and all of its message counted as sent there."""
    note = tmp_path / "order.txt"
    note.write_text("one ticket")
    path, at_most = str(note), fabric_turn.MEDIA_MAX_BYTES

    def with_file(turn):
        return turn(f"read {path}", [], persist={"sent": (Sent("m1", words="read it", files=(path,)),)})

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 1)
        first = with_file(turn)
        await sent_to(rig, first)
        await async_wait_until(lambda: users(store.load_transcript(session_id)))
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert [entry["to"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["host-b"]
        if then != "it cannot":
            monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", at_most)
        moved(rig, store, key)
        if then == "the gateway has it":
            leaves(rig, store, key)
            assert await with_file(turn) is None, "the turn runs here"
        elif then == "it cannot":
            assert (await with_file(turn))["already_ran"] is True
        else:
            following = with_file(turn)
            [delivery] = (await sent_to(rig, following, host="host-c"))["deliveries"]
            assert len(delivery["media"]) == 1 and "Do not do again what it asks" in delivery["message"]
            following.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_message_named_twice_in_one_turn_is_sent_once(tmp_path, monkeypatch):
    """Prism b28ca994f560: the second one was taken for one sent elsewhere, and the turn never went out."""
    async def steps(rig, _store, _key, _session_id, turn):
        waiting = joined(turn, "a ticket", "a ticket")
        assert [one["message"] for one in (await sent_to(rig, waiting))["deliveries"]] == ["a ticket"]
        waiting.cancel()
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("noted", [True, False], ids=["by the file of the session", "by its waiting line"])
def test_what_goes_with_a_new_file_stays_known_as_sent_before(tmp_path, monkeypatch, noted):
    """Prism df6953a4f2ea: the text that went to host-c with its file counted as sent there first, and went out again with
    no word of host-b."""
    note = tmp_path / "order.txt"
    note.write_text("one ticket")
    at_most = fabric_turn.MEDIA_MAX_BYTES

    def with_file(turn):
        return turn(f"read {note}", [], persist={"sent": (Sent("m1", words="read it", files=(str(note),)),)})

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 1)
        await ran_on_host_b(rig, store, key, session_id, with_file(turn))
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", at_most)
        for _ in range(2):
            following = with_file(turn)
            [delivery] = (await sent_to(rig, following, host="host-c"))["deliveries"]
            assert len(delivery["media"]) == 1 and delivery["message"].count("Do not do again what it asks") == 1
            await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id)[0].get("to") == "host-c")
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
            rig.conns["host-c"].sent.clear()
            assert sorted(fabric_turn.sent_where(tmp_path, session_id).values()) == ["host-b", "host-c"]
            if not noted:
                break
        if not noted:
            fabric_turn._where_file(tmp_path, session_id).unlink()
            following = with_file(turn)
            [delivery] = (await sent_to(rig, following, host="host-c"))["deliveries"]
            assert "Do not do again what it asks" in delivery["message"]
            following.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_file_that_finds_no_room_in_the_turn_sends_nothing_again(tmp_path, monkeypatch):
    """Prism d9390afe7642: it was looked at alone, where it has room; in the turn it had none, and the old text went out."""
    for name in ("one", "two"):
        (tmp_path / name).write_text("6bytes")

    def entry(session_id, name, message_id):
        path = str(tmp_path / name)
        return fabric_turn._entry(session_id, f"read {path}", message_id, {
            "sent": (Sent(message_id, words="read it", files=(path,)),)})

    def with_file(turn):
        path = str(tmp_path / "one")
        return turn(f"read {path}", [], persist={"sent": (Sent("m1", words="read it", files=(path,)),)})

    async def steps(rig, store, key, session_id, turn):
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 1)
        await ran_on_host_b(rig, store, key, session_id, with_file(turn))
        monkeypatch.setattr(fabric_turn, "MEDIA_MAX_BYTES", 10)
        new = entry(session_id, "two", "m2")
        fabric_turn.hold(tmp_path, session_id, new)
        following = with_file(turn)
        sent = (await sent_to(rig, following, host="host-c"))["deliveries"]
        assert [one["id"] for one in sent] == [new["deliveries"][0]["id"]] and len(sent[0]["media"]) == 1
        await async_wait_until(lambda: len(owed(tmp_path, session_id)) == 1)
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_row_that_alone_tells_of_a_dropped_message_stays(tmp_path, monkeypatch):
    """Prism c8186d5c0891 (second text): what was left to send of the turn had run before and has a row; the row of the
    whole turn was taken out with it."""
    async def steps(rig, store, key, session_id, turn):
        await ran_on_host_b(rig, store, key, session_id, joined(turn, "a coffee"))
        host_pin.set_session_pin(store, key, "host-b")
        [[ticket]] = [fabric_turn._parts(session_id, Sent("m a ticket", words="a ticket"))]
        fabric_turn._note_where(tmp_path, session_id, {ticket["id"]: "host-c"})
        both = joined(turn, "a ticket", "a coffee")
        sent = (await sent_to(rig, both, count=2))["deliveries"]
        assert [one["message"] for one in sent] == ["a coffee"]
        await answered(rig, both, reply="", result={"already_ran": True, "left_out": [sent[0]["id"]]}, count=2)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["a coffee", "a ticket\n\na coffee"]
    chat(tmp_path, monkeypatch, steps)


def leaves(rig, store, key, word="left"):
    """`/host clear`; the computer the chat is on answers *word* when it is asked to leave."""
    host_pin.clear(store, key)

    async def leave(*_where):
        return word
    rig.hosts._leave = leave


@pytest.mark.parametrize("word", ["left", "silent"], ids=["the computer confirmed it", "it is forced"])
def test_a_message_that_came_again_and_did_not_run_here_is_no_turn_of_the_gateway(tmp_path, monkeypatch, word):
    """Prism 0956dafaeae7: the chat was noted as one that ran here, and each later turn on a pool computer was refused.
    What waits beside the message is not let go either: no turn has it."""
    async def steps(rig, store, key, session_id, turn):
        def again():
            return joined(turn, "a ticket")
        await ran_on_host_b(rig, store, key, session_id, again())
        fabric_turn.hold(tmp_path, session_id, fabric_turn._entry(session_id, "a coffee", "m2", None))
        leaves(rig, store, key, word)
        if word == "silent":
            refused = await again()
            assert "has not confirmed that it stopped this chat" in refused["final_response"]
            rig.hosts.force_local(key, session_id, tmp_path)
        assert (await again())["already_ran"] is True
        assert stub.was_placed(tmp_path)[session_id] == (stub.LEFT if word == "left" else "host-b")
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["a coffee"]
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["a ticket"]

        moved(rig, store, key)
        following = turn("a tea", store.load_transcript(session_id), message_id="m3")
        sent = await sent_to(rig, following, host="host-c")
        assert [delivery["message"] for delivery in sent["deliveries"]] == ["a coffee", "a tea"]
        following.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_where_a_message_was_sent_keeps_the_newest_and_a_damaged_file_holds_no_turn(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(fabric_turn, "WHERE_KEPT", 3)

    def note(host, *names):
        fabric_turn._note_where(tmp_path, SID, dict.fromkeys(names, host))
    note("host-b", "1", "2", "3")
    note("host-c", "1", "4")
    assert fabric_turn.sent_where(tmp_path, SID) == {"3": "host-b", "1": "host-c", "4": "host-c"}
    fabric_turn._where_file(tmp_path, SID).write_text('{"1": "ho')

    async def steps(rig, _store, _key, session_id, turn):
        fabric_turn._where_file(tmp_path, SID).replace(fabric_turn._where_file(tmp_path, session_id))
        waiting = turn("a ticket", [])
        assert len((await sent_to(rig, waiting))["deliveries"]) == 1
        assert "where its messages were sent cannot be read" in caplog.text
        await async_wait_until(lambda: list(fabric_turn.sent_where(tmp_path, session_id).values()) == ["host-b"])
        waiting.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_messages_that_were_dropped_are_told_by_the_computer_they_were_sent_to():
    whats = ["host-b", "host-b", "host-d"]
    assert stub.owed_line([stub.Owed(str(at), stub.DROPPED + name) for at, name in enumerate(whats)]) == (
        "(2 messages of this chat had been sent to host-b before the chat moved. It is not known whether they ran "
        "there, and they were not sent again. 1 message of this chat had been sent to host-d before the chat moved. "
        "It is not known whether it ran there, and it was not sent again.)")
    assert stub.silent_hosts([stub.Owed("1", stub.DROPPED + "host-b")]) == ""


def test_a_message_queued_for_one_computer_and_sent_to_another_is_sent_there_again(tmp_path, monkeypatch):
    """Prism 09553fac99db: it kept the name of the computer it was queued for, and after a second kill it was taken for
    one that was sent there: it ran nowhere and nobody was told."""
    async def steps(rig, store, key, session_id, turn):
        await killed_while_it_waits(rig, store, session_id, turn, text="buy one ticket")
        rig.computer("host-c")
        host_pin.set_session_pin(store, key, "host-c")
        rig.now[0] += 1000      # host-b's grant ran out
        both = ["buy one ticket", "and a coffee"]
        before = await killed_before_it_began(rig, store, session_id, turn, both[1], "m2", "host-c", rows=both)
        assert [entry["to"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["host-c", "host-c"]
        resumed = turn("", store.load_transcript(session_id), message_id=None)
        sent = await sent_to(rig, resumed, host="host-c")
        assert sent["deliveries"] == before and [d["message"] for d in before] == both
        resumed.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_message_delivered_again_still_says_where_it_was_sent(tmp_path, monkeypatch):
    """Its second delivery takes the place of the first in the waiting file. A kill before that one is sent leaves the
    row of the first send, and without the computer's name the message would be taken for one sent elsewhere."""
    async def steps(rig, store, key, session_id, turn):
        before = await killed_before_it_began(rig, store, session_id, turn)
        start, asked = rig.hosts._process, asyncio.Event()

        async def slow(*_where):
            asked.set()
            await asyncio.Event().wait()
        rig.hosts._process = slow
        again = turn("buy one ticket", store.load_transcript(session_id))
        await asyncio.wait_for(asked.wait(), 30)
        again.cancel()
        await asyncio.gather(again, return_exceptions=True)
        rig.hosts._process = start
        resumed = turn("", store.load_transcript(session_id), message_id=None)
        assert (await sent_to(rig, resumed))["deliveries"] == before
        resumed.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_only_the_process_a_turn_was_sent_to_says_that_it_began(tmp_path, monkeypatch, caplog):
    """Prism 183b358effdc: the word of any session process let the message go."""
    async def steps(rig, store, key, session_id, turn):
        running = turn("buy one ticket", [])
        sent = await sent_to(rig, running)
        await async_wait_until(lambda: users(store.load_transcript(session_id)))
        began = {"op": "began", "turn": sent["turn"]}
        rig.hosts._answer(rig.computer("host-c"), began)
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
        assert caplog.text.count("says that a turn of another one began") == 1
        rig.hosts._answer(rig.conns["host-b"], began)
        assert fabric_turn.waiting(tmp_path, session_id) == []
        await answered(rig, running)
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("first", ["the row", "the begin"])
def test_a_message_waits_no_more_once_its_row_is_written_and_it_began(tmp_path, monkeypatch, first):
    """Whichever comes last: the turn goes on for minutes after it, and a restart resumes it then as before."""
    write, go = fabric_turn._write_held, threading.Event()
    if first == "the row":
        go.set()
    monkeypatch.setattr(fabric_turn, "_write_held", lambda *args: go.wait(30) and write(*args))

    async def steps(rig, store, key, session_id, turn):
        running = turn("buy one ticket", [])
        sent = await sent_to(rig, running)

        def rows():
            return users(store.load_transcript(session_id))
        if first == "the row":
            await async_wait_until(rows)
        assert len(fabric_turn.waiting(tmp_path, session_id)) == 1
        rig.hosts._answer(rig.conns["host-b"], {"op": "began", "turn": sent["turn"]})
        assert bool(fabric_turn.waiting(tmp_path, session_id)) is (first == "the begin")
        go.set()
        await async_wait_until(lambda: rows() and not fabric_turn.waiting(tmp_path, session_id))
        assert not running.done()
        await answered(rig, running)
    chat(tmp_path, monkeypatch, steps)


def test_a_message_began_with_its_turns_first_model_call(tmp_path, monkeypatch):
    """Card t_b2ef8857: it was noted before the agent was built up for its turn, and a kill in that time (3 of 50 of the
    rig) left it refused as "already ran" though nothing had. The gateway is told once it is noted."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far, told, seen = there.process(connect=True), threading.Event(), []
            answer, ask = far.run, far.far.fence.before_model_call

            def killed(**_turn):
                raise RuntimeError("the process is killed while it prepares the turn")

            def noted(**call):
                seen.append(session_host.ran_before(there.home, SID))
                ask(**call)
                seen.append(session_host.ran_before(there.home, SID))
            far.run = killed
            assert (await stack.say("host-b", A["message"], has_history=False, deliveries=[A], on_began=told.set))["failed"]
            assert not told.is_set()
            far.run, far.far.fence.before_model_call = answer, noted
            ran = await stack.say("host-b", A["message"], has_history=False, deliveries=[A], on_began=told.set)
            assert ran["final_response"] == "host-b answers: buy one ticket" and seen == [[], ["placed-a"]]
            assert told.wait(30)
            told.clear()
            assert (await stack.say("host-b", A["message"], deliveries=[A], on_began=told.set))["already_ran"] is True
            assert len(seen) == 2 and not told.is_set()
        finally:
            stack.close()
    asyncio.run(run())


@pytest.mark.parametrize("live", ["codex_app_server", "chat_completions"], ids=["on it", "a fallback moved it off"])
def test_a_runtime_that_asks_no_hook_began_before_it_was_asked(tmp_path, monkeypatch, live):
    """Prism 8ecd4344064e: the codex app-server runs the turn and its tools with no hook before a model call, so a
    process killed in it had noted nothing, and the tools ran again. An agent on its fallback goes back to its
    primary runtime at the start of the turn."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far, tools = there.process(connect=True), []
            agent = far.far._agent

            def killed(**_turn):
                tools.append("bought")
                raise RuntimeError("the process is killed while the turn runs")

            def codex(*args):
                one = agent(*args)
                one.api_mode, one._primary_runtime, one.run_conversation = live, {"api_mode": "codex_app_server"}, killed
                return one
            far.far._agent = codex
            assert (await stack.say("host-b", A["message"], has_history=False, deliveries=[A]))["failed"]
            assert (await stack.say("host-b", A["message"], has_history=False, deliveries=[A])).get("already_ran") is True
            assert tools == ["bought"]
        finally:
            stack.close()
    asyncio.run(run())


def test_a_turn_whose_begin_cannot_be_written_down_asks_no_model(tmp_path, monkeypatch):
    """Unnoted it would run a second time when the gateway sends it again."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far, stopped = there.process(connect=True), []
            agent = far.far._agent
            monkeypatch.setattr(session_host, "note_ran", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))

            def watched(*args):
                one = agent(*args)
                one.interrupt = lambda reason, **_how: stopped.append(reason)
                one.run_conversation = lambda **turn: (
                    far.far.fence.before_model_call(session_id=SID), {"interrupted": bool(stopped)})[1]
                return one
            far.far._agent = watched
            ran = await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            assert stopped and "cannot be written down" in ran["stopped"]
        finally:
            stack.close()
    asyncio.run(run())


@pytest.mark.parametrize("why", ["the begin cannot be written down", "the lease ran out"])
def test_a_turn_the_fence_stops_sends_a_provider_that_does_not_stream_nothing(why):
    """Prism 3cfe631143cf: only the streaming call looked at the stop before it asked, so a real agent without streaming
    sent the request and was stopped while it waited."""
    asked = []
    with (patch("tools.schemas.get_tool_definitions", return_value=[]), patch("agent.process_bootstrap.OpenAI"),
          patch("tools.schemas.check_toolset_requirements", return_value={})):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, session_id=SID)
    agent.client, agent._disable_streaming, agent._cached_system_prompt = MagicMock(), True, "You are helpful."
    provider = MagicMock()
    provider.chat.completions.create.side_effect = lambda **request: asked.append(request) or _mock_response(content="done")
    here = FencedComputer()
    here.fence.agents[SID] = agent
    if why == "the begin cannot be written down":
        here.lease.adopt(grant("host-a", 1), here.lease.now())
        here.fence.begins[SID] = MagicMock(side_effect=OSError("disk full"))

    def hook(name, **call):
        if name == "pre_api_request":
            here.fence.before_model_call(**call)
        return []
    with (patch("hermes_cli.lifecycle.has_hook", side_effect=lambda name: name == "pre_api_request"),
          patch("hermes_cli.lifecycle.invoke_hook", side_effect=hook), patch.object(agent, "_persist_session"),
          patch.object(agent, "_create_request_openai_client", return_value=provider)):
        ran = agent.run_conversation("buy one ticket")
    assert asked == [] and ran["interrupted"] and SID in here.fence.stopped


def test_a_refusal_of_the_new_message_leaves_the_one_that_ran_before_in_the_gateways_record(tmp_path, monkeypatch):
    """Prism c040b7ac5098: the refused turn's cleanup took every message the turn named out of the record, also
    the one the computer had left out of it. (Prism e8445b52b5fb, an edit of a message is another delivery:
    ``test_a_message_delivered_again_has_the_id_of_its_first_send_whatever_the_model_is_sent_for_it``.)"""
    async def steps(rig, store, key, session_id, turn):
        before = await killed_after_the_send(rig, monkeypatch, turn)
        resumed = turn("REFUSE this", [], message_id="m2")
        await sent_to(rig, resumed)
        refused = await answered(rig, resumed, reply="Too long.", result={
            "failed": True, "compression_exhausted": True, "left_out": [before[0]["id"]]})
        await persisted(store, key, session_id, refused)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket"]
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
    async def steps(rig, store, key, session_id, turn):
        def edited(text, revision):
            return turn(text, store.load_transcript(session_id), persist={"sent": (Sent("m1", revision, words=text),)})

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


# ---- card t_d570baa6: the five cases the reviewer's third round left open


def test_a_message_delivered_again_is_named_also_when_its_row_is_in_the_record_and_it_still_waits(
        tmp_path, monkeypatch):
    """Prism 6bbdd43a4b42 (second text): a gateway killed between the rows of a sent batch [A, B] and their
    release finds both waiting with their rows written. B delivered again was sent with no name, and the pool
    computer runs an unnamed turn without looking at what it ran."""
    async def steps(rig, store, key, session_id, turn):
        await killed_after_the_send(rig, monkeypatch, turn)
        release = fabric_turn.release
        monkeypatch.setattr(fabric_turn, "release", lambda *_a: None)    # the kill: rows written, nothing released
        batch = turn("and a coffee", [], message_id="m2")
        sent = (await sent_to(rig, batch))["deliveries"]
        await persisted(store, key, session_id, await answered(rig, batch, result={"left_out": [sent[0]["id"]]}))
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == [
            "buy one ticket", "and a coffee"]
        monkeypatch.setattr(fabric_turn, "release", release)

        again = turn("and a coffee", store.load_transcript(session_id), message_id="m2")
        resent = await sent_to(rig, again, count=2)
        assert resent["deliveries"] == sent
        await answered(rig, again, reply="", result={"already_ran": True, "left_out": [d["id"] for d in sent]}, count=2)
        assert users(store.load_transcript(session_id, repair_alternation=False)) == ["buy one ticket", "and a coffee"]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_message_delivered_again_has_the_id_of_its_first_send_whatever_the_model_is_sent_for_it(
        tmp_path, monkeypatch):
    """Prism c0f777c20c16: the id held a digest of the text the model is sent, and that text holds what an
    ``@file:`` reference reads at the time: the file changed, the same message had another id and ran again.
    So did a message that opened a session with a bound skill: only its first delivery has the skill before it.
    The id is of the message as its sender wrote it; an edit the platform gives no revision for has other
    words, so it is a message of its own: its own delivery, and its own row in the record."""
    async def steps(rig, store, key, session_id, turn):
        def delivered(words, rendered):
            return turn(rendered, store.load_transcript(session_id), persist={"sent": (Sent("m1", words=words),)})

        first = delivered("Process @file:order.txt", "[skill loaded]\n\nProcess @file:order.txt\n\norder.txt: red")
        red = (await sent_to(rig, first))["deliveries"][0]
        await persisted(store, key, session_id, await answered(rig, first))

        again = delivered("Process @file:order.txt", "Process @file:order.txt\n\norder.txt: blue")
        blue = (await sent_to(rig, again, count=2))["deliveries"][0]     # the session is not new: no skill before it
        assert blue["id"] == red["id"] and blue["message"].endswith("blue")
        await answered(rig, again, reply="", result={"already_ran": True, "left_out": [blue["id"]]}, count=2)

        edit = delivered("Process @file:invoice.txt", "Process @file:invoice.txt\n\ninvoice.txt: 3")
        assert (await sent_to(rig, edit, count=3))["deliveries"][0]["id"] != red["id"]
        history = await persisted(store, key, session_id, await answered(rig, edit, count=3))
        assert len(users(history)) == 2
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("verdict", [{"failure_reason": "content_policy_blocked"},
                                     {"failure_reason": "oversized_user_message"}, {"compression_exhausted": True}],
                         ids=["the provider refused it", "it is too long", "the conversation is too long"])
def test_a_message_the_record_took_out_is_not_put_back_when_it_is_delivered_again(tmp_path, monkeypatch, verdict):
    """Prism 1e416f19a1fb, b72de1bc7e92: the turn's end took the message's row out of what the model is sent.
    Delivered again, the pool computer answers "already ran" with no verdict, and the row written at that send
    stayed: the oversized text was back in the record. (The refused one was not, also before this card: its
    row is kept for display with its mark, so 1e416f19a1fb as written is false; its case passes on the base.)
    Prism 664e34132c3f: an edit of that message (no revision from the platform, other words) is another
    message, and its row is written."""
    async def steps(rig, store, key, session_id, turn):
        def turn_m2(text):
            return turn(text, store.load_transcript(session_id), message_id="m2", persist={"sent": (Sent("m2", words=text),)})
        await persisted(store, key, session_id, await answered(rig, turn("hello", [])))
        refused = turn_m2("REFUSE this")
        named = (await sent_to(rig, refused, count=2))["deliveries"][0]["id"]
        await persisted(store, key, session_id, await answered(
            rig, refused, reply="Not this one.", result={"failed": True, **verdict}, count=2))
        before = store.load_transcript(session_id, repair_alternation=False)
        assert "REFUSE this" not in [row["content"] for row in before]

        again = turn_m2("REFUSE this")
        assert (await sent_to(rig, again, count=3))["deliveries"][0]["id"] == named
        await persisted(store, key, session_id, await answered(
            rig, again, reply="", result={"already_ran": True, "left_out": [named]}, count=3))
        after = store.load_transcript(session_id, repair_alternation=False)
        assert users(after) == users(before) and "REFUSE this" not in [row["content"] for row in after]
        if verdict.get("failure_reason") == "content_policy_blocked":
            return      # the edit below needs this card's mark; up to here the case passes on the base

        edit = turn_m2("a short one")
        assert (await sent_to(rig, edit, count=4))["deliveries"][0]["id"] != named
        await async_wait_until(lambda: "a short one" in users(store.load_transcript(session_id, repair_alternation=False)),
                               what="the row of the edit")
        await answered(rig, edit, count=4)
    chat(tmp_path, monkeypatch, steps)


def test_a_message_whose_turn_was_cut_short_is_not_sent_to_the_model_as_part_of_the_next_one(tmp_path, monkeypatch):
    """Prism 9fa4183fdb50: the turn of A ended with no answer (a kill; here a turn that ends silent). A is
    left out of the next turn's message, and was still its last row of history: the agent joins two user rows
    that follow one another, so the provider was asked ``A\\n\\nB``. What the provider is asked is read with
    the agent's own repair of the rows it sends."""
    from session_rules.turns import repair_message_sequence

    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far, asked = there.process(connect=True), []
            run_turn = far.run

            def run_and_note(user_message, conversation_history):
                request = [dict(row) for row in conversation_history] + [{"role": "user", "content": user_message}]
                repair_message_sequence(None, request)
                asked.append(request[-1]["content"])
                return run_turn(user_message, conversation_history)
            far.run, far.silent = run_and_note, True
            await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            far.silent = False
            both = await stack.say("host-b", "buy one ticket\n\nand a coffee", deliveries=[A, B])
            assert both["left_out"] == ["placed-a"] and asked == ["buy one ticket", "and a coffee"]
            await stack.say("host-b", "and a tea", deliveries=[{"id": "placed-c", "message": "and a tea"}])
            assert asked[-1] == "and a tea"
            assert [row for row in there.rows() if row] == [
                "buy one ticket", "and a coffee", "host-b answers: and a coffee", "and a tea", "host-b answers: and a tea"]
        finally:
            stack.close()
    asyncio.run(run())


def test_a_turn_cut_short_while_a_tool_ran_is_not_sent_to_the_model_as_part_of_the_next_one(tmp_path, monkeypatch):
    """Prism d2585f852611: the agent writes the row of its tool calls before the tools run, so a turn killed
    meanwhile ends in that row and not in the message. The agent's repair of what it sends drops a call with
    no result, and the message before it is the last row again: the provider was asked ``A\\n\\nB``.

    Prism 4983f52458a9: so also in every later turn. The closing row is stored after the row of the calls, the
    repair joins two assistant rows and then drops the joined one with its calls, as it had nothing else."""
    from session_rules.turns import repair_message_sequence
    from tests.fabric.handoff_rig import seed_messages

    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far, asked, said = there.process(connect=True), [], []
            run_turn = far.run

            def run_and_note(user_message, conversation_history):
                request = [dict(row) for row in conversation_history] + [{"role": "user", "content": user_message}]
                repair_message_sequence(None, request)
                asked.append(request[-1]["content"])
                said.append([row["content"] for row in request if row["role"] == "user"])
                ran = run_turn(user_message, conversation_history)
                if far.silent:      # killed while the tool ran: the call is a row, its result is not
                    seed_messages(there.store(), SID, {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
                return ran
            far.run, far.silent = run_and_note, True
            await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            far.silent = False
            await stack.say("host-b", "buy one ticket\n\nand a coffee", deliveries=[A, B])
            assert asked == ["buy one ticket", "and a coffee"]
            await stack.say("host-b", "and a tea", deliveries=[{"id": "placed-c", "message": "and a tea"}])
            await stack.say("host-b", "and a bun", deliveries=[{"id": "placed-d", "message": "and a bun"}])
            assert said[1:] == [["buy one ticket", "and a coffee"], ["buy one ticket", "and a coffee", "and a tea"],
                                ["buy one ticket", "and a coffee", "and a tea", "and a bun"]]
        finally:
            stack.close()
    asyncio.run(run())


# ---- card t_a10bd3a7


def test_a_message_with_no_message_id_delivered_again_after_a_kill_is_sent_under_the_same_name(tmp_path, monkeypatch):
    """A Signal or SimpleX message has no message id. Its second delivery had a random name of its own: it was a
    second message in the waiting file and on the pool computer, which ran both."""
    async def steps(rig, store, key, session_id, turn):
        def delivered(text, _history=None):
            return turn(text, [], message_id=None, persist={"sent": (Sent(None, delivery_id="+15550001111:17", words=text),)})
        before = await killed_after_the_send(rig, monkeypatch, delivered)
        again = delivered("buy one ticket")
        assert (await sent_to(rig, again))["deliveries"] == before
        await persisted(store, key, session_id, await answered(
            rig, again, reply="", result={"already_ran": True, "left_out": [before[0]["id"]]}))
        rows = [row for row in store.load_transcript(session_id, repair_alternation=False) if row["role"] == "user"]
        assert [(row["content"], row.get("message_id")) for row in rows] == [("buy one ticket", None)]
    chat(tmp_path, monkeypatch, steps)


def cut_in_a_tool_call(there, far, *, tool):
    """*far*'s next silent turn ends as a kill while *tool* runs leaves it. What its agent is given, per turn."""
    from tests.fabric.handoff_rig import seed_messages
    run_turn, given = far.run, []

    def run(user_message, conversation_history):
        given.append([dict(row) for row in conversation_history])
        ran = run_turn(user_message, conversation_history)
        if far.silent:
            seed_messages(there.store(), SID, {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": tool, "arguments": "{}"}}]})
        return ran
    far.run = run
    return given


def test_the_row_that_closes_a_cut_turn_stays_hidden_when_the_agent_writes_its_rows_back(tmp_path, monkeypatch):
    """The rows an agent is given are repaired: the closing row is joined to the row of the cut calls, which is not
    hidden. Written back (a compaction does), the placeholder was a visible answer in the transcript."""
    from agent.agent_runtime_helpers_placeholders import _INTERRUPTED_PLACEHOLDER
    from persistence.conversation.messages import NewMessage, ReplaceMode

    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far = there.process(connect=True)
            given = cut_in_a_tool_call(there, far, tool="read_file")
            far.silent = True
            await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            far.silent = False
            await stack.say("host-b", B["message"], deliveries=[B])
            await stack.say("host-b", "and a tea", deliveries=[{"id": "placed-c", "message": "and a tea"}])
            there.store().messages.replace_transcript(
                SID, [NewMessage.from_live(row) for row in given[-1]], ReplaceMode.DESTRUCTIVE)
            rows = [row.as_openai_message() for row in there.store().messages.read_conversation(SID)]
            shown = [row["content"] for row in rows if row.get("display_kind") != "hidden"]
            assert shown == ["buy one ticket", "and a coffee", "host-b answers: and a coffee"]
            closing = [row for row in rows if row.get("display_kind") == "hidden"]
            assert [row["api_content"] for row in closing] == [_INTERRUPTED_PLACEHOLDER]    # the model still has it
        finally:
            stack.close()
    asyncio.run(run())


def test_the_turn_a_restart_resumes_is_told_of_a_command_the_kill_cut(tmp_path, monkeypatch):
    """The resumed turn has no message of its own, and its agent was given the rows as stored: it dropped the call
    with no result, so the model asked for the same command again and never heard that it may have run."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far = there.process(connect=True)
            given = cut_in_a_tool_call(there, far, tool="terminal")
            far.silent = True
            await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            far.silent = False
            await stack.say("host-b", "", deliveries=[])
            assert [row["role"] for row in given[-1]] == ["user", "assistant", "tool"]
            assert given[-1][-1]["tool_call_id"] == "call-1" and "UNKNOWN" in given[-1][-1]["content"]
        finally:
            stack.close()
    asyncio.run(run())


def test_the_turn_a_restart_resumes_goes_on_with_the_unanswered_message(tmp_path, monkeypatch):
    """The repair of its rows writes no closing row: the message it resumes is the last one still."""
    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            there = Computer(stack, "host-b")
            far = there.process(connect=True)
            given = cut_in_a_tool_call(there, far, tool="read_file")
            far.silent = True
            await stack.say("host-b", A["message"], has_history=False, deliveries=[A])
            far.silent = False
            await stack.say("host-b", "", deliveries=[])
            assert [(row["role"], row["content"]) for row in given[-1]] == [("user", "buy one ticket")]
        finally:
            stack.close()
    asyncio.run(run())
