"""``gateway.update_files``: what a platform handed over is on disk until it is answered, refused or stored elsewhere.

``GatewayRunner`` lives over one home, as in ``test_silent_restart_replies``; a new life without ``stop()`` is a kill."""

import asyncio
import contextlib
import json
import os
import time
from types import SimpleNamespace

import pytest

from gateway.drain_notice import SETTLE_POLL_S, _InWork, hand_over, kept, nobody_was_told
from gateway.fork_ext import restart_followups as rf
from gateway.inbound_record import mark_merged
from gateway.platforms.base import MessageEvent
from gateway.update_files import UpdateFiles, answered_meanwhile, offered_again
from tests.gateway.test_silent_restart_replies import _Life, _source, _spooled, home as _home
from tests.waiting import async_wait_until

home = _home  # the fixture, under its own name
BOT = 7


class _Kept(_Life):
    """A life whose adapter keeps its updates, as the Telegram adapter does."""

    def __init__(self, home, notices=True, bot=BOT):
        super().__init__(home, notices)
        self.home, self.buffered = home, set()
        self.files = UpdateFiles(self.runner, self.adapter, home, bot, lambda: (self.buffered, False))
        take = self.adapter.handle_message

        async def _handing_over(event):
            async with self.files.handing_over(event):
                await take(event)

        self.adapter.handle_message = _handing_over

    async def fetch(self, *texts, first=1):
        """getUpdates brought these."""
        await self.files.store([{"update_id": first + n, "text": text} for n, text in enumerate(texts)])

    def event(self, update_id, text):
        event = MessageEvent(text=text, source=_source(), message_id=text)
        self.files.attach(event, update_id)
        return event

    async def dispatch(self, update_id, text):
        self.files.dispatching(update_id)
        event = self.event(update_id, text)
        await self.adapter.handle_message(event)
        return event

    async def receive(self, update_id, text):
        await self.fetch(text, first=update_id)
        return await self.dispatch(update_id, text)

    async def take_leftovers(self):
        """What the adapter does before its first poll; returns the texts it dispatched."""
        out = []
        for work, update, late in await self.files.leftovers():
            _work, leftover = self.files.dispatching(update["update_id"])
            event = self.event(update["update_id"], update["text"])
            if late:
                await self.files.too_late(work, event)
            elif leftover and await self.files.answered(work, event):
                await self.files.done(work)
            else:
                out.append(update["text"])
                await self.adapter.handle_message(event)
        return out


def _on_disk(home):
    texts = []
    for path in sorted((home / "gateway/unanswered_updates").glob("*.json")):
        with contextlib.suppress(FileNotFoundError):  # deleted since
            texts.append(json.loads(path.read_text())["text"])
    return texts


async def _life(home, notices=True, **kw):
    life = _Kept(home, notices, **kw)
    await life.start()
    return life


async def _looked(times=4):
    """The sweep has looked this often."""
    await asyncio.sleep(SETTLE_POLL_S * times)  # health: allow HX013 -- nothing happens: there is no event to wait for


async def _gone(home):
    await async_wait_until(lambda: not _on_disk(home), what="the deletion of what was answered")


@pytest.mark.asyncio
async def test_a_message_is_on_disk_from_the_fetch_until_its_answer(home):
    life = await _life(home)
    await life.fetch("long", "b")
    assert _on_disk(home) == ["long", "b"]
    assert all(os.stat(p).st_mode & 0o77 == 0 for p in ((home / "gateway/unanswered_updates"), *(home / "gateway/unanswered_updates").iterdir()))
    await life.dispatch(1, "long")
    await _looked()
    assert _on_disk(home) == ["long", "b"]  # one is worked on, the other is still in the library's queue
    life.hold.set()
    await life.dispatch(2, "b")
    await life.answered("b")
    await _gone(home)
    await life.stop()


