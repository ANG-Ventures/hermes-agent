"""Held /queue items survive a gateway restart as HELD, never as a turn (spec 2026-10-12 D22/I13).

Drives the real shutdown sweep (``_spool_adapter_pending_for_restart``) and the real boot loader
(``_load_restart_followups``) through the real restart-follow-up spool on disk.
"""

import importlib
import os
import time
from types import SimpleNamespace

import pytest

from gateway import drain_notice, queue_mgmt
from gateway.config import Platform, PlatformConfig
from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import (
    BasePlatformAdapter, MessageEvent, MessageType, SendResult, merge_pending_message_event)
from gateway.session import SessionSource
from gateway.update_files import UpdateFiles
from tests.gateway.test_queue_verbs_durable import chat, decisions  # noqa: F401
from tests.waiting import async_wait_until

KEY = "agent:main:telegram:dm:99"


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        return SendResult(success=True, message_id="m1")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


def _source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="99", chat_type="dm")


def _runner():
    gateway_run = importlib.import_module("gateway.run")
    runner = object.__new__(gateway_run.GatewayRunner)
    adapter = _Adapter()
    runner.adapters = {adapter.platform: adapter}
    runner._running_agents = {}
    runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False)
    runner._restore_queue = []
    runner._queue_startup_restore_event = lambda ev: runner._restore_queue.append(ev)
    runner._status_action_label = lambda: "restart"
    runner.session_store = SimpleNamespace(lookup_by_session_key=lambda key: None)  # no transcript row of anything
    return runner, adapter


def _ev(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source())


@pytest.mark.asyncio
async def test_held_queue_spool_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_state(KEY).conversation.held_queue.extend([_ev("a"), _ev("b")])
    adapter._pending_messages[KEY] = _ev("active-1")

    spooled = await before._spool_adapter_pending_for_restart()
    assert spooled == 3
    assert list(before._session_state(KEY).conversation.held_queue) == []      # removed once spooled
    files = sorted(rf.spool_dir().glob("*.json"))
    assert len(files) == 3

    after, _ = _runner()                                                         # the next process
    await after._load_restart_followups()
    assert [e.text for e in after._session_state(KEY).conversation.held_queue] == ["a", "b"]
    assert [e.text for e in after._restore_queue] == ["active-1"]                # replays as a turn
    assert len(sorted(rf.spool_dir().glob("*.json"))) == 3, "a hard kill from here on loses nothing either"


@pytest.mark.asyncio
async def test_held_records_are_never_stale(tmp_path, monkeypatch):
    """Downtime beyond MAX_REPLAY_AGE_S must not strand a held item as *.stale."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, _ = _runner()
    before._session_state(KEY).conversation.held_queue.append(_ev("old"))
    await before._spool_adapter_pending_for_restart()
    later = time.time() + rf.MAX_REPLAY_AGE_S + 3600
    records, stale = rf.take_followups(now=later)
    assert stale == 0 and [r["text"] for r in records] == ["old"]


@pytest.mark.asyncio
async def test_held_items_spool_before_drain_survive_forced_exit(tmp_path, monkeypatch):
    """The shutdown watchdog can os._exit a wedged drain before the late sweep runs. Held items
    must already be on disk once the teardown's notify phase is done (2026-10-26 03:11: a /stop-held
    voice note was missed by the spool and re-injected by restart backfill as a new turn)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, _ = _runner()
    before._session_state(KEY).conversation.held_queue.extend([_ev("voice"), _ev("link")])

    async def _noop(*a, **k):
        return None

    before._restart_requested = True
    before._cancel_secondary_profile_reconnect_tasks = _noop
    before._notify_active_sessions_of_shutdown = _noop
    before._cancel_pending_boot_resumes_for_shutdown = _noop
    before._mark_api_runs_shutdown_requested = lambda: None
    before._clear_plugin_message_injector = lambda: None
    ctx = SimpleNamespace(elapsed=lambda: 0.0, started_at=None)
    await before._stop_begin_teardown(ctx)
    # Simulated forced exit: nothing after _stop_begin_teardown runs.
    assert list(before._session_state(KEY).conversation.held_queue) == []
    assert len(sorted(rf.spool_dir().glob("*.json"))) == 2

    after, _ = _runner()
    await after._load_restart_followups()
    assert [e.text for e in after._session_state(KEY).conversation.held_queue] == ["voice", "link"]
    assert after._restore_queue == []                                             # never a turn
    assert await before._spool_held_queues_for_restart() == 0                     # late sweep no-op


