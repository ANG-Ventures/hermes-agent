"""API-server agent turns must not occupy asyncio's default executor (#144362).

The session handlers do their SessionDB work with ``asyncio.to_thread`` (the default pool). If live
turns hold that pool, every /api/sessions read queues behind a whole turn.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.platforms import api_server_runs as api_runs
from tests.waiting import wait_until


@pytest.mark.asyncio
async def test_cron_fire_body_keeps_contextvars_off_the_default_pool():
    import contextvars

    var = contextvars.ContextVar("probe_scope", default="unset")
    var.set("profile-a")
    seen = {}

    def _fire(job, *, adapters, loop):
        seen.update(job=job, scope=var.get(), adapters=adapters)
        return "fired"

    out = await api_runs.on_turn_executor(_fire, "job-1", adapters={"a": 1}, loop=asyncio.get_running_loop())
    assert out == "fired"
    assert seen["scope"] == "profile-a" and seen["job"] == "job-1" and seen["adapters"] == {"a": 1}


@pytest.mark.asyncio
async def test_adapter_disconnect_leaves_no_api_turn_thread_behind():
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    loop = asyncio.get_running_loop()
    ran_on = []
    await api_runs._submit_api_worker(loop, lambda: ran_on.append(threading.current_thread()))
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    await adapter.disconnect()
    ran_on[0].join(5)
    assert not ran_on[0].is_alive(), "an idle API turn thread outlived the adapter's disconnect"
    assert await api_runs._submit_api_worker(loop, lambda: "ran") == "ran", "no API turn ran after it"


class _StartedThenPausedExecutor(api_runs._UnboundedThreadExecutor):
    """Its worker marks the item RUNNING, then waits on ``gate`` before calling it: a worker that has
    taken the item but not yet entered it, the window a handler cancellation can land in."""

    def __init__(self) -> None:
        super().__init__(thread_name_prefix="probe-paused")
        self.started, self.gate = threading.Event(), threading.Event()

    def submit(self, fn, /, *args, **kwargs):
        def _paused():
            self.started.set()
            self.gate.wait(10)
            return fn(*args, **kwargs)

        return super().submit(_paused)


@pytest.mark.asyncio
async def test_cancel_as_the_worker_starts_keeps_its_live_count(monkeypatch):
    executor = _StartedThenPausedExecutor()
    monkeypatch.setattr(api_runs, "_API_TURN_EXECUTOR", executor)
    before = api_runs.api_worker_live_count()
    ran = threading.Event()
    turn = api_runs._submit_api_worker(asyncio.get_running_loop(), ran.set)
    try:
        assert await asyncio.to_thread(executor.started.wait, 5)
        turn.cancel()  # the handler goes away while the worker is about to run the turn
        with pytest.raises(asyncio.CancelledError):
            await turn
        for _ in range(3):  # a settled future raises without yielding: let its done callbacks run
            await asyncio.sleep(0)
        assert api_runs.api_worker_live_count() == before + 1, "a starting worker read as gone: shutdown would close its SessionDB"
    finally:
        executor.gate.set()
    assert await asyncio.to_thread(ran.wait, 5)
    wait_until(lambda: api_runs.api_worker_live_count() == before, timeout=5, what="the worker released its count")
    executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_an_api_run_builds_its_agent_inside_the_requests_context():
    """The build moved to a worker thread; the request's context variables (session, platform) go with it."""
    import contextlib
    import contextvars
    from gateway.platforms.api_server_runs import _build_run_agent

    request = contextvars.ContextVar("request", default=None)
    seen = []

    class Server:
        _profile_scope = staticmethod(lambda profile: contextlib.nullcontext())

        def _create_agent(self, **_kwargs):
            seen.append((request.get(), threading.current_thread() is threading.main_thread()))
            return "agent"

    request.set("req-1")
    run = SimpleNamespace(request_profile=None, agent_kwargs={})
    assert await _build_run_agent(Server(), run, asyncio.get_running_loop()) == "agent"
    assert seen == [("req-1", False)]