@pytest.mark.asyncio
async def test_a_kill_loses_no_message_and_repeats_no_answer(home):
    first = await _life(home)
    await first.receive(1, "done")
    await first.answered("done")
    first.record(first.turns[0], "answer to done")
    await _gone(home)
    await first.receive(2, "long")
    await first.receive(3, "waits")
    await first.fetch("fetched", first=4)
    # The file of a finished answer that the process had no time to delete.
    await first.fetch("done", first=1)
    second = await _life(home)
    assert await second.take_leftovers() == ["long", "waits", "fetched"]
    assert all(e._maybe_answered for e in second.turns)
    second.hold.set()
    await second.answered("fetched")
    await _gone(home)
    assert "answer to done" not in second.sent
    await second.stop()


@pytest.mark.asyncio
async def test_a_copy_from_telegram_is_not_written_beside_the_first(home):
    life = await _life(home)
    await life.fetch("a")
    await life.fetch("a")
    assert _on_disk(home) == ["a"]
    second = await _life(home)
    await second.files.leftovers()
    await second.fetch("a")
    assert _on_disk(home) == ["a"]
    assert second.files.dispatching(1)[1] is True and second.files.dispatching(1)[1] is False  # one of the two is new


@pytest.mark.asyncio
async def test_two_bots_of_one_home_keep_apart(home):
    life = await _life(home)
    other = UpdateFiles(life.runner, life.adapter, home, 8, lambda: (set(), False))
    await life.fetch("mine")
    await other.store([{"update_id": 1, "text": "theirs"}])
    second = await _life(home, bot=8)
    assert [u["text"] for _w, u, _late in await second.files.leftovers()] == ["theirs"]


@pytest.mark.asyncio
async def test_what_never_became_a_message_goes(home):
    life = await _life(home)
    await life.fetch("a reaction")
    life.files.dispatching(1)
    await _gone(home)


@pytest.mark.asyncio
async def test_a_buffered_message_stays(home):
    life = await _life(home)
    await life.fetch("half an album")
    work, _ = life.files.dispatching(1)
    life.buffered.add(work.path)
    await _looked()
    assert _on_disk(home) == ["half an album"]
    life.buffered.clear()
    await _gone(home)


@pytest.mark.asyncio
async def test_a_failed_preparation_is_left_to_the_next_process(home):
    life = await _life(home)
    await life.fetch("no download")
    life.files.dispatching(1)
    life.files.failed(1)
    await life.fetch("b", first=2)  # keeps the sweep going
    life.files.dispatching(2)
    await async_wait_until(lambda: _on_disk(home) == ["no download"], what="the other file's deletion")
    assert await life.files.leftovers() == []  # a reconnect does not try it in a loop
    assert await (await _life(home)).take_leftovers() == ["no download"]


@pytest.mark.asyncio
async def test_a_failed_turn_nobody_was_told_about_is_left_to_the_next_process(home):
    life = await _life(home)
    event = await life.receive(1, "long")
    nobody_was_told(life.runner, event)
    life.hold.set()
    await async_wait_until(lambda: not life.adapter._background_tasks, what="the end of the turn")
    await _looked()
    assert _on_disk(home) == ["long"]


@pytest.mark.asyncio
async def test_a_disk_that_refuses_does_not_stop_the_messages(home, monkeypatch, caplog):
    life = await _life(home)
    monkeypatch.setattr(rf, "_write", lambda *a: None)
    await life.receive(1, "hello")
    await life.answered("hello")
    assert "PHASE=update_not_kept count=1" in caplog.text and not kept(life.runner).updates
    await life.stop()


@pytest.mark.asyncio
async def test_a_joined_message_answers_for_every_update_it_holds(home):
    first = await _life(home)
    await first.fetch("one", "two")
    head, tail = first.event(1, "one"), first.event(2, "two")
    mark_merged(head, tail)
    assert len(head._update_files) == 2
    first.record(head, "answer")
    second = await _life(home)
    assert await second.take_leftovers() == []  # the row names both, though it has only the first one's message id
    assert _on_disk(home) == []


