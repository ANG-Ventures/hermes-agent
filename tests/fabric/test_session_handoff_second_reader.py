"""The hand-over as the independent reader of hermes-agent#1955 ran it at 75c3daa4 (card t_985ae043; its report
and rig are attached to the card). N1 to N4 are its findings with placement on, replayed on the real gateway stub,
session host, lease client, holder link, sync loop, pull and receiver (``handoff_rig``) through
``gateway.fabric_turn``. The last section holds the changes it reverted one at a time with every suite green.
Its O1 to O3 (webhook deliveries, placement off) are in ``tests/gateway/test_webhook_adapter.py``."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from fabric.lease import STOP_AFTER_S
from fabric.session import stub
from fabric.sync import pull
from gateway import fabric_turn, host_pin
from persistence import PermanentStoreError
from tests.fabric.handoff_rig import Computer
from tests.fabric.test_session_handoff_reader import (
    FLIGHT, _pages, deliver, owed_a_line_on_host_b, sent_turns, the_gateway)
from tests.fabric.test_session_handoff_unsaid import _new_chat_with_a_placed_file, go
from tests.fabric.test_session_host import SID, Connection, chat_key, holder, pinned
from tests.waiting import async_wait_until


async def _on_host_a_with_a_delivery_it_never_saw(stack, monkeypatch):
    _new_chat_with_a_placed_file(stack, monkeypatch)
    a = Computer(stack, "host-a")
    await stack.say("host-a", "m1", has_history=False)
    assert not deliver()
    return a


def _while_the_turn_runs(stack, happens):
    """*happens* runs when the pool computer's answer arrives: after the turn ran, before its reply is returned."""
    done = stack.hosts._done

    def done_after(found):
        happens()
        done(found)
    stack.hosts._done = done_after


# ---- N2: after a turn ran, nothing the ledger's files hold replaces its reply


def test_a_byte_that_is_no_text_in_the_unseen_file_does_not_take_the_reply(tmp_path, monkeypatch):
    """N2. One byte that is not UTF-8 in the chat's ``fabric-unseen`` file: host-a ran every turn, and
    ``UnicodeDecodeError`` replaced each reply. A record that cannot be read owes the line."""
    async def steps(stack):
        a = await _on_host_a_with_a_delivery_it_never_saw(stack, monkeypatch)
        noted = host_pin._unseen_file(stack.home, SID)
        noted.write_bytes(noted.read_bytes() + b"\xff\xfe\n")
        runner, message = the_gateway(stack, monkeypatch)
        for text in ("m2", "m3"):
            assert (await message("host-a", text))["final_response"] == f"host-a answers: {text}"
        assert [turn["message"] for turn in sent_turns(a)] == ["m1", "m2", "m3"]
        assert len(runner.sent) == 2 and all("delivered into this chat" in line for _chat, line in runner.sent)
    go(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("value", [5, ["host-b"], {"x1": None}], ids=["a number", "a list", "an entry that is no name"])
def test_an_owed_lines_file_of_another_shape_after_the_turn_ran_does_not_take_its_reply(
        tmp_path, monkeypatch, caplog, value):
    """N2. ``fabric-left-silent.json`` is JSON and its value for the chat is no table of lines: ``TypeError``,
    ``ValueError`` or ``AttributeError`` replaced the reply of a turn that ran. Only ``OSError`` was caught."""
    async def steps(stack):
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        paged = _pages(monkeypatch)
        _while_the_turn_runs(stack, lambda: (stack.home / stub.SILENT_FILE).write_text(json.dumps({SID: value})))
        _runner, message = the_gateway(stack, monkeypatch)
        with caplog.at_level("ERROR"):
            reply = await message("host-a", "m2")
        assert reply["final_response"] == "host-a answers: m2" and not reply.get("failed")
        assert "could not be read" in caplog.text and len(paged) == 1
    go(tmp_path, monkeypatch, steps)


# ---- N3: the reply of a turn that ran waits for the line no longer than ``OWED_WAIT_S``


def test_the_reply_does_not_wait_for_the_mirror_lock(tmp_path, monkeypatch):
    """N3. Another writer took ``fabric-mirror.lock`` while host-a ran the turn: the line was sent, its
    acknowledgement waited for the lock, and the reply with it (30.0 s measured). The reply goes out, and the
    line is acknowledged when the lock is free."""
    monkeypatch.setattr(fabric_turn, "OWED_WAIT_S", 0.3)

    async def steps(stack):
        await _on_host_a_with_a_delivery_it_never_saw(stack, monkeypatch)
        runner, message = the_gateway(stack, monkeypatch)
        taken, free = threading.Event(), threading.Event()

        def hold():
            with host_pin.mirror_lock(stack.home):
                taken.set()
                free.wait(20)

        def taken_by_another_writer():
            threading.Thread(target=hold, daemon=True).start()
            assert taken.wait(10)
        _while_the_turn_runs(stack, taken_by_another_writer)
        began = time.monotonic()
        reply = await message("host-a", "m2")
        assert time.monotonic() - began < 10 and not free.is_set()
        assert reply["final_response"] == "host-a answers: m2"
        assert "1 message was delivered into this chat" in runner.sent[0][1]
        assert host_pin.unseen(stack.home, SID)                 # sent, and not acknowledged yet
        free.set()
        await async_wait_until(lambda: not host_pin.unseen(stack.home, SID), timeout=10)
    go(tmp_path, monkeypatch, steps)


def test_the_reply_does_not_wait_for_a_send_of_the_line_that_hangs(tmp_path, monkeypatch):
    """N3. The send of the owed line never answered, and the reply of a turn that ran was withheld behind it
    with no limit. The reply goes out and the line stays owed."""
    monkeypatch.setattr(fabric_turn, "OWED_WAIT_S", 0.3)

    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)

        async def hangs(*_found, **_more):
            await asyncio.Event().wait()
        runner._delivery_adapter_for = lambda _source: SimpleNamespace(send=hangs)
        reply = await asyncio.wait_for(message("host-b", "m4"), 10)
        assert reply["final_response"] == "host-b answers: m4"
        assert stub.left_silent(stack.home, SID) == ["host-a"]
    go(tmp_path, monkeypatch, steps)


