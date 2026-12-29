"""Three writers of the gateway's transcript that are no turn (card t_0147a99f): the fold and the marker of
`/merge`, a pending message a restart recovers, and a group message an adapter only observed. A chat on a pool
computer never sees such a row, so each is owed a line, as a cron delivery is (``gateway.mirror``). Before, the
three wrote with no marker: on two real pool hosts `/merge` answered "a summary of this session is now in its
context" and the target, on its pool computer, answered without it and said nothing."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import host_pin
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, SessionStore
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages

HOST = "host-a"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    import hermes_state

    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", tmp_path / "state.db")
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    yield store
    store.close_all_db_handles()


def _home(store) -> Path:
    return Path(store.persistence.scope.profile_dir)


def _on_a_pool_computer(store, session_id: str) -> Path:
    """The profile placed chats, and the placed file names host-a for the session."""
    home = _home(store)
    (home / host_pin.PLACED_FILE).write_text(json.dumps({session_id: HOST}), encoding="utf-8")
    return home


def _owed(home: Path, session_id: str) -> list[str]:
    return [host for _entry, host in host_pin.unseen(home, session_id)]


def test_a_group_message_that_was_only_observed_is_owed_to_a_chat_on_a_pool_computer(store):
    from plugins.platforms.telegram.adapter import TelegramAdapter

    adapter = TelegramAdapter.__new__(TelegramAdapter)
    adapter._session_store = store
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="4242",
                           user_name="Igor", thread_id="7")
    session_id = store.get_or_create_session(adapter._telegram_group_observe_shared_source(source)).session_id
    home = _on_a_pool_computer(store, session_id)
    event = MessageEvent(text="the meeting moved to 15:00", message_type=MessageType.TEXT, source=source,
                         user_id=source.user_id, user_name=source.user_name, message_id="991")

    adapter._observe_unmentioned_group_message(SimpleNamespace(chat=SimpleNamespace(id=-100)), MessageType.TEXT,
                                               event=event)

    assert [row["content"] for row in transcript_rows(store.persistence, session_id) if row.get("observed")] == [
        "[Igor|4242]\nthe meeting moved to 15:00"]
    assert _owed(home, session_id) == [HOST]
    assert host_pin.was_mirrored(home, session_id)


def test_a_turns_own_row_is_owed_nothing(store):
    """The rows of a turn are the pool computer's own: only a row marked as observed is one it never sees."""
    session_id = store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5", chat_type="dm", user_id="5")).session_id
    home = _on_a_pool_computer(store, session_id)

    store.append_to_transcript(session_id, {"role": "user", "content": "a turn's message", "timestamp": time.time()})

    assert _owed(home, session_id) == [] and not host_pin.was_mirrored(home, session_id)


def test_a_message_a_restart_recovers_is_owed_to_a_chat_on_a_pool_computer(store, monkeypatch):
    from gateway.shutdown_flush import flush_pending_to_file, recover_gateway_pending

    source = SessionSource(platform=Platform.TELEGRAM, chat_id="5", chat_type="dm", user_id="5")
    entry = store.get_or_create_session(source)
    home = _on_a_pool_computer(store, entry.session_id)
    monkeypatch.setattr("gateway.shutdown_flush._get_flush_dir", lambda: home / "pending_messages")
    (home / "pending_messages").mkdir(exist_ok=True)
    assert flush_pending_to_file({entry.session_key: SimpleNamespace(text="queued when it stopped", source=None)},
                                 reason="shutdown") == 1

    assert recover_gateway_pending(SimpleNamespace(config=store.config, session_store=store)) == 1

    assert "queued when it stopped" in [row["content"] for row in transcript_rows(store.persistence, entry.session_id)]
    assert _owed(home, entry.session_id) == [HOST]


