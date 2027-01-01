"""Three writers of the gateway's transcript that are no turn (card t_0147a99f): the fold and the marker of
`/merge`, a pending message a restart recovers, and a group message an adapter only observed. A chat on a pool
computer never sees such a row, so each is owed a line, as a cron delivery is (``gateway.mirror``). Before, the
three wrote with no marker: on two real pool hosts `/merge` answered "a summary of this session is now in its
context" and the target, on its pool computer, answered without it and said nothing."""
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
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
    home = _switched_on(_home(store))
    (home / host_pin.PLACED_FILE).write_text(json.dumps({session_id: HOST}), encoding="utf-8")
    return home


def _switched_on(home: Path) -> Path:
    (home / "config.yaml").write_text("placement:\n  sessions: fabric\n", encoding="utf-8")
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
    home = _switched_on(_home(store))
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
    from gateway.run_exit_backstop import wait_for_shutdown_writes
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
    # Prism 58224d1dc2bb: the row waited with its note on a thread nothing drained, and a gateway that stopped
    # first lost it. The row is written at once, after its marker; only the look for the computer waits.
    assert [row["content"] for row in transcript_rows(store.persistence, session_id)
            if row.get("observed")] == ["moved to 15:00"]
    assert host_pin.was_mirrored(home, session_id) and _owed(home, session_id) == []
    free.set()
    thread.join()
    wait_for_shutdown_writes()                          # what a gateway that stops waits for before it exits
    assert _owed(home, session_id) == [HOST]
    assert len([row for row in transcript_rows(store.persistence, session_id) if row.get("observed")]) == 1


#: A gateway that observes a message on its event loop and is killed before anything else of it runs.
_OBSERVE_AND_DIE = """
import asyncio, os, signal, sys
from pathlib import Path
import hermes_state
home, session_id = Path(sys.argv[1]), sys.argv[2]
hermes_state.DEFAULT_DB_PATH = home / "state.db"
from gateway.config import GatewayConfig
from gateway.session import SessionStore
store = SessionStore(sessions_dir=home, config=GatewayConfig())

async def observe():
    store.append_to_transcript(session_id, {"role": "user", "content": "moved to 15:00", "observed": True})
    os.kill(os.getpid(), signal.SIGKILL)
asyncio.run(observe())
"""


def _killed_in_the_gap(home: Path, session_id: str) -> None:
    """A gateway process on *home* observes a message while the lock is busy, and is killed before its late look."""
    _switched_on(home)
    with host_pin.mirror_lock(home):                    # a delivery or a placement holds it
        killed = subprocess.run([sys.executable, "-c", _OBSERVE_AND_DIE, str(home), session_id], timeout=120,
                                env={**os.environ, "HERMES_HOME": str(home)}, capture_output=True, text=True)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert _owed(home, session_id) == []                # no line was written


@pytest.mark.platforms("posix")
def test_a_gateway_killed_before_its_late_look_says_the_line_after_its_restart(tmp_path, monkeypatch):
    """Card t_bfb084ff; model ``look-dies-with-gateway``. The lock was busy, the message was written, and the
    gateway was killed while the look for the chat's computer waited. The record had the message, host-a never saw
    it, and nothing on the disk said that a line was owed: no reply after the restart told the owner."""
    from tests.fabric.handoff_rig import Computer
    from tests.fabric.test_session_handoff_reader import a_chat_with_no_placed_file
    from tests.fabric.test_session_handoff_unsaid import go
    from tests.fabric.test_session_host import SID, holder

    async def steps(stack):
        record = a_chat_with_no_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        await asyncio.to_thread(_killed_in_the_gap, stack.home, SID)
        assert [row["content"] for row in transcript_rows(record, SID) if row.get("observed")] == ["moved to 15:00"]
        stack.restarted(holder(stack.home))
        said = await stack.say("host-a", "when is the meeting?")
        assert "1 message was delivered into this chat while it ran on host-a, which does not have it" in said["owed_line"]
        assert (await stack.say("host-a", "thanks"))["owed_line"] == ""         # once
    go(tmp_path, monkeypatch, steps)


