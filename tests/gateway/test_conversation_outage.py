"""``records.conversation_address: on`` and a chat that cannot be looked up: who hears of it (t_0458b8aa).

``build_session_key`` raises then. Every caller is here with what the person and the operator see: no message goes
silently, and the operator gets one page for the outage.
"""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from gateway import turn_error_pager
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.parked_route_refusal import PARKED_ROUTE_NOTICE, retryable_ingress
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource, SessionStore, _now
from tests.hermes_cli import kanban_records_board as rec
from tests.waiting import async_wait_until, wait_until
from hermes_cli import conversations as db

PAGER = """import json, pathlib, sys
with open(pathlib.Path(__file__).with_name("calls.jsonl"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The switch is on and there is no store."""
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, conversations="off", conversation_address="on")
    lib = home / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "episode_pager.py").write_text(PAGER)
    monkeypatch.setattr(turn_error_pager, "pager_script", lambda: lib / "episode_pager.py")
    monkeypatch.setattr(turn_error_pager, "_store_outage", None)
    return home


def pages(home):
    path = home / "scripts" / "lib" / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Adapter(BasePlatformAdapter):
    async def connect(self, **kwargs):
        return True

    async def disconnect(self):
        pass

    async def get_chat_info(self, chat_id):
        return {"name": "fixture", "type": "dm"}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content))
        return SendResult(success=True, message_id="sent")


@pytest.fixture
def adapter(home):
    adapter = Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter.sent, adapter.ran = [], []
    adapter.gateway_runner = SimpleNamespace(_thread_metadata_for_source=lambda source: None)

    async def handler(event):
        adapter.ran.append(event.text)

    adapter.set_message_handler(handler)
    return adapter


def event(chat="7", **fields):
    return MessageEvent(text="hello", source=SessionSource(Platform.TELEGRAM, chat, user_id=chat), message_id="m",
                        **fields)


async def settle(adapter):
    await async_wait_until(lambda: not adapter._background_tasks, what="the notices are out")


