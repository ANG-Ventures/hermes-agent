"""An accepted input is one row of the gateway's record, whoever writes it and whatever the database answers.

Card t_928061bf. Each writer used to look for the input's mark by itself, and each new answer of that look was handled
wrongly by some of them. There is one writer now (``write_transcript_row``, behind ``SessionStore.append_input_once``). The table
here runs every end of a turn against every state the record can be in, for a chat on a pool computer and for one that
runs in the gateway."""
import ast
import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.message_metadata import OVERSIZED_USER_PROMPT
from gateway import fabric_turn, host_pin
from gateway.inbound_record import Sent
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import AsyncSessionStore
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.shutdown_flush import recover_gateway_pending
from tests.fabric.test_placed_turn_record import (
    answered, began, chat, looks_fail, queued, refuses_rows, restarted, sent_to, stored)
from tests.fabric.test_session_host import ALICE, async_wait_until

PAY = "pay the invoice once"
ADMISSION = "of-the-admission"
#: How the turn ends. A result of the model or an error that is raised before the result is written.
ENDS = {
    "answered": {"completed": True},
    "failed": {"failed": True, "error": "RuntimeError: the model call failed"},
    "raised": RuntimeError("between the result and its writing"),
    "refused": {"failed": True, "failure_reason": "content_policy_blocked"},
    "refused, raised": RuntimeError("blocked by the provider's filter"),
    "the conversation is too long": {"failed": True, "compression_exhausted": True},
    "the conversation is too long, raised": RuntimeError("the context is too long"),
    "the message is too long": {"failed": True, "failure_reason": "oversized_user_message"},
}
NO_ROW = ("refused", "refused, raised", "the conversation is too long", "the conversation is too long, raised")


class Faults:
    """What the database refuses now: its reads of a mark, its writes, both at the storage interface."""

    def __init__(self, monkeypatch, store):
        self.on = set()
        kind = type(store.persistence.messages)
        for fault, names in {"reads": ("has_gateway_input_owner", "gateway_input_owner_row"),
                             "writes": ("append", "deactivate_message", "retain_refused_turn_for_display")}.items():
            for name in names:
                self.fail(monkeypatch, kind, name, fault)

    def fail(self, monkeypatch, kind, name, fault):
        works = getattr(kind, name)

        def call(*args, **kwargs):
            if fault in self.on:
                raise sqlite3.OperationalError("database is locked")
            return works(*args, **kwargs)
        monkeypatch.setattr(kind, name, call)


def gateway_runner(store):
    runner = object.__new__(GatewayRunner)
    runner.session_store, runner._session_db = store, store._db
    runner._async_session_store = AsyncSessionStore(store)

    async def nothing(*_a, **_k):
        return None
    runner._refresh_agent_cache_message_count = runner._hmwa_stop_typing_for_turn = nothing
    runner._take_steer_before_eviction = runner._evict_cached_agent = runner._queue_steer_after_eviction = (
        lambda *_a, **_k: None)
    return runner


async def write_end(store, key, event, end, result):
    """The gateway's own writer of a turn that ended so."""
    runner, entry = gateway_runner(store), store.entry_for(key)
    prepared = SimpleNamespace(history=[], persist_user_message=None, message_text=event.text,
                               persist_user_timestamp=None, persist_user_display_kind=None,
                               persistence_owner=event.admission, persistence_session_id=entry.session_id)
    if isinstance(ENDS[end], Exception):
        assert await runner._hmwa_agent_error_reply(ENDS[end], event, ALICE, entry, key, prepared)
        return
    early, hidden, overflow = runner._hmwa_classify_turn_failure(result, [], entry)
    await runner._hmwa_persist_turn_transcript(
        event=event, source=ALICE, session_entry=entry, session_key=key, agent_result=result,
        agent_messages=result.get("messages") or [], prepared=prepared, response=result["final_response"],
        agent_failed_early=early, hidden_reasoning_incomplete=hidden, is_context_overflow_failure=overflow)