@pytest.mark.platforms("posix")
def test_new_after_a_gateway_killed_before_its_late_look_says_the_line(store):
    from gateway.fabric_turn import owed_on_leaving
    session_id = store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="4242")).session_id
    home = _on_a_pool_computer(store, session_id)
    _killed_in_the_gap(home, session_id)
    assert f"delivered into the conversation that just ended while it ran on {HOST}" in owed_on_leaving(home, session_id)


def test_a_late_look_is_made_once_whoever_comes_first(tmp_path):
    """The chat's next turn and the waiting thread both look: one message is owed one line, and another chat's
    look stays due."""
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": HOST, "s2": HOST}), encoding="utf-8")
    host_pin.note_look(tmp_path, "s1")
    host_pin.note_look(tmp_path, "s2")
    host_pin.look_late(tmp_path, "s1")
    host_pin.look_late(tmp_path, "s1")
    assert _owed(tmp_path, "s1") == [HOST] and _owed(tmp_path, "s2") == []
    host_pin.look_late(tmp_path, "s2")
    assert _owed(tmp_path, "s2") == [HOST]


def test_an_observed_message_is_written_when_its_look_cannot_be_noted(store):
    """Prism 34bf7b25a01e: the adapter has accepted the update, so a folder of looks that cannot be written must not
    cost the message. Its line is then owed as soon as the lock is free, and only a kill before that loses it."""
    from gateway.run_exit_backstop import wait_for_shutdown_writes
    session_id = store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="4242")).session_id
    home = _on_a_pool_computer(store, session_id)
    (home / host_pin.LOOKS_DIR).write_text("a file where the folder goes", encoding="utf-8")

    async def observe():
        store.append_to_transcript(session_id, {"role": "user", "content": "moved to 15:00", "observed": True})
    with host_pin.mirror_lock(home):
        asyncio.run(observe())
    assert [row["content"] for row in transcript_rows(store.persistence, session_id)
            if row.get("observed")] == ["moved to 15:00"]
    wait_for_shutdown_writes()
    assert _owed(home, session_id) == [HOST]


@contextlib.contextmanager
def _lock_held_elsewhere(home: Path):
    """Another writer holds the mirror lock until the block ends or the event it gives is set."""
    held, free = threading.Event(), threading.Event()

    def holder():
        with host_pin.mirror_lock(home):
            held.set()
            free.wait(60)
    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(30)
    try:
        yield free
    finally:
        free.set()
        thread.join(30)


@pytest.mark.platforms("posix")
def test_a_turn_does_not_wait_for_a_look_whose_lock_stays_busy(tmp_path, monkeypatch):
    """Prism 9a947cd1c1e7: a look was due, and the chat's next turn waited for the lock as long as its holder, which
    can work for another chat, kept it. The turn runs, the look stays due, and the next reply says the line."""
    from tests.fabric.handoff_rig import Computer
    from tests.fabric.test_session_handoff_reader import a_chat_with_no_placed_file
    from tests.fabric.test_session_handoff_unsaid import go
    from tests.fabric.test_session_host import SID
    monkeypatch.setattr(host_pin, "LOOK_WAIT_S", 0.2, raising=False)

    async def steps(stack):
        a_chat_with_no_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        host_pin.note_look(stack.home, SID)
        write_place = stack.hosts._write_place
        with _lock_held_elsewhere(stack.home) as free:
            async def once_it_is_there(*args):      # the turn is past the look: the holder lets go
                free.set()
                await write_place(*args)
            monkeypatch.setattr(stack.hosts, "_write_place", once_it_is_there)
            said = await asyncio.wait_for(stack.say("host-a", "when is the meeting?"), 20)
        assert said["final_response"] and said["owed_line"] == ""
        assert len(list((stack.home / host_pin.LOOKS_DIR).iterdir())) == 1
        assert "1 message was delivered into this chat" in (await stack.say("host-a", "thanks"))["owed_line"]
    go(tmp_path, monkeypatch, steps)


