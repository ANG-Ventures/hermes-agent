"""A handoff's files arrive beside its line, or the chat is told which did not (t_cb0d6d9b).

Every test drives the real notifier loop and the real Discord adapter over a channel double, over a real board.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway import kanban_artifact_delivery
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from tests.gateway.test_kanban_notifier_batch_loss import _gateway, _run_ticks
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn


class Channel:
    """A Discord channel: ``refusals`` maps a file name to the errors its uploads get, in turn; a timed-out one lands."""

    def __init__(self, refusals):
        self.id, self.guild, self.refusals = 555, None, refusals
        self.lines, self.files, self.tries = [], [], []

    async def send(self, content=None, files=None, **_kwargs):
        names = [f.filename for f in files or []]
        self.tries += names
        for name in names:
            if self.refusals.get(name):
                error = self.refusals[name].pop(0)
                self.files += names if isinstance(error, TimeoutError) else []
                raise error
        self.files += names
        if content:
            self.lines.append(content)
        return SimpleNamespace(id=len(self.tries) + len(self.lines), attachments=names)


@pytest.fixture
def one_board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    kb.init_db()


def _hand_off(monkeypatch, tmp_path, names, refusals, *, ticks=3):
    """A card completes with the files ``names``; the channel after ``ticks`` ticks, and the card's id."""
    from plugins.platforms.discord.adapter import DiscordAdapter

    paths = []
    for name in names:
        if not (tmp_path / name).exists():
            (tmp_path / name).write_bytes(b"x")
        paths.append(str(tmp_path / name))
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, boomerang_wake=False, title="t", assignee="worker",
                             session_id="agent:main:discord:group:555")
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id="555", chat_type="group",
                           delivery_mode="notify")
        kb._append_event(conn, tid, "completed", {"summary": "shipped", "artifacts": paths})
    finally:
        conn.close()
    channel = Channel(refusals)
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = MagicMock(get_channel=lambda _id: channel, user=SimpleNamespace(id=1))
    runner = _gateway(None)
    runner.adapters = {Platform.DISCORD: adapter}
    _run_ticks(monkeypatch, None, ticks, runner)
    assert sum("shipped" in line for line in channel.lines) == 1
    return channel, tid


def _notices(channel):
    return [line for line in channel.lines if "shipped" not in line]


def test_a_document_that_never_goes_out_is_reported_in_the_chat(one_board, monkeypatch, tmp_path):
    channel, tid = _hand_off(monkeypatch, tmp_path, ["a.pdf", "b.txt"], {"a.pdf": [RuntimeError("503 upstream")] * 9})
    assert channel.files == ["b.txt"], "the file that went out is not sent again"
    assert len(_notices(channel)) == 1
    assert tid in _notices(channel)[0] and "a.pdf" in _notices(channel)[0] and "b.txt" not in _notices(channel)[0]


def test_only_the_refused_file_is_tried_again(one_board, monkeypatch, tmp_path):
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.pdf", "b.txt"], {"a.pdf": [RuntimeError("503 upstream")]})
    assert sorted(channel.files) == ["a.pdf", "b.txt"] and channel.tries.count("b.txt") == 1
    assert _notices(channel) == []


@pytest.mark.parametrize("text", ["", "Timeout on reading data from socket"])
def test_an_upload_with_no_answer_is_not_sent_again(one_board, monkeypatch, tmp_path, text):
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.pdf"], {"a.pdf": [asyncio.TimeoutError(text)]})
    assert channel.tries == ["a.pdf"]
    assert len(_notices(channel)) == 1 and "no confirmation" in _notices(channel)[0] and "a.pdf" in _notices(channel)[0]


def test_a_file_the_adapter_already_refused_in_the_chat_is_not_reported_twice(one_board, monkeypatch, tmp_path):
    from plugins.platforms.discord.adapter import DiscordAdapter
    monkeypatch.setattr(DiscordAdapter, "_discord_upload_limit_bytes", staticmethod(lambda _channel: 0))
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.pdf"], {})
    assert channel.tries == [] and len(_notices(channel)) == 1 and "a.pdf" in _notices(channel)[0]


def test_one_image_of_a_batch_that_never_goes_out_is_reported(one_board, monkeypatch, tmp_path):
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.png", "b.png"], {"a.png": [RuntimeError("503 upstream")] * 9})
    assert channel.files == ["b.png"]
    assert len(_notices(channel)) == 1 and "a.png" in _notices(channel)[0] and "b.png" not in _notices(channel)[0]


