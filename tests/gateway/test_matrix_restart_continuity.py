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

Two different "encrypted" cases are covered and kept apart: an encrypted ATTACHMENT (``file``
with key/iv/hash, decrypted by the adapter on download) and an end-to-end encrypted EVENT
(``m.room.encrypted``, which mautrix decrypts in a background task and re-dispatches later).
Real Megolm decryption is not exercised (no libolm in the test lane); the background hand-off
is modelled on mautrix 0.21.1's DecryptionDispatcher.
"""
import asyncio
import inspect
import json
import time
import types
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import pytest

from gateway import owner_reach
from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType

from tests.gateway.test_matrix import _make_fake_mautrix
from tests.gateway.test_owner_reach_inbox import InboxFleet

BOT = "@bot:example.org"
ALICE = "@alice:example.org"
MALLORY = "@mallory:example.org"
DM = "!dm:example.org"
GROUP = "!group:example.org"
OTHER = "!other:example.org"
NEW_DM = "!newdm:example.org"


class FakeMatrixError(Exception):
    """Shape of mautrix's MatrixRequestError: ``http_status`` + ``errcode``."""

    def __init__(self, http_status, errcode=None, message=""):
        super().__init__(f"{http_status} {errcode}: {message}")
        self.http_status, self.errcode = http_status, errcode


class FakeHomeserver:
    """One ordered event stream; sync tokens are ``s<last position delivered>``."""

    def __init__(self):
        self.events = []  # (pos, room_id, event dict)
        self.rooms = {}  # room_id -> {"members": [...], "joined_at": pos}
        self.pos = 0
        self.media = {}
        self.reject_since = False
        self.sync_calls = []
        self.sync_failures = []  # exceptions raised by the next /sync calls, in order
        self.window = None  # per-room timeline cap for incremental syncs (limited=true beyond it)
        self.messages_calls = []
        self.messages_error = None
        self.full_state = False  # set by FakeClient.sync for the call in flight
        self.left = {}  # room_id -> position of our leave

    def leave_room(self, room_id):
        del self.rooms[room_id]
        self.left[room_id] = self.pos

    def add_room(self, room_id, members):
        self.rooms[room_id] = {"members": list(members), "joined_at": self.pos}
        self.left.pop(room_id, None)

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
        if self.sync_failures:
            raise self.sync_failures.pop(0)
        if since is not None and self.reject_since:
            raise FakeMatrixError(400, "M_UNKNOWN", "Invalid stream token")  # Synapse's answer
        after = int(since[1:]) if since else None
        join = {}
        for room_id, room in self.rooms.items():
            if after is None or room["joined_at"] > after:
                timeline = [ev for p, r, ev in self.events if r == room_id][-10:]  # recent window
                join[room_id] = {"timeline": {"events": timeline}}
                continue
            items = [(p, ev) for p, r, ev in self.events if r == room_id and p > after]
            if not items and not self.full_state:
                continue  # an incremental /sync leaves out rooms with nothing new
            entry = {"events": [ev for _, ev in items]}
            if self.window and len(items) > self.window:
                items = items[-self.window:]
                entry = {"events": [ev for _, ev in items], "limited": True, "prev_batch": f"s{items[0][0] - 1}"}
            join[room_id] = {"timeline": entry}
        rooms = {"join": join}
        leave = {r: {"timeline": {"events": []}} for r, p in self.left.items() if after is not None and p >= after}
        if leave:
            rooms["leave"] = leave
        return {"rooms": rooms, "next_batch": f"s{self.pos}"}

    def messages(self, room_id, query):
        """GET /rooms/{id}/messages?dir=b&from=&to=&limit= (backwards pagination)."""
        self.messages_calls.append((room_id, dict(query)))
        if self.messages_error:
            raise self.messages_error
        assert query["dir"] == "b"
        hi, lo, limit = int(query["from"][1:]), int(query["to"][1:]), int(query["limit"])
        items = sorted(((p, ev) for p, r, ev in self.events if r == room_id and lo < p <= hi), reverse=True)
        chunk = items[:limit]
        if not chunk:  # spec: no ``end`` when there are no more events in this direction
            return {"start": query["from"], "chunk": []}
        return {"start": query["from"], "end": f"s{chunk[-1][0] - 1}", "chunk": [ev for _, ev in chunk]}