@pytest.mark.platforms("posix")
def test_a_turn_whose_place_cannot_be_written_for_a_busy_lock_is_refused(tmp_path, monkeypatch):
    """The other wait of the same turn for the same lock: the place has to be written before the send, so the turn
    is not sent. The user hears that nothing ran, and the next message runs."""
    from fabric.session import stub
    from tests.fabric.handoff_rig import Computer
    from tests.fabric.test_session_handoff_reader import a_chat_with_no_placed_file
    from tests.fabric.test_session_handoff_unsaid import go
    monkeypatch.setattr(stub, "PLACE_WAIT_S", 0.2, raising=False)

    async def steps(stack):
        a_chat_with_no_placed_file(stack, monkeypatch)
        Computer(stack, "host-a")
        await stack.say("host-a", "m1", has_history=False)
        with _lock_held_elsewhere(stack.home):
            with pytest.raises(stub.HostUnavailable, match="holds fabric-mirror.lock.* Nothing ran"):
                await asyncio.wait_for(stack.say("host-a", "m2"), 20)
        assert (await stack.say("host-a", "m2 again"))["final_response"]
    go(tmp_path, monkeypatch, steps)


@pytest.mark.platforms("posix")
def test_new_does_not_wait_for_a_look_whose_lock_stays_busy(tmp_path, monkeypatch):
    """Prism 9a947cd1c1e7 and cdaa29b18760: `/new` is used once and no turn of the conversation follows, so its one
    reply says the line of the look too. The look stays due, and `/resume` finds one line for it, not two."""
    from gateway.fabric_turn import owed_on_leaving
    monkeypatch.setattr(host_pin, "LOOK_WAIT_S", 0.2, raising=False)
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": HOST}), encoding="utf-8")
    with host_pin.writing_outside_a_turn(tmp_path, "s1"):
        pass
    host_pin.note_look(tmp_path, "s1")

    async def new():
        return await asyncio.wait_for(asyncio.to_thread(owed_on_leaving, tmp_path, "s1"), 20)
    with _lock_held_elsewhere(tmp_path) as free:
        rescue = threading.Timer(25, free.set)      # a wait with no limit fails here, and does not hang the suite
        rescue.start()
        line = asyncio.run(new())
        rescue.cancel()
    assert f"2 messages were delivered into the conversation that just ended while it ran on {HOST}" in line
    assert len(_owed(tmp_path, "s1")) == 1 and len(list((tmp_path / host_pin.LOOKS_DIR).iterdir())) == 1
    host_pin.look_late(tmp_path, "s1")
    assert _owed(tmp_path, "s1") == [HOST, HOST]


@pytest.mark.platforms("posix")
def test_new_owes_no_line_for_a_look_of_a_chat_that_runs_in_the_gateway(tmp_path, monkeypatch):
    from gateway.fabric_turn import owed_on_leaving
    monkeypatch.setattr(host_pin, "LOOK_WAIT_S", 0.0)
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": ""}), encoding="utf-8")
    host_pin.note_look(tmp_path, "s1")
    with _lock_held_elsewhere(tmp_path):
        assert owed_on_leaving(tmp_path, "s1") == ""


def test_new_says_what_is_owed_when_the_folder_of_looks_is_broken(tmp_path, caplog):
    """Prism e7c2eee3102d: the looks that are due and the ledger were read in one ``try``, so a folder of looks that
    cannot be read took every line of the ledger from the reply of `/new`."""
    from gateway.fabric_turn import owed_on_leaving
    (tmp_path / host_pin.PLACED_FILE).write_text(json.dumps({"s1": HOST}), encoding="utf-8")
    with host_pin.writing_outside_a_turn(tmp_path, "s1"):
        pass
    (tmp_path / host_pin.LOOKS_DIR).write_text("a file where the folder goes", encoding="utf-8")
    assert "1 message was delivered into the conversation that just ended" in owed_on_leaving(tmp_path, "s1")
    assert "observed message" in caplog.text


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