def test_an_image_batch_with_no_answer_is_not_sent_again(one_board, monkeypatch, tmp_path):
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.png", "b.png"], {"a.png": [asyncio.TimeoutError()]})
    assert sorted(channel.files) == ["a.png", "b.png"]
    assert len(_notices(channel)) == 1 and "no confirmation" in _notices(channel)[0]


def test_a_notice_for_one_image_does_not_hide_another(one_board, monkeypatch, tmp_path):
    from plugins.platforms.discord.adapter import DiscordAdapter
    monkeypatch.setattr(DiscordAdapter, "_discord_upload_limit_bytes", staticmethod(lambda _channel: 1))
    (tmp_path / "big.png").write_bytes(b"xx")
    channel, tid = _hand_off(monkeypatch, tmp_path, ["big.png", "small.png"],
                             {"small.png": [RuntimeError("503 upstream")] * 9})
    assert channel.files == []
    ours = [line for line in _notices(channel) if tid in line]
    assert len(ours) == 1 and "small.png" in ours[0] and "big.png" not in ours[0]
    assert sum("big.png" in line for line in _notices(channel)) == 1


def test_a_refused_forum_post_is_not_a_delivered_image():
    from plugins.platforms.discord.adapter import DiscordAdapter

    async def create_thread(**_kwargs):
        raise RuntimeError("403 Missing Access")

    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._is_forum_parent = lambda _channel: True
    forum = SimpleNamespace(id=1, create_thread=create_thread)
    assert "403" in asyncio.run(adapter._post_images(forum, None, [SimpleNamespace(filename="a.png")]))


def _deliver(monkeypatch, tmp_path, name, result):
    """Uploads of ``name`` through an adapter that answers ``result``, and the lines it posted."""
    monkeypatch.setattr(kanban_artifact_delivery, "_RETRY_DELAYS_S", (0, 0))
    (tmp_path / name).write_bytes(b"x")
    uploads, lines = [], []

    async def upload(**kwargs):
        uploads.append(kwargs)
        return result

    async def send(content, **_kwargs):
        lines.append(content)
        return SendResult(success=True)

    adapter = SimpleNamespace(send=send, send_document=upload, send_multiple_images=upload)
    asyncio.run(kanban_artifact_delivery.deliver_artifacts(
        adapter, chat_id="1", metadata={}, paths=[str(tmp_path / name)], task_id="t_1"))
    return len(uploads), lines


def test_a_success_the_platform_did_not_confirm_is_reported(monkeypatch, tmp_path):
    """Telegram and Relay answer so when the receipt of an upload is lost."""
    uploads, lines = _deliver(monkeypatch, tmp_path, "a.pdf", SendResult(success=True, raw_response={"ambiguous": True}))
    assert uploads == 1 and len(lines) == 1 and "no confirmation" in lines[0]


@pytest.mark.parametrize("deferred, uploads, lines", [(True, 1, 0), (False, 3, 1)])
def test_a_photo_telegram_queued_for_later_is_not_uploaded_again(monkeypatch, tmp_path, deferred, uploads, lines):
    path = tmp_path / "a.png"
    raw = {"failed": [(str(path), "503 upstream")], "deferred": [path.as_uri()] if deferred else []}
    tries, posted = _deliver(monkeypatch, tmp_path, "a.png", SendResult(success=False, error="all images failed", raw_response=raw))
    assert (tries, len(posted)) == (uploads, lines)


def test_an_image_batch_with_no_answer_is_not_a_confirmed_delivery(tmp_path):
    from plugins.platforms.discord.adapter import DiscordAdapter

    image = tmp_path / "a.png"
    image.write_bytes(b"x")
    channel = Channel({"a.png": [asyncio.TimeoutError()]})
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._client = MagicMock(get_channel=lambda _id: channel, user=SimpleNamespace(id=1))
    result = asyncio.run(adapter.send_multiple_images("555", [(image.as_uri(), "")]))
    assert not result.success and channel.tries == ["a.png"]
    assert result.raw_response == {"undelivered_images": {image.as_uri(): ""}}


def _deliver_through(adapter, monkeypatch, tmp_path, names):
    """Deliver ``names`` through ``adapter``'s own batch code, and the lines it posted."""
    monkeypatch.setattr(kanban_artifact_delivery, "_RETRY_DELAYS_S", (0, 0))
    lines = []

    async def send(chat_id, content, **_kwargs):
        lines.append(content)
        return SendResult(success=True)

    for name in names:
        (tmp_path / name).write_bytes(b"x")
    adapter.send = send
    asyncio.run(kanban_artifact_delivery.deliver_artifacts(
        adapter, chat_id="1", metadata={}, paths=[str(tmp_path / name) for name in names], task_id="t_1"))
    return lines