class FakeAPI:
    def __init__(self, server):
        self.server = server
        self.session = MagicMock()
        self.session.close = AsyncMock()

    async def request(self, method, path, content=None, query_params=None, **_):
        assert str(getattr(method, "value", method)) == "GET"
        prefix, suffix = "/_matrix/client/v3/rooms/", "/messages"
        assert path.startswith(prefix) and path.endswith(suffix), path
        return self.server.messages(unquote(path[len(prefix):-len(suffix)]), query_params)


class FakeClient:
    """Enough of mautrix.client.Client for connect() and real handle_sync dispatch."""

    def __init__(self, server, mxid=None, device_id=None, api=None, state_store=None, sync_store=None, **_):
        self.server = server
        self.mxid = mxid
        self.device_id = device_id
        self.api = FakeAPI(server)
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
        self.server.full_state = full_state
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


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    import plugins.platforms.matrix.adapter as matrix_mod
    monkeypatch.setattr(matrix_mod, "_RESUME_SYNC_BACKOFF", 0, raising=False)


@pytest.fixture
def server():
    s = FakeHomeserver()
    s.add_room(DM, [BOT, ALICE])
    s.add_room(GROUP, [BOT, ALICE, MALLORY])
    return s


@pytest.fixture
def fake_mods(server, monkeypatch):
    import plugins.platforms.matrix.adapter as matrix_mod

    async def download(client, url, limit):  # the adapter streams the body under a size cap, not client.download_media
        return await client.download_media(url)

    monkeypatch.setattr(matrix_mod, "download_mxc_capped", download)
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
    kwargs = {"since": since} if "since" in inspect.signature(adapter._absorb_sync).parameters else {}
    full_state = bool(getattr(adapter, "_needs_initial_sync", False))
    return await adapter._absorb_sync(client, await client.sync(since=since, timeout=0, full_state=full_state), **kwargs)


def _texts(adapter):
    return [e.text for e in adapter.captured]


def _backdate_cursor(adapter, seconds):
    """The last successful /sync happened *seconds* ago (the gateway or its link went away then)."""
    writer = getattr(adapter, "_cursor_writer", None)
    if writer is not None:
        assert writer.wait_idle()
    path = adapter._sync_cursor_path()
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    data["saved_at"] -= seconds
    path.write_text(json.dumps(data), encoding="utf-8")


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
async def test_offline_encrypted_attachment_audio_reaches_agent_after_restart(server, fake_mods):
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
    server.post(NEW_DM, BOT, {"membership": "join"}, age_seconds=40)
    server.events[-1][2].update(type="m.room.member", state_key=BOT)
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
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    data["saved_at"] = time.time() - 3600
    path.write_text(json.dumps(data), encoding="utf-8")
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
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    data["user_id"] = "@someone-else:example.org"
    path.write_text(json.dumps(data), encoding="utf-8")
    server.text(DM, "sent while down", age_seconds=60)
    b = await _run(fake_mods)
    assert b.captured == []
    assert server.sync_calls[-1] is None
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_file_is_private(server, fake_mods):
    a = await _run(fake_mods)
    assert a._cursor_writer.wait_idle()
    path = a._sync_cursor_path()
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    assert set(data) == {"user_id", "next_batch", "saved_at", "rooms", "delivered"}
    assert data["rooms"] == sorted([DM, GROUP]) and data["delivered"] == []
    await _go_down(a)


def _cursor(adapter):
    writer = getattr(adapter, "_cursor_writer", None)
    if writer is not None:
        assert writer.wait_idle()
    return json.loads(adapter._sync_cursor_path().read_text(encoding="utf-8-sig"))["next_batch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    FakeMatrixError(502, None, "Bad Gateway"),
    asyncio.TimeoutError(),
    FakeMatrixError(429, "M_LIMIT_EXCEEDED", "Too many requests"),
])
async def test_transient_resume_failure_at_startup_keeps_cursor(server, fake_mods, failure):
    """A 502, timeout or throttle on the resumed /sync retries from the same cursor."""
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    server.text(DM, "offline-A", age_seconds=60)
    server.sync_failures = [failure]
    b = await _run(fake_mods)
    assert _texts(b) == ["offline-A"]
    assert server.sync_calls[-2:] == [saved, saved]  # never a fresh sync without since
    assert _cursor(b) == f"s{server.pos}"
    await b.disconnect()


