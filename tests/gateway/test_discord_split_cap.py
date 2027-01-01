"""Discord split delivery never cuts a reply off (issue #86581, #152012).

The #86581 incident delivered 60,698 chars as 31 messages. A reply that needs more than
``MAX_SPLIT_MESSAGES`` now goes out as one file (``test_reply_file_handoff.py``); when that upload
fails the gateway falls back to ``send()``, which must then deliver every chunk, in order, with no
truncation notice (Teknium's ruling on PR #153476: Discord matches Telegram). discord.py's
rate-limit buckets pace the sends.
"""

from __future__ import annotations

import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from gateway.config import PlatformConfig


def _ensure_discord_mock():
    if "discord" in sys.modules and hasattr(sys.modules["discord"], "__file__"):
        return
    discord_mod = MagicMock()
    discord_mod.Intents.default.return_value = MagicMock()
    discord_mod.Client = MagicMock
    discord_mod.File = MagicMock
    discord_mod.DMChannel = type("DMChannel", (), {})
    discord_mod.Thread = type("Thread", (), {})
    discord_mod.ForumChannel = type("ForumChannel", (), {})
    ext_mod = MagicMock()
    commands_mod = MagicMock()
    commands_mod.Bot = MagicMock
    ext_mod.commands = commands_mod
    sys.modules.setdefault("discord", discord_mod)
    sys.modules.setdefault("discord.ext", ext_mod)
    sys.modules.setdefault("discord.ext.commands", commands_mod)


_ensure_discord_mock()

from gateway.platforms.base import mark_commentary_send
from plugins.platforms.discord.adapter import DiscordAdapter


MAX = DiscordAdapter.MAX_MESSAGE_LENGTH
CAP = DiscordAdapter.MAX_SPLIT_MESSAGES
_TAG = re.compile(r" \((\d+)/(\d+)\)$")


def _make_adapter():
    return DiscordAdapter(PlatformConfig(enabled=True, token="***"))