# --- the adapter base ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_persons_message_is_refused_out_loud_and_the_outage_is_one_page(home, adapter):
    for chat in ("7", "7", "8"):
        message = event(chat)
        await adapter.handle_message(message)
        assert message._gateway_accepted is False
    adapter._enqueue_text_event(event("9"))
    await settle(adapter)
    assert sorted(adapter.sent) == [(chat, PARKED_ROUTE_NOTICE) for chat in ("7", "8", "9")]
    assert not adapter.ran and not adapter._pending_text_batches
    await async_wait_until(lambda: pages(home), what="the page")
    (page,) = pages(home)
    assert page[:5] == ["page", "--producer", turn_error_pager.STORE_PRODUCER, "--key", "lookup"]
    assert "conversations.db" in page[page.index("--text") + 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("made", ["internal", "replay", "routed"])
async def test_a_producer_keeps_what_it_made(home, adapter, made):
    message = event(internal=made == "internal")
    if made == "replay":
        message._hermes_startup_restore_replay = True
    if made == "routed":
        message.metadata["gateway_session_key"] = "agent:main:telegram:dm:7"
    with pytest.raises(db.ConversationStoreUnavailable):
        await adapter.handle_message(message)
    assert not adapter.sent and not adapter.ran


@pytest.mark.asyncio
async def test_a_delivery_not_yet_acknowledged_is_answered_retryably(home, adapter):
    with retryable_ingress() as scope:
        await adapter.handle_message(event())
    assert scope.refused and not adapter.sent


@pytest.mark.asyncio
async def test_a_stranger_is_not_answered(home, adapter):
    adapter.gateway_runner._is_user_authorized_for_source = lambda source: False
    await adapter.handle_message(event())
    await settle(adapter)
    assert not adapter.sent and not adapter.ran


@pytest.mark.asyncio
async def test_a_command_to_a_running_turn_that_meets_the_outage_is_answered(home, adapter):
    """The adapter had the key; the runner's own lookup failed."""
    async def handler(event):
        raise db.ConversationStoreUnavailable("gone meanwhile")

    adapter.set_message_handler(handler)
    message = event()
    message.text = "/status"
    await adapter._handle_message_while_active(message, "agent:main:telegram:dm:7")
    await settle(adapter)
    assert adapter.sent == [("7", PARKED_ROUTE_NOTICE)]


@pytest.mark.asyncio
async def test_a_turn_that_meets_the_outage_tells_its_sender_and_adds_no_page(home, adapter):
    error = db.ConversationStoreUnavailable("gone meanwhile")
    await adapter._notify_turn_error(event(), error)
    assert len(adapter.sent) == 1 and not turn_error_pager._open_episodes
    # Another error during the outage has a page of its own, without the key nobody can tell.
    await adapter._notify_turn_error(event(), RuntimeError("other"))
    assert list(turn_error_pager._open_episodes) == ["telegram:7"]
    turn_error_pager._forget("telegram:7")
    await async_wait_until(lambda: len(pages(home)) == 2, what="both pages")


def test_the_outage_page_clears_and_a_later_outage_pages_again(home, monkeypatch):
    monkeypatch.setattr(turn_error_pager, "QUIET_S", 0.05)
    turn_error_pager.page_store_outage(RuntimeError("a"))
    wait_until(lambda: turn_error_pager._store_outage is None, what="the outage is over")
    turn_error_pager.page_store_outage(RuntimeError("b"))
    wait_until(lambda: turn_error_pager._store_outage is None, what="the outage is over")
    assert [call[0] for call in pages(home)] == ["page", "clear", "page", "clear"]


# --- the runner, the store and what starts from them ---------------------------------------------------

def runner(home, **config):
    made = object.__new__(GatewayRunner)
    made.config = GatewayConfig(**config)
    made.session_store = SessionStore(home / "sessions", made.config)
    made.adapters = {}
    return made


def test_the_runner_and_the_store_say_so_and_make_no_route(home):
    made, source = runner(home), event().source
    with pytest.raises(db.ConversationStoreUnavailable):
        made._session_key_for_source(source)
    with pytest.raises(db.ConversationStoreUnavailable):
        made.session_store.get_or_create_session(source)
    assert made.session_store.snapshot_entries() == []


@pytest.mark.asyncio
async def test_startup_keeps_a_held_message_and_goes_on_with_the_other_chats(home, adapter):
    """One chat that cannot be looked up is not in the way of the rest, and its message stays queued."""
    made = runner(home)
    stuck, free = event("stuck"), event("free")
    made._startup_restore_queue = [stuck, free]
    made._adapter_for_source = lambda source: adapter
    made._session_key_for_source = lambda source: (_ for _ in ()).throw(db.ConversationStoreUnavailable("no"))
    real, tried = adapter._event_session_key, []

    def key(message):
        tried.append(message.source.chat_id)
        if message is stuck and tried.count("stuck") < 3:
            raise db.ConversationStoreUnavailable("no")
        rec.switch(home, conversation_address="off")
        return "agent:main:telegram:dm:" + message.source.chat_id

    adapter._event_session_key = key
    assert await asyncio.wait_for(made._drain_startup_restore_queue(), 30) == 2
    assert tried.index("free") < 2 and tried.count("stuck") == 3
    assert not adapter.sent and real


def _seed(store, *keys):
    for key, source in keys:
        store._entries[key] = SessionEntry(session_key=key, session_id="s" + key[-3:], created_at=_now(),
                                           updated_at=_now(), origin=source, platform=source.platform,
                                           chat_type=source.chat_type)
    store._loaded = True


def test_a_start_leaves_the_routes_it_cannot_fold(home):
    """The two repairs at a start (Matrix room shape, Discord types) neither end it nor lose a route."""
    store = SessionStore(home / "sessions", GatewayConfig(group_sessions_per_user=False))
    room = SessionSource(Platform.MATRIX, "!r:x", chat_type="group", user_id="@a:x")
    channel = SessionSource(Platform.DISCORD, "123", chat_type="group", user_id="1")
    _seed(store, ("agent:main:matrix:group:!r:x:@a:x", room), ("agent:main:discord:thread:123:1", channel))
    before = dict(store._entries)
    assert store._redirect_legacy_alias_routes(store._entries) == (0, set())
    assert store.migrate_discord_session_keys({"123": "group"}) == 0
    assert store._entries == before


@pytest.mark.asyncio
async def test_a_handoff_fails_with_the_reason(home):
    made = runner(home)
    dest = SimpleNamespace(handoff_config=made.config, platform=Platform.TELEGRAM, source=event().source)
    with pytest.raises(db.ConversationStoreUnavailable):
        made._handoff_session_key(dest, None)


def test_a_wake_waits_for_the_store(home):
    """The kanban notifier and owner wake read this as "not now": the subscription keeps its place."""
    made = runner(home)
    source = event().source
    _seed(made.session_store, ("agent:main:telegram:dm:7", source))
    with pytest.raises(db.ConversationStoreUnavailable):
        made._build_wake_source(Platform.TELEGRAM, None, {"_wake_key": "agent:main:telegram:dm:7"})


def test_undo_and_redo_drop_the_cached_agent_by_the_route_they_changed(home, monkeypatch):
    """The lookup may fail between the change and the eviction: the next turn must not run on the old transcript."""
    made, evicted = runner(home), []
    entry = SimpleNamespace(session_key="agent:work:telegram:dm:7", session_id="s", last_prompt_tokens=1)

    async def answer(*_):
        return {"half_turns": 1, "rewound_count": 1, "ops_redone": 1, "reactivated_count": 1, "target_text": "x"}

    async def route(source):
        return entry

    monkeypatch.setattr(GatewayRunner, "async_session_store", SimpleNamespace(
        get_or_create_session=route, rewind_session=answer, restore_session=answer))
    made._session_turn_draining = lambda source: False
    made._record_model_friction = lambda *a, **k: None
    made._checkpoint_manager = lambda source: None
    made._evict_cached_agent = evicted.append
    message = event()
    message.text = "/undo"
    asyncio.run(made._handle_undo_command(message))
    message.text = "/redo"
    asyncio.run(made._handle_redo_command(message))
    assert evicted == [entry.session_key] * 2


def test_the_page_is_asked_for_on_a_worker_thread_too(home):
    made = runner(home)
    failed = []

    def ask():
        try:
            made.session_store._generate_session_key(event().source)
        except db.ConversationStoreUnavailable as exc:
            failed.append(exc)

    for _ in range(3):
        thread = threading.Thread(target=ask)
        thread.start()
        thread.join()
    wait_until(lambda: pages(home), what="the page")
    assert len(failed) == 3 and len(pages(home)) == 1