@pytest.mark.asyncio
async def test_homeserver_down_through_first_connect_resumes_from_cursor_in_sync_loop(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    server.text(DM, "offline-B", age_seconds=60)
    server.sync_failures = [FakeMatrixError(502, None, "Bad Gateway")] * 3  # every startup attempt
    b = await _run(fake_mods)
    assert b.captured == []
    assert None not in server.sync_calls[-3:] and _cursor(b) == saved  # checkpoint preserved
    assert await b._client.sync_store.get_next_batch() == saved
    await _sync_once(b)  # the homeserver is back: the sync loop resumes from the cursor
    assert _texts(b) == ["offline-B"]
    assert _cursor(b) == f"s{server.pos}"
    await b.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    FakeMatrixError(401, "M_UNKNOWN_TOKEN", "Invalid access token"),
    FakeMatrixError(403, "M_FORBIDDEN", "Forbidden"),
    FakeMatrixError(404, "M_NOT_FOUND", "Not found"),
    FakeMatrixError(400, "M_BAD_JSON", "Bad request"),
])
async def test_auth_and_other_4xx_on_resume_never_fall_back_to_fresh_sync(server, fake_mods, failure):
    """Only an invalid-cursor answer (400 M_UNKNOWN / M_INVALID_PARAM) discards the cursor."""
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    server.text(DM, "offline-C", age_seconds=60)
    server.sync_failures = [failure] * 3
    first = len(server.sync_calls)
    b = await _run(fake_mods)
    assert server.sync_calls[first:] and None not in server.sync_calls[first:]
    assert _cursor(b) == saved
    assert await b._client.sync_store.get_next_batch() == saved
    assert b.captured == []
    await b.disconnect()


