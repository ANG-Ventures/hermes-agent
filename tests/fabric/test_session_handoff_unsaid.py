"""Nothing the owner was owed is dropped unsaid: the six paths the sixth independent read of hermes-agent#1772
found by running the hand-over (card t_985ae043), each replayed on the real gateway stub, session host, lease
client, holder link, sync loop, pull and receiver (``handoff_rig``). The model is skill
``verify-session-placement``; a test names its configuration."""
import asyncio
import contextlib
import errno
import os
import threading

import pytest

from fabric.session import host as session_host
from fabric.session import stub
from gateway import host_pin, mirror
from gateway.outbound import send
from persistence.conversation.messages import NewMessage
from tests.fabric.handoff_rig import Computer, Stack
from tests.fabric.test_session_host import SID
from tests.fixtures.storage_seed import seed_session
from tests.waiting import async_wait_until


def go(tmp_path, monkeypatch, steps):
    """Run *steps*(stack) on a fresh stack."""
    monkeypatch.setattr(session_host, "COPIED_WAIT_S", 0.0)

    async def run():
        stack = Stack(tmp_path, monkeypatch)
        try:
            await steps(stack)
        finally:
            stack.close()
    asyncio.run(run())


async def moved_without_the_last_messages(stack, b_replies=True):
    """The chat ran on host-a, whose last two messages were not copied when its network stopped; 100 s later a
    message is pinned to host-b, which pulls without them. host-a's network is still down."""
    a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
    await stack.say("host-a", "m1", has_history=False)
    a.copy_now()
    await stack.say("host-a", "the code word is BANANA")
    a.procs[-1].cut()
    a.up = False
    stack.now[0] += 100
    b.process(connect=True).silent = not b_replies
    there = await stack.say("host-b", "m3")
    return a, b, there


