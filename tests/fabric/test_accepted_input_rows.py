"""An accepted input in the gateway's record: who may write its row, and what becomes of it in each case (t_8e35b294).

Two tables run every case against the code as it is. The cases in which a message is lost or is there twice are marked
expected-fail (strict: one that starts to pass fails the test) with what the user sees. They are the source of "Known
limits of placed-turn records" in ``apps/docs/content/en/developer-guide/gateway-session-lifecycle.md``."""
import ast
import asyncio
import itertools
import sqlite3
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.message_metadata import OVERSIZED_USER_PROMPT
from fabric.session import stub
from fabric.session.deliveries import left_to_run
from gateway import fabric_turn, host_pin
from gateway.config import GatewayConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import AsyncSessionStore, SessionStore
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.shutdown_flush import recover_gateway_pending
from tests.fabric import test_placed_turn_record as placed
from tests.fabric.test_session_host import ALICE, async_wait_until

PAY = "pay the invoice once"
#: How the turn ends: a result of the model, or an error that is raised before the result is written.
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
#: What the database refuses while the message is sent and its turn ends.
REFUSES = {"queued": {"writes"}, "spooled": {"writes"}, "unread": {"reads"}}
POOL, SAME, MOVED, HERE = "on a pool computer", "the same computer", "moved", "in the gateway"
LOOKS_FAIL_LATE = "written, then unread"

#: What the user sees in the cases that go wrong, by the number the limit has in the document.
LIMITS = {
    1: "its row waited in memory for a database that took none: the gateway's record never has the message",
    6: "its row could not be found to take it out: the refused or too long text is sent to the model again",
}


class LimitSeen(AssertionError):
    """What a known limit says of a cell, and the only failure such a cell may have: any other is a fault."""


def holds(found, right):
    if found != right:
        raise LimitSeen(f"{found} is not {right}")


class Faults(set):
    """What the database refuses now: its looks for a mark, its writes, both at the storage interface."""

    def __init__(self, monkeypatch, store):
        kind = type(store.persistence.messages)
        for fault, names in {"reads": ("has_gateway_input_owner", "gateway_input_owner_row"),
                             "writes": ("append", "append_unless_input_owner", "deactivate_message",
                                        "retain_refused_turn_for_display")}.items():
            for name in names:
                self.fail(monkeypatch, kind, name, fault)

    def fail(self, monkeypatch, kind, name, fault):
        works = getattr(kind, name)

        def call(*args, **kwargs):
            if fault in self:
                raise sqlite3.OperationalError("database is locked")
            return works(*args, **kwargs)
        monkeypatch.setattr(kind, name, call)


def chat(tmp_path, monkeypatch, steps):
    """``test_placed_turn_record.chat``, and *steps* gets a ``Chat``."""
    runners = []

    class Runner(placed.Runner):
        def __init__(self, *args):
            super().__init__(*args)
            runners.append(self)
    monkeypatch.setattr(placed, "Runner", Runner)

    async def with_chat(rig, store, key, session_id, turn):
        await steps(Chat(rig, runners[0], store, key, session_id, turn, tmp_path, Faults(monkeypatch, store)))
    placed.chat(tmp_path, monkeypatch, with_chat)


