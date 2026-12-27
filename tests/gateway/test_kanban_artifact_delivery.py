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


def test_an_upload_with_no_answer_is_not_sent_again(one_board, monkeypatch, tmp_path):
    channel, _ = _hand_off(monkeypatch, tmp_path, ["a.pdf"], {"a.pdf": [asyncio.TimeoutError()]})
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
