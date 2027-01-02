"""What a gateway keeps without a word (``gateway_restart_notification: false``) is safely stored, bounded,
answered in order and as soon as work is accepted again; whatever it cannot keep gets the old reply.

Two real ``GatewayRunner`` lives over one home, as in ``test_silent_restart_replies``."""

import asyncio
import json
import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.drain_notice import (
    _InWork, _model_got, MAX_AGAIN, MISSED, SETTLE_POLL_S, carry_silently, chat_cleared, drop_unwanted_notices, kept, load_kept, mark_loaded,
    question_stays_open, queues_in_drain, replay_busy_mode, replay_carried, restart_notices_off, tell_missed)
from gateway.fork_ext import restart_followups as rf
from gateway.inbound_record import mark_merged
from gateway.platforms.base import MessageEvent, SendResult
from gateway.restart_when_idle import _reopen_after_restart
from gateway.session import SessionSource
from tests.gateway.test_silent_restart_replies import _Life, _source, _spooled, home as _home
from tests.waiting import async_wait_until

home = _home  # the fixture, under its own name
NOT_ACCEPTING = "not accepting"


async def _started(home, notices=False):
    life = _Life(home, notices)
    await life.start()
    return life


def _answers(life):
    """Without the "Interrupting current task" a second message gets in interrupt mode, restart or not."""
    return [s for s in life.sent if s.startswith("answer")]


async def _yield():
    """Let everything that is ready run."""
    for _ in range(50):
        await asyncio.sleep(0)


def _past_setup(life, route):
    """The running turn has its agent and is past Telegram's follow-up grace window."""
    turn = life.runner._session_state(route).turn
    turn.agent, turn.started_ts = SimpleNamespace(), time.time() - 60


async def _settled(life):
    await async_wait_until(lambda: not life.runner._startup_restore_queue and not life.adapter._background_tasks
                           and not kept(life.runner).in_work, what="the replay")


async def _emptied():
    await async_wait_until(lambda: not _spooled(), what="the deletion of what was answered")


# ---- the start window ----

@pytest.mark.asyncio
async def test_a_start_that_dies_leaves_its_message_to_the_next_one(home):
    first = await _started(home)
    first.runner._startup_restore_in_progress = True
    await first.write("one")
    await first.write("two")
    await async_wait_until(lambda: len(_spooled()) == 2, what="the store")
    assert first.sent == [] and len(_spooled()) == 2
    # No stop(): the process is killed here.
    second = await _started(home)
    await second.answered("two")
    assert _answers(second) == ["answer to one", "answer to two"]
    await _settled(second)
    await _emptied()
    await second.stop()