# ---- Off (``placement.sessions`` is not ``fabric``): each of these writers does what it did before a chat could
# be placed, whatever the hand-over's files say and whatever its code would raise.

def _never(*_a, **_k):
    raise AssertionError("code of the hand-over ran in a profile whose chats cannot be placed")


@pytest.fixture()
def off(store, monkeypatch):
    """A profile that is off and has a placed file all the same (it was on once), every helper of the hand-over
    raising (the thread of a late note with them)."""
    from gateway import fabric_turn
    home = _home(store)
    (home / "config.yaml").write_text("placement:\n  sessions: local\n", encoding="utf-8")
    for name in ("writing_outside_a_turn", "mirror_lock", "note_mirrored", "note_unseen", "note_when_free",
                 "note_look", "look_late", "placed_once", "_note_outside"):
        monkeypatch.setattr(host_pin, name, _never, raising=False)
    monkeypatch.setattr(fabric_turn, "with_owed_on_leaving", _never)
    return home


def _named_on_a_computer(home: Path, *session_ids: str) -> None:
    (home / host_pin.PLACED_FILE).write_text(json.dumps(dict.fromkeys(session_ids, HOST)), encoding="utf-8")


def _nothing_of_the_hand_over(home: Path) -> bool:
    return not any((home / name).exists() for name in (
        host_pin.UNSEEN_DIR, host_pin.LOOKS_DIR, host_pin.MIRRORED_DIR, host_pin.MIRROR_LOCK))


@pytest.mark.parametrize("config", ["placement:\n  sessions: local\n", "", None, ": not yaml ["],
                         ids=["local", "no key", "no file", "a file that cannot be read"])
def test_off_an_observed_message_is_written_as_before(store, off, config):
    (off / "config.yaml").unlink()
    if config is not None:
        (off / "config.yaml").write_text(config, encoding="utf-8")
    session_id = store.get_or_create_session(
        SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="4242")).session_id
    _named_on_a_computer(off, session_id)
    row = {"role": "user", "content": "moved to 15:00", "observed": True, "timestamp": 1700000000.0}

    async def observe():        # on the event loop, as an adapter does
        store.append_to_transcript(session_id, dict(row))
    asyncio.run(observe())

    assert [(r["content"], r.get("observed")) for r in transcript_rows(store.persistence, session_id)] == [
        ("moved to 15:00", True)]
    assert _nothing_of_the_hand_over(off)


def test_off_a_message_a_restart_recovers_is_written_as_before(store, off, monkeypatch):
    from gateway.shutdown_flush import flush_pending_to_file, recover_gateway_pending
    entry = store.get_or_create_session(SessionSource(platform=Platform.TELEGRAM, chat_id="5", chat_type="dm", user_id="5"))
    _named_on_a_computer(off, entry.session_id)
    monkeypatch.setattr("gateway.shutdown_flush._get_flush_dir", lambda: off / "pending_messages")
    (off / "pending_messages").mkdir(exist_ok=True)
    assert flush_pending_to_file({entry.session_key: SimpleNamespace(text="queued when it stopped", source=None)},
                                 reason="shutdown") == 1

    assert recover_gateway_pending(SimpleNamespace(config=store.config, session_store=store)) == 1

    assert [row["content"] for row in transcript_rows(store.persistence, entry.session_id)] == ["queued when it stopped"]
    assert _nothing_of_the_hand_over(off)


def _merge(store, home, placed: bool):
    """`/merge target-p` typed in another conversation; (what it answered, the target's session id, the source's)."""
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
    if placed:
        _named_on_a_computer(home, target.session_id, mine.session_id)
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
    return said, target.session_id, mine.session_id


