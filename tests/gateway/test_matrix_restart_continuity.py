"""Matrix restart continuity: messages sent while the gateway was down reach the agent once.

Every scenario drives the real adapter end to end: ``connect()`` -> initial ``/sync`` ->
``_absorb_sync`` -> ``client.handle_sync`` -> the registered ``m.room.message`` handler ->
``handle_message``. Only the homeserver is fake: ``FakeHomeserver`` keeps one ordered event
stream with ``s<pos>`` sync tokens and answers ``/sync`` the way a homeserver does (no ``since``:
the recent timeline of every joined room; ``since``: only what came after it). All identifiers
are synthetic.

The drop these tests pin: the adapter kept the sync token in memory only and dropped every
event older than ``startup - 5s``, so anything sent while the gateway was down (or between a
disconnect and an in-process reconnect) was silently lost.
"""
import asyncio
import json
import time
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType

from tests.gateway.test_matrix import _make_fake_mautrix

BOT = "@bot:example.org"
ALICE = "@alice:example.org"
MALLORY = "@mallory:example.org"
DM = "!dm:example.org"
GROUP = "!group:example.org"
OTHER = "!other:example.org"
NEW_DM = "!newdm:example.org"


class FakeHomeserver:
    """One ordered event stream; sync tokens are ``s<last position delivered>``."""

    def __init__(self):
        self.events = []  # (pos, room_id, event dict)
        self.rooms = {}  # room_id -> {"members": [...], "joined_at": pos}
        self.pos = 0
        self.media = {}
        self.reject_since = False
        self.sync_calls = []

    def add_room(self, room_id, members):
        self.rooms[room_id] = {"members": list(members), "joined_at": self.pos}

    def post(self, room_id, sender, content, *, age_seconds=0.0, event_id=None):
        self.pos += 1
        ev = {
            "type": "m.room.message",
            "event_id": event_id or f"$e{self.pos}",
            "sender": sender,
            "origin_server_ts": int((time.time() - age_seconds) * 1000),
            "content": content,
        }
        self.events.append((self.pos, room_id, ev))
        return ev["event_id"]

    def text(self, room_id, body, *, sender=ALICE, age_seconds=0.0):
        return self.post(room_id, sender, {"msgtype": "m.text", "body": body}, age_seconds=age_seconds)

    def sync(self, since):
        self.sync_calls.append(since)
        if since is not None and self.reject_since:
            raise Exception("M_UNKNOWN: unknown since token")  # shape of a homeserver 400
        after = int(since[1:]) if since else None
        join = {}
        for room_id, room in self.rooms.items():
            if after is None or room["joined_at"] > after:
                timeline = [ev for p, r, ev in self.events if r == room_id][-10:]  # recent window
            else:
                timeline = [ev for p, r, ev in self.events if r == room_id and p > after]
            join[room_id] = {"timeline": {"events": timeline}}
        return {"rooms": {"join": join}, "next_batch": f"s{self.pos}"}


class FakeClient:
    """Enough of mautrix.client.Client for connect() and real handle_sync dispatch."""

    def __init__(self, server, mxid=None, device_id=None, api=None, state_store=None, sync_store=None, **_):
        self.server = server
        self.mxid = mxid
        self.device_id = device_id
        self.api = api
        self.sync_store = sync_store
        self.crypto = None
        self.handlers = {}
        self.state_store = MagicMock()
        self.state_store.get_members = AsyncMock(side_effect=lambda rid: server.rooms[str(rid)]["members"])
        self.state_store.get_member = AsyncMock(return_value=None)

    def add_event_handler(self, event_type, handler, **_):
        self.handlers.setdefault(str(event_type), []).append(handler)

    def add_dispatcher(self, _):
        pass

    async def whoami(self):
        return types.SimpleNamespace(user_id=BOT, device_id="DEVTEST")

    async def sync(self, since=None, timeout=30000, full_state=False, **_):
        return self.server.sync(since)

    def handle_sync(self, data):
        tasks = []
        for room_id, room in data.get("rooms", {}).get("join", {}).items():
            for ev in room.get("timeline", {}).get("events", []):
                obj = types.SimpleNamespace(
                    room_id=room_id, sender=ev["sender"], event_id=ev["event_id"],
                    timestamp=ev["origin_server_ts"], content=dict(ev["content"]))
                for handler in self.handlers.get(ev["type"], []):
                    tasks.append(asyncio.ensure_future(handler(obj)))
        return tasks

    async def get_account_data(self, kind):
        return types.SimpleNamespace(content={ALICE: [DM]})

    async def get_state_event(self, *_):
        raise Exception("no state")

    async def download_media(self, url):
        return self.server.media.get(str(url))


