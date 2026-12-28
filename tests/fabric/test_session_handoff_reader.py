"""The hand-over as the independent reader of hermes-agent#1876 ran it (card t_985ae043; its report and probes are
attached to the card): thirteen findings at head 2f45f2d0, each replayed here on the real gateway stub, session
host, lease client, holder link, sync loop, pull and receiver (``handoff_rig``), and through ``gateway.fabric_turn``
where the gateway's own send decides. F1 to F13 are the reader's numbers. The model is skill
``verify-session-placement``; a test names its configuration."""
import asyncio
import contextlib
import errno
import json
import os
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

from fabric.session import stub
from fabric.sync import pull
from gateway import fabric_turn, host_pin, mirror, slash_host, turn_error_pager
from persistence import PermanentStoreError
from persistence.core.admin import SessionCopyIncomplete
from persistence.core.errors import CorruptStoreError
from tests.fabric.handoff_rig import Computer
from tests.fabric.test_session_handoff_unsaid import (
    _compact, _new_chat_with_a_placed_file, _transcript, go, moved_without_the_last_messages)
from tests.fabric.test_session_host import ALICE, SID, Runner
from tests.fabric.test_session_placement_paths import Gateway
from tests.fixtures.storage_seed import seed_session

FLIGHT = "your flight is at 07:40"


def deliver(text=FLIGHT):
    """A cron delivery into the chat (``send_message`` and a webhook take the same call)."""
    return mirror.mirror_to_session("discord", "123", text, role="user", session_id=SID)


def whats(owed):
    return [entry.what for entry in owed]


def sent_turns(computer):
    return [message for process in computer.procs for message in process.sent if message["op"] == "turn"]


def a_chat_with_no_placed_file(stack, monkeypatch):
    """The profile never placed a chat: no placed file, and a delivery writes no marker."""
    monkeypatch.setenv("HERMES_HOME", str(stack.home))
    from persistence_assembly import open_persistence, profile_scope
    store = open_persistence(profile_scope(home=stack.home))
    seed_session(store, SID, "discord", system_prompt="sys")
    return store


def while_the_grant_is_waited_for(monkeypatch, happens):
    """*happens* runs after the coordinator granted the turn and before it is sent: inside the wait that can be
    ten minutes on a busy computer."""
    admit, did = host_pin.admit, []

    def waited(*found, **more):
        granted = admit(*found, **more)
        did.append(happens())
        return granted
    monkeypatch.setattr(host_pin, "admit", waited)
    return did


# ---- F2, F3, F7: the marker is asked at the last step before a turn is sent, on every path that sends one


async def _first_message_of_a_profile(stack, monkeypatch):
    store = a_chat_with_no_placed_file(stack, monkeypatch)
    return store, dict(has_history=False)


async def _chat_pinned_before_its_first_message(stack, monkeypatch):
    store = _new_chat_with_a_placed_file(stack, monkeypatch)
    return store, dict(has_history=False)


@pytest.mark.parametrize("chat", [_first_message_of_a_profile, _chat_pinned_before_its_first_message],
                         ids=lambda chat: chat.__name__)
def test_a_delivery_while_a_first_turn_waits_for_its_grant_is_history(tmp_path, monkeypatch, chat):
    """F2, F3, F7; model `delivery-in-the-grant-wait`. The marker was read once, before the wait for the grant
    and the process, and not at all for a chat with no entry; in a profile that never placed a chat no marker is
    written. The delivery landed in the wait, the turn was sent, and host-a answered without it, unsaid."""
    async def steps(stack):
        store, turn = await chat(stack, monkeypatch)
        a = Computer(stack, "host-a")
        did = while_the_grant_is_waited_for(monkeypatch, deliver)
        with pytest.raises(stub.HostUnavailable, match="before it was pinned"):
            await stack.say("host-a", "when is my flight?", grew=lambda: bool(_transcript(store)), **turn)
        assert did == [mirror.Mirror.MIRRORED] and _transcript(store) == [FLIGHT]                 # delivered, and the gateway's
        assert sent_turns(a) == [] and stack.hosts.where(SID, stack.home) is None
        assert stub.was_placed(stack.home).get(SID) is None                     # it has history: not new any more
    go(tmp_path, monkeypatch, steps)


async def _on_the_same_computer(stack):
    return "host-a", "host-a"


async def _on_another_computer(stack):
    stack.computers["host-a"].copy_now()
    Computer(stack, "host-b")
    return "host-b", "a pool computer"      # it left host-a with its word: on no computer while the grant is waited for


@pytest.mark.parametrize("move", [_on_the_same_computer, _on_another_computer], ids=lambda move: move.__name__)
def test_a_delivery_while_a_placed_chats_turn_waits_for_its_grant_is_said(tmp_path, monkeypatch, move):
    """F2 on the paths of a chat that is on a pool computer already (the same one again, and a move), with F6:
    the delivery cannot reach that computer, so the sender is not told "mirrored" and the reply says so."""
    async def steps(stack):
        store = _new_chat_with_a_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        pin, named = await move(stack)
        did = while_the_grant_is_waited_for(monkeypatch, deliver)
        answered = await stack.say(pin, "when is my flight?")
        assert did == [mirror.Mirror.WRITTEN] and _transcript(store) == [FLIGHT]
        assert answered["final_response"] and FLIGHT not in str(stack.computers[pin].procs[-1].reads)
        assert f"1 message was delivered into this chat while it ran on {named}" in answered["owed_line"]
    go(tmp_path, monkeypatch, steps)


def test_a_first_pinned_message_counts_the_transcript_again(tmp_path, monkeypatch):
    """F3. The transcript was read (empty), a delivery wrote into it, and then the chat was noted as new without
    a look: every later message was placed without the delivery."""
    async def steps(stack):
        store = a_chat_with_no_placed_file(stack, monkeypatch)
        assert deliver() is mirror.Mirror.MIRRORED
        assert stack.hosts.gateway_only(stack.home, SID, False, lambda: bool(_transcript(store))) is True
        assert stub.was_placed(stack.home).get(SID) is None
    go(tmp_path, monkeypatch, steps)


