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
from gateway.drain_notice import MISSED, carry_silently, restart_notices_off
from gateway.fork_ext import restart_followups as rf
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
    await async_wait_until(lambda: not life.runner._startup_restore_queue and not life.adapter._background_tasks,
                           what="the replay")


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
    assert _spooled() == []
    await second.stop()


@pytest.mark.asyncio
async def test_a_slow_disk_in_the_start_neither_speaks_nor_reorders(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    store, disk = rf.spool_followup, threading.Event()

    def _slow(*args, **kwargs):
        assert disk.wait(30)
        return store(*args, **kwargs)

    monkeypatch.setattr(rf, "spool_followup", _slow)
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
    real = life.runner._preserve_followup_across_restart

    async def _slow(*args, **kwargs):
        life.runner._startup_restore_in_progress = False
        life.runner._schedule_startup_restore_queue_drain()
        await _yield()
        return await real(*args, **kwargs)

    monkeypatch.setattr(life.runner, "_preserve_followup_across_restart", _slow)
    await life.write("hello")
    await life.answered("hello")
    await _settled(life)
    assert life.sent == ["answer to hello"] and _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_start_message_that_cannot_be_stored_is_told(home, monkeypatch):
    life = await _started(home)
    life.runner._startup_restore_in_progress = True
    monkeypatch.setattr(rf, "spool_followup", lambda *a, **k: None)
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
    assert life.sent == ["answer to hello"] and _spooled() == []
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
    assert _answers(life) == ["answer to one", "answer to two"] and _spooled() == []
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("operator_drain", [False, True])
async def test_called_off_during_the_store_answers(home, monkeypatch, operator_drain):
    life = await _started(home)
    real = life.runner._preserve_followup_across_restart

    async def _slow(*args, **kwargs):
        stored = await real(*args, **kwargs)
        life.runner._external_drain_active = operator_drain
        _reopen_after_restart(life.runner, "test")
        return stored

    monkeypatch.setattr(life.runner, "_preserve_followup_across_restart", _slow)
    life.drain()
    await life.write("hello")
    if operator_drain:
        await _yield()
        assert life.sent == [] and len(_spooled()) == 1
        life.runner._exit_external_drain()
    await life.answered("hello")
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
    assert rf.spool_followup("k", "text", chat, home=tmp_path, kept=True, replaces=str(first)) is not None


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