@pytest.mark.asyncio
async def test_invalid_param_cursor_falls_back_to_fresh_sync(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.sync_failures = [FakeMatrixError(400, "M_INVALID_PARAM", "since parameter invalid")]
    b = await _run(fake_mods)
    assert server.sync_calls[-1] is None and b.captured == []
    assert _cursor(b) == f"s{server.pos}"
    await b.disconnect()


@pytest.mark.asyncio
async def test_failed_dispatch_keeps_checkpoint_and_refetches_batch(server, fake_mods, monkeypatch):
    a = await _run(fake_mods)
    saved = _cursor(a)
    server.text(DM, "first")
    server.text(DM, "second")
    real = FakeClient.handle_sync
    calls = {"n": 0}

    def broken_once(self, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("dispatch blew up before reaching the events")
        return real(self, data)

    monkeypatch.setattr(FakeClient, "handle_sync", broken_once)
    assert await _sync_once(a) is None
    assert a.captured == [] and _cursor(a) == saved  # a restart now would replay the batch
    await _sync_once(a)  # the loop fetches the same batch again
    assert _texts(a) == ["first", "second"]
    assert _cursor(a) == f"s{server.pos}"
    await a.disconnect()


@pytest.mark.asyncio
async def test_failed_dispatch_moves_on_after_bounded_retries(server, fake_mods, monkeypatch):
    a = await _run(fake_mods)
    server.text(DM, "poison")

    def always_broken(self, data):
        raise RuntimeError("poison batch")

    monkeypatch.setattr(FakeClient, "handle_sync", always_broken)
    results = [await _sync_once(a) for _ in range(3)]
    assert results == [None, None, f"s{server.pos}"]
    assert _cursor(a) == f"s{server.pos}"
    await a.disconnect()


@pytest.mark.asyncio
async def test_offline_federated_event_with_old_origin_ts_is_delivered(server, fake_mods):
    """Ordering is by stream position: a late-federated event carries an older timestamp."""
    a = await _run(fake_mods)
    await _go_down(a, downtime=60)
    server.text(GROUP, "federated late", age_seconds=600)  # origin ts before the cursor's save time
    b = await _run(fake_mods)
    assert _texts(b) == ["federated late"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_room_joined_after_resumed_restart_does_not_replay_history(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a, downtime=3600)
    b = await _run(fake_mods)
    server.text("!later:example.org", "history before our join", age_seconds=1800)
    server.add_room("!later:example.org", [BOT, ALICE])
    await _sync_once(b)
    assert b.captured == []
    server.text("!later:example.org", "live in the new room")
    await _sync_once(b)
    assert _texts(b) == ["live in the new room"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_limited_timeline_is_backfilled_after_downtime(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a, downtime=600)
    server.window = 10  # the homeserver returns only the newest 10 with limited=true
    for i in range(25):
        server.text(DM, f"off{i}", age_seconds=500 - i)
    b = await _run(fake_mods)
    assert _texts(b) == [f"off{i}" for i in range(25)]
    assert server.messages_calls and {room for room, _ in server.messages_calls} == {DM}
    await b.disconnect()


@pytest.mark.asyncio
async def test_limited_timeline_gap_that_cannot_be_backfilled_is_logged(server, fake_mods, caplog):
    a = await _run(fake_mods)
    await _go_down(a, downtime=600)
    server.window = 10
    server.messages_error = FakeMatrixError(502, None, "Bad Gateway")
    for i in range(25):
        server.text(DM, f"off{i}", age_seconds=500 - i)
    with caplog.at_level("WARNING", logger="plugins.platforms.matrix.adapter"):
        b = await _run(fake_mods)
    assert _texts(b) == [f"off{i}" for i in range(15, 25)]
    assert any("message gap in " + DM in r.getMessage() for r in caplog.records)
    await b.disconnect()


@pytest.mark.asyncio
async def test_crash_after_handoff_before_checkpoint_does_not_redeliver(server, fake_mods):
    a = await _run(fake_mods)
    server.text(DM, "live-1")
    a._save_sync_cursor = lambda token: None  # the process dies after hand-off, before the checkpoint
    await _sync_once(a)
    assert _texts(a) == ["live-1"]
    await _go_down(a, downtime=30)
    b = await _run(fake_mods)
    assert b.captured == []  # replayed from the old cursor, recognised as already handed off
    server.text(DM, "live-2")
    await _sync_once(b)
    assert _texts(b) == ["live-2"]
    await b.disconnect()


def _encrypted_dispatch(monkeypatch, *, decrypt=True, delay=0.05):
    """mautrix 0.21.1: m.room.encrypted is handled in a background task (wait_sync=False) that
    decrypts and re-dispatches the plaintext event; the sync dispatch never awaits it."""
    real = FakeClient.handle_sync

    def handle_sync(self, data):
        plain_rooms = {}
        for room_id, room in data.get("rooms", {}).get("join", {}).items():
            plain_rooms[room_id] = {"timeline": {"events": [
                e for e in room["timeline"]["events"] if e["type"] != "m.room.encrypted"]}}
            for ev in room["timeline"]["events"]:
                if ev["type"] == "m.room.encrypted" and decrypt:
                    plain = dict(ev, type="m.room.message", content=ev["content"]["_plain"])

                    async def decrypt_then_dispatch(plain=plain, room_id=room_id):
                        await asyncio.sleep(delay)
                        real(self, {"rooms": {"join": {room_id: {"timeline": {"events": [plain]}}}}})

                    asyncio.ensure_future(decrypt_then_dispatch())
        return real(self, {"rooms": {"join": plain_rooms}})

    monkeypatch.setattr(FakeClient, "handle_sync", handle_sync)


def _post_encrypted(server, body, age_seconds=60):
    server.pos += 1
    server.events.append((server.pos, DM, {
        "type": "m.room.encrypted", "event_id": f"$enc{server.pos}", "sender": ALICE,
        "origin_server_ts": int((time.time() - age_seconds) * 1000),
        "content": {"_plain": {"msgtype": "m.text", "body": body}}}))


@pytest.mark.asyncio
async def test_checkpoint_waits_for_delayed_decrypted_handoff(server, fake_mods, monkeypatch):
    _encrypted_dispatch(monkeypatch)
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    _post_encrypted(server, "encrypted-offline")
    b = await _run(fake_mods)
    assert b.captured == [] and _cursor(b) == saved  # not past the undelivered encrypted event
    await asyncio.sleep(0.2)
    assert _texts(b) == ["encrypted-offline"]
    assert _cursor(b) == f"s{server.pos}"
    await b.disconnect()


@pytest.mark.asyncio
async def test_crash_before_decrypted_handoff_replays_encrypted_event(server, fake_mods, monkeypatch):
    _encrypted_dispatch(monkeypatch, decrypt=False)  # the process dies before decryption finishes
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    _post_encrypted(server, "encrypted-offline")
    b = await _run(fake_mods)
    assert b.captured == [] and _cursor(b) == saved
    await _go_down(b)
    _encrypted_dispatch(monkeypatch)
    c = await _run(fake_mods)
    await asyncio.sleep(0.2)
    assert _texts(c) == ["encrypted-offline"]
    await c.disconnect()


@pytest.mark.asyncio
async def test_undecryptable_event_stops_holding_checkpoint_after_timeout(server, fake_mods, monkeypatch):
    import plugins.platforms.matrix.adapter as matrix_mod
    monkeypatch.setattr(matrix_mod, "_ENCRYPTED_HANDOFF_TIMEOUT", 0.0, raising=False)
    _encrypted_dispatch(monkeypatch, decrypt=False)
    a = await _run(fake_mods)
    _post_encrypted(server, "no keys", age_seconds=0)
    await _sync_once(a)
    assert _cursor(a) == f"s{server.pos}"
    await a.disconnect()


@pytest.mark.asyncio
async def test_offline_unlisted_sender_keeps_its_identity_for_gateway_auth(server, fake_mods):
    """allowed_users is enforced by the gateway on handle_message: a replayed event keeps its sender."""
    a = await _run(fake_mods, allowed_users=ALICE)
    await _go_down(a)
    server.text(GROUP, "from-mallory", sender=MALLORY, age_seconds=60)
    server.text(GROUP, "from-alice", age_seconds=50)
    b = await _run(fake_mods, allowed_users=ALICE)
    # Handlers run as concurrent tasks, so the two may finish in either order.
    assert sorted((e.text, e.source.user_id) for e in b.captured) == [("from-alice", ALICE), ("from-mallory", MALLORY)]
    await b.disconnect()


def _cursor_rooms(adapter):
    """Rooms in the checkpoint as written to disk (after the writer thread has flushed it)."""
    assert adapter._cursor_writer.wait_idle()
    return json.loads(adapter._sync_cursor_path().read_text(encoding="utf-8-sig"))["rooms"]


def _sparse_incremental(server):
    """The homeserver answers the next incremental /sync with only the rooms that changed,
    whatever full_state says (the worst case for the deferred initial sync)."""
    real = server.sync

    def sparse(since):
        data = real(since)
        if since is not None:
            data["rooms"]["join"] = {r: v for r, v in data["rooms"]["join"].items() if v["timeline"]["events"]}
        return data

    server.sync = sparse
    return real


@pytest.mark.asyncio
async def test_deferred_startup_sync_keeps_idle_rooms_in_checkpoint(server, fake_mods):
    """Two-room cursor -> 502 through connect -> DM-only incremental sync -> flushed save ->
    fresh process: offline text and audio in the idle group room reach the agent once."""
    a = await _run(fake_mods)
    await _go_down(a)
    assert _cursor_rooms(a) == sorted([DM, GROUP])
    server.text(DM, "offline-A", age_seconds=60)
    server.sync_failures = [FakeMatrixError(502, None, "Bad Gateway")] * 3  # every startup attempt
    b = await _run(fake_mods)
    assert b.captured == []
    real = _sparse_incremental(server)
    await _sync_once(b)
    assert _texts(b) == ["offline-A"]
    rooms_after_sparse_batch = _cursor_rooms(b)  # flushed to disk before the process stops
    await _go_down(b)
    server.sync = real
    server.text(GROUP, "offline group text", age_seconds=60)
    server.media["mxc://example.org/voice-g"] = b"OggS-group"
    server.post(GROUP, ALICE, {
        "msgtype": "m.audio", "body": "voice.ogg", "url": "mxc://example.org/voice-g",
        "info": {"mimetype": "audio/ogg", "size": 10}, "org.matrix.msc3245.voice": {}}, age_seconds=50)
    c = await _run(fake_mods)
    assert len(c.captured) == 2  # concurrent handler tasks: either may finish first
    text, = [e for e in c.captured if e.message_type != MessageType.VOICE]
    voice, = [e for e in c.captured if e.message_type == MessageType.VOICE]
    assert text.text == "offline group text"
    assert open(voice.media_urls[0], "rb").read() == b"OggS-group"
    await _sync_once(c)
    assert len(c.captured) == 2
    await _go_down(c)
    d = await _run(fake_mods)
    assert d.captured == []  # delivered once across all restarts
    await d.disconnect()
    assert rooms_after_sparse_batch == sorted([DM, GROUP])  # the idle group survived the DM-only batch


@pytest.mark.asyncio
async def test_deferred_startup_sync_asks_for_full_state(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.sync_failures = [FakeMatrixError(502, None, "Bad Gateway")] * 3
    b = await _run(fake_mods)
    real, seen = server.sync, []

    def one_sync(since):  # let the real sync loop run one /sync, then stop it
        seen.append(server.full_state)
        b._closing = True
        return real(since)

    server.sync = one_sync
    await b._sync_loop()
    assert seen == [True]  # the deferred initial sync is a full-state one
    b._closing = False
    await b._sync_loop()
    assert seen == [True, False]  # later syncs are incremental
    await b.disconnect()


@pytest.mark.asyncio
async def test_room_left_while_down_leaves_checkpoint_and_rejoin_skips_history(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a)
    server.leave_room(GROUP)
    server.sync_failures = [FakeMatrixError(502, None, "Bad Gateway")] * 3
    b = await _run(fake_mods)
    await _sync_once(b)
    assert _cursor_rooms(b) == [DM]
    await _go_down(b)
    server.text(GROUP, "said while we were out", age_seconds=600)
    server.add_room(GROUP, [BOT, ALICE, MALLORY])
    server.post(GROUP, BOT, {"membership": "join"}, age_seconds=40)
    server.events[-1][2].update(type="m.room.member", state_key=BOT)
    server.text(GROUP, "after the rejoin", age_seconds=30)
    c = await _run(fake_mods)
    assert _texts(c) == ["after the rejoin"]
    assert _cursor_rooms(c) == sorted([DM, GROUP])
    await c.disconnect()


def _empty_pages_first(server, n):
    """The first *n* /messages pages come back empty with an end token that still moves (the
    homeserver filtered every event in that range). ``s0<pos>`` names the same stream position."""
    real, calls = server.messages, {"n": 0}

    def messages(room_id, query):
        calls["n"] += 1
        if calls["n"] <= n:
            server.messages_calls.append((room_id, dict(query)))
            return {"start": query["from"], "end": "s0" + query["from"][1:], "chunk": []}
        return real(room_id, query)

    server.messages = messages


@pytest.mark.asyncio
async def test_backfill_continues_past_empty_page_with_advancing_end(server, fake_mods):
    a = await _run(fake_mods)
    await _go_down(a, downtime=600)
    server.window = 10
    for i in range(25):
        server.text(DM, f"off{i}", age_seconds=500 - i)
    _empty_pages_first(server, 1)
    b = await _run(fake_mods)
    assert _texts(b) == [f"off{i}" for i in range(25)]
    await b.disconnect()


@pytest.mark.asyncio
async def test_backfill_of_only_empty_pages_is_bounded_and_logged_as_gap(server, fake_mods, caplog):
    import plugins.platforms.matrix.adapter as matrix_mod
    a = await _run(fake_mods)
    await _go_down(a, downtime=600)
    server.window = 10
    for i in range(25):
        server.text(DM, f"off{i}", age_seconds=500 - i)
    _empty_pages_first(server, 10 ** 6)
    with caplog.at_level("WARNING", logger="plugins.platforms.matrix.adapter"):
        b = await _run(fake_mods)
    assert len(server.messages_calls) == matrix_mod._BACKFILL_PAGES
    assert _texts(b) == [f"off{i}" for i in range(15, 25)]
    assert any("message gap in " + DM in r.getMessage() for r in caplog.records)
    await b.disconnect()


def _fail_handoff_once(adapter, body, exc):
    """The agent hand-off raises (or is cancelled) the first time it sees *body*."""
    real, seen = adapter.handle_message, set()

    async def handle(event):
        if event.text == body and body not in seen:
            seen.add(body)
            raise exc
        await real(event)

    adapter.handle_message = handle


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [RuntimeError("agent hand-off failed"), asyncio.CancelledError()])
async def test_failed_decrypted_handoff_keeps_checkpoint_for_fresh_process(server, fake_mods, monkeypatch, exc):
    _encrypted_dispatch(monkeypatch)
    a = await _run(fake_mods)
    await _go_down(a)
    saved = _cursor(a)
    _post_encrypted(server, "encrypted-offline")
    b = _make_adapter()
    _fail_handoff_once(b, "encrypted-offline", exc)
    await _run(fake_mods, b)
    await asyncio.sleep(0.2)
    assert b.captured == [] and _cursor(b) == saved  # the failed hand-off still holds the checkpoint
    await _go_down(b)
    c = await _run(fake_mods)
    await asyncio.sleep(0.2)
    assert _texts(c) == ["encrypted-offline"]
    assert _cursor(c) == f"s{server.pos}"
    await _go_down(c)
    d = await _run(fake_mods)
    await asyncio.sleep(0.2)
    assert d.captured == []
    await d.disconnect()


@pytest.mark.asyncio
async def test_failed_plaintext_handoff_is_retried_once_and_successes_are_not(server, fake_mods):
    a = _make_adapter(ignore_user_patterns="^@mallory:")
    await _run(fake_mods, a)
    saved = _cursor(a)
    server.text(DM, "first")
    server.text(GROUP, "ignored sender", sender=MALLORY)
    server.text(DM, "second")
    _fail_handoff_once(a, "second", RuntimeError("agent hand-off failed"))
    assert await _sync_once(a) is None  # the batch is fetched again
    assert _texts(a) == ["first"] and _cursor(a) == saved
    await _sync_once(a)
    assert _texts(a) == ["first", "second"]  # the success is not repeated, the drop stays dropped
    assert _cursor(a) == f"s{server.pos}"
    await a.disconnect()


@pytest.mark.asyncio
async def test_failed_plaintext_handoff_then_crash_retries_in_fresh_process(server, fake_mods):
    a = await _run(fake_mods)
    server.text(DM, "first")
    server.text(DM, "second")
    _fail_handoff_once(a, "second", RuntimeError("agent hand-off failed"))
    assert await _sync_once(a) is None
    await _go_down(a, downtime=30)  # the process dies before the re-fetch
    b = await _run(fake_mods)
    assert _texts(b) == ["second"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_long_hold_behind_encrypted_event_does_not_redeliver_after_restart(server, fake_mods, monkeypatch):
    """Over 256 events handed off while the checkpoint waits on one encrypted event: a restart
    replays them all from the held cursor and delivers only the encrypted one."""
    _encrypted_dispatch(monkeypatch, decrypt=False)
    a = await _run(fake_mods)
    held = _cursor(a)
    _post_encrypted(server, "encrypted-late", age_seconds=0)
    await _sync_once(a)
    for batch in range(3):
        for i in range(100):
            server.text(DM, f"live-{batch}-{i}")
        await _sync_once(a)
    assert len(a.captured) == 300 and _cursor(a) == held
    await _go_down(a, downtime=30)
    _encrypted_dispatch(monkeypatch)
    b = await _run(fake_mods)
    await asyncio.sleep(0.2)
    assert _texts(b) == ["encrypted-late"]
    assert _cursor(b) == f"s{server.pos}"
    assert len(json.loads(b._sync_cursor_path().read_text(encoding="utf-8-sig"))["delivered"]) <= 1
    await b.disconnect()


@pytest.mark.asyncio
async def test_cursor_without_room_list_never_delivers_pre_join_history(server, fake_mods):
    """A cursor with no ``rooms`` (written only by an unmerged head of this change; main never
    persisted a cursor) treats every room as joined meanwhile: nothing from before our join."""
    a = await _run(fake_mods)
    await _go_down(a)
    path = a._sync_cursor_path()
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    del data["rooms"]
    path.write_text(json.dumps(data), encoding="utf-8")
    server.text(GROUP, "older room history", age_seconds=200)
    server.text(NEW_DM, "history from before our join", age_seconds=86400)
    server.add_room(NEW_DM, [BOT, ALICE])
    server.post(NEW_DM, BOT, {"membership": "join"}, age_seconds=40)
    server.events[-1][2].update(type="m.room.member", state_key=BOT)
    server.text(NEW_DM, "after our join", age_seconds=30)
    b = await _run(fake_mods)
    assert _texts(b) == ["after our join"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_reinvite_while_down_after_deferred_startup_is_joined(server, fake_mods):
    """Kicked and re-invited while down, 502 through connect: the restored room list must not
    make the authorized re-invite look like a room we are already in."""
    a = await _run(fake_mods, allowed_users=ALICE)
    await _go_down(a)
    server.sync_failures = [FakeMatrixError(502, None, "Bad Gateway")] * 3
    b = await _run(fake_mods, allowed_users=ALICE)
    assert GROUP in b._joined_rooms  # seeded from the checkpoint
    joins = []
    b._schedule_invite_join = lambda room_id, **kw: joins.append((room_id, kw.get("inviter")))
    real = server.sync

    def with_invite(since):
        data = real(since)
        data["rooms"]["join"].pop(GROUP, None)
        data["rooms"]["invite"] = {GROUP: {"invite_state": {"events": [{
            "type": "m.room.member", "state_key": BOT, "sender": ALICE,
            "content": {"membership": "invite"}}]}}}
        return data

    server.sync = with_invite
    await _sync_once(b)
    assert GROUP not in b._joined_rooms
    assert joins == [(GROUP, ALICE)]
    await b.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("he,cancels", [
    ("joined long ago", False), ("joined long ago, first sync fails", False),
    ("wrote while it was down", True), ("writes after the restart", True)])
async def test_only_what_he_did_since_the_filing_cancels_an_ask_at_a_restart(
        server, fake_mods, tmp_path, monkeypatch, he, cancels):
    """The first /sync repeats old state of every room, so its events count from when they were sent."""
    import plugins.platforms.matrix.adapter_sync as sync_mod
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    fleet = InboxFleet(tmp_path)
    monkeypatch.setattr(sync_mod, "time", types.SimpleNamespace(time=fleet.clock, monotonic=fleet.clock.monotonic))
    joined = {"type": "m.room.member", "sender": ALICE, "state_key": ALICE, "content": {"membership": "join"},
              "origin_server_ts": int(fleet.clock() * 1000)}
    answer = server.sync

    def sync(since):
        data = answer(since)
        if since is None:
            data["rooms"]["join"][DM]["state"] = {"events": [joined]}
        return data

    def writes(at):
        server.text(DM, "hi")
        server.events[-1][2]["origin_server_ts"] = int(at * 1000)

    monkeypatch.setattr(server, "sync", sync)
    fleet.start()
    await fleet.run(60)
    fleet.file("A47")
    await fleet.run(600)
    if he == "wrote while it was down":
        writes(fleet.clock() - 60)
    reach = fleet.start()
    reach.owner_ids = {"matrix": frozenset({ALICE})}
    monkeypatch.setattr(owner_reach, "_active", reach)
    if he.endswith("fails"):
        server.sync_failures = [FakeMatrixError(502)]
    adapter = await _run(fake_mods)
    await fleet.run(60)
    if he == "writes after the restart":
        writes(0)  # by the homeserver's clock before the filing: what is new in the stream counts from now
    await _sync_once(adapter)
    await fleet.settle()
    await fleet.run(3600)
    await adapter.disconnect()
    if cancels:
        assert fleet.sent == [] and fleet.why() == ["owner event: matrix m.room.message on default"]
    else:
        assert fleet.sent == [("text", "A47"), ("call", "A47: Which disk?")]