def test_a_delivery_that_overlaps_the_profiles_first_placement_finds_it_afterwards(tmp_path, monkeypatch):
    """F7. The delivery looked for the placed file before there was one and wrote no marker; its message landed
    after the chat was placed on host-a. It looks again after its write: the chat is on host-a, which does not
    have the message, and the next reply says so."""
    async def steps(stack):
        a_chat_with_no_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        append, placed = mirror._append_to_sqlite, []

        async def place():
            placed.append(await stack.say("host-a", "m1", has_history=False))

        def after_the_chat_was_placed(*found):
            asyncio.run_coroutine_threadsafe(place(), loop).result(60)
            append(*found)
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(mirror, "_append_to_sqlite", after_the_chat_was_placed)
        assert await asyncio.to_thread(deliver) is mirror.Mirror.WRITTEN
        assert placed[0]["final_response"] and host_pin.was_mirrored(stack.home, SID) is True
        assert "delivered into this chat while it ran on host-a" in (await stack.say("host-a", "m2"))["owed_line"]
    go(tmp_path, monkeypatch, steps)


def test_every_turn_that_is_sent_was_looked_at_last(tmp_path, monkeypatch):
    """The operator's rule for F2 and F3: one function asks for the marker and writes the place, and every path
    that sends a turn to a pool computer goes through it right before the send. The paths: a first message, the
    same computer again, a move, a move back (with a pull), and a gateway that restarted."""
    async def steps(stack):
        from tests.fabric.test_session_host import holder
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        order = []

        def watch(hosts):
            look = hosts._write_place

            async def looked(home, session_id, host, grew):
                await look(home, session_id, host, grew)
                order.append(("looked", host))
            hosts._write_place = looked
        watch(stack.hosts)
        for computer in (a, b):
            process = computer.process

            def started(connect=False, process=process, name=computer.name):
                one = process(connect)
                send = one.send

                def sent(message):
                    if message["op"] == "turn":
                        order.append(("sent", name))
                    send(message)
                one.send = sent
                return one
            computer.process = started
        await stack.say("host-a", "m1", has_history=False)
        await stack.say("host-a", "m2")
        a.copy_now()
        await stack.say("host-b", "m3")
        b.copy_now()
        await stack.say("host-a", "m4")
        a.copy_now()
        for computer in (a, b):
            for process in computer.procs:
                process.cut()
        stack.restarted(holder(stack.home))
        watch(stack.hosts)
        stack.now[0] += 1000
        await stack.say("host-b", "m5")
        turns = [name for what, name in order if what == "sent"]
        assert turns == ["host-a", "host-a", "host-b", "host-a", "host-b"]
        assert order == [(what, name) for name in turns for what in ("looked", "sent")]
    go(tmp_path, monkeypatch, steps)


# ---- F6: a delivery into a chat that a pool computer holds


def test_a_delivery_into_a_chat_on_a_pool_computer_is_not_mirrored_and_the_next_reply_says_so(tmp_path, monkeypatch, caplog):
    """F6; model `mirror-unseen`. The ordinary case once the switch is on: the mirror answered True, the sender
    was told "mirrored", host-a never saw the message, and no reply said so."""
    async def steps(stack):
        store = _new_chat_with_a_placed_file(stack, monkeypatch)
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        with caplog.at_level("WARNING", logger="gateway.mirror"):
            assert deliver() is mirror.Mirror.WRITTEN and deliver("gate B12") is mirror.Mirror.WRITTEN
        assert "does not have this message" in caplog.text
        assert _transcript(store) == [FLIGHT, "gate B12"]                       # the gateway's record keeps them
        undelivered = await stack.say("host-a", "when is my flight?", delivered=False)
        assert FLIGHT not in str(a.procs[-1].reads)
        line = "2 messages were delivered into this chat while it ran on host-a, which does not have them"
        assert line in undelivered["owed_line"]
        assert line in (await stack.say("host-a", "and the gate?"))["owed_line"]         # owed until it was delivered
        assert (await stack.say("host-a", "thanks"))["owed_line"] == ""                  # then said once
    go(tmp_path, monkeypatch, steps)


def test_a_delivery_noted_while_a_reply_was_on_its_way_stays_owed(tmp_path):
    """The reply that said one delivery was delivered after a second one was noted: only the first is used up."""
    (tmp_path / host_pin.PLACED_FILE).write_text('{"%s": "host-a"}' % SID)
    with host_pin.writing_outside_a_turn(tmp_path, SID):
        pass
    told = stub.to_say(tmp_path, SID, "host-a")
    with host_pin.writing_outside_a_turn(tmp_path, SID):
        pass
    stub.said(tmp_path, SID, told)
    assert whats(stub.to_say(tmp_path, SID, "host-a")) == [stub.UNSEEN + "host-a"]


# ---- F4, F1(a): a line is owed until the message that carried it was delivered


def the_gateway(stack, monkeypatch, config=None, delivers=True, current=lambda: True):
    """``gateway.fabric_turn`` on the stack: the turn path a message takes, and the chat's adapter."""
    import gateway.run
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: stack.config if config is None else config)
    monkeypatch.setattr(gateway.run, "_get_channel_override", lambda found, *_a, **_k: found)
    monkeypatch.setenv("HERMES_HOME", str(stack.home))
    runner = Runner(stack.store, stack.hosts)
    runner.delivers, runner.sent = delivers, []
    runner._run_still_current_fn = lambda *_a: current

    def message(pin, text, history=({"role": "user", "content": "earlier"},)):
        if pin:
            host_pin.set_session_pin(stack.store, stack.key, pin)
        else:
            host_pin.clear(stack.store, stack.key)
        return fabric_turn.run_off_host(
            runner, history=list(history), event_message_id=None, scheduled_heartbeat=False, message=text,
            source=ALICE, session_id=SID, session_key=stack.key, run_generation=1, context_prompt="")
    return runner, message