class Chat:
    def __init__(self, rig, store, key, session_id, turn):
        self.rig, self.store, self.key, self.session_id, self.turn, self.sent = rig, store, key, session_id, turn, 0

    async def run(self, text, message_id, reply, end="answered", here=False, before=lambda: None, out=lambda: None,
                  written=False):
        """One turn from its message to its written end. *before* it is sent; *out*: when it is."""
        event = MessageEvent(text=text, source=ALICE, message_id=message_id)
        event.admission = f"{ADMISSION}-{message_id}-{'here' if here else 'there'}"
        persist = {"display_metadata": {"gateway_input_owner": event.admission}}
        verdict = ENDS[end] if isinstance(ENDS[end], dict) else {"completed": True}
        bound = _SESSION_TURN_EVENT.set(event)      # as the gateway binds the turn's event around its run
        try:
            before()
            waiting = self.turn(text, self.store.load_transcript(self.session_id), message_id=message_id, persist=persist)
            if here:
                assert await waiting is None, "the turn runs in the gateway"
                row = {"role": "user", "content": OVERSIZED_USER_PROMPT if end == "the message is too long" else text, "display_metadata": persist["display_metadata"]}
                if written:     # its agent wrote the row, past the store's retry queue
                    self.store._append_transcript_message(self.session_id, row)
                out()
                result = {**verdict, "final_response": reply, "agent_persisted": False, "history_offset": 0,
                          "messages": [row, {"role": "assistant", "content": reply}] if end == "answered" else []}
            else:
                self.sent += 1
                await sent_to(self.rig, waiting, self.sent)
                if written:
                    await async_wait_until(lambda: ("user", text) in stored(self.store, self.session_id))
                out()
                result = await answered(self.rig, waiting, reply=reply, result=verdict, count=self.sent)
                assert result["final_response"] == reply
        finally:
            _SESSION_TURN_EVENT.reset(bound)
        await write_end(self.store, self.key, event, end, result)

    def leaves_its_computer(self):
        host_pin.clear(self.store, self.key)

        async def left(*_where):
            return "left"
        self.rig.hosts._leave = left


@pytest.mark.parametrize("then", ["the next turn", "the gateway is killed"])
@pytest.mark.parametrize("place", ["on a pool computer", "in the gateway", "in the gateway, answered before"])
@pytest.mark.parametrize("record", ["written", "queued", "spooled", "unread", "unread, written", "nowhere"])
@pytest.mark.parametrize("end", list(ENDS))
def test_an_accepted_input_is_one_row_before_its_answer(tmp_path, monkeypatch, end, record, place, then):
    """*record*: what the store has of the message while its turn ends. *place*: on a pool computer; in the gateway,
    after it was sent to one and its row was not written; the same, but it was answered there too."""
    monkeypatch.setattr("gateway.run_turn_context_overflow.is_content_policy_exception",
                        lambda error, *_a: error is ENDS["refused, raised"])
    monkeypatch.setattr("gateway.run_turn_context_overflow.is_context_overflow_exception",
                        lambda error, *_a: error is ENDS["the conversation is too long, raised"])

    async def steps(rig, store, key, session_id, turn):
        faults, one = Faults(monkeypatch, store), Chat(rig, store, key, session_id, turn)
        here, want = place != "on a pool computer", [("user", "hello"), ("assistant", "hi")]
        await one.run("hello", "m0", "hi")
        if place == "in the gateway":
            fabric_turn._keep_sent(tmp_path, session_id, [fabric_turn._entry(session_id, PAY, "m1", None)])
        elif here:      # its row was queued at the send and written with the reply: the copy on disk waits on
            entry = fabric_turn._entry(session_id, PAY, "m1", None)
            await one.run(PAY, "m1", "paid")
            fabric_turn._keep_sent(tmp_path, session_id, [entry])
            want += [("user", PAY), ("assistant", "paid")]
        if here:
            one.leaves_its_computer()

        def fails():
            faults.on |= {"queued": {"writes"}, "spooled": {"writes"}, "unread": {"reads"}}.get(record, set())
            if record == "nowhere" and not here:
                refuses_rows(monkeypatch, 99)

        def once_out():
            if record == "unread, written":
                faults.on.add("reads")
            if record == "spooled":
                store._transcript_append_failures[session_id] = 99      # the next failed write moves the queue to disk
        await one.run(PAY, "m1", "done", end, here, before=fails, out=once_out, written="written" in record)
        faults.on.clear()
        monkeypatch.setattr(fabric_turn, "_write_held", WRITE_HELD)

        kept = True
        if then == "the gateway is killed":
            kept = not any(store._dirty_transcripts.values())   # what only the store's memory had is gone with it
            one.store = restarted(rig, tmp_path)
            recover_gateway_pending(SimpleNamespace(session_store=one.store, config=one.store.config))
        await one.run("one more", "m2", "ok", here=here)

        rows = stored(one.store, session_id)
        assert rows[:len(want)] == want, rows                      # what was answered stays
        assert rows[-2:] == [("user", "one more"), ("assistant", "ok")], rows
        its = rows[len(want):-2]
        if end in NO_ROW:
            assert its == []
        elif its or not (place.endswith("answered before") and (end in ("failed", "the message is too long") or not kept)):
            # (Not there: a failed turn adds no second row of a platform message that was answered.)
            text = OVERSIZED_USER_PROMPT if end == "the message is too long" else PAY
            assert its[0] == ("user", text) and [role for role, _text in its].count("user") == 1, rows
            if end == "answered" and kept:
                assert its == [("user", PAY), ("assistant", "done")]
        fabric_turn._write_late(one.store, tmp_path, session_id)
        assert stored(one.store, session_id) == rows
        assert fabric_turn.waiting(tmp_path, session_id) == [] and not any(one.store._dirty_transcripts.values())
        assert not list(tmp_path.glob("pending_messages/pending-*.json"))
    chat(tmp_path, monkeypatch, steps)