@pytest.fixture
def server():
    s = FakeHomeserver()
    s.add_room(DM, [BOT, ALICE])
    s.add_room(GROUP, [BOT, ALICE, MALLORY])
    return s


@pytest.fixture
def fake_mods(server):
    mods = _make_fake_mautrix()
    mods["mautrix.client"].Client = lambda **kw: FakeClient(server, **kw)

    def decrypt_attachment(data, key, hash_, iv):
        assert (key, hash_, iv) == ("k-test", "h-test", "iv-test")
        return data.removeprefix(b"cipher:")

    mods["mautrix.crypto.attachments"].decrypt_attachment = decrypt_attachment
    return mods


def _make_adapter(**extra):
    from plugins.platforms.matrix.adapter import MatrixAdapter
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_synthetic", extra={
        "homeserver": "https://matrix.example.org", "user_id": BOT, "encryption": False,
        "require_mention": False, **extra}))
    adapter._text_batch_delay_seconds = 0
    adapter._background_read_receipt = MagicMock()
    adapter.captured = []

    async def capture(event):
        adapter.captured.append(event)

    adapter.handle_message = capture
    return adapter


async def _run(fake_mods, adapter=None, *, reconnect=False, **extra):
    """One gateway lifetime: connect (initial sync only), return the adapter still connected."""
    import plugins.platforms.matrix.adapter as matrix_mod
    adapter = adapter or _make_adapter(**extra)
    with patch.dict("sys.modules", fake_mods), \
            patch.object(matrix_mod, "_create_matrix_session", return_value=MagicMock()), \
            patch.object(adapter, "_sync_loop", AsyncMock(return_value=None)):
        assert await adapter.connect(is_reconnect=reconnect) is True
    return adapter


async def _sync_once(adapter):
    """One incremental /sync the way _sync_loop runs it."""
    client = adapter._client
    since = await client.sync_store.get_next_batch()
    await adapter._absorb_sync(client, await client.sync(since=since, timeout=0))


def _texts(adapter):
    return [e.text for e in adapter.captured]


def _backdate_cursor(adapter, seconds):
    """The last successful /sync happened *seconds* ago (the gateway or its link went away then)."""
    path = adapter._sync_cursor_path()
    data = json.loads(path.read_text())
    data["saved_at"] -= seconds
    path.write_text(json.dumps(data))


async def _go_down(adapter, downtime=300):
    """Stop the gateway; it went down *downtime* seconds ago."""
    await adapter.disconnect()
    cursor_path = getattr(adapter, "_sync_cursor_path", None)  # absent on a pre-fix adapter
    if cursor_path and cursor_path().exists():
        _backdate_cursor(adapter, downtime)


@pytest.mark.asyncio
async def test_first_sync_does_not_replay_historical_backlog(server, fake_mods):
    server.text(DM, "old history 1", age_seconds=86400 * 3)
    server.text(DM, "old history 2", age_seconds=3600)
    a = await _run(fake_mods)
    assert a.captured == []
    server.text(DM, "live after connect")
    await _sync_once(a)
    assert _texts(a) == ["live after connect"]
    await a.disconnect()


@pytest.mark.asyncio
async def test_offline_text_reaches_agent_after_restart(server, fake_mods):
    server.text(DM, "old history", age_seconds=3600)
    a = await _run(fake_mods)
    server.text(DM, "before shutdown")
    await _sync_once(a)
    await _go_down(a)
    server.text(DM, "sent while down", age_seconds=120)
    server.text(DM, "also sent while down", age_seconds=60)
    b = await _run(fake_mods)
    assert _texts(b) == ["sent while down", "also sent while down"]
    assert all(e.source.chat_type == "dm" and e.source.user_id == ALICE for e in b.captured)
    await b.disconnect()