@pytest.mark.asyncio
async def test_an_edit_is_not_answered_by_the_answer_to_its_message(home):
    first = await _life(home)
    first.record(MessageEvent(text="hello", source=_source(), message_id="hello"), "answer")
    await first.fetch("hello")
    second = await _life(home)
    (work, _update, _late), = await second.files.leftovers()
    edit = second.event(1, "hello")
    assert await second.files.answered(work, edit)
    edit.edit_revision = "u1"
    assert not await second.files.answered(work, edit)


@pytest.mark.asyncio
async def test_the_resume_that_answered_first_wins(home):
    first = await _life(home)
    event = await first.receive(1, "long")
    second = await _life(home)
    (_work, _update, _late), = await second.files.leftovers()
    again = second.event(1, "long")
    assert offered_again(again) and not answered_meanwhile(second.runner, again)
    second.record(event, "answer of the resumed turn", row=False)
    assert answered_meanwhile(second.runner, again)
    assert second.runner._is_telegram_boot_redelivered_duplicate(again, None) is True


async def _joined_leftovers(home):
    """A process died with "long" in work and "tail" fetched; the next one joined the two before their turn."""
    first = await _life(home)
    await first.fetch("long", "tail")
    second = await _life(home)
    for _work, update, _late in await second.files.leftovers():
        second.files.dispatching(update["update_id"])
    head, tail = second.event(1, "long"), second.event(2, "tail")
    mark_merged(head, tail)
    return second, head, tail


@pytest.mark.asyncio
@pytest.mark.parametrize("names_its_update", [False, True])
async def test_an_answer_to_the_head_is_none_to_the_message_joined_to_it(home, names_its_update):
    life, joined, tail = await _joined_leftovers(home)
    assert offered_again(joined) and not answered_meanwhile(life.runner, joined)
    head = MessageEvent(text="long", source=_source(), message_id="long")
    if names_its_update:  # the row of a turn that the dead process began
        head._update_files = joined._update_files[:1]
    life.record(head, "answer of the resumed turn")
    assert not answered_meanwhile(life.runner, joined)
    assert life.runner._is_telegram_boot_redelivered_duplicate(joined, None) is False
    life.record(MessageEvent(text="tail", source=_source(), message_id="tail"), "answer to tail")
    assert answered_meanwhile(life.runner, joined)  # each by its own message id


@pytest.mark.asyncio
async def test_the_id_row_of_a_joined_message_is_no_sign_that_the_model_got_it(home):
    """``_persist_telegram_aggregate_constituents`` stores it before the turn's own row; a kill comes between them."""
    from persistence.conversation.messages import NewMessage
    life = await _life(home)
    await life.fetch("a", "b")
    store = life.runner.session_store
    session_id = store.get_or_create_session(_source()).session_id
    store._persistence_for_session_id(session_id).messages.append(
        session_id, NewMessage(role="user", content="", platform_message_id="b", observed=True))

    second = await _life(home)
    assert await second.take_leftovers() == ["a", "b"]
    second.hold.set()
    await second.answered("b")
    await second.stop()


@pytest.mark.asyncio
async def test_a_shutdown_keeps_the_file_of_what_was_joined_to_an_answered_message(home):
    life, joined, _tail = await _joined_leftovers(home)
    life.held.add("long")
    life.record = lambda *a, **kw: None  # the turn of the joined message is cut before it wrote anything
    await life.adapter.handle_message(joined)
    await async_wait_until(lambda: life.turns, what="the running turn")
    _Kept.record(life, MessageEvent(text="long", source=_source(), message_id="long"), "answer of the resumed turn")
    life.drain()
    for lane in (life.adapter._active_sessions, life.adapter._session_tasks, life.adapter._pending_messages):
        lane.clear()
    life.runner._running_agents.clear()
    await async_wait_until(lambda: "long" not in _on_disk(home), what="the deletion of the answered one")
    await _looked()
    assert _on_disk(home) == ["tail"]


# ---- a restart that was planned ----

@pytest.mark.asyncio
async def test_a_refused_message_is_not_answered_after_the_restart(home):
    life = await _life(home, notices=True)
    life.drain()
    await life.receive(1, "hello")
    await async_wait_until(lambda: life.sent and not life.adapter._background_tasks, what="the refusal")
    assert "not accepting" in life.sent[0] and _on_disk(home) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle-chat", "busy-chat"])