WRITE_HELD = fabric_turn._write_held


async def moves_to_host_c(rig, store, key):
    rig.answers = True
    rig.computer("host-c")
    host_pin.set_session_pin(store, key, "host-c")
    rig.now[0] += 1000


@pytest.mark.parametrize("killed", ["after it began", "before it began"])
@pytest.mark.parametrize("record", ["written", "queued", "spooled", "unread"])
def test_a_message_that_began_on_one_computer_is_not_sent_to_another(tmp_path, monkeypatch, record, killed):
    """host-b has the message when the gateway is killed, and the chat moves to host-c. What began on host-b is not sent
    there, whatever the record has of it. What is not known to have begun is, unless its row says that it was sent."""
    async def steps(rig, store, key, session_id, turn):
        faults = Faults(monkeypatch, store)
        faults.on |= {"queued": {"writes"}, "spooled": {"writes"}, "unread": {"reads"}}.get(record, set())
        if record == "spooled":
            store._transcript_append_failures[session_id] = 99
        first = turn(PAY, [])
        await sent_to(rig, first)
        await async_wait_until({"written": lambda: ("user", PAY) in stored(store, session_id),
                                "spooled": lambda: list(tmp_path.glob("pending_messages/pending-*.json"))}.get(
                                    record, lambda: queued(store)))
        if killed == "after it began":
            began(rig)
            assert all(entry["open"] == "" for entry in fabric_turn.waiting(tmp_path, session_id))
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        store = restarted(rig, tmp_path)
        faults.on.clear()
        recover_gateway_pending(SimpleNamespace(session_store=store, config=store.config))

        await moves_to_host_c(rig, store, key)
        second = turn("one more", store.load_transcript(session_id), message_id="m2")
        sent = await sent_to(rig, second, host="host-c")
        again = killed == "before it began" and record in ("queued", "unread")      # its row went with the process
        assert [delivery["message"] for delivery in sent["deliveries"]] == [PAY] * again + ["one more"]
        rig.hosts._turns[sent["turn"]]["reply"] = "ok"
        rig.hosts._done({"turn": sent["turn"], "result": {}})
        await second
        assert stored(store, session_id) == [("user", PAY), ("user", "one more")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_message_sent_elsewhere_is_not_sent_again_on_a_failed_look(tmp_path, monkeypatch):
    """Whether host-c may be sent it cannot be told from a record that cannot be read: the next turn asks again."""
    async def steps(rig, store, key, session_id, turn):
        first = turn(PAY, [])
        await sent_to(rig, first)
        await async_wait_until(lambda: stored(store, session_id))
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        store = restarted(rig, tmp_path)
        await moves_to_host_c(rig, store, key)
        looks_fail(monkeypatch, 1)
        second = turn("one more", store.load_transcript(session_id), message_id="m2")
        sent = await sent_to(rig, second, host="host-c")
        assert [delivery["message"] for delivery in sent["deliveries"]] == ["one more"]
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == [PAY, "one more"]
        second.cancel()
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("killed", ["while it waits for its computer", "after the send", "after its answer"])
def test_a_message_over_the_cap_has_a_copy_on_disk(tmp_path, monkeypatch, caplog, killed):
    """The database takes no row for a long time. The waiting file keeps its size, and a gateway that is killed at any
    time has every message on disk: in that file, or as a row in the store's spool."""
    monkeypatch.setattr(fabric_turn, "WAITING_MAX", 2)

    async def steps(rig, store, key, session_id, turn):
        faults, one = Faults(monkeypatch, store), Chat(rig, store, key, session_id, turn)
        faults.on.add("writes")
        for number in range(5):
            await one.run(f"message {number}", f"m{number}", f"reply {number}")
        assert [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)] == ["message 0", "message 1"]
        assert caplog.text.count("the next ones wait in the store's spool only") == 1
        if killed == "after its answer":
            await one.run(PAY, "m5", "paid")
        else:
            if killed == "while it waits for its computer":
                rig.hosts._process, start = (lambda *_a: asyncio.Event().wait()), rig.hosts._process
            last = turn(PAY, [], message_id="m5")
            await async_wait_until(lambda: PAY in [entry["message"] for entry in fabric_turn.waiting(tmp_path, session_id)])
            if killed == "after the send":
                await sent_to(rig, last, 6)
            else:
                rig.hosts._process = start
            last.cancel()
            await asyncio.gather(last, return_exceptions=True)
        store = one.store = restarted(rig, tmp_path)
        faults.on.clear()
        recover_gateway_pending(SimpleNamespace(session_store=store, config=store.config))
        rig.conns["host-b"].sent.clear()
        one.sent = 0
        await one.run("one more", "m6", "ok")
        want = [(role, f"{what} {number}") for number in range(5) for role, what in (("user", "message"), ("assistant", "reply"))]
        its = [("user", PAY), ("assistant", "paid")] if killed == "after its answer" else [("user", PAY)]
        assert stored(store, session_id) == [*want, *its, ("user", "one more"), ("assistant", "ok")]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