class Chat:
    def __init__(self, rig, runner, store, key, session_id, turn, home, faults):
        self.rig, self.runner, self.store, self.key, self.session_id = rig, runner, store, key, session_id
        self.turn, self.home, self.faults = turn, home, faults
        self.host, self.sent, self.began, self.runs = "host-b", Counter(), {"host-b": [], "host-c": []}, Counter()
        self.again = set()      # the ids of messages the platform delivers again
        self.history = []       # what the last turn was given to read, as it was when the turn began

    def rows(self):
        return placed.spoken_rows(self.store.load_transcript(self.session_id, repair_alternation=False))

    def owed(self):
        """What the chat is told beside its replies, of its messages."""
        owed = stub.all_owed(self.home, self.session_id)
        return stub.owed_line([entry for entry in owed if entry.what.startswith(stub.DROPPED)]).strip("()")

    def refuses(self, record):
        self.faults |= REFUSES.get(record, set())
        if record == "spooled":     # the next failed write moves the retry queue to disk
            self.store._transcript_append_failures[self.session_id] = 99

    def killed(self):
        """The gateway's process ends with what its store held in memory, and another one starts."""
        self.faults.clear()
        self.store = self.runner.session_store = SessionStore(self.home / "sessions", GatewayConfig())
        recover_gateway_pending(SimpleNamespace(session_store=self.store, config=self.store.config))

    def moves(self, place):
        if place == MOVED:
            self.host, self.rig.answers = "host-c", True
            self.rig.computer("host-c")
            host_pin.set_session_pin(self.store, self.key, "host-c")
            self.rig.now[0] += 1000
        elif place == HERE:
            self.host = None
            host_pin.clear(self.store, self.key)

            async def left(*_where):
                return "left"
            self.rig.hosts._leave = left

    async def goes_out(self, waiting, begins=True, heard=True):
        """The computer has the turn, and runs what it did not run before. *heard*: the gateway is told so."""
        self.sent[self.host] += 1
        sent = await placed.sent_to(self.rig, waiting, self.sent[self.host], self.host)
        if begins:
            run, new = left_to_run(sent["deliveries"], self.began[self.host])
            self.began[self.host] += new
            self.runs.update(delivery["message"] for delivery in run)
            if heard:
                self.rig.hosts._answer(self.rig.conns[self.host], {"op": "began", "turn": sent["turn"]})
        return sent

    async def run(self, text, message_id, reply, end="answered", record="written"):
        """One turn from its message to its written end."""
        event = MessageEvent(text=text, source=ALICE, message_id=message_id)
        mark = {"gateway_input_owner": f"admission-{message_id}-{self.host}"}
        verdict = ENDS[end] if isinstance(ENDS[end], dict) else {"completed": True}
        bound = _SESSION_TURN_EVENT.set(event)      # as the gateway binds the turn's event around its run
        try:
            self.history = self.store.load_transcript(self.session_id)     # a turn that runs here can add to it
            waiting = self.turn(text, self.history, message_id=message_id, persist={"display_metadata": mark})
            if message_id in self.again and self.host != "host-b":     # it was sent to host-b before
                result = await waiting
                assert result["already_ran"] and "had been sent to host-b before" in result["final_response"]
                assert "not known whether it ran there, so it was not run again" in result["final_response"]
                assert fabric_turn.waiting(self.home, self.session_id) == []
            elif self.host is None:
                assert await waiting is None, "the turn runs in the gateway"
                self.runs[text] += 1
                # A runtime that leaves its rows to the gateway's writer: an agent that writes them itself is not of
                # this record's making.
                result = {**verdict, "final_response": reply, "agent_persisted": False, "history_offset": 0, "messages": []}
            else:
                sent = await self.goes_out(waiting)
                if "written" in record:
                    await async_wait_until(lambda: ("user", text) in self.rows())
                self.rig.hosts._turns[sent["turn"]]["reply"] = reply
                if record == LOOKS_FAIL_LATE:
                    self.faults.add("reads")
                self.rig.hosts._done({"turn": sent["turn"], "result": verdict})
                result = await waiting
        finally:
            _SESSION_TURN_EVENT.reset(bound)
        if record == LOOKS_FAIL_LATE:
            self.faults.add("reads")
        owner = mark["gateway_input_owner"]
        if not isinstance(ENDS[end], Exception):
            try:
                return await self.write_end(event, end, result, owner)
            except Exception as error:      # as the gateway does: the turn then ends in an error
                raised = error
        else:
            raised = ENDS[end]
        runner, entry, prepared = self.writer(event, owner)
        assert await runner._hmwa_agent_error_reply(raised, event, ALICE, entry, self.key, prepared)

    def writer(self, event, owner):
        """The gateway's own writer of a turn that ended."""
        runner, entry = object.__new__(GatewayRunner), self.store.entry_for(self.key)
        runner.session_store, runner._session_db = self.store, self.store._db
        runner._async_session_store = AsyncSessionStore(self.store)

        async def nothing(*_a, **_k):
            return None
        runner._refresh_agent_cache_message_count = runner._hmwa_stop_typing_for_turn = nothing
        runner._take_steer_before_eviction = runner._evict_cached_agent = runner._queue_steer_after_eviction = (
            lambda *_a, **_k: None)
        return runner, entry, SimpleNamespace(
            history=[], persist_user_message=None, message_text=event.text, persist_user_timestamp=None,
            persist_user_display_kind=None, persistence_owner=owner, persistence_session_id=entry.session_id)

    async def write_end(self, event, end, result, owner):
        runner, entry, prepared = self.writer(event, owner)
        early, hidden, overflow = runner._hmwa_classify_turn_failure(result, [], entry)
        await runner._hmwa_persist_turn_transcript(
            event=event, source=ALICE, session_entry=entry, session_key=self.key, agent_result=result,
            agent_messages=result["messages"], prepared=prepared, response=result["final_response"],
            agent_failed_early=early, hidden_reasoning_incomplete=hidden, is_context_overflow_failure=overflow)