async def _next_process():
    """What a start after a hard kill makes of the spool: ``(runner, held texts, texts that run)``."""
    runner, _ = _runner()
    await runner._load_restart_followups()
    [key] = {k for k, held in runner._held_queues.items() if held} or {None}
    held = [e.text for e in runner._held_queues[key]] if key else []
    return runner, held, [e.text for e in runner._restore_queue]


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [True, False])
async def test_an_edit_and_a_stop_are_on_disk_when_they_are_acknowledged(monkeypatch, busy):
    """A hard kill right after the reply (t_dc907dc1): the next start ran the prompt as first typed, also one /stop
    had held. Real runner, real Discord adapter; the next process reads what the reply left on disk."""
    async with chat(monkeypatch, True) as (runner, adapter, _authority, _owner, key, send):
        for text in ("one", "two"):
            await send(f"/queue {text}")
        assert "two again" in str(await send("/queue edit 2 two again"))
        after, held, runs = await _next_process()
        assert (held, runs) == ([], ["one", "two again"]), "the edited text runs, after the one ahead of it"
        assert after._held_platform_message_ids == {Platform.DISCORD: {"/queue one", "/queue two"}}, "no sweep gives them"

        if not busy:
            runner._session_state(key).turn.agent = None
        await send("/stop")
        assert (await _next_process())[1:] == (["one", "two again"], [])
        await send("/queue edit 1 one again")
        assert (await _next_process())[1:] == (["one again", "two again"], []), "an edit keeps its place"
        assert (await _next_process())[1:] == (["one again", "two again"], []), "nor does a second kill release them"

        await send("/queue move 2 1")
        assert (await _next_process())[1:] == (["two again", "one again"], [])
        await send("/queue rm 2")
        assert (await _next_process())[1:] == (["two again"], [])
        await send("/queue rm all")
        assert list(rf.spool_dir().glob("*.json")) == []