def test_a_refused_message_leaves_the_record_when_the_waiting_file_cannot_be_written(tmp_path, monkeypatch):
    async def steps(rig, store, key, session_id, turn):
        one = Chat(rig, store, key, session_id, turn)

        def unwritable():
            def fails(*_args):
                raise PermissionError("the folder cannot be written")
            monkeypatch.setattr(fabric_turn, "_rewrite", fails)
        await one.run(PAY, "m1", "too long", "the conversation is too long", out=unwritable, written=True)
        assert stored(store, session_id) == []
    chat(tmp_path, monkeypatch, steps)


@pytest.mark.parametrize("current", [False, True], ids=["no chat is in it", "a chat is in it"])
def test_a_conversation_a_compression_ended_with_no_live_child_is_tried_once(tmp_path, monkeypatch, caplog, current):
    """It refuses every row for good: the copy on disk was tried at every turn without end."""
    async def steps(rig, store, key, session_id, _turn):
        fabric_turn._keep_sent(tmp_path, session_id, [fabric_turn._entry(session_id, PAY, "m1", None)])
        if not current:
            store.reset_session(key)
            store.persistence.sessions.reopen(session_id)
        store.persistence.sessions.end(session_id, "compression")
        for _ in range(3):
            if current:
                fabric_turn._write_late(store, tmp_path, session_id)
            else:
                fabric_turn._write_ended(store, tmp_path)
        assert fabric_turn.waiting(tmp_path, session_id) == [] and queued(store) == []
        assert [record.levelname for record in caplog.records if session_id in record.getMessage()] == ["WARNING"]
        assert "has no live continuation" in caplog.text
    chat(tmp_path, monkeypatch, steps)


def test_a_waiting_file_that_cannot_be_read_stops_no_other_chat(tmp_path, monkeypatch):
    async def steps(rig, store, _key, session_id, turn):
        (tmp_path / fabric_turn.WAITING_DIR).mkdir()
        (tmp_path / fabric_turn.WAITING_DIR / "damaged").write_bytes(b"\xff\xfe\xff")
        assert (await answered(rig, turn(PAY, []), reply="paid"))["final_response"] == "paid"
        assert stored(store, session_id) == [("user", PAY)]
    chat(tmp_path, monkeypatch, steps)


def test_a_message_that_comes_again_with_a_new_file_is_told_once(tmp_path, monkeypatch):
    """Sent before the kill, and its line waits on for what became of it: the computer was sent its text twice."""
    async def steps(rig, store, _key, session_id, turn):
        first = turn(PAY, [], persist={"sent": (Sent("m1", words=PAY),)})
        await sent_to(rig, first)
        await async_wait_until(lambda: stored(store, session_id))
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        store = restarted(rig, tmp_path)
        bill = tmp_path / "bill.txt"
        bill.write_text("42")
        again = turn(PAY, [], persist={"sent": (Sent("m1", words=PAY, files=(str(bill),)),)})
        sent = await sent_to(rig, again, 2)
        assert [(one["message"], len(one["parts"])) for one in sent["deliveries"]] == [(PAY, 2)]
        began(rig)
        await async_wait_until(lambda: fabric_turn.waiting(tmp_path, session_id) == [])
        again.cancel()
    chat(tmp_path, monkeypatch, steps)