@pytest.mark.parametrize("b_replies", [True, False])
def test_a_computer_the_chat_returns_to_says_which_of_its_own_messages_the_conversation_lacks(
        tmp_path, monkeypatch, b_replies):
    """Finding 1; model `own-tail-unsaid`. host-a's late rows are filed beside the conversation, and no pull
    returns a tail: back on host-a the pull replaced them, host-a answered without them, and no line was said."""
    async def steps(stack):
        a, b, there = await moved_without_the_last_messages(stack, b_replies)
        assert there["left_silent"] == "host-a"
        b.copy_now()
        a.up = True
        a.copy_now()
        assert [(tail["host"], tail["rows"]) for tail in stack.central.tails()] == [("host-a", 2)]
        back = await stack.say("host-a", "what is the code word?")
        assert "the code word is BANANA" not in a.procs[-1].reads[-1]           # replaced, as the copy has it
        assert back["final_response"] and "host-a held messages of this chat" in back.get("owed_line", "")
        assert "the code word is BANANA" not in a.rows()
        again = await stack.say("host-a", "and now?")
        # Said once. host-a's own line was in no reply of host-a: when host-b never replied it is still owed.
        assert again.get("owed_line", "") == ""
        assert stub.left_silent(stack.home, SID) == ([] if b_replies else ["host-a"])
    go(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("pin", ["host-b", ""])
def test_messages_that_reach_the_copy_after_the_chat_moved_on_are_said_once_with_their_count(
        tmp_path, monkeypatch, pin):
    """Card t_cae48aee F2, from two real hosts (t_2e0aaeec run 5): host-a's rows were filed beside the
    conversation after host-b had pulled, and no later reply, on host-b or in the gateway, said so."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        assert "reached the central copy" not in (await stack.say("host-b", "m4"))["owed_line"]     # nothing filed yet
        b.copy_now()
        a.up = True
        a.copy_now()
        assert [(tail["host"], tail["rows"]) for tail in stack.central.tails()] == [("host-a", 2)]
        after = await stack.say(pin, "m5")
        line = stub.owed_line(stub.to_say(stack.home, SID, pin)) if after is None else after["owed_line"]
        assert "2 messages of this chat written on host-a reached the central copy after the chat had moved on" in line
        # Prism a2542033b2f6: a tail holds what was sent late, also what the conversation got before a lost answer.
        assert "fabric.receiver tails list" in line and "may be without them" in line and "not in the" not in line
        if after is None:
            stub.said(stack.home, SID, stub.to_say(stack.home, SID, pin))
        again = await stack.say(pin, "m6")
        assert stub.owed_line(stub.to_say(stack.home, SID, pin) if again is None else again["owed"]) == ""
    go(tmp_path, monkeypatch, steps)


def test_a_return_whose_pull_failed_does_not_count_its_late_messages_as_said(tmp_path, monkeypatch):
    """Prism 478793462a9c: the turn back on host-a failed before its pull replaced anything, so no line was owed
    of host-a's late messages; they were noted as said by that pull all the same, and no later reply said them."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        a.up = True
        a.copy_now()
        monkeypatch.setattr(stack.hosts, "_replaced", lambda *_a: {"noted": False})
        assert (await stack.say("host-a", "what is the code word?"))["failed"]
        stack.now[0] += 100
        after = await stack.say("host-b", "m5")
        assert "2 messages of this chat written on host-a reached the central copy" in after["owed_line"]
    go(tmp_path, monkeypatch, steps)


def test_a_move_that_waits_for_a_computer_that_does_not_answer_says_so_and_for_how_long(tmp_path, monkeypatch):
    """Card t_cae48aee F3, from two real hosts (t_2e0aaeec runs 4 and 5): the return from a computer that was
    killed held the chat 74 s and 89 s with nothing shown."""
    monkeypatch.setattr(stub, "WAIT_LINE_AFTER_S", 0.0)

    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        a.procs[-1].cut()
        a.up = False
        b.process(connect=True)
        shown, said, post = [], threading.Event(), stack.coord.post

        async def show(line):
            shown.append(line)
            said.set()

        def waited_for(path, body):     # the coordinator's answer comes once the turn has waited its three seconds
            said.wait(10)
            return post(path, body)
        stack.coord.post = waited_for
        with pytest.raises(host_pin.PinnedHostUnavailable):     # host-a renewed under 75 s ago: no grant yet
            await stack.say("host-b", "m2", show=show)
        assert len(shown) == 1 and "Waiting for host-a" in shown[0] and f"{stub.SILENT_WAIT_S:.0f} s" in shown[0]
        stack.now[0] += 100
        monkeypatch.setattr(stub, "WAIT_LINE_AFTER_S", 60.0)
        there = await stack.say("host-b", "m3", show=show)      # granted before the line is due: none
        assert there["final_response"] and len(shown) == 1
    go(tmp_path, monkeypatch, steps)


def test_a_pull_that_cannot_tell_the_gateway_replaces_nothing(tmp_path, monkeypatch):
    """The line is owed before the rows are replaced: a gateway that does not note it gets no turn."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        a.up = True
        a.copy_now()
        monkeypatch.setattr(stack.hosts, "_replaced", lambda *_a: {"noted": False})
        back = await stack.say("host-a", "what is the code word?")
        assert back["failed"] and "nothing was replaced" in back["error"]
        assert "the code word is BANANA" in a.rows()
    go(tmp_path, monkeypatch, steps)


def _compact(computer, text):
    """A compaction on *computer*: a summary row and a summary tree."""
    from plugins.context_engine.lcm.session_move import import_session_tree, make_store
    if not (computer.home / "lcm.db").exists():
        make_store(computer.home)
    import_session_tree(computer.home / "lcm.db", computer.home / "lcm-large-outputs", {
        "session_id": SID, "files": {}, "lifecycle": None, "messages": [],
        "nodes": [{"node_id": 5, "session_id": SID, "depth": 0, "summary": text, "source_ids": "[]",
                   "source_type": "messages", "token_count": 5, "source_token_count": 5, "created_at": 1.0}]})
    computer.store().messages.compact(
        SID, [NewMessage.from_live({"role": "user", "content": "[CONTEXT COMPACTION] " + text})], carried_tail_count=0)


def test_a_summary_tree_pushed_after_the_chat_moved_is_filed_not_destroyed(tmp_path, monkeypatch):
    """Finding 2; model `late-tree-acked-then-replaced`. host-a compacts and is cut off; host-b pulls; host-a's
    loop pushes the tree and is told `applied`; host-b compacts and pushes. host-a's summary was then in no store,
    and back on host-a no line was said."""
    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        in_copy = lambda: [node["summary"] for node in
                           (stack.central.export_session(SID).get("lcm") or {"nodes": []})["nodes"]]
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        a.procs[-1].cut()
        a.up = False
        stack.now[0] += 100
        _compact(a, "A: BANANA is the code word")
        b.process(connect=True)
        await stack.say("host-b", "m3")
        a.up = True
        a.copy_now()
        assert in_copy() == ["A: BANANA is the code word"]                      # taken, and acknowledged to host-a
        _compact(b, "B's own summary")
        b.copy_now()
        a.copy_now()
        assert in_copy() == ["B's own summary"]
        tail_tree = getattr(stack.central, "tail_tree", lambda _tail_id: None)
        filed = [tail_tree(tail["tail_id"]) for tail in stack.central.tails() if tail["host"] == "host-a"]
        assert [node["summary"] for tree in filed if tree for node in tree["nodes"]] == ["A: BANANA is the code word"]
        back = await stack.say("host-a", "m4")
        assert back["final_response"] and "host-a held messages of this chat" in back.get("owed_line", "")
    go(tmp_path, monkeypatch, steps)


def test_the_message_that_takes_the_chat_to_the_gateway_carries_an_owed_line(tmp_path, monkeypatch):
    """Finding 3; model `gateway-reply-drops-warning`. host-a is owed its line, host-b's turn was stopped before
    it replied, then `/host clear` and a message: the chat ran here and the line was deleted unsaid."""
    async def steps(stack):
        _a, b, _there = await moved_without_the_last_messages(stack, b_replies=False)
        b.copy_now()
        assert stub.left_silent(stack.home, SID) == ["host-a"]
        assert await stack.say("", "m4") is None                                # nothing is refused: it runs here
        assert stub.was_placed(stack.home)[SID] == stub.RAN_HERE
        assert [owed.what for owed in stub.to_say(stack.home, SID, "")] == ["host-a"]   # owed until delivered
    go(tmp_path, monkeypatch, steps)


def test_a_delivery_into_a_chat_that_was_pinned_before_its_first_message_is_history(tmp_path, monkeypatch):
    """Finding 4; model `new-hides-mirrored`. The first pinned message is refused, so the chat is noted as new;
    a cron delivery then writes into the gateway's transcript. The next message was placed, and host-a answered
    without the delivery, unsaid."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        a.up = False
        monkeypatch.setenv("HERMES_HOME", str(stack.home))
        from persistence_assembly import open_persistence, profile_scope
        seed_session(open_persistence(profile_scope(home=stack.home)), SID, "discord", system_prompt="sys")
        assert stack.hosts.gateway_only(stack.home, SID, False) is False
        with pytest.raises(stub.HostUnavailable):
            await stack.say("host-a", "first", has_history=False)
        assert stack.hosts.gateway_only(stack.home, SID, True) is False         # a refused message is not history
        assert mirror.mirror_to_session("discord", "123", "your flight is at 07:40", role="user", session_id=SID)
        a.up = True
        assert stack.hosts.refused_next(SID, stack.home, True) == "before"      # what `/host host-a` will say
        assert stack.hosts.gateway_only(stack.home, SID, True) is True
        with pytest.raises(stub.HostUnavailable, match="not in the central copy"):
            await stack.say("host-a", "when is my flight?", has_history=True)
        assert a.procs == []
    go(tmp_path, monkeypatch, steps)


def test_a_delivery_in_a_profile_that_never_placed_a_chat_writes_no_marker(tmp_path, monkeypatch):
    """Switched off (no placed file), a mirrored message leaves nothing in the profile home."""
    host_pin.note_mirrored(tmp_path, SID)
    assert not (tmp_path / host_pin.MIRRORED_DIR).exists()


async def _kept_the_lease_of_a_refused_turn(stack):
    """host-a took the grant of a first turn, answered that it did not start, and keeps the lease: it has shown no
    hold since."""
    a = Computer(stack, "host-a")
    start = stack.hosts._process

    async def slow(*found):
        process = await start(*found)
        stack.now[0] += 50
        return process
    stack.hosts._process = slow
    first = await stack.say("host-a", "m1", has_history=False)
    stack.hosts._process = start
    assert first["failed"] and stub.was_placed(stack.home).get(SID) in (None, stub.FRESH)
    return a.procs[0]


def _one_place(stack, process, ran_here):
    """The message ran here exactly when no pool computer is the chat's place."""
    place = stack.hosts.where(SID, stack.home)
    if ran_here:
        assert place is None and stub.was_placed(stack.home)[SID] == stub.RAN_HERE
    else:
        assert place == "host-a" and stub.was_placed(stack.home)[SID] == "host-a"
        assert not any(message["op"] == "end" for message in process.sent)


def test_a_hold_that_lands_after_the_gateway_read_the_place_stops_its_own_turn(tmp_path, monkeypatch):
    """Finding 5; model `hold-races-here`. The hold lands between the gateway's read of the place and its note
    that the chat ran here: the gateway ran the message, and host-a was the place and answered without it."""
    async def steps(stack):
        process = await _kept_the_lease_of_a_refused_turn(stack)
        wait_s = stack.hosts.damaged_wait_s

        def between(session_id, home):      # on `_here`'s worker thread, after the place was read
            process.far.lease_tick()
            stack.now[0] += 16
            process.far.lease_tick()
            process.far.show_holds()
            return wait_s(session_id, home)
        monkeypatch.setattr(stack.hosts, "damaged_wait_s", between)
        with pytest.raises(stub.HostUnavailable, match="host-a showed that it holds this chat"):
            await stack.say("", "m2 in the gateway")
        _one_place(stack, process, ran_here=False)
    go(tmp_path, monkeypatch, steps)


def test_the_gateways_note_does_not_land_inside_a_holds_read_then_write(tmp_path, monkeypatch):
    """Finding 5, the other order: the hold's thread has read that the chat did not run here and is about to
    write host-a down as its place when the gateway's own turn starts. The file said host-a, or "ran here" with
    host-a remembered, and the gateway had run the message."""
    async def steps(stack):
        process = await _kept_the_lease_of_a_refused_turn(stack)
        stack.now[0] += 16
        await asyncio.to_thread(process.far.lease_tick)
        reading, go_on = threading.Event(), threading.Event()

        class Remembered(dict):
            def __setitem__(self, key, value):
                reading.set()
                assert go_on.wait(20)
                super().__setitem__(key, value)
        stack.hosts._where = Remembered(stack.hosts._where)
        hold = asyncio.ensure_future(asyncio.to_thread(process.far.show_holds))
        assert await asyncio.to_thread(reading.wait, 20)
        threading.Timer(1.0, go_on.set).start()     # the gateway's message is under way by then, or waits
        try:
            ran_here = await stack.say("", "m2 in the gateway") is None
        except stub.HostUnavailable:
            ran_here = False
        await hold
        _one_place(stack, process, ran_here)
    go(tmp_path, monkeypatch, steps)


def test_a_stop_before_the_turn_is_sent_leaves_no_computer_named_that_was_sent_nothing(tmp_path, monkeypatch):
    """Finding 6, first window; model `stop-leaves-place`. The owner's stop lands after the place was written and
    before a thread took the send: the file named host-a, host-a was sent nothing, and `/host clear` plus a
    message was refused for good."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        a.process(connect=True)
        stack.now[0] += 1000
        note, written, held = stub.note_placed, [], asyncio.Event()

        def noted(home, session_id, host, name=stub.PLACED_FILE):
            written.append(host)
            return note(home, session_id, host, name)
        monkeypatch.setattr(stub, "note_placed", noted)
        to_thread = asyncio.to_thread

        async def no_thread_for_the_send(call, *args):      # every worker thread is busy when the send is due
            if "host-a" in written and args and isinstance(args[0], dict) and args[0].get("op") == "turn":
                held.set()
                await asyncio.Event().wait()
            return await to_thread(call, *args)
        monkeypatch.setattr(asyncio, "to_thread", no_thread_for_the_send)
        turn = asyncio.ensure_future(stack.say("host-a", "m1", has_history=False))
        await held.wait()
        assert stub.was_placed(stack.home).get(SID) == "host-a"
        turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn
        monkeypatch.setattr(asyncio, "to_thread", to_thread)
        assert a.procs[-1].sent == [] and not stack.hosts._turns
        assert stub.was_placed(stack.home).get(SID) != "host-a" and stack.hosts.where(SID, stack.home) is None
        assert await stack.say("", "m2") is None                               # nothing to ask: it runs here
    go(tmp_path, monkeypatch, steps)


def test_a_reply_the_gateway_discards_does_not_use_up_the_line(tmp_path, monkeypatch):
    """Finding 6, second window; model `discarded-reply-takes-line`. The owner's stop lands after host-b's reply
    frame passed: the gateway discards that reply, and the line it carried was owed no more."""
    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        await stack.say("host-a", "BANANA")
        a.procs[-1].cut()
        a.up = False
        stack.now[0] += 100
        b.process(connect=True)
        stopped, done = [], stack.hosts._done

        def done_then_stopped(message):     # the stop lands after the frame passed, before the turn's end is read
            stopped.append(1)
            done(message)
        stack.hosts._done = done_then_stopped
        discarded = await stack.say("host-b", "m3", cancelled=lambda: bool(stopped), delivered=False)
        assert discarded["final_response"] and discarded["left_silent"] == "host-a"
        assert stub.left_silent(stack.home, SID) == ["host-a"]
        stack.hosts._done = done
        assert (await stack.say("host-b", "m4"))["left_silent"] == "host-a"
        assert stub.left_silent(stack.home, SID) == []
    go(tmp_path, monkeypatch, steps)


def test_an_owed_lines_file_that_cannot_be_read_owes_the_placed_chats_a_line(tmp_path, monkeypatch):
    """Finding 6, third window; model `owed-file-lost`. The file was moved aside and read as empty: the owed
    line was lost with a log entry."""
    async def steps(stack):
        _a, b, _there = await moved_without_the_last_messages(stack, b_replies=False)
        assert stub.left_silent(stack.home, SID) == ["host-a"]
        b.procs[-1].silent = False
        (stack.home / stub.SILENT_FILE).write_text("{cut sho")
        answered = await stack.say("host-b", "m4")
        assert (stack.home / (stub.SILENT_FILE + stub.DAMAGED)).is_file()
        assert answered["final_response"] and "could not be read" in answered.get("owed_line", "")
        assert (await stack.say("host-b", "m5")).get("owed_line", "") == ""             # said once
    go(tmp_path, monkeypatch, steps)


def test_a_message_this_computer_wrote_again_after_the_chat_moved_is_said_too(tmp_path, monkeypatch):
    """Prism f656d169f4f7; model `own-tail-unsaid`. host-a writes a message again that host-b already pulled, and
    writes no new one. The receiver files that write beside the conversation; back on host-a the pull found
    every message of host-a in the conversation by its name, replaced the later write, and no line was said."""
    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        a.procs[-1].cut()
        a.up = False
        stack.now[0] += 100
        b.process(connect=True)
        await stack.say("host-b", "m3")
        messages = a.store().messages
        row_id = messages.active_user_row_by_message_uid(SID, messages.read_conversation(SID)[0].message_uid)[0]
        assert messages.set_user_message_content(SID, row_id, "m1: the code word is BANANA")
        a.up = True
        a.copy_now()
        b.copy_now()
        assert [(tail["host"], tail["rows"]) for tail in stack.central.tails()] == [("host-a", 1)]
        back = await stack.say("host-a", "what is the code word?")
        assert "m1: the code word is BANANA" not in a.rows()                    # replaced, as the copy has it
        assert back["final_response"] and "host-a held messages of this chat" in back.get("owed_line", "")
        a.copy_now()
        await stack.say("host-b", "m5")
        b.copy_now()
        assert (await stack.say("host-a", "m6")).get("owed_line", "") == ""      # the tail is said once
    go(tmp_path, monkeypatch, steps)


def test_a_chat_that_left_its_computer_runs_here_with_the_line_of_a_lost_file(tmp_path, monkeypatch):
    """Prism 0c95dbdff85e; model `owed-file-lost`. The chat left host-a, the computer it was pinned to never
    started, and the owed-lines file cannot be read. The message that runs it here wrote "ran here" before it
    read the file, so the file's loss owed this chat nothing and the message ran without the line."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        with pytest.raises(stub.HostUnavailable):
            await stack.say("host-b", "m2")                                     # no such computer
        assert stub.was_placed(stack.home)[SID] == stub.LEFT
        (stack.home / stub.SILENT_FILE).write_text("{cut sho")
        assert await stack.say("", "m3") is None
        assert "could not be read" in stub.owed_line(stub.to_say(stack.home, SID, ""))
    go(tmp_path, monkeypatch, steps)


def _new_chat_with_a_placed_file(stack, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(stack.home))
    from persistence_assembly import open_persistence, profile_scope
    store = open_persistence(profile_scope(home=stack.home))
    seed_session(store, SID, "discord", system_prompt="sys")
    assert stack.hosts.gateway_only(stack.home, SID, False) is False            # noted as new: a placed file
    return store


def _transcript(store):
    return [row.as_openai_message()["content"] for row in store.messages.read_conversation(SID)]


def test_a_delivery_whose_marker_cannot_be_written_is_not_mirrored_and_says_so(tmp_path, monkeypatch, caplog):
    """Prism a293dea87058 (operator ruling: the marker first, fail visibly). The marker's write fails though its
    folder can be written. The delivery was written without it, and the chat was placed as new without the
    message. Now nothing is written, the mirror answers False and warns, and the send path does not say
    "mirrored"."""
    async def steps(stack):
        store = _new_chat_with_a_placed_file(stack, monkeypatch)
        (stack.home / host_pin.MIRRORED_DIR).mkdir(mode=0o700)

        def full(self, *args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")
        with monkeypatch.context() as patched:
            patched.setattr(type(stack.home), "touch", full)
            with caplog.at_level("WARNING", logger="gateway.mirror"):
                assert mirror.mirror_to_session(
                    "discord", "123", "your flight is at 07:40", role="user", session_id=SID) is mirror.Mirror.NOT_WRITTEN
            patched.setattr(mirror, "_find_session_id", lambda *found, **more: SID)
            assert send._mirror_sent_message("discord", "123", "your flight is at 07:40", None) is False
        assert "marker could not be written" in caplog.text
        assert host_pin.was_mirrored(stack.home, SID) is False
        assert _transcript(store) == []
        assert stack.hosts.gateway_only(stack.home, SID, False) is False        # still new: nothing is in it
    go(tmp_path, monkeypatch, steps)


def test_a_marker_whose_delivery_is_not_written_still_ends_the_new_chat(tmp_path, monkeypatch):
    """The other order of the same two writes: the marker is there and the append fails. The chat is treated as
    having history, and is not placed."""
    async def steps(stack):
        store = _new_chat_with_a_placed_file(stack, monkeypatch)

        def broken(*found):
            raise RuntimeError("database is locked")
        monkeypatch.setattr(mirror, "_append_to_sqlite", broken)
        assert mirror.mirror_to_session(
            "discord", "123", "your flight is at 07:40", role="user", session_id=SID) is mirror.Mirror.NOT_WRITTEN
        assert host_pin.was_mirrored(stack.home, SID) is True
        assert _transcript(store) == []
        assert stack.hosts.gateway_only(stack.home, SID, False) is True
    go(tmp_path, monkeypatch, steps)


def _a_file_for_the_folder(markers, _marker):
    markers.write_text("")


def _a_broken_link_for_the_folder(markers, _marker):
    markers.symlink_to(markers.with_name("gone"))


def _a_folder_that_cannot_be_listed(markers, _marker):
    markers.mkdir(mode=0o300)


def _a_folder_that_cannot_be_searched(markers, _marker):
    markers.mkdir(mode=0o600)


def _a_folder_for_the_marker(markers, marker):
    marker.mkdir(parents=True)


def _a_broken_link_for_the_marker(markers, marker):
    markers.mkdir()
    marker.symlink_to(markers / "gone")


UNREADABLE = [_a_file_for_the_folder, _a_broken_link_for_the_folder, _a_folder_that_cannot_be_listed,
              _a_folder_that_cannot_be_searched, _a_folder_for_the_marker, _a_broken_link_for_the_marker]


@pytest.mark.parametrize("damage", UNREADABLE, ids=lambda damage: damage.__name__)
def test_markers_that_cannot_be_read_hold_a_new_chat_and_say_why(tmp_path, monkeypatch, damage):
    """Prism a293dea87058 at d6979b1d (operator ruling: only "the marker is not there" is not mirrored). The
    record of deliveries cannot be read as one. That read as "no delivery": the chat pinned before its first
    message was placed on host-a without what was written into it. Now the pinned message is refused with the
    reason, nothing starts on host-a, `/host` says the same, and `/host clear` (which asks with no history) is
    not kept from clearing."""
    if not os.geteuid() and damage in (_a_folder_that_cannot_be_listed, _a_folder_that_cannot_be_searched):
        pytest.skip("root reads every folder")

    async def steps(stack):
        a = Computer(stack, "host-a")
        assert stack.hosts.gateway_only(stack.home, SID, False) is False        # noted as new
        markers = stack.home / host_pin.MIRRORED_DIR
        damage(markers, host_pin._mirrored_file(stack.home, SID))
        try:
            with pytest.raises(host_pin.MarkersUnreadable):
                host_pin.was_mirrored(stack.home, SID)
            with pytest.raises(stub.HostUnavailable, match="cannot be read"):
                stack.hosts.gateway_only(stack.home, SID, True)
            assert stub.was_placed(stack.home)[SID] == stub.FRESH               # held where it is
            assert stack.hosts.refused_next(SID, stack.home, True) == "unknown"
            assert stack.hosts.refused_next(SID, stack.home, False) == ""
            assert a.procs == []
        finally:
            if markers.is_dir() and not markers.is_symlink():
                markers.chmod(0o700)
    go(tmp_path, monkeypatch, steps)


def test_a_new_chat_with_no_marker_is_still_placed(tmp_path, monkeypatch):
    """The clean answers stay answers: no markers folder, and a folder with another session's marker only."""
    async def steps(stack):
        assert stack.hosts.gateway_only(stack.home, SID, False) is False
        assert host_pin.was_mirrored(stack.home, SID) is False
        host_pin.note_mirrored(stack.home, "another-session")
        assert host_pin.was_mirrored(stack.home, SID) is False
        assert host_pin.was_mirrored(stack.home, "another-session") is True
        assert stack.hosts.gateway_only(stack.home, SID, True) is False
    go(tmp_path, monkeypatch, steps)


def test_a_placed_file_that_is_no_file_still_gets_the_marker(tmp_path):
    """The same rule on the writer's side: "this profile never placed a chat" is only read from two files that
    are not there. Something else at the placed file's name skipped the marker."""
    (tmp_path / host_pin.PLACED_FILE).mkdir()
    host_pin.note_mirrored(tmp_path, SID)
    assert host_pin.was_mirrored(tmp_path, SID) is True


def test_a_delivery_is_in_the_transcript_whenever_its_marker_is(tmp_path, monkeypatch):
    """Prism b9bb2e85d206, as it stands after a293dea87058: where the markers' folder cannot be made, no marker
    is written and so no delivery is; the mirror answers False. With the folder back, both are written."""
    async def steps(stack):
        store = _new_chat_with_a_placed_file(stack, monkeypatch)
        (stack.home / host_pin.MIRRORED_DIR).write_text("")                     # a file where the folder goes
        assert mirror.mirror_to_session(
            "discord", "123", "your flight is at 07:40", role="user", session_id=SID) is mirror.Mirror.NOT_WRITTEN
        assert _transcript(store) == []
        (stack.home / host_pin.MIRRORED_DIR).unlink()
        assert host_pin.was_mirrored(stack.home, SID) is False
        assert mirror.mirror_to_session("discord", "123", "your flight is at 07:40", role="user", session_id=SID)
        assert _transcript(store) == ["your flight is at 07:40"]
        assert stack.hosts.gateway_only(stack.home, SID, True) is True
    go(tmp_path, monkeypatch, steps)