def cells(limit, *axes):
    """Each combination of *axes*; *limit* is the number of its known limit, None for one that holds."""
    for cell in itertools.product(*axes):
        if HERE in cell and cell[1] in (LOOKS_FAIL_LATE, "nowhere"):
            continue    # the gateway writes the row of a turn it runs at the turn's end: nothing was written before
        known = [pytest.mark.xfail(strict=True, raises=LimitSeen, reason=f"limit {n}: {LIMITS[n]}")
                 for n in [limit(*cell)] if n]
        yield pytest.param(*cell, id=" | ".join(cell), marks=known)


def limit_of_an_end(end, record, place, then):
    raised, gone = isinstance(ENDS[end], Exception), record == "queued" and then == "killed"
    if end in NO_ROW:
        if place == POOL:
            return 6 if not gone and record != "nowhere" and (raised or record != "written") else None
        return 6 if end == "refused, raised" and not gone and record in ("queued", "spooled") else None
    if end == "the message is too long" and place == POOL:
        return 6 if record not in ("written", "nowhere") else None
    if gone and end != "answered":      # an answered turn writes more rows, and the third that fails moves all to disk
        return 1
    return None


@pytest.mark.parametrize("end, record, place, then", cells(
    limit_of_an_end, ENDS, ["written", "queued", "spooled", "unread", LOOKS_FAIL_LATE, "nowhere"], [POOL, HERE],
    ["the next turn", "killed"]))
def test_an_accepted_input_is_one_row_before_its_answer(tmp_path, monkeypatch, end, record, place, then):
    """*record*: what the gateway's record has of the message while its turn ends."""
    for kind, named in (("content_policy", "refused, raised"), ("context_overflow", "the conversation is too long, raised")):
        monkeypatch.setattr(f"gateway.run_turn_context_overflow.is_{kind}_exception",
                            lambda error, *_a, named=named: error is ENDS[named])

    async def steps(one):
        await one.run("hello", "m0", "hi")
        one.moves(place)
        one.refuses(record)
        with monkeypatch.context() as patch:
            if record == "nowhere":
                def gone(*_args):
                    raise RuntimeError("the store is gone")
                patch.setattr(fabric_turn, "_write_held", gone)
            await one.run(PAY, "m1", "done", end, record)
        one.faults.clear()
        if then == "killed":
            one.killed()
        await one.run("one more", "m2", "ok")
        rows = one.rows()
        assert rows[:2] == [("user", "hello"), ("assistant", "hi")]
        assert rows[-2:] == [("user", "one more"), ("assistant", "ok")]
        its = rows[2:-2]
        if end in NO_ROW:
            holds(its, [])
        else:
            holds([text for role, text in its if role == "user"],
                  [OVERSIZED_USER_PROMPT if end == "the message is too long" else PAY])
            assert end != "answered" or its[1:] == [("assistant", "done")]
    chat(tmp_path, monkeypatch, steps)


def limit_of_a_kill(killed, record, place, then):
    again = then == "it is delivered again"
    return 1 if record == "queued" and not again and killed == "it began" else None


@pytest.mark.parametrize("killed, record, place, then", cells(
    limit_of_a_kill, ["before it began", "it began, unheard", "it began"],
    ["written", "queued", "spooled", "unread", LOOKS_FAIL_LATE], [SAME, MOVED, HERE],
    ["the user writes again", "it is delivered again"]))
def test_a_message_runs_once_when_the_gateway_is_killed_in_its_turn(tmp_path, monkeypatch, killed, record, place, then):
    """host-b has the message when the gateway is killed. *killed*: whether its turn began there, and whether the
    gateway heard so. *place*: where the chat's next turn runs. One that runs in the gateway reads a message that did
    not begin in the record, before the new one. One that runs on another computer is not sent a message the gateway
    did not hear begin: only the old computer knows, and the chat is told so. Delivered again after a move the message
    runs nowhere, also when it had not begun: the reply says so."""
    async def steps(one):
        one.refuses(record)
        first = one.turn(PAY, [])
        await one.goes_out(first, begins=killed != "before it began", heard=killed == "it began")
        await async_wait_until({"queued": lambda: any(one.store._dirty_transcripts.values()),
                                "spooled": lambda: list(tmp_path.glob("pending_messages/pending-*.json"))}.get(
                                    record, one.rows))
        if killed == "it began":
            await async_wait_until(lambda: fabric_turn.waiting(tmp_path, one.session_id) == [])
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        one.killed()
        one.moves(place)
        if record == LOOKS_FAIL_LATE:
            one.faults.add("reads")
        again = then == "it is delivered again"
        one.again |= {"m1"} if again else set()
        await one.run(PAY if again else "one more", "m1" if again else "m2", "ok", record="")
        one.faults.clear()
        holds([text for role, text in one.rows() if role == "user"], [PAY] if again else [PAY, "one more"])
        holds(one.runs[PAY], 0 if place != SAME and killed == "before it began" else 1)
        dropped = place == MOVED and not again and killed != "it began"
        holds(one.owed(), ("1 message of this chat had been sent to host-b before the chat moved. It is not known whether "
                           "it ran there, and it was not sent again.") if dropped else "")
        if place == HERE and not again:
            assert placed.users(one.history) == [PAY], "the turn in the gateway reads it before the new one"
    chat(tmp_path, monkeypatch, steps)