def test_a_locked_database_is_tried_once_for_all_that_waits(tmp_path, monkeypatch):
    """A write waits up to minutes for a locked database: not once for each message that waits."""
    async def steps(rig, store, key, session_id, turn):
        faults, tries = Faults(monkeypatch, store), []
        entries = [fabric_turn._entry(session_id, f"message {number}", f"m{number}", None) for number in range(5)]
        fabric_turn._keep_sent(tmp_path, session_id, entries)
        write = store._append_transcript_message
        monkeypatch.setattr(store, "_append_transcript_message", lambda *args: tries.append(args) or write(*args))
        faults.on.add("writes")
        fabric_turn._write_held(store, session_id, entries, fabric_turn._rows_there(tmp_path, session_id))
        assert len(tries) == 1 and len(queued(store)) == 5
        faults.on.clear()
        fabric_turn._write_held(store, session_id, entries, fabric_turn._rows_there(tmp_path, session_id))
        assert stored(store, session_id) == [("user", f"message {number}") for number in range(5)]
        assert fabric_turn.waiting(tmp_path, session_id) == []
    chat(tmp_path, monkeypatch, steps)


#: Who may write a row of the record past ``append_to_transcript``, and why. Everybody else goes through that, which
#: gives an accepted input to ``append_input_once``.
RAW_WRITERS = {
    "_append_transcript_message": {
        ("session_transcript.py", "_write_row"): "the one writer: it hands it to write_transcript_row, which looks for the mark"},
    "_write_row": {
        ("session_transcript.py", "_drain_transcript_queue"): "the retry queue",
        ("session_transcript.py", "replay"): "the spool, before the next row"},
    "write_transcript_row": {
        ("session_transcript.py", "_write_row"): "as above",
        ("shutdown_flush.py", "_recover_one_payload"): "the spool, at the start: no store serves the session yet"},
    "_append_to_transcript_serialized": {
        ("session_transcript.py", "append_to_transcript"): "a row with no mark",
        ("session_transcript.py", "append_input_once"): "the one way in for an input",
        ("session_transcript.py", "_append_observed"): "a message no turn ran for: it is no accepted input"},
    "_enqueue_transcript_message": {
        ("session_transcript.py", "_append_to_transcript_serialized"): "as above",
        ("session_transcript.py", "take_back_inputs"): "a note that takes an input out: it never becomes a row"},
    "messages.append*": {
        ("session_transcript.py", "_append_transcript_message"): "as above",
        ("shutdown_flush.py", "_recover_one_payload"): "inside write_transcript_row",
        ("host_pin.py", "append_outside_a_turn"): "a row no turn ran for: it has no mark",
        ("run.py", "_persist_telegram_aggregate_constituents"): "an observed, empty row that carries a platform id",
        ("mirror.py", "_append_to_sqlite"): "a row no turn ran for: it has no mark",
        ("wake.py", "persist_delegation_delivery"): "a delegation's result: it has no mark",
        ("session_ask.py", "_note"): "a note of the gateway: it has no mark",
        ("session_completion_notes.py", "note_if_unviewed"): "as above",
        ("session_note.py", "_append"): "as above"},
    "messages, kept under a name": {
        ("session_stored_reads.py", "_segment_window"): "the rows of a page that was read",
        ("outbound/send.py", "_send_on_behalf"): "a function that cuts a text into messages"},
}


def called(tree):
    """``(function it is in, name)`` of each call, and of each of these names that is handed on. A repository of rows
    (``x.messages``) that is not used at once (``m = x.messages``) is one: what is called on it is not seen."""
    def walk(node, inside, used=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = node.name
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Attribute) and node.value.attr == "messages" and node.attr.startswith("append"):
                yield inside, "messages.append*"
            elif node.attr == "messages" and not used:
                yield inside, "messages, kept under a name"
            else:
                yield inside, node.attr
        elif isinstance(node, ast.Name):
            yield inside, node.id
        for child in ast.iter_child_nodes(node):
            yield from walk(child, inside, isinstance(node, ast.Attribute))
    return walk(tree, "")


@pytest.mark.parametrize("line", ["store.messages.append(row)", "store.messages.append_batch(rows)",
                                  "m = store.messages; m.append(row)", "write(store.messages)"])
def test_the_walk_sees_a_writer_in_each_of_its_shapes(line):
    assert {name for _inside, name in called(ast.parse(line))} & set(RAW_WRITERS)


def test_nobody_writes_a_row_past_the_one_writer():
    gateway = Path(fabric_turn.__file__).parent
    found = {name: set() for name in RAW_WRITERS}
    for path in sorted(gateway.rglob("*.py")):
        for inside, name in called(ast.parse(path.read_text(encoding="utf-8"))):
            if name in found:
                found[name].add((str(path.relative_to(gateway)), inside))
    assert found == {name: set(allowed) for name, allowed in RAW_WRITERS.items()}