# ---- N4, N1: who is shown the line


def test_a_route_that_shows_nobody_anything_does_not_acknowledge_the_line(tmp_path, monkeypatch):
    """N4. A webhook route with ``deliver: log`` answers success to every send and shows nobody the text: the
    owed line was acknowledged and gone. Such a chat is told nothing, in a message or in the reply, and the line
    stays owed."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)
        adapter = runner._delivery_adapter_for(None)
        adapter.shows_nobody = lambda _chat: True
        for shows in (True, False):
            adapter.send_shows_text = shows
            runner._delivery_adapter_for = lambda _source: adapter
            assert (await message("host-b", f"m{shows}"))["final_response"] == f"host-b answers: m{shows}"
        assert runner.sent == [] and stub.left_silent(stack.home, SID) == ["host-a"]
    go(tmp_path, monkeypatch, steps)


def _local():
    from gateway.session_local import LocalSessionAdapter
    return LocalSessionAdapter


def _msgraph():
    from gateway.platforms.msgraph_webhook import MSGraphWebhookAdapter
    return MSGraphWebhookAdapter


def _a2a():
    from plugins.platforms.a2a.adapter import A2AAdapter
    return A2AAdapter


def _raft():
    from plugins.platforms.raft.adapter import RaftAdapter
    return RaftAdapter


@pytest.mark.parametrize("adapter", [_local, _msgraph, _a2a, _raft], ids=["local", "msgraph", "a2a", "raft"])
def test_a_chat_whose_adapter_shows_only_replies_gets_the_line_in_the_reply(tmp_path, monkeypatch, adapter):
    """N1. The sends of these adapters show nobody the text (a local session's viewers read the event stream;
    msgraph logs; a2a and raft ignore a send that is no final reply), and each answers success: the line was
    never shown, where main put it into the reply. It is in the reply again, once, and then owed no more."""
    async def steps(stack):
        await owed_a_line_on_host_b(stack)
        runner, message = the_gateway(stack, monkeypatch)
        runner._delivery_adapter_for = lambda _source: object.__new__(adapter())    # its ``send`` is not called
        first = (await message("host-b", "m4"))["final_response"]
        assert first == ("(host-a did not answer when this chat left it: its last messages may be missing from "
                         "what host-b read.)\n\nhost-b answers: m4")
        assert stub.left_silent(stack.home, SID) == []
        assert (await message("host-b", "m5"))["final_response"] == "host-b answers: m5"
    go(tmp_path, monkeypatch, steps)


# ---- changes of #1955 that no test held (the reader reverted each alone, with every suite green)


def test_a_forced_clear_does_not_withdraw_the_line_of_the_computer_it_was_forced_from(tmp_path, monkeypatch):
    """A line is withdrawn only when the computer it names said that the chat left with every row copied. A
    chat forced away from a silent computer (`/host clear --force`) keeps the line owed of it."""
    async def run():
        hosts = holder(tmp_path)
        monkeypatch.setattr(hosts, "quiet_s", lambda _session_id, _host: STOP_AFTER_S + 60)
        hosts._where[SID] = (str(tmp_path), "host-a")       # it ran on host-a, whose connection is gone
        stub.note_placed(tmp_path, SID, "host-a")
        stub._owe(tmp_path, SID, "host-a")                  # it left host-a without its word once, and came back
        assert hosts.force_local(chat_key(tmp_path), SID, tmp_path) == "host-a"
        assert await pinned(tmp_path, monkeypatch, hosts, "", Connection())() is None       # it runs here, forced
        assert stub.left_silent(tmp_path, SID) == ["host-a"]
    asyncio.run(run())


def _no_lock_file(home):
    """The pull's lock file cannot be opened: a folder is in its place."""
    (home / pull.LOCK_FILE).unlink(missing_ok=True)
    (home / pull.LOCK_FILE).mkdir(parents=True)


