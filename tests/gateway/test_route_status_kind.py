"""A line that says which model answers reaches every client as ``route_change``: Desktop, the TUI (and the
dashboard chat that embeds it) and API clients get plain strings, so the kind is all that tells it from a retry line."""
from __future__ import annotations

import pytest

from agent.chat_completion_helpers import _emit_fallback_announce, format_chat_pin_notice
from agent.error_classifier import FailoverReason
from agent.notice_text import NoticeKind, NoticeText
from tests.gateway.test_local_viewer_compaction_status import _local_turn


class _Agent:
    provider, model = "lane-b", "model-b"

    def __init__(self):
        self.seen = []

    def _emit_status(self, message):
        self.seen.append(("lifecycle", message))
        return True


def _announced(**kwargs):
    agent = _Agent()
    _emit_fallback_announce(agent, old_model="model-a", new_model="model-b", old_provider="lane-a",
                            new_provider="lane-b", **kwargs)
    [line] = agent.seen
    return line


def _slot_moved():
    from agent.model_slots import _announce_slot_move
    agent = _Agent()
    _announce_slot_move(agent, "sol", "model-a")
    [line] = agent.seen
    return line


def _lines(tmp_path, monkeypatch):
    """(event type, line, kind the client must get), each line from the code that writes it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    pin = format_chat_pin_notice("model-b", "lane-b", {"model": "model-a", "provider": "lane-a"}, own_fallback=True)
    return [
        (*_announced(reason=FailoverReason.overloaded), "route_change"),
        ("info", pin, "route_change"),
        (*_announced(kind="recovery", recovery_via="restore"), "route_change"),
        (*_slot_moved(), "route_change"),
        ("lifecycle", NoticeText("⏳ Retrying in 5.0s (attempt 1/3)...", NoticeKind.RETRY), "lifecycle"),
    ]


def test_local_viewers_get_the_route_kind(tmp_path, monkeypatch):
    published = []
    turn = _local_turn(published)
    lines = _lines(tmp_path, monkeypatch)[:4]
    for event_type, line, _ in lines:
        turn._status_callback_sync(event_type, line)
    assert [payload for _, payload in published] == [{"kind": kind, "text": str(line)} for _, line, kind in lines]


def test_the_embedded_backend_sends_the_route_kind(tmp_path, monkeypatch):
    from tui_gateway import server
    sent = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: sent.append((event, payload)))
    monkeypatch.setattr(server, "_agent_presentation_enabled", lambda sid, diagnostic=False: True)
    lines = _lines(tmp_path, monkeypatch)
    for event_type, line, _ in lines:
        server._agent_status_update("sid", event_type, line)
    assert sent == [("status.update", {"kind": kind, "text": str(line)}) for _, line, kind in lines]


@pytest.mark.asyncio
async def test_api_clients_get_the_route_kind(tmp_path, monkeypatch):
    from gateway.platforms.api_server import ThreadSafeAsyncQueue
    from gateway.platforms.api_server_openai_routes import OpenAICompatRoutesMixin

    lines = _lines(tmp_path, monkeypatch)

    async def run_agent(*, status_callback, **_):
        for event_type, line, _ in lines:
            status_callback(event_type, line)

    queue = ThreadSafeAsyncQueue()
    task, _ = OpenAICompatRoutesMixin._spawn_stream_agent(None, queue, run_agent=run_agent)
    await task
    got = [await queue.get() for _ in lines]
    assert got == [("__status__", {"kind": kind, "text": str(line)}) for _, line, kind in lines]
