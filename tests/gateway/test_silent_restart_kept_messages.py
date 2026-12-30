"""What a gateway keeps without a word (``gateway_restart_notification: false``) is safely stored, bounded,
answered in order and as soon as work is accepted again; whatever it cannot keep gets the old reply.

Two real ``GatewayRunner`` lives over one home, as in ``test_silent_restart_replies``."""

import asyncio
import json
import os
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.drain_notice import (
    MISSED, SETTLE_POLL_S, carry_silently, drop_unwanted_notices, kept, load_kept, mark_loaded, replay_carried, restart_notices_off, tell_missed)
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
@pytest.mark.parametrize("offered_again", [False, True])
async def test_the_telegram_redelivery_check_lets_a_message_offered_again_pass(monkeypatch, tmp_path, offered_again):
    """A failed turn leaves its row behind, which that check reads as an answer."""
    from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot
    first = GatewayBoot(monkeypatch, tmp_path)
    await first.deliver("pay it", message_id="500", update_id=1000)
    assert first.runner._tg_redelivery_hwm.maybe_checkpoint(force=True)
    second = GatewayBoot(monkeypatch, tmp_path)
    event = MessageEvent(text="pay it", message_id="500", platform_update_id=1000, source=SessionSource(
        platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1"))
    event._maybe_answered = offered_again
    await second.adapter.handle_message(event)
    await async_wait_until(lambda: not [t for t in second.adapter._session_tasks.values() if not t.done()], what="the turn")
    assert len(second.turns) == offered_again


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
async def test_a_held_item_does_not_name_its_deleted_file(home):
    rf.spool_followup("agent:main:telegram:dm:701", "held", _source().to_dict(), reason="queue_held")
    life = await _started(home)
    (event,) = life.runner._session_state("agent:main:telegram:dm:701").conversation.held_queue
    assert event.text == "held" and event._followup_files == () and _spooled() == []
    await life.stop()


def test_a_message_that_kills_every_process_is_given_up(tmp_path):
    path = str(rf.spool_followup("k", "text", {"platform": "telegram", "chat_id": "1"}, home=tmp_path))
    for n in range(rf.MAX_OFFERS):
        (record,), stale = rf.take_followups(tmp_path)
        assert (record["_offered"], stale) == (n, 0)
        path = rf.mark_in_work(path, f"{n:08x}")
        assert rf.mark_in_work(path, f"{n:08x}") == path  # once per process
    assert rf.take_followups(tmp_path) == ([], 1)


@pytest.mark.asyncio
async def test_a_stored_restart_command_ends_one_process_only(home, monkeypatch):
    """Its file goes at the hand-over: the process it ends would not live to see its chat idle."""
    monkeypatch.setattr("gateway.drain_notice.SETTLE_POLL_S", 3600)
    path = rf.spool_followup("k", "/restart", _source().to_dict(), kept=True)
    life = _Life(home, False)
    life.adapter.handle_message = lambda event: _note(life.taken, event.text)
    await life.start()
    await async_wait_until(lambda: life.taken == ["/restart"] and not _spooled(), what="the command")
    assert not path.exists()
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
    monkeypatch.setattr(life.runner, "_load_restart_followups", lambda: _note(loads, "load"))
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
    now = time.time()
    spool = rf.spool_dir(tmp_path)
    fresh = rf.spool_followup("k", "old", {"platform": "telegram", "chat_id": "1"}, home=tmp_path, now=now - 30 * 86400)
    os.utime(fresh, (now - 30 * 86400,) * 2)
    (spool / "x.json").write_text("{half", encoding="utf-8")
    assert rf.take_followups(tmp_path) == ([], 1)  # set aside now, whatever its age
    names = {p.name for p in spool.iterdir()}
    assert names == {fresh.with_suffix(".stale").name, "x.bad"}
    (spool / "y.json.tmp").write_text("", encoding="utf-8")
    assert rf.delete_old_set_aside(tmp_path, now=now + 6.9 * 86400) == 0
    kept = rf.spool_followup("k", "waiting", {"platform": "telegram", "chat_id": "1"}, home=tmp_path)
    assert rf.delete_old_set_aside(tmp_path, now=now + 7.1 * 86400) == 3
    assert list(spool.iterdir()) == [kept]


@pytest.mark.asyncio
async def test_the_hourly_housekeeping_deletes_old_set_aside_files(home):
    life = await _started(home)
    old = rf.spool_dir() / "x.stale"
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