async def test_a_refusal_the_chat_did_not_get_leaves_the_file(home, monkeypatch, busy):
    """A process killed while it sends the notice: the message must not be gone without a word."""
    life = await _life(home, notices=True)
    if busy:
        await life.receive(1, "long")
        await async_wait_until(lambda: life.turns, what="the running turn")
        monkeypatch.setattr("gateway.run_busy.queues_in_drain", lambda *a: False)
    sending, reached = asyncio.Event(), asyncio.Event()
    send = life.adapter._send_with_retry

    async def _slow(*args, **kw):
        reached.set()
        await sending.wait()
        return await send(*args, **kw)

    monkeypatch.setattr(life.adapter, "_send_with_retry", _slow)
    life.drain()
    receiving = asyncio.create_task(life.receive(2, "hello"))
    await asyncio.wait_for(reached.wait(), 30)
    await _looked()
    assert "hello" in _on_disk(home)
    sending.set()
    await receiving
    await async_wait_until(lambda: "hello" not in _on_disk(home), what="the deletion after the notice")
    life.hold.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("told", ["queued", "refused", "a bot is told nothing"])
async def test_only_a_refusal_the_chat_got_counts_as_a_reply(home, monkeypatch, told):
    """A replayed message that is told "queued" still waits for its turn: its file must outlive this process."""
    life = await _life(home, notices=True)
    life.drain()
    event = MessageEvent(text="hello", source=_source(), message_id="hello")
    work = kept(life.runner).in_work["stored"] = _InWork(event, life.adapter, set())
    event._followup_files = ("stored",)
    event.source.is_bot = told == "a bot is told nothing"
    monkeypatch.setattr("gateway.run_busy.queues_in_drain", lambda *a: told == "queued")
    await life.runner._send_busy_drain_notice(event, life.runner._session_key_for_source(event.source), "queue")
    assert len(life.sent) == (0 if event.source.is_bot else 1)
    assert work.replied is (told == "refused")
    kept(life.runner).in_work.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("killed", [False, True], ids=["stored", "killed-between-the-writes"])
async def test_a_message_the_spool_took_over_is_answered_once(home, killed):
    first = await _life(home, notices=False)
    first.drain()
    await first.receive(1, "hello")
    await async_wait_until(lambda: _spooled() and not _on_disk(home), what="the spool has it")
    if killed:
        kept(first.runner).updates.clear()
        name = json.loads(rf.spool_dir(home).joinpath(sorted(os.listdir(rf.spool_dir(home)))[0]).read_text())["updates"][0]
        (home / "gateway/unanswered_updates" / f"{name}.json").write_text(json.dumps({"update_id": 1, "text": "hello"}))
    second = await _life(home, notices=False)
    assert await second.take_leftovers() == [] and _on_disk(home) == []
    await second.answered("hello")
    assert second.sent == ["answer to hello"]
    await second.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("notices", [True, False])
async def test_a_message_the_shutdown_stored_survives_a_kill_of_the_next_process(home, notices):
    """With notices on the spool deletes a file as soon as the adapter has the message: not one that was on disk
    before the shutdown stored it."""
    first = await _life(home, notices)
    await first.receive(1, "hello")
    event = first.event(1, "hello")
    event._maybe_answered = False
    route = first.runner._session_key_for_source(event.source)
    assert await first.runner._preserve_followup_across_restart(route, event, None)
    assert _spooled() and not _on_disk(home)
    second = _Kept(home, notices)
    second.held.add("hello")
    second.unanswered.add("hello")
    second.record = lambda *a, **kw: None  # killed before its turn wrote anything
    await second.start()
    await async_wait_until(lambda: second.turns, what="the hand-over")
    await _looked()
    assert _spooled(), "in memory only"
    third = await _life(home, notices)
    await third.answered("hello")
    await async_wait_until(lambda: not _spooled(), what="the deletion of the answered message")
    await third.stop()