def _huge_content(chars: int = 60_000) -> str:
    # Distinct filler — this test is about SIZE, not repetition.  The last
    # token is a sentinel standing in for the reply's conclusion.
    body = " ".join(f"word-{i}-" + "x" * 12 for i in range(chars // 20))
    return body + " FINAL-CONCLUSION-SENTINEL"


def _assert_tags_consistent(messages):
    """Every tagged message carries (i/total) with one shared total that
    equals the number of tagged messages, numbered 1..total in order."""
    tags = [_TAG.search(m) for m in messages]
    tagged = [(int(t.group(1)), int(t.group(2))) for t in tags if t]
    if not tagged:
        return
    totals = {total for _, total in tagged}
    assert totals == {len(tagged)}, f"inconsistent chunk totals: {tagged}"
    assert [i for i, _ in tagged] == list(range(1, len(tagged) + 1)), tagged


class TestSendDeliversEveryChunk:
    @pytest.mark.asyncio
    async def test_send_delivers_every_chunk_past_the_cap(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        sends = []

        async def fake_send(*, content, reference=None):
            sends.append(content)
            return SimpleNamespace(id=9000 + len(sends))

        channel = SimpleNamespace(id=555, send=AsyncMock(side_effect=fake_send))
        adapter._client = SimpleNamespace(
            get_channel=lambda _cid: channel,
            fetch_channel=AsyncMock(),
        )

        content = _huge_content()
        result = await adapter.send("555", content)

        assert result.success is True
        assert len(sends) > CAP
        assert sends == adapter.truncate_message(adapter.format_message(content), MAX)


class TestForumDeliversEveryChunk:
    @pytest.mark.asyncio
    async def test_send_to_forum_delivers_every_followup_chunk(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        thread_sends = []

        async def fake_thread_send(*, content, reference=None):
            thread_sends.append(content)
            return SimpleNamespace(id=8000 + len(thread_sends))

        thread_channel = SimpleNamespace(
            id=777, send=AsyncMock(side_effect=fake_thread_send)
        )
        forum_channel = SimpleNamespace(
            id=666,
            type=SimpleNamespace(value=15),
            create_thread=AsyncMock(return_value=SimpleNamespace(
                id=777,
                thread=thread_channel,
                message=SimpleNamespace(id=8000),
            )),
        )

        content = _huge_content()
        result = await adapter._send_to_forum(forum_channel, content)

        assert result.success is True
        # The starter carries chunk 1; every later chunk follows in the thread.
        chunks = adapter.truncate_message(adapter.format_message(content), MAX)
        assert forum_channel.create_thread.call_args.kwargs["content"] == chunks[0]
        assert thread_sends == chunks[1:]


class TestEditOverflowDeliversEveryChunk:
    @pytest.mark.asyncio
    async def test_edit_overflow_split_delivers_every_chunk(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        edits = []
        sends = []

        async def fake_edit(*, content):
            edits.append(content)

        async def fake_send(*, content, reference=None):
            sends.append(content)
            return SimpleNamespace(id=9000 + len(sends))

        msg = SimpleNamespace(id=42, edit=AsyncMock(side_effect=fake_edit))
        channel = SimpleNamespace(id=555, send=AsyncMock(side_effect=fake_send))

        content = _huge_content()
        result = await adapter._edit_overflow_split(channel, msg, "42", content)

        assert result.success is True
        # 1 in-place edit + every remaining chunk as a continuation send.
        chunks = adapter.truncate_message(adapter.format_message(content), MAX)
        assert edits == chunks[:1]
        assert sends == chunks[1:]


class TestCommentaryDeliversEveryChunk:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("chars", [100, 5_000, 22_000])
    async def test_interim_commentary_takes_the_normal_split(self, monkeypatch, tmp_path, chars):
        """Narration is split like any reply (t_9b9322a1): never collapsed to one message with a
        "continued in session log" footer, and its end always arrives (t_784a01bd)."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        sends = []

        async def fake_send(*, content, reference=None):
            sends.append(content)
            return SimpleNamespace(id=9000 + len(sends))

        channel = SimpleNamespace(send=fake_send, fetch_message=AsyncMock())
        adapter._client = SimpleNamespace(get_channel=lambda _cid: channel, fetch_channel=AsyncMock(return_value=channel))
        content = _huge_content(chars)

        result = await adapter.send("555", content, metadata=mark_commentary_send(None))

        assert result.success is True
        assert sends == adapter.truncate_message(adapter.format_message(content), MAX)
        assert "FINAL-CONCLUSION-SENTINEL" in sends[-1]
        _assert_tags_consistent(sends)


class TestForumPostWithARefusedPart:
    """A 4-part cron report on a local connection: Discord refused part 2, and the reader saw part 1 only."""

    def _forum(self, adapter, faults):
        posted, tries = [], []

        async def send(content=None, **_):
            tries.append(content)
            if fault := faults.pop(len(tries), None):
                raise fault
            posted.append(content[:2])
            return SimpleNamespace(id=9000 + len(tries))

        async def create_thread(name=None, content=None, **_):
            return SimpleNamespace(id=77, thread=post, message=await send(content))
        post = SimpleNamespace(id=77, type=11, guild=None, parent=None, parent_id=555, send=send)
        forum = SimpleNamespace(id=555, type=15, guild=None, create_thread=create_thread)
        adapter._client = MagicMock(get_channel={555: forum, 77: post}.get, user=SimpleNamespace(id=1))
        return posted

    TEXT = "\n\n".join(f"P{i} " + "x" * 1500 for i in range(4))

    @pytest.mark.asyncio
    async def test_the_later_parts_are_posted_and_the_refused_one_is_named(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        posted = self._forum(adapter, {2: RuntimeError("400 Bad Request (error code: 200000): blocked by AutoMod")})
        result = await adapter.send("555", self.TEXT)
        assert posted == ["P0", "P2", "P3"]
        assert not result.success and "200000" in result.error
        raw = result.raw_response
        assert [part[:2] for part in raw["undelivered_chunks"]] == ["P1"]
        assert (raw["delivered_chunks"], raw["total_chunks"]) == (3, 4)

    @pytest.mark.asyncio
    async def test_a_part_whose_answer_was_lost_is_not_called_refused(self, monkeypatch, tmp_path):
        """Discord may have it: it is not named as missing, nor posted again."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        posted = self._forum(adapter, {2: aiohttp.ServerDisconnectedError()})
        result = await adapter._send_with_retry("555", self.TEXT, base_delay=0)
        assert posted == ["P0"] and not result.success
        assert "undelivered_chunks" not in result.raw_response

    @pytest.mark.asyncio
    async def test_a_lost_connection_after_it_still_stops_and_the_rest_goes_on_in_the_post(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        adapter = _make_adapter()
        refused = RuntimeError("400 Bad Request (error code: 200000): blocked by AutoMod")
        posted = self._forum(adapter, {2: refused, 3: ConnectionResetError("connection reset"), 4: refused})
        result = await adapter._send_with_retry("555", self.TEXT, base_delay=0)
        assert posted == ["P0", "P2", "P3"]
        assert not result.success and [part[:2] for part in result.raw_response["undelivered_chunks"]] == ["P1"]