@pytest.mark.asyncio
async def test_offline_voice_reaches_agent_after_restart(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.media["mxc://example.org/voice1"] = b"OggS-synthetic"
    server.post(DM, ALICE, {
        "msgtype": "m.audio", "body": "voice.ogg", "url": "mxc://example.org/voice1",
        "info": {"mimetype": "audio/ogg", "size": 14}, "org.matrix.msc3245.voice": {}}, age_seconds=90)
    b = await _run(fake_mods)
    assert len(b.captured) == 1
    msg = b.captured[0]
    assert msg.message_type == MessageType.VOICE
    assert msg.media_urls and open(msg.media_urls[0], "rb").read() == b"OggS-synthetic"
    await b.disconnect()


@pytest.mark.asyncio
async def test_offline_encrypted_audio_reaches_agent_after_restart(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.media["mxc://example.org/enc1"] = b"cipher:OggS-encrypted"
    server.post(DM, ALICE, {
        "msgtype": "m.audio", "body": "voice.ogg", "info": {"mimetype": "audio/ogg"},
        "org.matrix.msc3245.voice": {},
        "file": {"url": "mxc://example.org/enc1", "key": {"k": "k-test"}, "iv": "iv-test",
                 "hashes": {"sha256": "h-test"}, "v": "v2"}}, age_seconds=90)
    b = await _run(fake_mods)
    assert len(b.captured) == 1
    assert open(b.captured[0].media_urls[0], "rb").read() == b"OggS-encrypted"
    await b.disconnect()


@pytest.mark.asyncio
async def test_restart_and_reconnect_do_not_duplicate(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.text(DM, "offline once", age_seconds=60)
    b = await _run(fake_mods)
    assert _texts(b) == ["offline once"]
    await _sync_once(b)  # the sync loop picks up from the same cursor: nothing new
    assert _texts(b) == ["offline once"]
    await _go_down(b)
    # A second restart with no new traffic replays nothing.
    c = await _run(fake_mods)
    assert c.captured == []
    # An in-process reconnect (same adapter) delivers the gap once and repeats nothing.
    server.text(DM, "during reconnect gap", age_seconds=30)
    _backdate_cursor(c, 60)  # the link dropped a minute ago; the gateway reconnects in-process
    await _run(fake_mods, c, reconnect=True)
    await _sync_once(c)
    assert _texts(c) == ["during reconnect gap"]
    await c.disconnect()


@pytest.mark.asyncio
async def test_offline_events_keep_room_and_sender_gates(server, fake_mods):
    server.add_room(OTHER, [BOT, ALICE, MALLORY])
    extra = {"allowed_rooms": GROUP, "ignore_user_patterns": "^@mallory:"}
    a = await _run(fake_mods, **extra)
    await _go_down(a)
    server.text(OTHER, "room not allowed", age_seconds=60)
    server.text(GROUP, "ignored sender", sender=MALLORY, age_seconds=60)
    server.text(GROUP, "bot echo", sender=BOT, age_seconds=60)
    server.text(GROUP, "bridge ghost", sender="@_bridge_123:example.org", age_seconds=60)
    server.text(GROUP, "allowed while down", age_seconds=60)
    b = await _run(fake_mods, **extra)
    assert _texts(b) == ["allowed while down"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_room_joined_while_down_skips_its_older_history(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.text(NEW_DM, "history from before our downtime", age_seconds=86400)
    server.add_room(NEW_DM, [BOT, ALICE])
    server.text(NEW_DM, "first message after the invite", age_seconds=30)
    b = await _run(fake_mods)
    assert _texts(b) == ["first message after the invite"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_older_than_catchup_window_is_not_used(server, fake_mods, monkeypatch):
    monkeypatch.setenv("MATRIX_OFFLINE_CATCHUP_SECONDS", "600")
    a = await _run(fake_mods)
    await _go_down(a)
    path = a._sync_cursor_path()
    data = json.loads(path.read_text())
    data["saved_at"] = time.time() - 3600
    path.write_text(json.dumps(data))
    server.text(DM, "sent an hour ago", age_seconds=3500)
    b = await _run(fake_mods)
    assert b.captured == []
    assert server.sync_calls[-1] is None  # fresh full sync, not a stale catch-up
    await b.disconnect()


@pytest.mark.asyncio
async def test_catchup_disabled_keeps_legacy_drop(server, fake_mods, monkeypatch):
    monkeypatch.setenv("MATRIX_OFFLINE_CATCHUP_SECONDS", "0")
    a = await _run(fake_mods)
    await _go_down(a)
    server.text(DM, "sent while down", age_seconds=60)
    b = await _run(fake_mods)
    assert b.captured == []
    assert not b._sync_cursor_path().exists()
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_rejected_by_homeserver_falls_back_to_fresh_sync(server, fake_mods):
    server.text(DM, "old history", age_seconds=3600)
    a = await _run(fake_mods)
    await _go_down(a)
    server.reject_since = True
    b = await _run(fake_mods)
    assert server.sync_calls[-2:] == [f"s{server.pos}", None]
    assert b.captured == []
    assert await b._client.sync_store.get_next_batch() == f"s{server.pos}"
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_from_another_account_is_ignored(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    path = a._sync_cursor_path()
    data = json.loads(path.read_text())
    data["user_id"] = "@someone-else:example.org"
    path.write_text(json.dumps(data))
    server.text(DM, "sent while down", age_seconds=60)
    b = await _run(fake_mods)
    assert b.captured == []
    assert server.sync_calls[-1] is None
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_file_is_private(server, fake_mods):
    a = await _run(fake_mods)
    path = a._sync_cursor_path()
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600
    data = json.loads(path.read_text())
    assert set(data) == {"user_id", "next_batch", "saved_at"}
    await _go_down(a)