@pytest.mark.asyncio
async def test_a_kill_between_the_second_store_and_the_deletion_of_the_first_answers_once(home, monkeypatch):
    first = await _life(home, notices=False)
    first.drain()
    await first.receive(1, "hello")
    await async_wait_until(_spooled, what="the first store")
    second = await _life(home, notices=False)
    await async_wait_until(lambda: second.turns, what="its turn")
    monkeypatch.setattr(rf, "acknowledge_followup", lambda path: True)  # killed before it could
    route = second.runner._session_key_for_source(_source())
    again = second.turns[0]
    if not again._followup_files:
        pytest.fail("the message no longer names its file")
    await second.runner._preserve_followup_across_restart(route, again, None)
    monkeypatch.undo()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    assert len(_spooled()) == 2
    third = await _life(home, notices=False)
    await third.answered("hello")
    await async_wait_until(lambda: not _spooled(), what="both files gone")
    assert len(third.turns) == 1
    await third.stop()


@pytest.mark.asyncio
async def test_the_shutdown_that_empties_the_queues_is_no_answer(home):
    life = await _life(home)
    await life.receive(1, "long")
    await async_wait_until(lambda: life.turns, what="the running turn")
    life.drain()
    for lane in (life.adapter._active_sessions, life.adapter._session_tasks, life.adapter._pending_messages):
        lane.clear()
    life.runner._running_agents.clear()
    await _looked()
    assert _on_disk(home) == ["long"]


@pytest.mark.asyncio
async def test_a_possible_answer_to_an_open_question_is_not_replayed(home, monkeypatch):
    life = await _life(home)
    monkeypatch.setattr("gateway.drain_notice._may_answer_a_prompt", lambda route: True)
    await life.receive(1, "long")
    assert _on_disk(home) == []
    life.hold.set()


@pytest.mark.asyncio
async def test_a_missed_message_that_was_no_update_goes_to_the_adapter_where_notices_are_on(home):
    """As without the switch: only a chat with restart notices off, or an update's message, gets ``MISSED``."""
    life = await _life(home, notices=True)
    event = MessageEvent(text="hello", source=_source(), message_id="hello")
    event._hermes_missed, event._followup_files = True, (str(home / "gone.json"),)
    await hand_over(life.runner, life.adapter, event)
    await life.answered("hello")
    assert life.sent == ["answer to hello"]


# ---- limits ----

@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["too old", "killed every process"])
@pytest.mark.parametrize("notices", [True, False])
async def test_a_message_is_given_up(home, why, notices):
    life = await _life(home)
    await life.fetch("hello")
    if why == "too old":
        path, = (home / "gateway/unanswered_updates").iterdir()
        old = int((time.time() - rf.MAX_REPLAY_AGE_S - 60) * 1e6)
        path.rename(path.with_name(f"{old:020d}-{path.name.split('-', 1)[1]}"))
    else:
        for _ in range(rf.MAX_OFFERS):
            life = await _life(home, notices)
            life.held.add("hello")
            assert await life.take_leftovers() == ["hello"]
    last = await _life(home, notices)
    assert await last.take_leftovers() == []
    await async_wait_until(lambda: last.sent, what="the notice")
    await async_wait_until(lambda: not _on_disk(home), what="set aside")
    assert len(last.sent) == 1 and "send it again" in last.sent[0]
    aside, = (home / "gateway/unanswered_updates").glob("*.stale")
    os.utime(aside, (0, time.time() - rf.SET_ASIDE_KEEP_S - 60))
    await last.files.leftovers()
    assert not aside.exists()


@pytest.mark.asyncio
async def test_an_unreadable_file_does_not_hold_back_the_others(home):
    life = await _life(home)
    await life.fetch("a", "b")
    first, _second = sorted((home / "gateway/unanswered_updates").iterdir())
    first.write_text("{")
    second = await _life(home)
    assert await second.take_leftovers() == ["b"]
    assert list((home / "gateway/unanswered_updates").glob("*.bad"))


def test_an_event_without_a_gateway_file_is_untouched():
    event = SimpleNamespace(_maybe_answered=True)
    assert not offered_again(event)