@pytest.mark.asyncio
async def test_a_released_prompt_runs_after_a_kill_until_it_is_answered(tmp_path, monkeypatch):
    """/queue run took it out of the held store: a kill while it waits behind another turn has the next start run
    it, and its file goes with its answer."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    answered = []
    monkeypatch.setattr(drain_notice, "SETTLE_POLL_S", 0.01)
    monkeypatch.setattr(drain_notice, "_model_got", lambda _runner, _path, work: work.event.text in answered)
    before._is_session_running = lambda key: not answered
    before._holds_unreleased_turn_lease = lambda key: False
    before._adapter_for_source = lambda source: adapter
    before._session_key_for_source = lambda source: KEY
    before._mute_drops = lambda event: False
    adapter._pending_messages[KEY] = _ev("held")
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert (await _next_process())[1:] == (["held"], [])

    assert queue_mgmt.restage_held(before, KEY, adapter) == 1
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="marked as in work")
    assert (await _next_process())[1:] == ([], ["held"])

    adapter._pending_messages.clear()
    answered.append("held")
    await async_wait_until(lambda: not list(rf.spool_dir().glob("*.json")), what="deleted once answered")


@pytest.mark.asyncio
async def test_a_second_stop_holds_a_released_prompt_over_the_next_kill(tmp_path, monkeypatch):
    """Released, killed, queued again by the start: that one counted as stored as held, so the /stop wrote nothing
    and the start after the next kill ran it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("held")
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await async_wait_until(lambda: not before._background_tasks, what="stored as held")  # not after the release
    assert queue_mgmt.restage_held(before, KEY, adapter) == 1
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="marked as in work")

    after, held, runs = await _next_process()
    assert (held, runs) == ([], ["held"])
    [adapter] = after.adapters.values()
    [adapter._pending_messages[KEY]] = after._restore_queue
    await queue_mgmt.hold_and_save(after, KEY, adapter)
    assert (await _next_process())[1:] == (["held"], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_by", ["runner", "adapter"])
async def test_every_message_of_a_restored_joined_prompt_is_held_until_it_is_refused(tmp_path, monkeypatch, refused_by):
    """An unread steer leads the joined turn, so it has no id of its own: a platform that reads its chats again after
    the start (Discord) gave the later prompt once more, beside the turn that has it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._queue_release_mode = "merged"
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    steers = [_ev("steer one"), _ev("steer two")]
    steers[0].message_id, steers[1].message_id = "81", "82"
    unread, later = _ev("\n\n".join(before._steer_text_with_origin(e.text, e) for e in steers)), _ev("later")
    later.message_id = "90"
    adapter._pending_messages[KEY] = unread
    before._enqueue_fifo(KEY, later, adapter)
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert queue_mgmt.restage_held(before, KEY, adapter) == 2
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="stored as one")

    after, _, _ = await _next_process()
    [event], [adapter] = after._restore_queue, after.adapters.values()
    assert event.message_id is None and after._held_platform_message_ids == {Platform.TELEGRAM: {"81", "82", "90"}}
    assert all(map(adapter.platform_message_is_held, ("81", "82", "90")))
    if refused_by == "runner":
        after._report_refused_restart_followup(event.source, "unauthorized")
    else:
        adapter.gateway_runner, event.source.profile_route_rejected = after, True
        monkeypatch.setattr(adapter, "_canonicalize", lambda source: None)
        assert adapter._drop_unresolved(event)
    assert after._held_platform_message_ids == {Platform.TELEGRAM: set()}
    assert not any(map(adapter.platform_message_is_held, ("81", "82", "90")))


@pytest.mark.asyncio
async def test_prompts_released_as_one_turn_are_one_file(tmp_path, monkeypatch):
    """``display.queue_release_mode: merged``: with a file each, a kill during their turn ran the later ones twice,
    once in that turn and once alone."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._queue_release_mode = "merged"
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("one")
    before._enqueue_fifo(KEY, _ev("two"), adapter)
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert len(list(rf.spool_dir().glob("*.json"))) == 2

    assert queue_mgmt.restage_held(before, KEY, adapter) == 2
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="stored as one")
    assert (await _next_process())[1:] == ([], ["one\n\ntwo"])