def test_a_relay_image_whose_receipt_is_lost_is_reported(monkeypatch, tmp_path):
    from tests.gateway.relay.test_relay_media import _adapter

    adapter, stub, _fake = _adapter()
    stub.next_media_result = {"success": False, "error": "relay outbound timed out", "ambiguous": True}
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["a.png"])
    assert [action["op"] for action in stub.sent] == ["send_media"]
    assert len(lines) == 1 and "no confirmation" in lines[0] and "a.png" in lines[0]


@pytest.mark.parametrize("refusals, posts, told", [(1, [["b.png"], ["a.png"]], 0), (9, [["b.png"]], 1)])
def test_an_image_mattermost_refused_beside_an_accepted_one_is_still_owed(monkeypatch, tmp_path, refusals, posts, told):
    from plugins.platforms.mattermost.adapter import MattermostAdapter

    adapter, left, posted = MattermostAdapter(PlatformConfig(enabled=True, token="t")), [refusals], []

    async def upload(_chat_id, _data, name, _content_type):
        if name == "a.png" and left[0]:
            left[0] -= 1
            return None
        return name

    async def post(_chat_id, _text, _reply_to, _metadata, file_ids):
        posted.append(file_ids)
        return {"id": "post"}

    adapter._upload_file, adapter._post_message = upload, post
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["a.png", "b.png"])
    assert posted == posts, "the accepted image is posted once"
    assert len(lines) == told and all("a.png" in line and "b.png" not in line for line in lines)


@pytest.mark.parametrize("platform, error", [("matrix", "refused"), ("slack", "refused"), ("signal", "")])
def test_a_native_batch_names_the_image_it_lost(monkeypatch, tmp_path, platform, error):
    """Signal retries a batch itself and cannot tell a refusal from a lost answer, so it reports no answer."""
    from importlib import import_module

    bad, good = (tmp_path / "bad.png", tmp_path / "good.png")
    for path in (bad, good):
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
    config = PlatformConfig(enabled=True, token="t", extra={"http_url": "http://x", "account": "+1", "homeserver": "https://x"})
    module = import_module(f"plugins.platforms.{platform}.adapter")
    adapter = getattr(module, f"{platform.capitalize()}Adapter")(config)

    async def one(chat_id, image_path, **_kwargs):
        return SendResult(success="bad" not in image_path, error="refused" if "bad" in image_path else None)

    adapter.send_image_file = one
    if platform == "slack":
        adapter._app = MagicMock()

        async def refuse(**_kwargs):
            raise RuntimeError("batch refused")

        async def same(chat_id, _metadata):
            return chat_id

        adapter._dm_target, adapter._client_for = same, lambda *_a: SimpleNamespace(files_upload_v2=refuse)
    if platform == "signal":
        async def batch(_scheduler, params, _n, _label):
            return "bad" not in params["attachments"][0]

        async def nothing(*_args):
            return None

        monkeypatch.setattr(module, "SIGNAL_MAX_ATTACHMENTS_PER_MSG", 1)
        adapter._send_attachment_batch, adapter._stop_typing_indicator = batch, nothing
    result = asyncio.run(adapter.send_multiple_images("+1555", [(p.as_uri(), "") for p in (bad, good)]))
    assert result.success and result.raw_response == {"undelivered_images": {bad.as_uri(): error}}


def test_a_forum_post_whose_connection_timed_out_is_tried_again(monkeypatch, tmp_path):
    """The post never left, so the image is still owed; the chat is not told that it may have arrived."""
    from aiohttp import ConnectionTimeoutError
    from plugins.platforms.discord.adapter import DiscordAdapter

    faults, posts = [ConnectionTimeoutError("Connection timeout to host")], []

    async def create_thread(files, **_kwargs):
        if faults:
            raise faults.pop()
        posts.append([f.filename for f in files])
        return SimpleNamespace(id=2, message=SimpleNamespace(id=3, attachments=files), thread=SimpleNamespace(id=2))

    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="***"))
    forum = SimpleNamespace(id=1, guild=None, create_thread=create_thread)
    adapter._client = MagicMock(get_channel=lambda _id: forum, user=SimpleNamespace(id=1))
    adapter._is_forum_parent = lambda _channel: True
    assert _deliver_through(adapter, monkeypatch, tmp_path, ["a.png"]) == []
    assert posts == [["a.png"]]


