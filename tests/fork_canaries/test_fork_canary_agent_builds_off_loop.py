"""Fork canaries: every agent the gateway builds for itself is built off the event loop, and an abandoned
build is still closed (t_f8274214; the hygiene liveness canary is test_fork_canary_hygiene_build_off_loop.py).

``AIAgent.__init__`` waits on the process-global context-engine load lock (20-60 s measured 2026-09-24).

RED, one per test:
* API runs: in ``api_server_runs._execute_run`` call ``self._create_agent(...)`` directly.
* /compress: in ``_build_manual_compression_agent`` call ``_build_tmp_agent()`` directly.
* cancel: in ``GatewayShutdownMixin._build_agent_off_loop`` use a bare ``await asyncio.to_thread(build)``.
* moved session: drop the ``attempt.session_id`` checks in ``gateway/run_turn.py``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import run as gateway_run
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms import api_server_runs
from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, SessionStore
from run_agent import AIAgent as RealAgent

BUILD_BLOCK_S = 5.0  # only a build on the loop waits this long; off the loop it is released at once
SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm", user_id="12345")


class _Build:
    """The slow stand-in for the agent build: blocks its thread until the test releases it."""

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.released_in_time: list[bool] = []
        self.agents: list = []

    def block(self):
        self.started.set()
        self.released_in_time.append(self.release.wait(BUILD_BLOCK_S))

    async def wait_started(self):
        async with asyncio.timeout(BUILD_BLOCK_S * 2):
            while not self.started.is_set():
                await asyncio.sleep(0.005)


async def _eventually(predicate, what):
    try:
        async with asyncio.timeout(BUILD_BLOCK_S):
            while not predicate():
                await asyncio.sleep(0.005)
    except TimeoutError:
        pytest.fail(what)


@pytest.fixture
def build(monkeypatch):
    build = _Build()

    class SlowBuildAgent:
        def __init__(self, **kwargs):
            build.agents.append(self)
            self.session_id, self._session_db = kwargs["session_id"], kwargs.get("session_db")
            self.closes = 0
            self.tools = None
            self.context_compressor = MagicMock(
                _last_compress_aborted=False, _last_summary_error=None, _last_aux_model_failure_model=None)
            self.compress = lambda messages: messages
            build.block()

        def shutdown_memory_provider(self, *_args):
            pass

        def close(self):
            self.closes += 1
            RealAgent._finalize_owned_session_row(self)  # the real rule for ending the session row

        def _compress_context(self, messages, *_args, **_kwargs):
            return self.compress(messages), None

    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = SlowBuildAgent
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    yield build
    build.release.set()


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    """A runner on a real SessionStore + state.db with one 12-message session."""
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda *_a, **_k: "test-model")
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *_a, **_k: 100)
    config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="fake")})
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=config)
    entry = store.get_or_create_session(SOURCE)
    for i in range(12):
        store.append_to_transcript(
            entry.session_id, {"role": "assistant" if i % 2 else "user", "content": f"{i} " + "x" * 400})
    db = store._db_for_session_id(entry.session_id)
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = config
    runner.adapters = {}
    runner.session_store = store
    runner._session_db = SimpleNamespace(_db=db, get_session=AsyncMock(return_value={"system_prompt": "stored"}))

    async def hygiene():
        return await runner._hmwa_run_session_hygiene(
            MessageEvent(text="hello", source=SOURCE, message_id="1"), SOURCE, entry, entry.session_key,
            store.load_transcript(entry.session_id), entry.session_key, 1)

    async def compress():
        return await runner._handle_compress_command(
            MessageEvent(text="/compress", source=SOURCE, message_id="1"))

    yield SimpleNamespace(runner=runner, store=store, entry=entry, db=db, hygiene=hygiene, compress=compress)
    runner._shutdown_executor()


@pytest.mark.asyncio
async def test_event_loop_keeps_turning_while_compress_builds_its_agent(gateway, build):
    command = asyncio.create_task(gateway.compress())
    await build.wait_started()
    build.release.set()  # reached in time only when the loop turned during the build
    await command
    assert build.released_in_time == [True], "the event loop stood still while /compress built its agent"


def _api_run(adapter):
    adapter._run_streams["run_1"] = queue = api_server_runs._RunStream()
    run = api_server_runs._RunLaunch(
        adapter, "run_1", queue, "sess-1", None, False, "hello", [], False,
        agent_kwargs=dict(session_id="sess-1", room_dispatch=None, room_execution_policy=None),
        request_profile=None, browser_control_principal=None, browser_control_transport_family=None,
        turn_author=None)
    from gateway.platforms import api_server
    task = asyncio.create_task(api_server_runs._execute_run(adapter, run, _api_server=api_server))
    adapter._active_run_tasks["run_1"] = task
    return task


@pytest.fixture
def api(build, monkeypatch):
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter.turns = []
    adapter.parked = []

    def _create_agent(**_kwargs):
        agent = MagicMock(session_id="sess-1")
        agent.run_conversation.side_effect = lambda **_k: adapter.turns.append(1) or {"final_response": "ok"}
        build.block()
        return agent

    monkeypatch.setattr(adapter, "_create_agent", _create_agent)
    monkeypatch.setattr(adapter._memory_sessions, "checkin", adapter.parked.append)
    return adapter


@pytest.mark.asyncio
async def test_event_loop_keeps_turning_while_an_api_run_builds_its_agent(api, build):
    task = _api_run(api)
    await build.wait_started()
    build.release.set()
    await task
    assert build.released_in_time == [True], "the event loop stood still while /v1/runs built its agent"
    assert api._run_statuses["run_1"]["status"] == "completed"
    assert api.turns == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("how, status", [
    ("stop", "cancelled"), ("shutdown", "interrupted"), ("cancel", "cancelled")])
async def test_api_run_ended_during_the_build_starts_no_turn(api, build, how, status):
    task = _api_run(api)
    await build.wait_started()
    if how == "stop":
        api._stopping_run_ids.add("run_1")
    elif how == "shutdown":
        api.interrupt_active_runs("shutdown")
    else:
        task.cancel()
        await asyncio.wait([task])
    build.release.set()
    await asyncio.wait([task])
    assert api._run_statuses["run_1"]["status"] == status
    await _eventually(lambda: api.parked, "the unused agent kept the session's memory manager")
    assert len(api.parked) == 1
    assert api.turns == []
    assert "run_1" not in api._active_run_agents
    await _eventually(lambda: not api_server_runs.api_worker_live_count(), "an API worker is still counted live")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["hygiene", "compress"])
async def test_agent_whose_build_was_cancelled_is_closed_once_and_the_session_stays_open(gateway, build, path):
    turn = asyncio.create_task(getattr(gateway, path)())
    await build.wait_started()
    turn.cancel()
    await asyncio.wait([turn])
    assert turn.cancelled()
    assert gateway.runner._active_deferred_agent_worker_count() == 1, "shutdown cannot see the running build"
    build.release.set()
    agent = build.agents[0]
    await _eventually(lambda: agent.closes, "the agent finished after the cancel and was never closed")
    await _eventually(lambda: not gateway.runner._deferred_agent_cleanup_tasks, "the cleanup never finished")
    assert (len(build.agents), agent.closes) == (1, 1)
    assert gateway.runner._active_deferred_agent_worker_count() == 0
    assert gateway.db.get_session(gateway.entry.session_id)["ended_at"] is None, "the live session row was ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["build", "summary"])
async def test_hygiene_leaves_a_session_that_moved_alone(gateway, build, window):
    """A late compression advances the live entry onto its child while hygiene works on the parent."""
    entry, store, db = gateway.entry, gateway.store, gateway.db
    parent, child = entry.session_id, "child-session"
    before = [m["content"] for m in db.get_messages_as_conversation(parent)]
    db.create_session(child, source="telegram")
    summaries = []

    def _move():
        assert store.advance_compression_session(entry.session_key, parent, child) is entry

    def _summary(messages):
        if window == "summary":
            _move()
        summaries.append(1)
        return messages[-4:]

    turn = asyncio.create_task(gateway.hygiene())
    await build.wait_started()
    build.agents[0].compress = _summary
    if window == "build":
        _move()
    build.release.set()
    await turn
    assert entry.session_id == child, "hygiene pointed the live entry back at the superseded session"
    assert [m["content"] for m in db.get_messages_as_conversation(parent)] == before, "hygiene rewrote it"
    assert summaries == ([] if window == "build" else [1])
    assert build.agents[0].closes == 1
    assert db.get_session(child)["ended_at"] is None