def test_a_pull_into_a_home_whose_lock_cannot_be_taken_replaces_nothing(tmp_path, monkeypatch):
    """``pull_session`` asks for the lock a pull never goes on without: with a lock file that cannot be opened it
    went on beside the sync loop."""
    async def steps(stack):
        a, b = Computer(stack, "host-a"), Computer(stack, "host-b")
        await stack.say("host-a", "m1", has_history=False)
        a.copy_now()
        _no_lock_file(b.home)
        moved = await stack.say("host-b", "m2")
        assert moved["failed"] and not moved["final_response"]
        assert b.procs[-1].reads == [] and b.rows() == []
    go(tmp_path, monkeypatch, steps)


def test_a_dead_pulls_mark_is_not_cleared_without_the_lock(tmp_path):
    """``arrive`` at the epoch a dead pull recorded clears that pull's mark under the same lock."""
    pull._note(tmp_path, SID, 3, pull.ARRIVED_FILE)
    pull._note(tmp_path, SID, True, pull.PULLING_FILE)
    _no_lock_file(tmp_path)
    with pytest.raises(OSError):
        pull.arrive(tmp_path, SID, 3, lambda _session_id: None, profile_name="default")
    assert pull.pulling(tmp_path, SID)


class _FailingStore:
    """A store whose copy reader fails in another way than "this store stamps no versions"."""

    def session_copy_reader(self, _sources):
        raise PermanentStoreError("the store is damaged")


@pytest.mark.parametrize("asks", [lambda home: pull._unpushed(home, _FailingStore(), SID),
                                  lambda home: pull._beside(home, _FailingStore(), {"session": {"id": SID}, "messages": []})],
                         ids=["unsent rows", "messages the copy does not hold"])
def test_a_store_that_fails_is_not_read_as_having_nothing_of_its_own(tmp_path, asks):
    """Only ``SessionCopyUnprepared`` reads as "nothing unsent" and "nothing beside the copy": any other failure
    of the store raises, and the pull replaces nothing. Each of the two asks alone."""
    with pytest.raises(PermanentStoreError):
        asks(tmp_path)


def test_a_delivery_before_a_first_pinned_turn_is_counted_before_a_computer_is_asked_for(tmp_path, monkeypatch):
    """The turn read an empty transcript and a delivery wrote into it before the chat was looked at: the turn
    path hands ``gateway_only`` the second count, so the chat is not noted as new and no computer is asked for
    a grant it would hold for a turn that is refused."""
    async def steps(stack):
        Computer(stack, "host-a")
        _runner, message = the_gateway(stack, monkeypatch)
        stack.store.load_transcript = lambda _session_id, **_how: [{"role": "user", "content": FLIGHT}]
        refused = await message("host-a", "when is my flight?", history=())
        assert "before it was pinned" in refused["final_response"]
        assert stack.coord.asked == [] and stub.was_placed(stack.home).get(SID) is None
    go(tmp_path, monkeypatch, steps)