def test_what_merge_folds_into_a_chat_on_a_pool_computer_is_owed_there(store):
    """`/merge <name>`: the fold goes into the target's transcript here, and the marker into the source's. Both
    conversations are on a pool computer, which has neither row."""
    from gateway.run import GatewayRunner

    target_source = SessionSource(platform=Platform.DISCORD, chat_id="123", chat_type="group", user_id="u1",
                                  user_name="ann", scope_id="g9")
    source = SessionSource(platform=Platform.DISCORD, chat_id="456", chat_type="group", user_id="u1",
                           user_name="ann", scope_id="g9")
    target, mine = store.get_or_create_session(target_source), store.get_or_create_session(source)
    for session_id, text in ((target.session_id, "the target"), (mine.session_id, "the secret word is KIWI")):
        seed_messages(store.persistence, session_id, {"role": "user", "content": text})
        seed_messages(store.persistence, session_id, {"role": "assistant", "content": "noted"})
    store.persistence.sessions.set_title(target.session_id, "target-p")
    home = _home(store)
    (home / host_pin.PLACED_FILE).write_text(json.dumps({target.session_id: HOST, mine.session_id: HOST}),
                                             encoding="utf-8")
    runner = object.__new__(GatewayRunner)
    runner.adapters, runner._profile_adapters, runner.config = {}, {}, {}
    runner.session_store = store
    summarizer = MagicMock()
    summarizer._generate_summary = lambda history, focus=None: "KIWI SUMMARY"
    runner._build_merge_summarizer = lambda: summarizer
    runner._gateway_session_origin_for_id = lambda sid: None
    runner._evict_cached_agent = MagicMock()
    runner._resume_target_allowed = AsyncMock(return_value=True)

    said = asyncio.run(runner._handle_merge_command(MessageEvent(text="/merge target-p", source=source)))

    assert any("KIWI SUMMARY" in str(row["content"]) for row in transcript_rows(store.persistence, target.session_id))
    assert _owed(home, target.session_id) == [HOST]
    assert _owed(home, mine.session_id) == [HOST]
    # Prism 4d4e79462b0f: the confirmation said the summary "is now in its context", of a target that never sees it.
    assert f"runs on {HOST}, which does not have the summary" in said


def test_a_merge_into_a_conversation_of_the_gateway_adds_nothing_to_its_confirmation():
    from gateway.fabric_turn import fold_unseen
    unnamed = host_pin.Outside()
    unnamed.unseen_on = ""
    assert fold_unseen(host_pin.Outside()) == "" and "a pool computer" in fold_unseen(unnamed)


def test_an_observed_message_that_finds_the_lock_busy_on_the_event_loop_is_written_once_it_is_free(store):
    """Prism e744921b1977: an adapter observes on the event loop, where the lock is taken at once or not at all. A
    delivery held it, the append raised, and the update, which the adapter had accepted, was lost with its line."""
    import threading
    from tests.waiting import wait_until
    session_id = store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="4242")).session_id
    home = _on_a_pool_computer(store, session_id)
    held, free = threading.Event(), threading.Event()

    def holder():
        with host_pin.mirror_lock(home):
            held.set()
            free.wait(30)
    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(30)

    async def observe():
        store.append_to_transcript(session_id, {"role": "user", "content": "moved to 15:00", "observed": True})
    asyncio.run(observe())
    assert _owed(home, session_id) == []            # the lock is held: nothing yet, and nothing raised
    free.set()
    thread.join()
    assert wait_until(lambda: _owed(home, session_id) == [HOST])
    assert wait_until(lambda: [row["content"] for row in transcript_rows(store.persistence, session_id)
                               if row.get("observed")] == ["moved to 15:00"])


def test_new_reads_the_ledger_of_the_home_it_is_given(tmp_path):
    """Prism 79c21a3ab913: a button's callback runs with the bot's profile bound; the conversation can be of
    another, and its line is in that one's home."""
    from gateway.fabric_turn import with_owed_on_leaving
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": HOST}), encoding="utf-8")
    with host_pin.writing_outside_a_turn(tmp_path, "s1"):
        pass
    assert "was delivered into the conversation that just ended" in with_owed_on_leaving("reset", "s1", tmp_path)


def test_new_says_what_the_conversation_it_ends_is_still_owed(tmp_path):
    """`/new` on a chat that is owed a line: no reply of that conversation follows, so the reply of `/new` carries
    it. It stays owed: `/resume` of the conversation says it again."""
    from gateway.fabric_turn import owed_on_leaving

    assert owed_on_leaving(tmp_path, "s1") == ""                               # never placed a chat: no file read
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": HOST}), encoding="utf-8")
    assert owed_on_leaving(tmp_path, "s1") == "" and owed_on_leaving(tmp_path, None) == ""
    with host_pin.writing_outside_a_turn(tmp_path, "s1"):
        pass                                                                    # a delivery host-a never sees
    line = owed_on_leaving(tmp_path, "s1")
    assert "1 message was delivered into the conversation that just ended while it ran on host-a" in line
    assert _owed(tmp_path, "s1") == [HOST]