def test_an_image_slack_only_warned_about_is_named_and_not_warned_about_again(monkeypatch, tmp_path):
    """The receipt of "Couldn't deliver the image" is not the image's, and that line does not say which one."""
    from plugins.platforms.slack.adapter import SlackAdapter

    adapter, tries = SlackAdapter(PlatformConfig(enabled=True, token="t")), []

    async def upload(file_uploads=None, file=None, **_kwargs):
        if file_uploads:
            raise RuntimeError("batch refused")
        tries.append(file.rsplit("/", 1)[-1])
        if "bad" in file:
            raise RuntimeError("refused")
        return {"ok": True}

    async def same(chat_id, _metadata):
        return chat_id

    adapter._app = MagicMock()
    adapter._dm_target, adapter._client_for = same, lambda *_a: SimpleNamespace(files_upload_v2=upload)
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["good.png", "bad.png"])
    assert tries == ["good.png", "bad.png"]
    assert len(lines) == 2 and "bad.png" not in lines[0]
    assert "could not send" in lines[1] and "bad.png" in lines[1] and "good.png" not in lines[1]


def test_a_document_slack_already_named_in_its_warning_is_not_reported_twice(monkeypatch, tmp_path):
    from plugins.platforms.slack.adapter import SlackAdapter

    async def refuse(**_kwargs):
        raise RuntimeError("refused")

    async def same(chat_id, _metadata):
        return chat_id

    adapter = SlackAdapter(PlatformConfig(enabled=True, token="t"))
    adapter._app = MagicMock()
    adapter._dm_target, adapter._client_for = same, lambda *_a: SimpleNamespace(files_upload_v2=refuse)
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["a.pdf"])
    assert len(lines) == 1 and "a.pdf" in lines[0]


class _Answer:
    """An aiohttp response, or the ``error`` met while it is awaited."""

    status = 201

    def __init__(self, body=None, error=None):
        self.body, self.error = body, error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self.body


@pytest.mark.parametrize("error, posts, told", [("SocketTimeoutError", 1, 1), ("ConnectionTimeoutError", 2, 0)])
def test_a_mattermost_file_is_posted_again_only_if_the_post_never_left(monkeypatch, tmp_path, error, posts, told):
    import aiohttp
    from plugins.platforms.mattermost.adapter import MattermostAdapter

    adapter, faults, seen = MattermostAdapter(PlatformConfig(enabled=True, token="t")), [getattr(aiohttp, error)("timeout")], []

    def post(url, **_kwargs):
        if url.endswith("/files"):
            return _Answer({"file_infos": [{"id": "f"}]})
        seen.append(url)
        return _Answer(error=faults.pop()) if faults else _Answer({"id": "p"})

    adapter._session = SimpleNamespace(post=post)
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["report.pdf"])
    assert len(seen) == posts and len(lines) == told and all("no confirmation" in line for line in lines)


@pytest.mark.parametrize("error, posts, told", [("ReadTimeout", 1, 1), ("ConnectTimeout", 2, 0)])
def test_a_signal_file_is_sent_again_only_if_the_request_never_left(monkeypatch, tmp_path, error, posts, told):
    import httpx
    from plugins.platforms.signal.adapter import SignalAdapter

    adapter = SignalAdapter(PlatformConfig(enabled=True, extra={"http_url": "http://x", "account": "+1"}))
    faults, seen = [getattr(httpx, error)("timeout")], []

    async def post(_url, json, **_kwargs):
        if json["method"] == "send":
            seen.append(json)
            if faults:
                raise faults.pop()
        return httpx.Response(200, json={"result": {"timestamp": 1}}, request=httpx.Request("POST", "http://x"))

    adapter.client = SimpleNamespace(post=post)
    lines = _deliver_through(adapter, monkeypatch, tmp_path, ["report.pdf"])
    assert len(seen) == posts and len(lines) == told and all("no confirmation" in line for line in lines)


def test_only_the_telegram_images_without_a_receipt_are_reported(monkeypatch, tmp_path):
    from telegram.error import TimedOut
    from plugins.platforms.telegram.adapter import TelegramAdapter

    adapter, albums = TelegramAdapter(PlatformConfig(enabled=True, token="1:t")), []

    async def album(media, **_kwargs):
        albums.append(len(media))
        if len(albums) == 2:
            raise TimedOut
        return [SimpleNamespace(message_id=1)]

    adapter._bot = MagicMock(send_media_group=album)
    adapter._compress_image_to_jpeg = lambda _path: None
    names = [f"{n:02}.png" for n in range(11)]
    lines = _deliver_through(adapter, monkeypatch, tmp_path, names)
    assert albums == [10, 1]
    assert len(lines) == 1 and "no confirmation" in lines[0]
    assert [name for name in names if name in lines[0]] == ["10.png"]
