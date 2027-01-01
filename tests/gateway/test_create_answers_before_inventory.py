"""``session.create`` answers its client while the banner inventory is still being built.

On a busy gateway one inventory build took 50 to 78 s (the skill-folder walk waiting for the interpreter lock)
and every ``hermes -z`` waiting on it gave up at 30 s with "Gateway connection failed" (2026-12-31)."""
import asyncio
import threading

import pytest

from acp_adapter.gateway_commands import _tools_text
from gateway import session_local_inventory
from tests.gateway.test_reconnect_inventory_reuse import _make_authority, _rpc
from tui_gateway.contracts.registry import CANONICAL_METHODS
from hermes_cli.gateway_client import DEFAULT_RPC_TIMEOUT

ANSWER_S = 5.0  # hang guard: a create that waits for the held build never answers


@pytest.fixture
def held_build(monkeypatch):
    """Every inventory build blocks until the event is set; the list counts the builds started."""
    release, builds = threading.Event(), []
    real = session_local_inventory.session_inventory

    def build(*args, **kwargs):
        builds.append(1)
        release.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(session_local_inventory, "session_inventory", build)
    yield release, builds
    release.set()


async def _connection(tmp_path, monkeypatch):
    from gateway.session_controls import AuthorityConnection
    _home, store, _runner, authority = await _make_authority(tmp_path, monkeypatch)
    return store, AuthorityConnection(authority, object(), {"user_id": "human"})


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["oneshot", "tool"])
async def test_a_finite_run_builds_no_inventory(tmp_path, monkeypatch, held_build, source):
    _release, builds = held_build
    store, conn = await _connection(tmp_path, monkeypatch)
    try:
        created = await asyncio.wait_for(
            _rpc(conn, "session.create", request_id="z", source=source, cwd=str(tmp_path)), ANSWER_S)
        CANONICAL_METHODS["session.create"].result.model_validate(created)
        assert created["info"]["model"] == "gpt-5.4"
        assert not builds
        assert created["info"].get("tool_count") is None  # unknown, never "0 tools"
    finally:
        await conn.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_chat_opens_without_its_banner_when_the_build_is_slow_and_the_next_open_has_it(
        tmp_path, monkeypatch, held_build):
    release, builds = held_build
    store, conn = await _connection(tmp_path, monkeypatch)
    folder = tmp_path / "folder"
    folder.mkdir()
    try:
        # A process's first build registers tools, and a build during which the tools change is not kept.
        release.set()
        await _rpc(conn, "session.create", request_id="first", source="tui", cwd=str(tmp_path))
        release.clear()
        builds.clear()
        monkeypatch.setattr(session_local_inventory, "_INVENTORY_ANSWER_S", 0.05)
        created = await asyncio.wait_for(
            _rpc(conn, "session.create", request_id="chat", source="tui", cwd=str(folder)), ANSWER_S)
        CANONICAL_METHODS["session.create"].result.model_validate(created)
        assert "tools" not in created["info"] and created["info"]["model"] == "gpt-5.4"
        release.set()  # the build the create started goes on, and answers the next read
        info = await _rpc(conn, "session.info", session_id=created["session_id"])
        assert "read_file" in info["tools"]["file"]
        assert len(builds) == 1
    finally:
        await conn.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_session_info_read_ends_before_its_client_gives_up(tmp_path, monkeypatch, held_build):
    """The read holds its socket's serial lane: unbounded, the chat's first prompt waited behind it."""
    release, _builds = held_build
    store, conn = await _connection(tmp_path, monkeypatch)
    assert session_local_inventory._INVENTORY_READ_S < DEFAULT_RPC_TIMEOUT
    monkeypatch.setattr(session_local_inventory, "_INVENTORY_READ_S", 0.05)
    try:
        created = await _rpc(conn, "session.create", request_id="z", source="oneshot", cwd=str(tmp_path))
        info = await asyncio.wait_for(_rpc(conn, "session.info", session_id=created["session_id"]), ANSWER_S)
        CANONICAL_METHODS["session.info"].result.model_validate(info)
        assert "tools" not in info and info["model"] == "gpt-5.4"
        assert _tools_text(info) != _tools_text({"tools": {}})  # unknown, never "No tools available."
    finally:
        release.set()
        await conn.close()
        store.close_all_db_handles()