def test_a_look_that_fails_is_logged_and_made_again_by_the_write(tmp_path, monkeypatch, caplog):
    async def steps(one):
        row = {"role": "user", "content": PAY, "display_metadata": {"gateway_input_owner": "m1"}}
        assert one.store.append_input(one.session_id, row, unless="m1")
        assert not one.store.append_input(one.session_id, row, unless="m1") and not caplog.records
        one.faults.add("reads")
        one.store.append_input(one.session_id, row, unless="m1")
        assert one.rows() == [("user", PAY)]
        [line] = [record for record in caplog.records if record.levelname == "WARNING"]
        assert one.session_id in line.getMessage() and PAY not in line.getMessage()
    caplog.set_level("WARNING", logger="gateway.session")
    chat(tmp_path, monkeypatch, steps)


#: A turn is sent after some 0.02 s, locked or not. The lock is held until it is sent, however long that takes.
SENT_WITHIN_S = 1.0


def test_a_locked_database_and_another_conversations_message_hold_no_turn_back(tmp_path, monkeypatch):
    """What closed the change before this one (hermes-agent#3094): each message an ended conversation had left waiting
    was tried, with the database's whole patience (180 s), before any chat's turn was sent."""
    async def steps(one):
        fabric_turn.hold(tmp_path, "ended", fabric_turn._entry("ended", "left over", "m0", None))
        lock = sqlite3.connect(one.store.persistence.scope.profile_dir / "state.db", isolation_level=None)
        lock.execute("BEGIN IMMEDIATE")
        try:
            asked = time.monotonic()
            waiting = one.turn(PAY, [])
            await one.goes_out(waiting)
            took = time.monotonic() - asked
            assert lock.in_transaction
            assert took < SENT_WITHIN_S, f"sent after {took:.3f} s: it waited for the database"
        finally:
            lock.close()
        await async_wait_until(lambda: one.rows() == [("user", PAY)])
        waiting.cancel()
    chat(tmp_path, monkeypatch, steps)


#: Who may write a row of the record past ``append_to_transcript``, and why. Everybody else goes through that, which
#: gives an accepted input to ``append_input``.
RAW_WRITERS = {
    "write_transcript_row": {
        ("session_transcript.py", "_append_transcript_message"): "the store's own rows",
        ("shutdown_flush.py", "_recover_one_payload"): "the spool, at the start: no store serves the session yet"},
    "_append_transcript_message": {
        ("session_transcript.py", "_append_to_transcript_serialized"): "the retry queue, which each row goes through",
        ("session_transcript.py", "replay"): "the spool, before the next row"},
    "_append_to_transcript_serialized": {
        ("session_transcript.py", "append_to_transcript"): "a row with no mark",
        ("session_transcript.py", "append_input"): "the one way in for an accepted input",
        ("session_transcript.py", "_append_observed"): "a message no turn ran for: it is no accepted input"},
    "_enqueue_transcript_message": {
        ("session_transcript.py", "_append_to_transcript_serialized"): "as above"},
    "messages.append*": {
        ("session_transcript.py", "write_transcript_row"): "the one place where a message becomes a row",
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


def called(node, inside="", used=False):
    """``(function it is in, name)`` of each call, and of each of these names that is handed on. A repository of rows
    (``x.messages``) that is not used at once (``m = x.messages``) is one: what is called on it is not seen."""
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
        yield from called(child, inside, isinstance(node, ast.Attribute))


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
                found[name].add((path.relative_to(gateway).as_posix(), inside))
    assert found == {name: set(allowed) for name, allowed in RAW_WRITERS.items()}