def test_off_merge_folds_as_before(store, off):
    said, target, mine = _merge(store, off, placed=True)

    assert sum("KIWI SUMMARY" in str(row["content"]) for row in transcript_rows(store.persistence, target)) == 1
    assert len(transcript_rows(store.persistence, mine)) == 3           # its two rows and the marker of the merge
    assert "pool computer" not in said and HOST not in said
    assert _nothing_of_the_hand_over(off)


def test_off_new_answers_as_before_and_waits_for_nothing(off, monkeypatch):
    from gateway import fabric_turn
    monkeypatch.setattr(asyncio, "to_thread", _never)
    assert asyncio.run(fabric_turn.reply_on_leaving("reset", "s1", lambda: off)) == "reset"

    def no_home():
        raise RuntimeError("the store cannot say whose the chat is")
    assert asyncio.run(fabric_turn.reply_on_leaving("reset", "s1", no_home)) == "reset"


def test_on_a_line_that_cannot_be_read_does_not_hold_the_reply_of_new(tmp_path, monkeypatch):
    from gateway import fabric_turn

    def fails(*_a):
        raise ValueError("a ledger of another shape")
    monkeypatch.setattr(fabric_turn, "with_owed_on_leaving", fails)
    assert asyncio.run(fabric_turn.reply_on_leaving("reset", "s1", lambda: _switched_on(tmp_path))) == "reset"


def test_a_fold_that_is_written_is_not_taken_for_unwritten_when_its_note_fails(store, monkeypatch):
    """Prism 4d4e79462b0f: `/merge` rolls its ledger entry back when the fold's append raises, so that a retry
    folds again. The note of what the chat is owed raised after the fold was committed (a first placement began
    meanwhile), and the retry folded the same summary a second time."""
    _switched_on(_home(store))
    looks = iter([False, True])
    monkeypatch.setattr(host_pin, "placed_once", lambda _home: next(looks))        # a first placement, meanwhile

    def cannot_note(*_a):
        raise OSError("the markers folder cannot be written")
    monkeypatch.setattr(host_pin, "_note_outside", cannot_note)

    said, target, _mine = _merge(store, _home(store), placed=False)

    assert "Merged" in said or "merged" in said
    assert sum("KIWI SUMMARY" in str(row["content"]) for row in transcript_rows(store.persistence, target)) == 1
    monkeypatch.setattr(host_pin, "placed_once", lambda _home: False)
    again = asyncio.run(_again(store))
    assert sum("KIWI SUMMARY" in str(row["content"]) for row in transcript_rows(store.persistence, target)) == 1, again


async def _again(store):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.adapters, runner._profile_adapters, runner.config = {}, {}, {}
    runner.session_store = store
    summarizer = MagicMock()
    summarizer._generate_summary = lambda history, focus=None: "KIWI SUMMARY"
    runner._build_merge_summarizer = lambda: summarizer
    runner._gateway_session_origin_for_id = lambda sid: None
    runner._evict_cached_agent = MagicMock()
    runner._resume_target_allowed = AsyncMock(return_value=True)
    source = SessionSource(platform=Platform.DISCORD, chat_id="456", chat_type="group", user_id="u1",
                           user_name="ann", scope_id="g9")
    return await runner._handle_merge_command(MessageEvent(text="/merge target-p", source=source))


def test_a_fold_whose_marker_cannot_be_written_is_not_written(store):
    """The other side: the marker comes first, and a message is not written without it."""
    home = _on_a_pool_computer(store, "s1")
    (home / host_pin.MIRRORED_DIR).write_text("a file where the markers folder goes", encoding="utf-8")
    wrote = []
    persistence = SimpleNamespace(scope=store.persistence.scope,
                                  messages=SimpleNamespace(append=lambda *_a: wrote.append(_a)))
    with pytest.raises(OSError):
        host_pin.append_outside_a_turn(persistence, "s1", "the fold")
    assert wrote == []