@pytest.mark.asyncio
async def test_a_slow_disk_in_the_start_neither_speaks_nor_reorders(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    store, disk = rf.spool_batch, threading.Event()

    def _slow(calls):
        assert disk.wait(30)
        return store(calls)

    monkeypatch.setattr(rf, "spool_batch", _slow)
    for text in "abc":
        await life.write(text)
    assert _spooled() == []  # the chat does not wait for the disk
    disk.set()
    await async_wait_until(lambda: len(_spooled()) == 3, what="the store")
    assert life.sent == []
    life.runner._startup_restore_in_progress = False
    life.runner._schedule_startup_restore_queue_drain()
    await life.answered("c")
    assert life.taken == [*"abc", *"abc"]  # on arrival, and replayed
    await life.stop()


@pytest.mark.asyncio
async def test_a_start_that_ends_during_the_store_answers_once(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    real, disk = rf.spool_batch, threading.Event()

    def _slow(calls):
        assert disk.wait(30)
        return real(calls)

    monkeypatch.setattr(rf, "spool_batch", _slow)
    await life.write("hello")
    life.runner._startup_restore_in_progress = False
    life.runner._schedule_startup_restore_queue_drain()
    await _yield()
    disk.set()
    await life.answered("hello")
    await _settled(life)
    await _emptied()
    assert life.sent == ["answer to hello"]
    await life.stop()


@pytest.mark.asyncio
async def test_a_start_message_that_cannot_be_stored_is_told(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    monkeypatch.setattr(rf, "_write", lambda *a: None)
    await life.write("hello")
    await async_wait_until(lambda: life.sent, what="the reply")
    assert len(life.sent) == 1 and "Still starting up" in life.sent[0]
    await life.stop()


@pytest.mark.asyncio
async def test_a_stranger_is_not_stored_in_the_start(home):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    await life.write("let me in", chat="900", user="stranger")
    (event,) = life.runner._startup_restore_queue
    await event._hermes_storing
    assert _spooled() == [] and life.sent == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_backlog_is_safe_before_its_first_single_file_is_written(home, monkeypatch):
    """A kill in the middle of the start must not find only the head of the backlog on disk."""
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    real, disk, batches = rf.spool_batch, threading.Event(), []

    def _slow(calls):
        assert disk.wait(30)
        batches.append(len(calls))
        return real(calls)

    write, killed = rf._write, threading.Event()

    def _killed_after_five(final, content):
        if final.suffix == ".json" and len(_spooled()) >= 5:
            if not killed.is_set():
                final.with_name(final.name + ".tmp").write_text("{half", encoding="utf-8")
            killed.set()
            return None
        return write(final, content)

    monkeypatch.setattr(rf, "spool_batch", _slow)
    monkeypatch.setattr(rf, "_write", _killed_after_five)
    monkeypatch.setattr(rf, "acknowledge_followup", lambda path: False)
    texts = [f"m{n}" for n in range(40)]
    for n, text in enumerate(texts):
        await life.write(text, chat=str(800 + n))
    disk.set()
    await async_wait_until(killed.is_set, what="the kill")
    await async_wait_until(lambda: sum(batches) == 40 and life.runner._kept_messages.writer.done(), what="the end of the write")
    assert len(batches) <= 2 and len(_spooled()) == 5
    monkeypatch.undo()
    monkeypatch.setenv("HERMES_HOME", str(home))
    records, stale = rf.take_followups()
    assert [r["text"] for r in records] == texts and stale == 0
    assert not list(rf.spool_dir().glob("*.batch"))
    assert len(rf.take_followups()[0]) == 40
    await life.stop()


@pytest.mark.asyncio
async def test_a_start_message_is_not_queued_twice_by_a_later_load(home):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    await life.write("hello")
    await async_wait_until(_spooled, what="the store")
    await life.runner._load_restart_followups()
    assert [e.text for e in life.runner._startup_restore_queue] == ["hello"]
    await life.stop()


# ---- the process dies after the hand-over ----

async def _handed_over(home, mode, *texts):
    """A process that took *texts* from the spool and is at work on the first."""
    old = await _started(home)
    old.drain()
    for text in texts:
        await old.write(text)
    await old.stop()
    life = _Life(home, False)
    life.held = {texts[0]}
    life.runner._busy_input_mode = mode
    await life.start()
    await async_wait_until(lambda: life.turns and not life.runner._startup_restore_queue, what="the hand-over")
    return life


@pytest.mark.asyncio
async def test_a_message_is_on_disk_until_it_is_answered(home):
    life = await _handed_over(home, "queue", "one")
    await asyncio.sleep(4 * SETTLE_POLL_S)  # health: allow HX013 -- the file must outlast several looks at the chat
    (path,) = _spooled()
    assert f".work-{kept(life.runner).boot}-1.json" in path.name
    life.hold.set()
    await _emptied()
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
async def test_a_kill_during_the_first_of_two_messages_loses_neither(home, mode, caplog):
    await _handed_over(home, mode, "one", "two")
    assert len(_spooled()) == 2
    # No stop(): the process is killed here.
    second = _Life(home, False)
    second.runner._busy_input_mode = mode
    with caplog.at_level("WARNING"):
        await second.start()
    await async_wait_until(lambda: {"one", "two"} <= {line for e in second.turns for line in e.text.split("\n")},
                           what="both messages")
    assert all(e._maybe_answered for e in second.turns)
    assert "PHASE=restart_followups_offered_again count=2 already_answered=0" in caplog.text
    await _settled(second)
    await _emptied()
    await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, again", [("done", False), (None, True), ("failed", True)])
async def test_a_message_its_chat_history_shows_answered_is_not_offered_again(home, reply, again):
    from agent.turn_failure_copy import FAILED_TURN_WIRE_MARKER
    first = await _handed_over(home, "queue", "one")
    store = first.runner.session_store
    session = store.get_or_create_session(_source()).session_id
    store.append_to_transcript(session, {"role": "user", "content": "one", "message_id": "one"})
    if reply:
        text = FAILED_TURN_WIRE_MARKER if reply == "failed" else reply
        store.append_to_transcript(session, {"role": "assistant", "content": text})
    second = await _started(home)
    assert len(second.runner._kept_messages.queued) == again
    await _settled(second)
    assert ([e.text for e in second.turns] == ["one"]) is again
    await _emptied()
    await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("offered_again, notices, passes", [(False, False, False), (True, False, True), (True, True, False)])
async def test_the_telegram_redelivery_check_lets_a_message_offered_again_pass(monkeypatch, tmp_path, offered_again, notices, passes):
    """A failed turn leaves its row behind, which that check reads as an answer. With notices on it still does."""
    from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot
    first = GatewayBoot(monkeypatch, tmp_path)
    await first.deliver("pay it", message_id="500", update_id=1000)
    assert first.runner._tg_redelivery_hwm.maybe_checkpoint(force=True)
    second = GatewayBoot(monkeypatch, tmp_path)
    monkeypatch.setattr("gateway.drain_notice.restart_notices_off", lambda *a: not notices)
    event = MessageEvent(text="pay it", message_id="500", platform_update_id=1000, source=SessionSource(
        platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1"))
    event._maybe_answered = offered_again
    await second.adapter.handle_message(event)
    await async_wait_until(lambda: not [t for t in second.adapter._session_tasks.values() if not t.done()], what="the turn")
    assert len(second.turns) == passes


def test_a_joined_message_answers_for_every_file_it_holds():
    first, second = MessageEvent(text="a", source=_source()), MessageEvent(text="b", source=_source())
    first._followup_files, second._followup_files = ("1.json",), ("2.json", "1.json")
    second._maybe_answered = True
    mark_merged(first, second)
    assert first._followup_files == ("1.json", "2.json") and first._maybe_answered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_a_turn_the_next_drain_cuts_before_an_answer_keeps_its_file(home, resumed):
    """``resumed``: the model had begun, so the next process goes on with the turn itself."""
    life = await _handed_over(home, "queue", "one")
    life.unanswered = {"one"}
    store, route = life.runner.session_store, life.runner._session_key_for_source(_source())
    session = store.get_or_create_session(_source()).session_id
    store.append_to_transcript(session, {"role": "user", "content": "one", "message_id": "one"})
    if resumed:
        store.append_to_transcript(session, {"role": "assistant", "content": "I look it up"})
    life.drain()
    assert store.mark_resume_pending(route)
    life.hold.set()
    if resumed:
        await _emptied()
    else:
        await async_wait_until(lambda: not life.adapter._session_tasks, what="the end of the turn")
        await asyncio.sleep(4 * SETTLE_POLL_S)  # health: allow HX013 -- the file must outlast several looks at the chat
        assert len(_spooled()) == 1
    await life.stop()


def test_the_model_is_told_that_a_message_may_have_been_answered():
    from gateway.inbound_reply_context import MAYBE_ANSWERED, with_reply_pointer
    event = MessageEvent(text="pay it", source=_source())
    assert with_reply_pointer(event, _source(), "pay it") == "pay it"
    event._maybe_answered = True
    assert with_reply_pointer(event, _source(), "pay it") == f"{MAYBE_ANSWERED}\n\npay it"
    assert "may already have been answered before a crash" in MAYBE_ANSWERED and "not repeat an action" in MAYBE_ANSWERED


def test_the_file_paths_of_a_message_are_not_stored_with_it():
    event = MessageEvent(text="x", source=_source())
    event._followup_files = ("/spool/1.json",)
    fields, bad = rf.event_fields(event)
    assert bad is None and "/spool/1.json" not in json.dumps(fields)


@pytest.mark.asyncio
async def test_a_held_item_keeps_one_file_through_a_start_and_a_stop(home):
    """A hard kill after the start would lose it otherwise; the orderly stop does not store it twice."""
    rf.spool_followup("agent:main:telegram:dm:701", "held", _source().to_dict(), reason="queue_held")
    life = await _started(home)
    (event,) = life.runner._session_state("agent:main:telegram:dm:701").conversation.held_queue
    assert event.text == "held" and event._followup_files == tuple(str(p) for p in _spooled()) != ()
    await life.stop()
    assert [json.loads(p.read_text())["text"] for p in _spooled()] == ["held"]


def test_a_message_that_kills_every_process_is_given_up(tmp_path):
    path = str(rf.spool_followup("k", "text", {"platform": "telegram", "chat_id": "1"}, home=tmp_path))
    for n in range(rf.MAX_OFFERS):
        (record,), stale = rf.take_followups(tmp_path)
        assert (record["_offered"], stale) == (n, 0)
        path = rf.mark_in_work(path, f"{n:08x}")
        assert rf.mark_in_work(path, f"{n:08x}") == path  # once per process
    assert rf.take_followups(tmp_path) == ([], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/restart", "/yolo", "/undo", "/new", "/stop", "/greet"])
async def test_a_stored_command_runs_at_most_once(home, command):
    """Its file is gone before it runs: a kill at any later moment cannot run it again."""
    rf.spool_followup("k", command, _source().to_dict(), kept=True)
    life = _Life(home, False)
    left = []

    async def _run(event):
        left.append((event.text, [p.name for p in _spooled()]))

    life.adapter.handle_message = _run
    await life.start()
    await async_wait_until(lambda: left, what="the command")
    assert left == [(command, [])] and not kept(life.runner).in_work
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("notices", [True, False])
async def test_a_command_whose_file_cannot_be_deleted_is_dropped_and_told(home, monkeypatch, caplog, notices):
    """Held until the delete worked, a stored /undo took back a turn that was newer than it (t_72469414)."""
    rf.spool_followup("k", "/undo", _source().to_dict(), kept=True)
    life, ran, unlink, stuck = _Life(home, notices), [], Path.unlink, [True]
    handle = life.runner._handle_message

    def _unlink(self, *args, **kw):
        if stuck[0] and self.parent == rf.spool_dir():
            raise PermissionError(13, "read-only")
        return unlink(self, *args, **kw)

    async def _handle(event):
        ran.append(event.text)
        return await handle(event)

    monkeypatch.setattr(Path, "unlink", _unlink)
    life.adapter.set_message_handler(_handle)
    monkeypatch.setattr(life.adapter, "set_message_handler", lambda handler: None)
    await life.start()
    await life.write("newer")
    await life.answered("newer")
    assert len(_spooled()) == 1
    stuck[0] = False
    await _emptied()
    await async_wait_until(lambda: len(life.sent) >= 2, what="the notice, or the reply of the command")
    assert ran == ["newer"] and not life.runner._startup_restore_queue
    await async_wait_until(lambda: not kept(life.runner).queued, what="the end of the retries")
    assert sorted(life.sent) == ["I did not run /undo after the restart, please send it again", "answer to newer"]
    marks = {text: bool((metadata or {}).get("_interim_send")) for _, text, metadata in life.adapter.sent_calls}
    assert marks["I did not run /undo after the restart, please send it again"]  # unmarked, it seals a live stream
    assert "PHASE=restart_command_dropped" in caplog.text
    await life.stop()
    after = await _started(home, notices)
    await _settled(after)
    assert after.taken == [] and after.sent == []
    await after.stop()


# ---- a turn that ends before the model saw its message ----

@pytest.mark.asyncio
async def test_a_message_whose_turn_was_cut_early_is_handed_over_again(home):
    life = _Life(home, False)
    life.cut = {"one"}
    rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"}, kept=True)
    await life.start()
    await async_wait_until(lambda: len(life.turns) == 2, what="the second turn")
    assert len(_spooled()) == 1 and life.sent == []
    life.cut = set()
    await life.answered("one")
    await _emptied()
    await life.stop()


@pytest.mark.asyncio
async def test_a_row_without_a_model_call_is_no_answer(home):
    life = await _handed_over(home, "queue", "one")
    life.unanswered = {"one"}
    life.held = {"one"}
    life.hold.set()
    await async_wait_until(lambda: len(life.turns) == 2, what="the second turn")
    life.unanswered = set()
    await _emptied()
    await life.stop()


@pytest.mark.asyncio
async def test_a_message_that_is_always_cut_waits_for_the_next_process(home, caplog):
    life = _Life(home, False)
    life.cut = {"one"}
    rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"}, kept=True)
    with caplog.at_level("WARNING"):
        await life.start()
        await async_wait_until(lambda: "after the next start" in caplog.text, what="the last try")
    assert len(life.turns) == 1 + MAX_AGAIN and len(_spooled()) == 1
    second = await _started(home)
    await second.answered("one")
    await _emptied()
    await second.stop()


@pytest.mark.asyncio
async def test_what_stop_ends_does_not_start_again(home):
    life = _Life(home, False)
    life.cut = {"one"}
    rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"}, kept=True)
    turn = life.runner._handle_message_with_agent

    async def _stopped(event, *args):
        chat_cleared(life.runner, life.runner._session_key_for_source(event.source))
        return await turn(event, *args)

    life.runner._handle_message_with_agent = _stopped
    await life.start()
    await async_wait_until(lambda: life.turns, what="the turn")
    await _emptied()
    assert len(life.turns) == 1 and life.sent == []
    await life.stop()


def test_a_replayed_message_waits_for_the_one_before_it():
    event = MessageEvent(text="b", source=_source())
    assert replay_busy_mode(event, "interrupt") == "interrupt"
    event._followup_files = ("1.json",)
    assert {replay_busy_mode(event, m) for m in ("interrupt", "queue", "steer")} == {"queue"}


@pytest.mark.asyncio
async def test_a_replayed_message_the_gateway_refuses_is_not_handed_over_again(home):
    rf.spool_followup("k", "let me in", _source("900", "stranger").to_dict(), event={"message_id": "1"}, kept=True)
    life = await _started(home)
    await _emptied()
    assert life.taken == ["let me in"] and life.turns == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_call_off_leaves_the_files_of_a_platform_with_notices_on(home):
    life = await _started(home)
    life.runner.config.platforms[Platform.SIGNAL] = PlatformConfig(enabled=True)
    signal = SessionSource(platform=Platform.SIGNAL, chat_id="1", chat_type="dm", user_id="u1").to_dict()
    other = rf.spool_followup("k", "next boot", signal)
    rf.spool_followup("k", "now", _source().to_dict(), event={"message_id": "now"}, kept=True)
    kept(life.runner).owed = True
    replay_carried(life.runner)
    await life.answered("now")
    await async_wait_until(lambda: _spooled() == [other], what="the deletion of the answered one only")
    assert life.runner._startup_restore_queue == [] and "next boot" not in life.taken
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["wake", "joined", "steered"])
async def test_an_answered_message_without_a_row_of_its_own_id_is_not_offered_again(home, kind):
    """A wake has no platform id, a joined message's row has the id of the one it was joined to, and one steered
    into a running turn is named only in the text of its row."""
    wake = kind == "wake"
    for text in ("a", "b"):
        rf.spool_followup("agent:main:telegram:dm:701", text, _source().to_dict(), kept=True,
                          event={"message_id": None if wake else text, "internal": wake})
    first = _Life(home, False)
    first.adapter.handle_message = lambda event: _note(first.turns, event)
    await first.start()
    await async_wait_until(lambda: len(first.turns) == 2, what="the hand-over")
    a, b = first.turns
    if wake:
        first.record(a, "done")
        first.record(b, "done")
    elif kind == "steered":
        store = first.runner.session_store
        session = store.get_or_create_session(_source()).session_id
        for event in (a, b):
            store.append_to_transcript(session, {
                "role": "user", "content": first.runner._steer_text_with_origin(event.text, event), "display_kind": "steer"})
        store.append_to_transcript(session, {"role": "assistant", "content": "done"})
    else:
        mark_merged(a, b)
        first.record(a, "done")
    # No stop(): the process is killed here.
    second = await _started(home)
    await _settled(second)
    assert second.turns == [] and _spooled() == []
    await second.stop()


async def _joined_and_killed(home, edit):
    """One stored record of two messages that the intake's text batch joined in a drain, and the event of the
    process that took it and was killed before its turn wrote anything. ``edit``: the first of the two is an edit
    of a message answered before, and has that one's id."""
    first = await _started(home)
    if edit:
        first.record(MessageEvent(text="haed", source=_source(), message_id="head"), "done")
    first.drain()
    for text in ("head", "tail"):
        first.adapter._enqueue_text_event(MessageEvent(
            text=text, source=_source(), message_id=text, edit_revision="u7" if edit and text == "head" else None))
    await async_wait_until(_spooled, what="the store")
    await first.stop()
    (path,) = _spooled()
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["text"] == "head\ntail" and record["event"]["message_id"] == "head"
    second = _Life(home, False)
    second.adapter.handle_message = lambda event: _note(second.turns, event)
    await second.start()
    await async_wait_until(lambda: second.turns, what="the hand-over")
    # No stop(): the process is killed here.
    return second, second.turns[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered, again", [("head", True), ("the message the head edits", True), ("both", False)])
async def test_an_answer_to_the_head_of_a_stored_record_is_none_to_the_message_joined_to_it(home, answered, again):
    killed, joined = await _joined_and_killed(home, edit=answered.startswith("the message"))
    if answered == "head":
        killed.record(MessageEvent(text="head", source=_source(), message_id="head"), "done")
    elif answered == "both":
        killed.record(joined, "done")
    third = await _started(home)
    await _settled(third)
    assert [e.text for e in third.turns] == (["head\ntail"] if again else [])
    await _emptied()
    await third.stop()


@pytest.mark.asyncio
async def test_work_without_an_event_counts_as_not_answered(home):
    life = await _started(home)
    answered = MessageEvent(text="hello", source=_source(), message_id="hello")
    life.record(answered, "done")
    routes = {life.runner._session_key_for_source(_source())}
    assert _model_got(life.runner, "f.json", _InWork(answered, life.adapter, routes))
    assert not _model_got(life.runner, "f.json", _InWork(None, life.adapter, routes))
    await life.stop()


@pytest.mark.asyncio
async def test_a_message_waits_for_the_end_of_an_operators_drain(home):
    rf.spool_followup("k", "hello", _source().to_dict(), event={"message_id": "hello"}, kept=True)
    life = _Life(home, False)
    life.runner._external_drain_active = True
    await life.start()
    await async_wait_until(lambda: not life.runner._startup_restore_queue, what="the replay")
    await _yield()
    assert life.sent == [] and life.turns == [] and len(_spooled()) == 1
    life.runner._exit_external_drain()
    await life.answered("hello")
    await _emptied()
    assert life.sent == ["answer to hello"]
    await life.stop()


# ---- restart notices on: the old path ----

@pytest.mark.asyncio
async def test_with_notices_on_a_file_goes_when_the_adapter_has_the_message(home):
    rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"})
    life = _Life(home, True)
    life.held = {"one"}
    await life.start()
    await async_wait_until(lambda: life.turns, what="the turn")
    await _emptied()
    assert not kept(life.runner).in_work and life.turns[0]._followup_files == ()
    life.hold.set()
    await life.stop()


@pytest.mark.asyncio
async def test_with_notices_on_a_drain_queues_what_silence_would_refuse(home, prompt):
    for notices, queued in ((True, True), (False, False)):
        life = await _started(home, notices)
        route = life.runner._session_key_for_source(_source())
        prompt(route)
        life.drain()
        event = MessageEvent(text="yes", source=_source(), message_id="yes")
        assert queues_in_drain(life.runner, event, route, "queue") is queued
        assert question_stays_open(life.runner, _source()) is not notices
        event.internal = True
        assert queues_in_drain(life.runner, event, route, "queue") is True
        life.runner._draining = False
        assert question_stays_open(life.runner, _source()) is False
        await life.stop()


@pytest.mark.asyncio
async def test_with_notices_on_the_first_other_chat_goes_ahead_of_a_blocked_one(home):
    """Up or down, as before; with notices off one whose platform is up is taken first."""
    for notices, first in ((True, "b"), (False, "c")):
        life = await _started(home, notices)
        for text, platform in (("a", Platform.SIGNAL), ("b", Platform.SIGNAL), ("c", Platform.TELEGRAM)):
            life.runner._startup_restore_queue.append(MessageEvent(text=text, message_id=text, source=SessionSource(
                platform=platform, chat_id=text, chat_type="dm", user_id="u1")))
        looks, find = [], life.runner._adapter_for_source

        def _look(source):
            looks.append(life.runner._startup_restore_queue[0].text)
            return None if source.platform is Platform.SIGNAL else find(source)

        life.runner._adapter_for_source = _look
        task = asyncio.create_task(life.runner._drain_startup_restore_queue())
        await async_wait_until(lambda: set(looks) - {"a"}, what="the next head")
        assert next(t for t in looks if t != "a") == first
        task.cancel()
        life.runner._startup_restore_queue.clear()
        await life.stop()


# ---- an answer to a waiting prompt ----

@pytest.fixture(params=["approval", "clarify"])
def prompt(request):
    """``open(route)`` leaves an approval, or a question, waiting in that chat."""
    from approval import clarify_gateway, gate
    routes = []

    def _open(route):
        routes.append(route)
        if request.param == "approval":
            gate._gateway_queues[route] = [SimpleNamespace(event=asyncio.Event(), data={}, result=None)]
        else:
            clarify_gateway.register("c1", route, "Which one?", None, authority={})

    yield _open
    for route in routes:
        gate._gateway_queues.pop(route, None)
        clarify_gateway.clear_session(route)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
async def test_a_typed_answer_in_the_drain_is_refused_and_never_stored(home, prompt, mode):
    life = await _started(home)
    life.runner._busy_input_mode = mode
    await life.busy()
    route = life.runner._session_key_for_source(_source())
    prompt(route)
    life.drain()
    event = MessageEvent(text="yes", source=_source(), message_id="yes")
    assert await life.runner._handle_active_session_busy_message(event, route) is True
    assert len(life.sent) == 1 and NOT_ACCEPTING in life.sent[0]
    # The runner's own busy path.
    _past_setup(life, route)
    again = await life.runner._hm_handle_running_session_message(
        MessageEvent(text="yes", source=_source(), message_id="yes2"), _source(), route)
    assert NOT_ACCEPTING in str(again)
    assert _spooled() == [] and not life.adapter._pending_messages
    life.hold.set()
    await life.stop()
    assert "yes" not in [json.loads(p.read_text(encoding="utf-8"))["text"] for p in _spooled()]  # the cut turn may be


@pytest.mark.asyncio
async def test_a_typed_answer_in_the_start_is_not_stored(home, prompt):
    life = await _started(home)
    prompt(life.runner._session_key_for_source(_source()))
    life.runner._startup_restore_in_progress = True
    await life.write("yes")
    await async_wait_until(lambda: life.sent, what="the reply")
    assert "Still starting up" in life.sent[0] and _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_typed_text_that_fits_no_choice_leaves_the_question_open_in_the_drain(home):
    from approval import clarify_gateway
    life = await _started(home)
    await life.busy()
    route = life.runner._session_key_for_source(_source())
    _past_setup(life, route)
    clarify_gateway.register("c2", route, "Which one?", ["red", "green"], authority={})
    try:
        life.drain()
        await life.write_busy("blue")
        await async_wait_until(lambda: life.sent, what="the reply")
        assert len(life.sent) == 1 and NOT_ACCEPTING in life.sent[0]
        # A withdrawn question stays listed until its waiting turn wakes up: look at its answer.
        assert not clarify_gateway.get_pending("c2").event.is_set() and _spooled() == []
        assert not life.adapter._pending_messages
    finally:
        clarify_gateway.clear_session(route)
    life.hold.set()
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("text, stored", [("/disk", False), ("/d", False), ("/greet", True), ("hello", True)])
async def test_a_shell_quick_command_is_refused_now_not_run_after_the_restart(home, caplog, busy, text, stored):
    life = await _started(home)
    life.runner.config.quick_commands = {
        "disk": {"type": "exec", "command": "touch ran"}, "d": {"type": "alias", "target": "/disk"},
        "greet": {"type": "alias", "target": "/unknown"}}
    if busy:
        await life.busy()
    life.drain()
    await (life.write_busy if busy else life.write)(text)
    await async_wait_until(lambda: life.sent or _spooled(), what="the outcome")
    assert len(_spooled()) == stored and len(life.sent) == (not stored)
    if not stored:
        assert NOT_ACCEPTING in life.sent[0] and "PHASE=restart_command_not_kept" in caplog.text
    life.hold.set()
    await life.stop()


# ---- the restart is called off ----

@pytest.mark.asyncio
async def test_called_off_under_an_operator_drain_answers_when_that_drain_lifts(home):
    life = await _started(home)
    life.drain()
    await life.write("hello")
    life.runner._external_drain_active = True
    _reopen_after_restart(life.runner, "test")
    await _yield()
    assert life.runner._kept_messages.owed and life.sent == [] and len(_spooled()) == 1
    life.runner._exit_external_drain()
    await life.answered("hello")
    await _settled(life)
    await _emptied()
    assert life.sent == ["answer to hello"]
    await life.stop()


@pytest.mark.asyncio
async def test_called_off_while_another_platform_is_down_answers_now_and_that_one_when_it_is_back(home):
    life = await _started(home)
    down = [MessageEvent(text=text, message_id=text, source=SessionSource(
        platform=Platform.SIGNAL, chat_id=text, chat_type="dm", user_id="u1")) for text in ("s1", "s2")]
    for event in down:  # two chats: they must not take turns at the head of the queue
        life.runner._queue_startup_restore_event(event)
    life.runner._schedule_startup_restore_queue_drain()
    life.drain()
    await life.write("hello")
    _reopen_after_restart(life.runner, "test")
    await life.answered("hello")
    assert life.sent == ["answer to hello"]
    back = []
    signal = SimpleNamespace(handle_message=lambda event: _note(back, event.text))
    find = life.runner._adapter_for_source
    life.runner._adapter_for_source = lambda s: signal if s.platform is Platform.SIGNAL else find(s)
    await async_wait_until(lambda: sorted(back) == ["s1", "s2"], what="the platform that is back", timeout=20)
    await life.stop()


async def _note(into, text):
    into.append(text)


@pytest.mark.asyncio
async def test_called_off_during_the_start_waits_for_the_start(home):
    life = await _started(home)
    life.drain()
    await life.write("hello")
    life.runner._startup_restore_in_progress = True
    _reopen_after_restart(life.runner, "test")
    await async_wait_until(lambda: life.runner._startup_restore_queue, what="the load")
    await _yield()
    assert life.runner._startup_restore_replay_task is None and life.sent == []
    life.runner._startup_restore_in_progress = False
    life.runner._schedule_startup_restore_queue_drain()
    await life.answered("hello")
    await life.stop()


@pytest.mark.asyncio
async def test_two_call_offs_before_the_replay_answer_once(home):
    life = await _started(home)
    for n, text in enumerate(("one", "two"), 1):
        life.drain()
        await life.write(text)
        life.runner._startup_restore_in_progress = True  # holds the replay, so the files stay
        _reopen_after_restart(life.runner, "test")
        await async_wait_until(lambda: len(life.runner._startup_restore_queue) >= n and not life.runner._kept_messages.lock.locked(),
                               what="the load")
        await _yield()
        life.runner._startup_restore_in_progress = False
    life.runner._schedule_startup_restore_queue_drain()
    await life.answered("two")
    await _settled(life)
    await _emptied()
    assert _answers(life) == ["answer to one", "answer to two"]
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("operator_drain", [False, True])
async def test_called_off_during_the_store_answers(home, monkeypatch, operator_drain):
    life = await _started(home)
    real = life.runner._followup_spooled

    def _called_off(*args):
        stored = real(*args)
        life.runner._external_drain_active = operator_drain
        _reopen_after_restart(life.runner, "test")
        return stored

    monkeypatch.setattr(life.runner, "_followup_spooled", _called_off)
    life.drain()
    await life.write("hello")
    if operator_drain:
        await _yield()
        assert life.sent == [] and len(_spooled()) == 1
        life.runner._exit_external_drain()
    await life.answered("hello")
    await life.stop()


@pytest.mark.asyncio
async def test_nothing_is_replayed_while_the_process_stops_and_only_once_after_a_call_off(home, monkeypatch):
    life = await _started(home)
    loads = []
    monkeypatch.setattr(life.runner, "_load_restart_followups", lambda **k: _note(loads, "load"))
    kept(life.runner).owed = True
    life.runner._stop_task = asyncio.current_task()
    replay_carried(life.runner)
    await _yield()
    assert loads == []
    life.runner._stop_task = None
    replay_carried(life.runner)
    replay_carried(life.runner)
    await _yield()
    assert loads == ["load"]
    await life.stop()


@pytest.mark.asyncio
async def test_a_second_drain_dates_older_messages_by_itself(home):
    """Not by the first drain: hours later that would make them too old to answer."""
    life = await _started(home)
    life.drain()
    await life.write("hello")
    _reopen_after_restart(life.runner, "test")
    await life.answered("hello")
    await _settled(life)
    await _emptied()
    called_off = time.time()
    route = life.runner._session_key_for_source(_source())
    assert await life.runner._preserve_followup_across_restart(
        route, MessageEvent(text="q0", source=_source(), message_id="q0"), "q0")
    (path,) = _spooled()
    assert json.loads(path.read_text(encoding="utf-8"))["ts"] >= called_off
    await life.stop()


@pytest.mark.asyncio
async def test_a_chat_that_waits_for_its_platform_keeps_its_order(home):
    life = await _started(home)
    life.runner.config.platforms[Platform.SIGNAL] = PlatformConfig(enabled=True, gateway_restart_notification=False)
    for text, chat in (("a1", "a"), ("a2", "a"), ("b1", "b")):
        life.runner._queue_startup_restore_event(MessageEvent(text=text, message_id=text, source=SessionSource(
            platform=Platform.SIGNAL, chat_id=chat, chat_type="dm", user_id="u1")))
    heads = []
    find, back = life.runner._adapter_for_source, []

    def _down(source):
        if source.platform is not Platform.SIGNAL:
            return find(source)
        heads.append([e.text for e in life.runner._startup_restore_queue if e.source.chat_id == "a"])
        return SimpleNamespace(handle_message=lambda event: _note(back, event.text)) if len(heads) > 12 else None

    life.runner._adapter_for_source = _down
    life.runner._schedule_startup_restore_queue_drain()
    await async_wait_until(lambda: len(back) == 3, what="the platform that is back", timeout=30)
    assert [t for t in back if t[0] == "a"] == ["a1", "a2"]
    assert all(h == ["a1", "a2"] for h in heads[:12])
    await life.stop()


# ---- order, limits, files ----

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
async def test_what_was_queued_before_the_drain_is_answered_first(home, mode):
    old = await _started(home)
    old.runner._busy_input_mode = mode
    await old.busy()
    for text in ("q0", "q1"):
        event = MessageEvent(text=text, source=_source(), message_id=text)
        old.runner._queue_or_replace_pending_event(old.runner._session_key_for_source(_source()), event)
    old.drain()
    for text in ("b1", "b2"):
        await old.write_busy(text)
    assert len(_spooled()) == 2
    old.hold.set()
    await old.stop()
    assert [text for p in sorted(_spooled())
            if (text := json.loads(p.read_text(encoding="utf-8"))["text"]) != "long"] == ["q0", "q1", "b1", "b2"]
    new = await _started(home)
    await async_wait_until(lambda: [t for t in new.taken if t != "long"] == ["q0", "q1", "b1", "b2"], what="the replay in order")
    await new.stop()


@pytest.mark.asyncio
async def test_over_the_limit_the_person_gets_the_old_reply(home, monkeypatch):
    assert (rf.MAX_KEPT_PER_CHAT, rf.MAX_KEPT) == (32, 500)
    monkeypatch.setattr(rf, "MAX_KEPT_PER_CHAT", 2)
    monkeypatch.setattr(rf, "MAX_KEPT", 3)
    life = await _started(home)
    life.drain()
    for text in ("a1", "a2"):
        await life.write(text)
    assert life.sent == []
    await life.write("a3")
    assert len(life.sent) == 1 and NOT_ACCEPTING in life.sent[0]
    await life.write("b1", chat="702")
    assert len(life.sent) == 1
    await life.write("c1", chat="703")
    assert len(life.sent) == 2 and NOT_ACCEPTING in life.sent[1]
    assert len(_spooled()) == 3
    await life.stop()


@pytest.mark.asyncio
async def test_a_replay_that_the_next_drain_catches_keeps_its_place_at_the_limit(home, monkeypatch):
    monkeypatch.setattr(rf, "MAX_KEPT_PER_CHAT", 1)
    life = await _started(home)
    life.drain()
    await life.write("hello")
    (first,) = _spooled()
    await life.runner._load_restart_followups()
    await life.runner._drain_startup_restore_queue()
    await async_wait_until(lambda: not life.adapter._background_tasks, what="the intake")
    (second,) = _spooled()
    assert second != first and second.name[:20] == first.name[:20] and life.sent == []
    await life.stop()


def test_a_message_kept_again_does_not_count_against_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "MAX_KEPT_PER_CHAT", 1)
    chat = {"platform": "telegram", "chat_id": "1"}
    first = rf.spool_followup("k", "text", chat, home=tmp_path, kept=True)
    assert rf.spool_followup("k", "text", chat, home=tmp_path, kept=True) is None
    assert rf.spool_followup("k", "text", chat, home=tmp_path, kept=True, replaces=(str(first),)) is not None


@pytest.mark.platforms("posix")
def test_spool_files_are_private(tmp_path):
    path = rf.spool_followup("k", "text", {"platform": "telegram", "chat_id": "1"}, home=tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_set_aside_files_are_deleted_after_seven_days(tmp_path):
    """Those of messages stored without a word. The others stay for an operator, as with notices on."""
    now, chat = time.time(), {"platform": "telegram", "chat_id": "1"}
    spool, month = rf.spool_dir(tmp_path), now - 30 * 86400
    silent, told = (rf.spool_followup("k", "old", chat, home=tmp_path, now=month, kept=k) for k in (True, False))
    (spool / "x.kept-1.json").write_text("{half", encoding="utf-8")
    for path in (silent, told):
        os.utime(path, (month, month))
    assert rf.take_followups(tmp_path) == ([], 2)  # set aside now, whatever its age
    stale = told.with_suffix(".stale")
    assert {p.name for p in spool.iterdir()} == {silent.with_suffix(".stale").name, stale.name, "x.kept-1.bad"}
    (spool / "y.kept-1.json.tmp").write_text("", encoding="utf-8")
    assert rf.delete_old_set_aside(tmp_path, now=now + 6.9 * 86400) == 0
    waiting = rf.spool_followup("k", "waiting", chat, home=tmp_path, kept=True)
    assert rf.delete_old_set_aside(tmp_path, now=now + 7.1 * 86400) == 3
    assert set(spool.iterdir()) == {waiting, stale}


def test_one_batch_counts_its_own_messages_and_leaves_no_batch_file(home, monkeypatch):
    monkeypatch.setattr(rf, "MAX_KEPT_PER_CHAT", 2)
    call = {"session_key": "k", "text": "x", "source": _source().to_dict(), "kept": True}
    assert [p is not None for p in rf.spool_batch([call] * 3)] == [True, True, False]
    assert sorted(rf.spool_dir().iterdir()) == sorted(_spooled())


def test_a_finished_batch_goes_and_an_unreadable_one_is_set_aside(home):
    path = rf.spool_followup("k", "x", _source().to_dict(), kept=True)
    record = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    (path.parent / "1.batch").write_text(json.dumps({f"../{path.name}": record}), encoding="utf-8")
    outside = path.parent.parent / f"{path.name}.tmp"
    outside.write_text("not ours", encoding="utf-8")
    (path.parent / "2.batch").write_text("{half", encoding="utf-8")
    assert [r["text"] for r in rf.take_followups()[0]] == ["x"]
    assert {p.name for p in path.parent.iterdir()} == {path.name, "2.batch.bad"} and outside.exists()


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_renamed_is_still_answered_and_deleted(home, monkeypatch):
    def _refused(path, boot):
        raise PermissionError("rename")

    monkeypatch.setattr(rf, "mark_in_work", _refused)
    rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"}, kept=True)
    life = await _started(home)
    await life.answered("one")
    await _emptied()
    await life.stop()


@pytest.mark.asyncio
async def test_messages_of_one_instant_keep_their_order(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    monkeypatch.setattr("gateway.drain_notice.time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    for text in "abc":
        await life.write(text)
    stamps = [e._hermes_kept_ts for e in life.runner._startup_restore_queue]
    assert stamps == sorted(set(stamps)) and len(stamps) == 3
    monkeypatch.undo()
    await life.stop()


@pytest.mark.asyncio
async def test_a_waiting_message_that_is_stored_again_keeps_its_time(home):
    """By the drain or by the stop: a later message must not overtake it after the second restart."""
    path = rf.spool_followup("k", "one", _source().to_dict(), event={"message_id": "one"}, now=time.time() - 600)
    life = await _started(home)
    await life.answered("one")
    await _emptied()
    event = MessageEvent(text="one", source=_source(), message_id="one")
    mark_loaded(event, {"_spool_path": str(path), "ts": time.time() - 600})
    route = life.runner._session_key_for_source(_source())
    for keep in (False, True):
        assert life.runner._followup_to_spool(route, event, None, kept=keep)["now"] == event._hermes_kept_ts
    fresh = MessageEvent(text="new", source=_source(), message_id="new")
    assert time.time() - life.runner._followup_to_spool(route, fresh, None)["now"] < 60
    await life.stop()


@pytest.mark.asyncio
async def test_one_idle_look_between_two_turns_is_no_end(home, monkeypatch):
    life = await _handed_over(home, "queue", "one")
    life.record(life.turns[0], "done", row=False)
    looks = []

    def _busy(*args):
        looks.append(len(_spooled()))
        return len(looks) in (1, 3, 5)  # idle at looks 2, 4 and 6: never twice in a row before the 7th

    monkeypatch.setattr("gateway.drain_notice._chat_busy", _busy)
    await _emptied()
    assert looks[:7] == [1] * 7
    life.hold.set()
    await life.stop()


@pytest.mark.asyncio
async def test_the_hourly_housekeeping_deletes_old_set_aside_files(home):
    life = await _started(home)
    old = rf.spool_dir() / "x.kept-1.stale"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("{}", encoding="utf-8")
    os.utime(old, (time.time() - 8 * 86400,) * 2)
    life.runner._last_session_store_prune_ts = 0.0
    await life.runner._session_housekeeping()
    assert not old.exists()
    await life.stop()


@pytest.mark.parametrize("kept_silently", [False, True])
def test_a_folder_that_refuses_chmod_still_stores(tmp_path, monkeypatch, caplog, kept_silently):
    def _refused(self, mode, **kwargs):
        raise PermissionError("not the owner")

    monkeypatch.setattr(type(tmp_path), "chmod", _refused)
    assert rf.spool_followup("k", "text", {"platform": "telegram", "chat_id": "1"}, home=tmp_path, kept=kept_silently)
    assert "restart follow-up folder keeps its mode" in caplog.text


# ---- a message that is too old to answer ----

def _age(path, hours):
    record = json.loads(path.read_text(encoding="utf-8"))
    record["ts"] -= hours * 3600
    path.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.asyncio
async def test_a_message_too_old_to_answer_is_told_once_per_chat(home):
    old = await _started(home)
    old.drain()
    for text, chat in (("a1", "701"), ("a2", "701"), ("b1", "702")):
        await old.write(text, chat=chat)
    await old.stop()
    for path in _spooled():
        _age(path, 7)
    new = await _started(home)
    await async_wait_until(lambda: len(new.sent) == 2 and not _spooled(), what="the notices")
    await _settled(new)
    assert sorted(new.adapter.sent_calls)[0][:2] == ("701", MISSED) and new.sent == [MISSED, MISSED]
    assert MISSED == "I missed your message while restarting, please send it again"
    assert len(list(rf.spool_dir().glob("*.stale"))) == 3
    await new.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["notices-on", "bot", "internal"])
async def test_nobody_else_is_told(home, why):
    source = {**_source().to_dict()}
    rf.spool_followup("k", "old", source, now=time.time() - 7 * 3600,
                      event={"internal": True} if why == "internal" else None,
                      admission={"is_bot": True} if why == "bot" else None)
    life = await _started(home, notices=why == "notices-on")
    assert _spooled() == [] and len(list(rf.spool_dir().glob("*.stale"))) == 1
    assert not life.runner._startup_restore_queue and life.sent == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_notice_that_cannot_be_sent_is_tried_at_the_next_boot(home, monkeypatch):
    rf.spool_followup("k", "old", _source().to_dict(), now=time.time() - 7 * 3600)
    first = _Life(home, False)

    async def _refused(*args, **kwargs):
        return SendResult(success=False, error="nope")

    monkeypatch.setattr(first.adapter, "_send_with_retry", _refused)
    await first.start()
    await _settled(first)
    assert len(_spooled()) == 1
    await first.stop()
    second = await _started(home)
    await async_wait_until(lambda: second.sent == [MISSED], what="the notice")
    await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("days, told", [(6.9, True), (7.1, False)])
async def test_after_seven_days_nobody_is_told(home, days, told):
    rf.spool_followup("k", "old", _source().to_dict(), now=time.time() - days * 86400)
    life = await _started(home)
    await _settled(life)
    assert life.sent == ([MISSED] if told else []) and _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_each_thread_and_each_bot_tells_for_itself(home):
    """Telegram's private chat id is the same for every bot a person writes to."""
    life = await _started(home)
    old = time.time() - 7 * 3600
    for thread, profile in ((None, None), ("5", None), (None, "two"), (None, "two")):
        source = {**_source().to_dict(), "thread_id": thread, "profile": profile}
        path = rf.spool_followup("k", "old", source, now=old)
        event = MessageEvent(text="old", source=SessionSource.from_dict(source))
        event._followup_files = (str(path),)
        await tell_missed(life.runner, life.adapter, event)
    assert life.sent == [MISSED] * 3 and _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_missed_message_does_not_hold_back_the_chats_own_resume(home):
    """The resume of a cut turn gives way to a waiting person's message; nobody waits for a turn on this one."""
    life = await _started(home)
    rf.spool_followup("k", "old", _source().to_dict(), now=time.time() - 7 * 3600)
    life.runner._startup_restore_in_progress = True
    await life.runner._load_restart_followups()
    (event,) = life.runner._startup_restore_queue
    assert event.internal
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("served", [False, True])
async def test_a_served_profiles_missed_message_follows_its_own_setting(home, served):
    """The spool is read before the served profiles are: launch profile on, served one off, and the reverse."""
    life = _Life(home, not served)
    life.runner.config.multiplex_profiles = True
    rf.spool_followup("agent:other:telegram:dm:701", "old", {**_source().to_dict(), "profile": "other"},
                      now=time.time() - 7 * 3600)
    records, stale = await load_kept(life.runner)
    assert [r["text"] for r in records] == ["old"] and stale == 1
    entry = PlatformConfig(enabled=True, token="t", gateway_restart_notification=served)
    life.runner._profile_configs = {"other": SimpleNamespace(platforms={Platform.TELEGRAM: entry})}
    event = MessageEvent(text="old", source=SessionSource.from_dict(records[0]["source"]))
    mark_loaded(event, records[0])
    queue = [event]
    await drop_unwanted_notices(life.runner, queue)
    assert queue == ([] if served else [event])
    assert len(list(rf.spool_dir().glob("*.stale"))) == served


# ---- what the notice and the carry leave alone ----

@pytest.mark.asyncio
@pytest.mark.parametrize("notices, planned, posts", [(False, True, False), (False, False, True), (True, True, True)])
async def test_the_restarted_line(home, notices, planned, posts):
    from gateway.fork_ext.unclean_restart_notice import PriorLifeVerdict
    life = _Life(home, notices)
    life.runner._prior_life_verdict = lambda: PriorLifeVerdict(
        unclean=True, boot_id="b", planned=planned, planned_by="ops", ended_at="2026-12-30T08:42:00+00:00")
    life.runner._unclean_restart_home = home
    turns = []
    life.adapter.handle_message = lambda event: _note(turns, "resumed")
    event = MessageEvent(text="", source=_source(), internal=True)
    await life.runner._run_startup_resume_event(life.adapter, event, "k", "restart_interrupted")
    assert turns == ["resumed"]  # with or without the line
    assert ["Restarted" in s for s in life.sent] == ([True] if posts else [])


@pytest.mark.asyncio
async def test_carry_leaves_internal_turns_and_admitted_rows_to_the_caller(home):
    from gateway.session_ingress import executing_admission
    life = await _started(home)
    life.drain()
    assert await carry_silently(life.runner, MessageEvent(text="wake", source=_source(), internal=True), "k") is False
    token = executing_admission.set(True)
    try:
        assert await carry_silently(life.runner, MessageEvent(text="row", source=_source()), "k") is False
    finally:
        executing_admission.reset(token)
    assert _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_the_runners_own_busy_path_keeps_the_message(home):
    life = await _started(home)
    await life.busy()
    life.drain()
    event = MessageEvent(text="hello", source=_source(), message_id="hello")
    route = life.runner._session_key_for_source(_source())
    _past_setup(life, route)
    assert await life.runner._hm_handle_running_session_message(event, _source(), route) is None
    assert len(_spooled()) == 1
    life.hold.set()
    await life.stop()


@pytest.mark.parametrize("launch, served", [(True, False), (False, True)])
def test_a_served_profiles_own_setting_wins(home, launch, served):
    runner = _Life(home, launch).runner
    entry = PlatformConfig(enabled=True, token="t", gateway_restart_notification=served)
    runner._profile_configs = {"other": SimpleNamespace(platforms={Platform.TELEGRAM: entry})}
    source = _source()
    assert restart_notices_off(runner, source) is not launch
    source.profile = "other"
    assert restart_notices_off(runner, source) is not served


async def _failed_turn(home, monkeypatch, notice_error):
    """A stored message whose turn raises; *notice_error*: the platform does not take the error notice."""
    old = await _started(home)
    old.drain()
    await old.write("one")
    await old.stop()
    life = _Life(home, False)

    async def _raise(event, source, quick_key, run_generation):
        life.turns.append(event)
        raise RuntimeError("no network")

    send = life.adapter.send

    async def _send(*args, **kwargs):
        if notice_error is None:
            return await send(*args, **kwargs)
        if isinstance(notice_error, Exception):
            raise notice_error
        return notice_error

    life.runner._handle_message_with_agent = _raise
    monkeypatch.setattr(life.adapter, "send", _send)
    await life.start()
    await async_wait_until(lambda: life.turns and not kept(life.runner).in_work, what="the end of the failed turn")
    return life


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("no network"), SendResult(success=False, error="no network")],
                         ids=["raises", "refused"])
async def test_a_failed_turn_nobody_was_told_of_is_offered_again(home, monkeypatch, error):
    life = await _failed_turn(home, monkeypatch, error)
    assert len(_spooled()) == 1 and life.sent == []
    await life.runner._load_restart_followups()
    assert not life.runner._startup_restore_queue  # by the next process, not in a loop by this one
    await life.stop()
    after = await _started(home)
    await after.answered("one")
    await _emptied()
    await after.stop()


@pytest.mark.asyncio
async def test_a_failed_turn_its_sender_was_told_of_is_done(home, monkeypatch):
    life = await _failed_turn(home, monkeypatch, None)
    assert len(life.sent) == 1
    await _emptied()
    await life.stop()


@pytest.mark.asyncio
async def test_a_load_during_the_hand_over_does_not_queue_the_message_twice(home, monkeypatch):
    old = await _started(home)
    old.drain()
    await old.write("one")
    await old.stop()
    life = _Life(home, False)
    mark, renamed, go = rf.mark_in_work, threading.Event(), threading.Event()

    def _slow(path, boot):
        marked = mark(path, boot)
        renamed.set()
        assert go.wait(30)
        return marked

    monkeypatch.setattr(rf, "mark_in_work", _slow)
    await life.start()
    await async_wait_until(renamed.is_set, what="the rename")
    load = asyncio.create_task(load_kept(life.runner))
    await asyncio.sleep(0.3)  # health: allow HX013 -- time for the load to read the folder, if nothing holds it
    go.set()
    records, _stale = await load
    assert records == []
    await life.answered("one")
    await _settled(life)
    await life.stop()