@pytest.mark.asyncio
async def test_a_prompt_that_joins_a_released_one_is_in_its_file(tmp_path, monkeypatch):
    """``queue_release_mode: merged``: what was typed after the /stop has no file of its own. The joined turn's
    file held only the stopped prompt: a kill before the turn was in the transcript lost the other."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._queue_release_mode = "merged"
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("held")
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await queue_mgmt.save_queue(before, KEY, adapter)
    adapter._pending_messages[KEY] = _ev("typed later")

    assert queue_mgmt.restage_held(before, KEY, adapter) == 2
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="stored as one")
    assert (await _next_process())[1:] == ([], ["held\n\ntyped later"])


@pytest.mark.asyncio
async def test_edited_prompts_run_in_the_order_the_queue_shows(monkeypatch):
    """They sorted by the time of their edit, and a move of two edited ones was not stored at all."""
    async with chat(monkeypatch, True) as (_runner_, _adapter, _authority, _owner, _key, send):
        for text in ("one", "two"):
            await send(f"/queue {text}")
        await send("/queue edit 2 two again")
        await send("/queue edit 1 one again")
        assert (await _next_process())[1:] == ([], ["one again", "two again"])
        await send("/queue move 2 1")
        assert (await _next_process())[1:] == ([], ["two again", "one again"])
        assert len(list(rf.spool_dir().glob("*.json"))) == 2


@pytest.mark.asyncio
async def test_an_edited_prompt_stays_behind_an_untouched_one_over_a_restart(tmp_path, monkeypatch):
    """Only the edited one had a file with an early time: the stop stored the one ahead of it as the younger."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("one")
    for text in ("two", "three"):
        before._enqueue_fifo(KEY, _ev(text), adapter)
    queue_mgmt._retype(queue_mgmt.active_items(before, KEY, adapter)[1], "two again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert (await _next_process())[1:] == ([], ["one", "two again"]), "killed: the one behind it is not stored"
    assert await before._spool_queued_for_restart() == 3
    assert (await _next_process())[1:] == ([], ["one", "two again", "three"])


def _begins_during_the_write(monkeypatch, adapter, joins=lambda: None, *, late=False):
    """The turn on the waiting prompt begins while its file is written, right after what *joins* it; *late*: the words
    are in the file by then. Returns what the turn's row says it holds."""
    row, write = [], queue_mgmt.spool_followup

    def begins_meanwhile(**call):
        if row:  # written once more, with what joined it
            return write(**call)
        written = write(**call) if late else None
        joins()
        row.extend(drain_notice.followup_metadata(adapter._pending_messages.pop(KEY)).get(drain_notice.FOLLOWUPS_KEY, ()))
        return written if late else write(**call)

    monkeypatch.setattr(queue_mgmt, "spool_followup", begins_meanwhile)
    return row


async def _runs_once_answered(row, *, answered=True):
    """What the next start runs when the turn with that row was answered before the kill, or cut before its answer."""
    runner, _ = _runner()
    rows = [{"role": "user", "content": "-", "display_metadata": {drain_notice.FOLLOWUPS_KEY: row}},
            {"role": "assistant", "content": "done"}][:2 if answered else 1]
    runner.session_store = SimpleNamespace(
        lookup_by_session_key=lambda key: SimpleNamespace(session_id="s"), load_transcript_rows=lambda session_id: rows)
    await runner._load_restart_followups()
    return [e.text for e in runner._restore_queue]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["first edit", "joined, both held", "joined, one typed later"])