async def owed_a_line_on_host_b(stack):
    """host-a was left without its word, and host-b's first turn gave no reply: the line is owed."""
    _a, b, _there = await moved_without_the_last_messages(stack, b_replies=False)
    b.copy_now()
    b.procs[-1].silent = False
    assert stub.left_silent(stack.home, SID) == ["host-a"]


def test_the_owed_line_reaches_the_owner_with_the_reply_and_is_then_owed_no_more(tmp_path, monkeypatch):
    """The owner's line of a reply from a pool computer: sent to the chat before the reply, once."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)
        reply = await message("host-b", "m4")
        assert reply["final_response"] == "host-b answers: m4"
        assert runner.sent == [("123", "(host-a did not answer when this chat left it: its last messages may be "
                                "missing from what host-b read.)")]
        assert stub.left_silent(stack.home, SID) == []
        await message("host-b", "m5")
        assert len(runner.sent) == 1
    go(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("why", ["the send failed", "the run is no longer current", "the gateway died before it sent"])
def test_a_line_that_was_not_delivered_stays_owed(tmp_path, monkeypatch, why):
    """F4; model `line-used-up-undelivered`. The line was deleted when the reply was made, before the gateway
    sent it: a reply the gateway discarded, a send that failed and a gateway that died in between each lost the
    line for good."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        now, done = [True], stack.hosts._done

        def done_then_stopped(found):       # the owner's stop lands after the reply's frame passed
            now[0] = why != "the run is no longer current"
            done(found)
        stack.hosts._done = done_then_stopped
        runner, message = the_gateway(stack, monkeypatch, delivers=why != "the send failed", current=lambda: now[0])
        if why == "the gateway died before it sent":
            async def died(*_found, **_more):
                raise SystemExit
            with monkeypatch.context() as dying, pytest.raises(SystemExit):
                dying.setattr(fabric_turn, "_say_owed", died)
                await message("host-b", "m4")
        else:
            assert (await message("host-b", "m4"))["final_response"]
        assert bool(runner.sent) is (why == "the send failed")
        assert stub.left_silent(stack.home, SID) == ["host-a"]
        stack.hosts._done, now[0] = done, True
        runner.delivers, runner.sent = True, []                                 # the next message, delivered
        await message("host-b", "m5")
        assert "host-a did not answer" in runner.sent[0][1] and stub.left_silent(stack.home, SID) == []
    go(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("switch", ["on, the pin cleared", "off"])
def test_the_message_that_takes_the_chat_to_the_gateway_runs_and_carries_the_line(tmp_path, monkeypatch, switch):
    """F1(a), F4(a); model `gateway-reply-drops-warning`. That message was refused once with the line, also with
    placement switched off, and a message that was stopped used the line up. Nothing is refused now: the line
    goes out before the turn that runs here, and is owed until that send succeeded."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        config = None if switch != "off" else {}
        stopped, stop = the_gateway(stack, monkeypatch, config, current=lambda: False)
        assert await stop("", "m4") is None and stopped.sent == []              # it runs here; nothing was said
        assert whats(stub.to_say(stack.home, SID, "")) == ["host-a"]
        runner, message = the_gateway(stack, monkeypatch, config)
        assert await message("", "m5") is None
        assert runner.sent == [("123", "(host-a did not answer when this chat left it: its last messages may be "
                                "missing.)")]
        assert stub.to_say(stack.home, SID, "") == [] and await message("", "m6") is None and len(runner.sent) == 1
    go(tmp_path, monkeypatch, steps)


# ---- F5: only "this store stamps no versions" reads as nothing unsent


@pytest.mark.parametrize("error", [CorruptStoreError("database disk image is malformed"),
                                   PermanentStoreError("no such column: x")], ids=["damaged", "any other failure"])
def test_a_store_that_cannot_be_read_at_the_pull_keeps_its_rows(tmp_path, monkeypatch, error):
    """F5; model `unreadable-store-replaced`. Every failure of the store read as "it stamps no versions, nothing
    is unsent": the pull then replaced host-a's last two messages, which were in no other store, and no line
    was said."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        a.up = True                                                             # back, its last rows not sent
        admin = type(pull.open_profile_repair(pull.profile_scope(home=a.home), read_only=True))
        reader = admin.session_copy_reader

        @contextlib.contextmanager
        def unreadable(self, marks=()):
            if "host-a" in str(self.db_path):
                raise error
            with reader(self, marks) as found:
                yield found
        with monkeypatch.context() as patched:
            patched.setattr(admin, "session_copy_reader", unreadable)
            back = await stack.say("host-a", "what is the code word?")
        assert back["failed"] and not back["final_response"]
        assert "the code word is BANANA" in a.rows()
    go(tmp_path, monkeypatch, steps)


def test_a_pull_does_not_go_on_without_its_lock(tmp_path, monkeypatch):
    """The reader's rank 3: a lock file that cannot be opened let the pull in beside the loop. The loop, which
    only reads a home it may not write, still goes on."""
    import builtins
    real = builtins.open

    def failing(path, *found, **more):
        if str(path).endswith(pull.LOCK_FILE):
            raise OSError(errno.EMFILE, "Too many open files")
        return real(path, *found, **more)
    monkeypatch.setattr(builtins, "open", failing)
    with pytest.raises(OSError):
        with pull.home_lock(tmp_path, pulls=True):
            pytest.fail("the pull went on without the lock")
    with pull.home_lock(tmp_path):
        pass


# ---- F9, F1(b): a file of the hand-over that cannot be looked at holds the chat, and only that chat


def _no_look_at_the_placed_file(monkeypatch):
    lstat = os.lstat

    def failing(path, *found, **more):
        if str(path).endswith(host_pin.PLACED_FILE):
            raise OSError(errno.EIO, "Input/output error")
        return lstat(path, *found, **more)
    monkeypatch.setattr(os, "lstat", failing)


def test_a_placed_file_that_cannot_be_looked_at_is_not_never_placed(tmp_path, monkeypatch):
    """F9. Switched back off while host-a holds the chat, and the look at the placed file fails: that read as
    "this profile never placed a chat", and the gateway ran the chat beside host-a."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        runner, message = the_gateway(stack, monkeypatch, config={})
        _no_look_at_the_placed_file(monkeypatch)
        with pytest.raises(OSError):
            host_pin.placed_once(stack.home)
        refused = await message("", "m2")
        assert refused is not None and "cannot be looked at" in refused["final_response"]
        assert not any(sent["op"] == "end" for sent in a.procs[-1].sent)       # host-a still has it, untouched
    go(tmp_path, monkeypatch, steps)


def test_an_owed_lines_file_that_cannot_be_opened_holds_the_placed_chat_and_no_other(tmp_path, monkeypatch):
    """F1(b). A folder where the owed-lines file goes: every message of every chat of the profile raised, also
    in chats that were never placed. The chat on host-a is held with a line and stays there; a chat that was
    never placed runs here as before."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        (stack.home / stub.SILENT_FILE).mkdir()
        for config in (None, {}):
            runner, message = the_gateway(stack, monkeypatch, config)
            held = await message("", "m2")
            assert held is not None and "cannot be read" in held["final_response"] and "Nothing ran" in held["final_response"]
            assert stub.was_placed(stack.home)[SID] == "host-a" and stack.hosts.where(SID) == "host-a"
            assert not any(sent["op"] == "end" for sent in a.procs[-1].sent)
        other = fabric_turn.run_off_host(
            runner, history=[], event_message_id=None, scheduled_heartbeat=False, message="hello",
            source=ALICE, session_id="another-session", session_key=stack.key, run_generation=1, context_prompt="")
        assert await other is None
    go(tmp_path, monkeypatch, steps)


# ---- F10, F11


def test_a_place_that_cannot_be_written_leaves_the_chat_where_it_was(tmp_path, monkeypatch):
    """F10. The disk was full when the place was written: the computer was remembered as the chat's place
    before the write, a raw error escaped, nothing was sent, and the chat then refused to leave a computer that
    never had it."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        note = stub.note_placed

        def full(home, session_id, host, name=stub.PLACED_FILE):
            if host == "host-a" and name == stub.PLACED_FILE:
                raise OSError(errno.ENOSPC, "No space left on device")
            return note(home, session_id, host, name)
        monkeypatch.setattr(stub, "note_placed", full)
        with pytest.raises(stub.HostUnavailable, match="could not be written"):
            await stack.say("host-a", "m1", has_history=False)
        assert sent_turns(a) == [] and stack.hosts._where == {} and not stack.hosts._turns
        monkeypatch.setattr(stub, "note_placed", note)
        assert await stack.say("", "m2") is None                               # nothing to leave: it runs here
    go(tmp_path, monkeypatch, steps)


def _lands_between_a_read_and_its_write(monkeypatch, does):
    """*does* starts on another thread right after the first read of the owed lines, as a hold's thread can."""
    read, others = stub._ledger, []

    def between(home, session_id):
        found = read(home, session_id)
        if not others:
            others.append(threading.Thread(target=does))
            others[0].start()
            others[0].join(1.0)     # with the lock it waits for the write; without, it finishes here
        return found
    monkeypatch.setattr(stub, "_ledger", between)
    return others


@pytest.mark.parametrize("writer", [lambda home: stub._owes_nothing(home, SID, "host-a"),
                                    lambda home: stub._owe(home, SID, "host-c")],
                         ids=["a computer that says it left", "a second silent leave"])
def test_a_line_owed_while_another_note_is_between_its_read_and_its_write_is_kept(tmp_path, monkeypatch, writer):
    """F11, and the lock of `_owe` that no test held. A line that became owed between the read and the write of
    another note of the same chat was written over."""
    stub._owe(tmp_path, SID, "host-a")
    others = _lands_between_a_read_and_its_write(
        monkeypatch, lambda: stub._owe(tmp_path, SID, stub.REPLACED + "host-b"))
    writer(tmp_path)
    others[0].join(20)
    monkeypatch.undo()
    assert stub.REPLACED + "host-b" in stub.left_silent(tmp_path, SID)


# ---- the hunks of #1876 whose revert left every test green


def _paused_under_the_mirror_lock(stack, monkeypatch, after_the_write=False):
    """The worker that writes a turn's place stops while it holds the mirror lock, until ``go``: before its
    write (in its look for a marker), or after it."""
    inside, go = threading.Event(), threading.Event()

    def stop_here():
        inside.set()
        go.wait(20)
    if after_the_write:
        lock = host_pin.mirror_lock

        @contextlib.contextmanager
        def held(home):
            with lock(home):
                yield
                if threading.current_thread() is not threading.main_thread():
                    stop_here()
        monkeypatch.setattr(host_pin, "mirror_lock", held)
    else:
        monkeypatch.setattr(stack.hosts, "_mirrored", lambda *_found: stop_here() or False)
    return inside, go


def _take_the_mirror_lock(home):
    with host_pin.mirror_lock(home):
        pass


@pytest.mark.platforms("posix")
def test_the_place_is_written_and_the_mirror_lock_let_go_without_the_loop(tmp_path, monkeypatch):
    """Prism f7dee6a3efef. The worker took the mirror lock and gave it to the loop to write under and let go: a
    delivery that waited for the lock on the loop then stopped the gateway for good. The loop is busy here from
    the moment the worker goes on, and the place is written and the lock is free all the same."""
    async def steps(stack):
        a_chat_with_no_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        inside, go = _paused_under_the_mirror_lock(stack, monkeypatch)
        turn = asyncio.ensure_future(stack.say("host-a", "m1", has_history=False))
        assert await asyncio.to_thread(inside.wait, 20)
        go.set()                                                                # no await from here: the loop is busy
        waiter = threading.Thread(target=_take_the_mirror_lock, args=(stack.home,), daemon=True)
        waiter.start()
        waiter.join(5)
        assert not waiter.is_alive()
        assert stub.was_placed(stack.home).get(SID) == "host-a"
        assert (await turn)["final_response"]
    go(tmp_path, monkeypatch, steps)


@pytest.mark.platforms("posix")
def test_the_mirror_lock_is_not_waited_for_on_an_event_loop(tmp_path):
    """The other half of f7dee6a3efef: on a thread that runs an event loop the lock is taken at once or the
    caller hears that it is held; off it, it is waited for."""
    held, let_go = threading.Event(), threading.Event()

    def hold():
        with host_pin.mirror_lock(tmp_path):
            held.set()
            let_go.wait(5)

    async def on_the_loop():
        with host_pin.mirror_lock(tmp_path):
            return "taken"
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(20)
    try:
        with pytest.raises(BlockingIOError):
            asyncio.run(on_the_loop())
    finally:
        let_go.set()
        holder.join(20)
    assert asyncio.run(on_the_loop()) == "taken"


@pytest.mark.parametrize("after_the_write", [False, True], ids=["before the write", "after the write"])
def test_a_stop_while_the_place_is_written_leaves_no_computer_named(tmp_path, monkeypatch, after_the_write):
    """The write is on a worker thread, which the owner's stop can overtake: a write that has not begun is
    never made, and one that was made is put back before the stop is answered. The file never names a computer
    that is sent nothing."""
    async def steps(stack):
        a_chat_with_no_placed_file(stack, monkeypatch)
        a = Computer(stack, "host-a")
        inside, go = _paused_under_the_mirror_lock(stack, monkeypatch, after_the_write)
        turn = asyncio.ensure_future(stack.say("host-a", "m1", has_history=False))
        assert await asyncio.to_thread(inside.wait, 20)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert stub.was_placed(stack.home).get(SID) != "host-a"                # as the stop is answered
        go.set()
        await asyncio.to_thread(_take_the_mirror_lock, stack.home)             # the worker is through
        assert stub.was_placed(stack.home).get(SID) != "host-a" and sent_turns(a) == []
        assert stack.hosts._where == {} and not stack.hosts._turns
    go(tmp_path, monkeypatch, steps)


def test_host_says_that_the_next_message_is_refused_when_the_markers_cannot_be_read(tmp_path, monkeypatch):
    """`/host` and `/host host-a` say what the pinned message will be told."""
    import gateway.run
    from types import SimpleNamespace
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    config = {"placement": {"sessions": "fabric"}, "fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
    monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: config)
    monkeypatch.setattr(slash_host, "fleet_host_id", lambda name: (True, name))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def run():
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        entry = store.get_or_create_session(ALICE)
        gateway_, command = Gateway(store), lambda args: SimpleNamespace(source=ALICE, get_command_args=lambda: args)
        assert "applies from the next message" in await gateway_._handle_host_command(command("host-a"))
        stub.note_placed(tmp_path, entry.session_id, stub.FRESH)                # pinned before its first message
        store.append_to_transcript(entry.session_id, {"role": "user", "content": "refused before it ran"})
        (tmp_path / host_pin.MIRRORED_DIR).write_text("")                       # a file where the folder goes
        for args in ("", "host-a"):
            said = await gateway_._handle_host_command(command(args))
            assert "will be refused" in said and "cannot be read" in said
    asyncio.run(run())


def test_a_purge_of_the_tails_takes_their_summary_trees(tmp_path, monkeypatch):
    """A tail's filed summary tree outlived the tail: nothing could list or delete it afterwards."""
    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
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
        _compact(b, "B's own summary")
        b.copy_now()
        a.copy_now()
        trees = lambda: stack.central._conn.execute("SELECT count(*) FROM copy_tail_lcm").fetchone()[0]
        assert trees() == 1
        now = stack.central._now_ms
        stack.central._now_ms = lambda: now() + 2 * 86400_000
        assert stack.central.purge_tails(86400_000) >= 1 and trees() == 0
    go(tmp_path, monkeypatch, steps)


def test_what_the_receiver_filed_is_for_the_pull_and_not_for_the_store(tmp_path, monkeypatch):
    """The receiver's answer names the tails it filed, for the pull's own count. The store's import is given
    the conversation, and none of the pull's own fields."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        a.up = True
        a.copy_now()
        open_repair, given = pull.open_profile_repair, []

        def recording(*found, **more):
            admin = open_repair(*found, **more)
            imported = admin.import_moved_session

            def imports(payload, **how):
                given.append(set(payload))
                return imported(payload, **how)
            admin.import_moved_session = imports
            return admin
        monkeypatch.setattr(pull, "open_profile_repair", recording)
        back = await stack.say("host-a", "what is the code word?")
        assert back["final_response"] and given and not given[-1] & {"filed", "position", "lcm"}
    go(tmp_path, monkeypatch, steps)


# ---- Prism round 1 on hermes-agent#1955 (operator ruling 12-27 22:16): the owed-lines files are read before
# ---- anything runs; after a turn ran, no bookkeeping failure replaces or withholds its reply


def _pages(monkeypatch):
    """What the gateway pages, instead of the pager's subprocess."""
    paged = []
    monkeypatch.setattr(turn_error_pager, "_owed_paged", set())
    monkeypatch.setattr(turn_error_pager, "_dispatch", lambda args, _key: paged.append(args))
    return paged


def test_an_owed_lines_file_that_cannot_be_opened_refuses_a_pinned_turn_before_it_is_sent(tmp_path, monkeypatch):
    """Prism 64692bbc96c5, 98a3bc761691. A turn pinned to the computer the chat is on read the owed lines only
    after the turn: host-a ran it, tools and all, and the gateway said "Nothing ran" in place of its reply."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        (stack.home / stub.SILENT_FILE).mkdir()
        _runner, message = the_gateway(stack, monkeypatch)
        held = await message("host-a", "m2")
        assert "cannot be read" in held["final_response"] and "Nothing ran" in held["final_response"]
        assert [turn["message"] for turn in sent_turns(a)] == ["m1"]
    go(tmp_path, monkeypatch, steps)


def test_an_owed_lines_file_that_cannot_be_opened_after_the_turn_ran_does_not_take_its_reply(
        tmp_path, monkeypatch, caplog):
    """98a3bc761691, the other half. The file went bad while host-a ran the turn: the reply is the turn's, "Nothing
    ran" is not said, and the failure is logged and paged."""
    async def steps(stack):
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        done, paged = stack.hosts._done, _pages(monkeypatch)

        def done_and_the_file_is_a_folder(found):
            (stack.home / stub.SILENT_FILE).mkdir(exist_ok=True)
            done(found)
        stack.hosts._done = done_and_the_file_is_a_folder
        _runner, message = the_gateway(stack, monkeypatch)
        with caplog.at_level("ERROR"):
            reply = await message("host-a", "m2")
        assert reply["final_response"] == "host-a answers: m2" and not reply.get("failed")
        assert "could not be read" in caplog.text and len(paged) == 1
    go(tmp_path, monkeypatch, steps)


def test_a_line_that_was_delivered_and_cannot_be_recorded_does_not_take_the_reply(tmp_path, monkeypatch, caplog):
    """Prism 6bdd893f7def. The owner got the line and its record could not be written (a folder this gateway may
    not write): the error escaped and the reply of a turn that ran was never returned, on every such message.
    The reply goes out, the line is said again next time, and the operator is paged once."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)
        paged = _pages(monkeypatch)

        def read_only(*_found):
            raise PermissionError(errno.EACCES, "Permission denied")
        monkeypatch.setattr(stub, "said", read_only)
        with caplog.at_level("ERROR"):
            for text in ("m4", "m5"):
                assert (await message("host-b", text))["final_response"] == f"host-b answers: {text}"
        assert len(runner.sent) == 2 and all("host-a did not answer" in line for _chat, line in runner.sent)
        assert stub.left_silent(stack.home, SID) == ["host-a"]
        assert "could not be recorded as said" in caplog.text and len(paged) == 1
    go(tmp_path, monkeypatch, steps)


def test_a_prepared_store_that_lost_a_trigger_keeps_its_rows_at_the_pull(tmp_path, monkeypatch):
    """Prism 01ed72fbba08. A store that was prepared and then lost a trigger (an interrupted rebuild of a table,
    ``test_sync_loop``) answered like one that never stamped a version, which reads as "nothing unsent": the
    pull replaced host-a's last two messages, which were in no other store. Only a store that holds nothing of
    the session copy gives that answer."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack)
        b.copy_now()
        a.up = True                                                             # back, its last rows not sent
        with contextlib.closing(sqlite3.connect(a.home / "state.db")) as conn, conn:
            conn.execute("DROP TRIGGER session_copy_message_update")
        back = await stack.say("host-a", "what is the code word?")
        assert back["failed"] and not back["final_response"]
        assert "the code word is BANANA" in a.rows()
        with pytest.raises(SessionCopyIncomplete):
            with pull.open_profile_repair(pull.profile_scope(home=a.home), read_only=True).session_copy_reader(()):
                pass
    go(tmp_path, monkeypatch, steps)


# ---- the owed-notice ledger (the operator's rulings of 12-27 23:26 and 23:32 on Prism's round at 6e303887)


def _watch_the_ledger(monkeypatch, home):
    """Every change of the two files of the ledger (``SILENT_FILE``, the chat's ``UNSEEN_DIR`` file), as it
    reaches the disk: (the function of ``stub`` or ``host_pin`` that made it, ids added, ids taken out)."""
    import pathlib
    seen, mine = [], (stub.__file__, host_pin.__file__)

    def ids():
        found = set()
        with contextlib.suppress(OSError, ValueError):
            for entries in json.loads((home / stub.SILENT_FILE).read_text()).values():
                found |= set(entries)
        with contextlib.suppress(OSError):
            for path in (home / host_pin.UNSEEN_DIR).iterdir():
                if not path.name.endswith(".new"):
                    found |= {line.partition("\t")[0] for line in path.read_text().splitlines()}
        return found

    def of_the_ledger(*paths):
        return any(str(path) == str(home / stub.SILENT_FILE) or (home / host_pin.UNSEEN_DIR) in pathlib.Path(path).parents
                   for path in paths)

    def watched(call):
        def changed(*args, **more):
            if not of_the_ledger(*(arg for arg in args[:2] if isinstance(arg, (str, os.PathLike)))):
                return call(*args, **more)
            before, frame, names = ids(), sys._getframe(1), []
            while frame is not None:
                if frame.f_code.co_filename in mine:
                    names.append(frame.f_code.co_name)
                frame = frame.f_back
            try:
                return call(*args, **more)
            finally:
                after = ids()
                if after != before:
                    seen.append((names, after - before, before - after))
        return changed
    monkeypatch.setattr(pathlib.Path, "replace", watched(pathlib.Path.replace))
    monkeypatch.setattr(pathlib.Path, "unlink", watched(pathlib.Path.unlink))
    monkeypatch.setattr(os, "replace", watched(os.replace))
    opened = open

    def appended(path, mode="r", *args, **more):    # ``note_unseen`` appends: the entry is on the disk at close
        held = opened(path, mode, *args, **more)
        if "a" in mode and of_the_ledger(path):
            before, close = ids(), held.close

            def closed():
                close()
                seen.append((["note_unseen"], ids() - before, before - ids()))
            held.close = closed
        return held
    monkeypatch.setattr(host_pin, "open", appended, raising=False)
    return seen


def test_an_entry_leaves_the_ledger_only_acknowledged_by_its_id_or_withdrawn_by_its_computer(tmp_path, monkeypatch):
    """The ledger's rule. Every writer of the two files is run on the real stack and named here; an entry is
    taken out by ``said`` (acknowledged: its id was in a delivered message) or by ``_owes_nothing`` (withdrawn:
    its computer said the chat left with every row copied), and by nothing else. One writer replaces the whole
    file: the one for a file that cannot be read."""
    async def steps(stack):
        seen = _watch_the_ledger(monkeypatch, stack.home)
        told, real_said = [], stub.said

        def said(home, session_id, entries):
            told.append({entry.id for entry in entries})
            return real_said(home, session_id, entries)
        monkeypatch.setattr(stub, "said", said)
        a, b, _there = await moved_without_the_last_messages(stack, b_replies=False)       # a silent leave: _owe
        assert stub.to_say(stack.home, SID, "host-a") == []         # a read, of the one computer owed a line
        a_chat_with_no_placed_file(stack, monkeypatch)              # the gateway's own transcript of the chat
        assert deliver() is mirror.Mirror.WRITTEN                                          # note_unseen
        b.copy_now()
        a.up = True
        a.copy_now()
        b.procs[-1].silent = False
        await stack.say("host-a", "back", delivered=False)                                 # _replaced: _owe; to_say
        assert stub.to_say(stack.home, SID, "host-a") and stub.to_say(stack.home, SID, "")  # reads
        await stack.say("host-a", "again")                                                 # delivered: said
        a.copy_now()
        await stack.say("host-b", "moved")                          # host-a says it left, every row copied; said
        (stack.home / stub.SILENT_FILE).write_text("{cut sho")
        await stack.say("host-b", "lost")                                                  # _owed_after_loss; said
        b.copy_now()
        assert await stack.say("", "here") is None                                         # _here
        # Who wrote: ``note_placed`` for an entry added (``_owe``) or taken out (``_strike``), the writer of a
        # file that could not be read, and the two of the chat's unseen file.
        assert {names[0] for names, _added, _gone in seen} == {
            "note_placed", "_owed_after_loss", "note_unseen", "said_unseen"}
        assert {names[1] for names, _added, _gone in seen if names[0] == "note_placed"} == {"_owe", "_strike"}
        removals = [(names, gone) for names, _added, gone in seen if gone]
        acknowledged = [gone for names, gone in removals if "said" in names]
        withdrawn = [gone for names, gone in removals if "_owes_nothing" in names]
        assert acknowledged and withdrawn and len(acknowledged) + len(withdrawn) == len(removals), removals
        assert all(any(gone <= ids for ids in told) for gone in acknowledged)   # by the ids its notice held
    go(tmp_path, monkeypatch, steps)


def test_a_late_acknowledgement_takes_only_what_its_notice_held(tmp_path):
    """Prism 7b973e8aade8. Two runs read the same owed delivery; the newer one acknowledged it, a second
    delivery was noted, and the older run's acknowledgement then counted one line off the file: the second
    delivery's, which no notice had held."""
    (tmp_path / host_pin.PLACED_FILE).write_text('{"%s": "host-a"}' % SID)
    with host_pin.writing_outside_a_turn(tmp_path, SID):
        pass
    first, second = stub.to_say(tmp_path, SID, "host-a"), stub.to_say(tmp_path, SID, "host-a")
    stub.said(tmp_path, SID, second)
    with host_pin.writing_outside_a_turn(tmp_path, SID):
        pass
    later = stub.to_say(tmp_path, SID, "host-a")
    stub.said(tmp_path, SID, first)                                 # the same snapshot again: harmless
    assert stub.to_say(tmp_path, SID, "host-a") == later and len(later) == 1 and later[0] not in first


def test_an_acknowledgement_takes_no_name_the_notice_did_not_hold(tmp_path):
    """The 23:32 ruling: ``said`` took the replying computer's own name out beside what the notice held. The
    notice never holds that name, and a line owed of it since is another entry."""
    stub._owe(tmp_path, SID, "host-a")
    stub._owe(tmp_path, SID, "host-b")
    told = stub.to_say(tmp_path, SID, "host-b")
    assert whats(told) == ["host-a"]
    stub._owe(tmp_path, SID, "host-a")                              # host-a was left silently once more
    stub.said(tmp_path, SID, told)
    assert stub.left_silent(tmp_path, SID) == ["host-b", "host-a"]


def test_reading_what_a_reply_says_takes_nothing_out(tmp_path):
    """Prism e9003841cd0c. ``to_say`` deleted the entry when the only computer owed a line was the one asked
    for, also when that computer's pull then failed: nobody had been told, and no later reply said it."""
    stub._owe(tmp_path, SID, "host-a")
    assert stub.to_say(tmp_path, SID, "host-a") == []
    assert stub.left_silent(tmp_path, SID) == ["host-a"]
    assert whats(stub.to_say(tmp_path, SID, "host-c")) == ["host-a"]


def test_a_failed_return_to_the_computer_a_line_names_keeps_the_line(tmp_path, monkeypatch):
    """Prism e9003841cd0c on the stack: the chat left host-a silently, host-b never replied and handed over,
    and the turn back on host-a failed at its pull. The line was deleted there, unsaid."""
    async def steps(stack):
        a, b, _there = await moved_without_the_last_messages(stack, b_replies=False)
        b.copy_now()
        a.up = True

        def fails(*_found, **_more):
            raise SessionCopyIncomplete("the copy is behind")
        monkeypatch.setattr(pull, "pull_session", fails)
        back = await stack.say("host-a", "m4")
        assert back["failed"] and stub.left_silent(stack.home, SID) == ["host-a"]
    go(tmp_path, monkeypatch, steps)


def test_a_send_that_shows_nobody_the_line_does_not_acknowledge_it(tmp_path, monkeypatch):
    """Prism 6bdd893f7def. ``LocalSessionAdapter.send`` publishes nothing and answers success: in a local
    session every owed line was taken as said with nobody told. The adapter declares it, and the line stays
    owed until a surface that shows it delivers it."""
    from gateway.session_local import LocalSessionAdapter
    assert LocalSessionAdapter.send_shows_text is False

    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)
        runner.shows = False
        assert (await message("host-b", "m4"))["final_response"] == "host-b answers: m4"
        assert runner.sent == [] and stub.left_silent(stack.home, SID) == ["host-a"]
        runner.shows = True
        await message("host-b", "m5")
        assert "host-a did not answer" in runner.sent[0][1] and stub.left_silent(stack.home, SID) == []
    go(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("chat", ["new", "pinned before its first message"])
def test_an_owed_lines_file_that_cannot_be_opened_does_not_hold_a_chat_that_was_never_placed(
        tmp_path, monkeypatch, chat):
    """Prism 64692bbc96c5. The read before a pinned turn was made for every chat: a folder where the owed-lines
    file goes refused the first message of every new pinned chat of the profile, which is owed nothing."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        (stack.home / stub.SILENT_FILE).mkdir()
        if chat != "new":
            assert stack.hosts.gateway_only(stack.home, SID, False) is False
            assert stub.was_placed(stack.home)[SID] == stub.FRESH
        assert (await stack.say("host-a", "m1", has_history=False))["final_response"] == "host-a answers: m1"
        assert [turn["message"] for turn in sent_turns(a)] == ["m1"]
    go(tmp_path, monkeypatch, steps)


def test_a_turn_stopped_while_its_place_was_written_is_not_sent(tmp_path, monkeypatch):
    """Prism c2c19e4966a8. The last look at the run was before the place is written, which can wait for a
    delivery that holds the profile's lock. A stop in that wait (the run is no longer current; the wait itself is
    not cancelled) was not seen, and the computer was sent the turn of a message the owner had stopped."""
    async def steps(stack):
        a = Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        b, stopped, write = Computer(stack, "host-b"), [], stack.hosts._write_place
        a.copy_now()

        async def written_then_stopped(*found):
            await write(*found)
            stopped.append(1)
        stack.hosts._write_place = written_then_stopped
        with pytest.raises(host_pin.PinWaitCancelled):
            await stack.say("host-b", "m2", cancelled=lambda: bool(stopped))
        assert sent_turns(b) == [] and stack.hosts.where(SID) is None
        assert stub.was_placed(stack.home)[SID] == stub.LEFT                    # put back: host-b was sent nothing
    go(tmp_path, monkeypatch, steps)


def test_a_cron_brief_seeded_into_a_chat_on_a_pool_computer_is_written_once(tmp_path, monkeypatch):
    """Prism 95995c9845a6. "Not mirrored" (the chat is on a pool computer) read as "not written" to the cron
    seed, so the plain mirror ran too: two transcript rows and two owed lines for one delivery."""
    from cron import scheduler_delivery

    async def steps(stack):
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        store = a_chat_with_no_placed_file(stack, monkeypatch)
        monkeypatch.setattr(mirror, "_find_session_id", lambda *_a, **_k: SID)
        job = {"id": "j1", "name": "brief"}
        seeded = scheduler_delivery._seed_cron_channel_session(
            job, SimpleNamespace(), "discord", "123", FLIGHT, is_dm=True, user_id=None)
        assert seeded is True                                       # written: the plain mirror does not run
        scheduler_delivery._maybe_mirror_cron_delivery(job, "discord", "123", FLIGHT, enabled=not seeded)
        assert len(_transcript(store)) == 1 and len(host_pin.unseen(stack.home, SID)) == 1
    go(tmp_path, monkeypatch, steps)


def test_owed_lines_written_before_they_had_ids_are_read_said_and_kept(tmp_path, monkeypatch):
    """Prism 48c9c7ace43b. The files as the code on main wrote them (the names in one string; a computer's name
    per line): every read of the ledger raised ``ValueError``, so a placed chat with a line owed was refused at
    every message. Every reader and writer of the ledger over such files; then the stack."""
    def as_main_wrote(home, first="host-a"):
        (home / stub.SILENT_FILE).write_text(json.dumps({SID: first + ", host-b", "other": "host-c"}))
        (home / host_pin.UNSEEN_DIR).mkdir(exist_ok=True)
        host_pin._unseen_file(home, SID).write_text("host-b\n\n")
    as_main_wrote(tmp_path)
    assert stub.left_silent(tmp_path, SID) == ["host-a", "host-b"]
    owed = stub.all_owed(tmp_path, SID)
    assert whats(owed) == ["host-a", "host-b", stub.UNSEEN + "host-b", stub.UNSEEN]
    assert stub.all_owed(tmp_path, SID) == owed and len({entry.id for entry in owed}) == 4     # the same ids
    told = stub.to_say(tmp_path, SID, "host-b")
    assert whats(told) == ["host-a", stub.UNSEEN + "host-b", stub.UNSEEN]
    stub._owe(tmp_path, SID, stub.REPLACED + "host-b")              # a write: the entries keep their ids
    host_pin.note_unseen(tmp_path, SID, "host-b")
    assert stub.all_owed(tmp_path, SID)[:2] == owed[:2] and set(owed) < set(stub.all_owed(tmp_path, SID))
    stub.said(tmp_path, SID, told)
    stub.said(tmp_path, SID, told)
    assert whats(stub.all_owed(tmp_path, SID)) == ["host-b", stub.REPLACED + "host-b", stub.UNSEEN + "host-b"]
    stub._owes_nothing(tmp_path, SID, "host-b")
    assert stub.left_silent(tmp_path, SID) == [stub.REPLACED + "host-b"]
    assert stub.left_silent(tmp_path, "other") == ["host-c"]       # another chat's, still as main wrote it
    stub._owes_nothing(tmp_path, "other", "host-c")
    assert stub.left_silent(tmp_path, "other") == []

    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        as_main_wrote(stack.home, "host-c")                         # host-a leaves with its word: not of host-a
        runner, message = the_gateway(stack, monkeypatch)
        reply = await message("host-b", "m2")                      # its check before the turn passes
        assert reply["final_response"] == "host-b answers: m2" and [turn["message"] for turn in sent_turns(b)] == ["m2"]
        assert "host-c did not answer" in runner.sent[0][1] and "2 messages were delivered" in runner.sent[0][1]
        assert whats(stub.all_owed(stack.home, SID)) == ["host-b"]
    (tmp_path / "stack").mkdir()
    go(tmp_path / "stack", monkeypatch, steps)