async def test_a_turn_that_begins_while_its_prompt_is_written_keeps_the_file(tmp_path, monkeypatch, prompt):
    """The new file was deleted, as the turn's row could not name it: a kill before the turn was in the transcript lost
    what no older file held, an edit or a prompt that had joined a held one (t_d320d083)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._queue_release_mode = "merged"
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("one")
    if prompt == "joined, both held":
        before._enqueue_fifo(KEY, _ev("two"), adapter)
    if prompt != "first edit":
        queue_mgmt.hold_user_items(before, KEY, adapter)
        await queue_mgmt.save_queue(before, KEY, adapter)
    if prompt == "joined, one typed later":
        adapter._pending_messages[KEY] = _ev("two")

    row = _begins_during_the_write(monkeypatch, adapter)
    if prompt == "first edit":
        queue_mgmt._retype(adapter._pending_messages[KEY], "one\n\ntwo", None)
        await queue_mgmt.save_queue(before, KEY, adapter)
    else:
        assert queue_mgmt.restage_held(before, KEY, adapter) == 2
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="stored, in work")
    await async_wait_until(lambda: not drain_notice.kept(before).queue_lock.locked(), what="written")
    [left] = rf.spool_dir().glob("*.json")
    assert drain_notice.followup_id(left) in row
    assert (await _next_process())[1:] == ([], ["one\n\ntwo"]), "killed before the turn is in the transcript"
    assert await _runs_once_answered(row) == [], "killed after its answer"


@pytest.mark.asyncio
async def test_a_turn_that_begins_while_its_edit_is_written_runs_as_edited(tmp_path, monkeypatch):
    """A Telegram prompt is on disk as its update, with the words as first typed: the edit's file takes over from it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._startup_restore_in_progress = False
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    updates = UpdateFiles(before, adapter, tmp_path / "updates", 7, lambda: (set(), False))
    await updates.store([{"update_id": 1, "text": "one"}])
    updates.dispatching(1)
    event = _ev("one")
    updates.attach(event, 1)
    async with updates.handing_over(event):
        adapter._pending_messages[KEY] = event
    row = _begins_during_the_write(monkeypatch, adapter)
    queue_mgmt._retype(event, "one again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)

    assert (await _next_process())[1:] == ([], ["one again"])
    assert await _runs_once_answered(row) == []
    after, _ = _runner()
    assert await UpdateFiles(after, adapter, tmp_path / "updates", 7, lambda: (set(), False)).leftovers() == [], "not both"


@pytest.mark.asyncio
@pytest.mark.parametrize("photo_is_in, late", [("its update", True), ("its update", False), ("the spool", True)])
async def test_a_photo_that_joins_while_the_edit_is_written_comes_back_with_it(tmp_path, monkeypatch, photo_is_in, late):
    """The edit's file held the prompt as it was before the photo came, and every file the event had by the end of the
    write was deleted, the photo's too: a kill before the turn's row lost the photo."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._startup_restore_in_progress = False
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    updates = UpdateFiles(before, adapter, tmp_path / "updates", 7, lambda: (set(), False))
    event = _ev("one")
    photo = MessageEvent(text="", message_type=MessageType.PHOTO, source=_source(), media_urls=["/p.jpg"],
                         media_types=["image/jpeg"])
    await updates.store([{"update_id": 1, "text": "one"}])
    updates.dispatching(1)
    updates.attach(event, 1)
    if photo_is_in == "the spool":  # a start gave it again
        photo._followup_files = (str(rf.spool_followup(**before._followup_to_spool(KEY, photo, None))),)
    else:
        await updates.store([{"update_id": 2, "photo": "p"}])
        updates.dispatching(2)
        updates.attach(photo, 2)
    adapter._pending_messages[KEY] = event
    row = _begins_during_the_write(
        monkeypatch, adapter, lambda: merge_pending_message_event(adapter._pending_messages, KEY, photo), late=late)
    queue_mgmt._retype(event, "one again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert event.media_urls == ["/p.jpg"], "the turn has the photo"

    runs = (await _next_process())[0]._restore_queue
    assert [(e.text, e.media_urls) for e in runs] == [("one again", ["/p.jpg"])], "killed before the turn's row"
    after, _ = _runner()
    left = await UpdateFiles(after, adapter, tmp_path / "updates", 7, lambda: (set(), False)).leftovers()
    assert left == [], "the edit's file has both: not twice"
    assert await _runs_once_answered(row) == [], "killed after its answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_a_discord_message_that_joins_while_the_edit_is_written_is_in_its_file(tmp_path, monkeypatch, late):
    """It has no file of its own, and the sweep takes it for part of the stored prompt (``_recover_unfinished``)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = event = _ev("one")
    event.message_id = "1"
    photo = MessageEvent(text="", message_type=MessageType.PHOTO, source=_source(), message_id="2",
                         media_urls=["/p.jpg"], media_types=["image/jpeg"])
    _begins_during_the_write(
        monkeypatch, adapter, lambda: merge_pending_message_event(adapter._pending_messages, KEY, photo), late=late)
    queue_mgmt._retype(event, "one again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)

    [again] = (await _next_process())[0]._restore_queue
    assert (again.text, again.media_urls, again.merged_message_ids) == ("one again", ["/p.jpg"], ("1", "2"))


@pytest.mark.asyncio
async def test_what_joins_during_the_write_keeps_its_file_when_it_cannot_be_written_again(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = event = _ev("one")
    photo = MessageEvent(text="", message_type=MessageType.PHOTO, source=_source(), media_urls=["/p.jpg"],
                         media_types=["image/jpeg"])
    photo._followup_files = (str(rf.spool_followup(**before._followup_to_spool(KEY, photo, None))),)
    write, written = rf.spool_followup, []

    def only_once(**call):
        if written:
            return None
        written.append(write(**call))
        merge_pending_message_event(adapter._pending_messages, KEY, photo)
        return written[0]

    monkeypatch.setattr(queue_mgmt, "spool_followup", only_once)
    queue_mgmt._retype(event, "one again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)
    runs = (await _next_process())[0]._restore_queue
    assert sorted((e.text, tuple(e.media_urls)) for e in runs) == [("", ("/p.jpg",)), ("one again", ())]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [True, False])
async def test_a_kill_before_the_new_file_is_marked_in_work_does_not_run_an_answered_prompt_again(
        tmp_path, monkeypatch, answered):
    """The turn began and ended during the write; the kill came before the written file was renamed as in work."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = event = _ev("one")
    row = _begins_during_the_write(monkeypatch, adapter)

    async def killed(*_args):
        raise KeyboardInterrupt
    monkeypatch.setattr(queue_mgmt, "waits_in_queue", killed)
    queue_mgmt._retype(event, "one again", None)
    try:
        await queue_mgmt.save_queue(before, KEY, adapter)
    except KeyboardInterrupt:
        pass
    [left] = rf.spool_dir().glob("*.json")
    assert ".work-" not in left.name
    assert await _runs_once_answered(row, answered=answered) == ([] if answered else ["one again"])


@pytest.mark.asyncio
async def test_a_prompt_dropped_while_it_is_written_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    adapter._pending_messages[KEY] = event = _ev("one")
    write = queue_mgmt.spool_followup

    def dropped_meanwhile(**call):
        queue_mgmt.drop_items(before, "rm", KEY, [adapter._pending_messages.pop(KEY)])
        return write(**call)

    monkeypatch.setattr(queue_mgmt, "spool_followup", dropped_meanwhile)
    queue_mgmt._retype(event, "one again", None)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert list(rf.spool_dir().glob("*")) == []


@pytest.mark.asyncio
async def test_a_joined_prompt_is_as_old_as_its_release(tmp_path, monkeypatch):
    """Held for longer than ``MAX_REPLAY_AGE_S``, then released as one turn: its new file was stale at once."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._queue_release_mode = "merged"
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("one")
    adapter._pending_messages[KEY]._hermes_kept_ts = time.time() - rf.MAX_REPLAY_AGE_S - 3600
    before._enqueue_fifo(KEY, _ev("two"), adapter)
    queue_mgmt.hold_user_items(before, KEY, adapter)
    await queue_mgmt.save_queue(before, KEY, adapter)
    assert queue_mgmt.restage_held(before, KEY, adapter) == 2
    await async_wait_until(lambda: list(rf.spool_dir().glob("*.work-*.json")), what="stored as one")
    assert (await _next_process())[1:] == ([], ["one\n\ntwo"])


@pytest.mark.asyncio
async def test_a_stored_prompt_is_not_read_as_a_command(tmp_path, monkeypatch):
    """/queue edit took the words as a prompt; typed in a DM they are /restart, which is what the replay made of them."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    before, adapter = _runner()
    before._session_key_for_source = lambda source: KEY
    before._is_session_running = lambda key: True
    adapter._pending_messages[KEY] = _ev("one")
    queue_mgmt._retype(adapter._pending_messages[KEY], "restart gateway", None)
    await queue_mgmt.save_queue(before, KEY, adapter)
    after, _, _ = await _next_process()
    [event] = after._restore_queue
    seen = []
    adapter._message_handler = object()
    monkeypatch.setattr(adapter, "_drop_unresolved", lambda ev: seen.append(ev.text) or True)
    await adapter.handle_message(event)
    await adapter.handle_message(_ev("restart gateway"))
    assert seen == ["restart gateway", "/restart"]
