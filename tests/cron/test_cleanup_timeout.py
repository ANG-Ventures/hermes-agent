"""Regression tests for bounded cron post-run cleanup.

A cron worker must release its in-memory dispatch guard even when SQLite or an
agent resource finalizer stops returning after the model turn has ended.

The bound is proven by ordering, not by a stopwatch: the caller must return
while the deliberately hung finalizer is still parked on its release Event
(``returned`` unset). ``run_job`` also assembles the prompt (notepad SQLite,
config load), so a whole-run ``elapsed < 0.5`` ceiling measured disk I/O
unrelated to cleanup and flaked on loaded CI runners.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cron.scheduler import _teardown_cron_agent, run_job
from cron.scheduler_detached_worker import defer_teardown_to_running_worker


_RUNTIME = {
    "api_key": "test-key",
    "base_url": "https://example.invalid/v1",
    "provider": "openrouter",
    "api_mode": "chat_completions",
}

# Generous guards: orders of magnitude above the 0.02s cleanup timeout so load
# cannot trip them, but finite so a regression fails by name instead of hanging.
HANG_GUARD_SECONDS = 5.0
SCHEDULING_GUARD_SECONDS = 10.0


@contextmanager
def _owner_execution(db, job, execution_id=None):
    from gateway import session_cron
    owner = SimpleNamespace(db=db)
    token = session_cron._execution.set((owner, "cleanup-session", job["id"], execution_id))
    try:
        yield
    finally:
        session_cron._execution.reset(token)


class HangingSessionDB:
    def __init__(self, release: threading.Event):
        self.release = release
        self.entered = threading.Event()
        self.returned = threading.Event()

    def get_compression_tip(self, _session_id):
        try:
            self.entered.set()
            self.release.wait(timeout=HANG_GUARD_SECONDS)
            return
        finally:
            self.returned.set()

    def end_session(self, *_args, **_kwargs):
        return None

    def close(self):
        return None


class HangingAgent:
    def __init__(self, release: threading.Event):
        self.release = release
        self.entered = threading.Event()
        self.returned = threading.Event()

    def close(self):
        try:
            self.entered.set()
            self.release.wait(timeout=HANG_GUARD_SECONDS)
        finally:
            self.returned.set()


def test_run_job_bounds_sessiondb_finalization(tmp_path):
    release = threading.Event()
    fake_db = HangingSessionDB(release)
    fake_db.db_path = tmp_path / "state.db"
    job = {"id": "cleanup-sessiondb-hang", "name": "test", "prompt": "hello"}

    try:
        with _owner_execution(fake_db, job), \
             patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("hermes_state_registry.acquire", return_value=fake_db), \
             patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value=_RUNTIME), \
             patch("run_agent.AIAgent") as mock_agent_cls, \
             patch("cron.scheduler._cron_cleanup_timeout_seconds", return_value=0.02):
            mock_agent = MagicMock()
            mock_agent.run_conversation.return_value = {"final_response": "ok"}
            mock_agent_cls.return_value = mock_agent

            success, _output, final_response, error = run_job(job)

        assert fake_db.entered.wait(timeout=SCHEDULING_GUARD_SECONDS)
        assert not release.is_set()
        assert not fake_db.returned.is_set(), (
            "run_job waited for the hung SessionDB finalizer instead of abandoning it"
        )
        assert success is True
        assert final_response == "ok"
        assert error is None
    finally:
        release.set()
        fake_db.returned.wait(timeout=SCHEDULING_GUARD_SECONDS)


def test_agent_teardown_is_bounded():
    release = threading.Event()
    agent = HangingAgent(release)

    try:
        _teardown_cron_agent(agent, "cleanup-agent-hang", timeout_seconds=0.02)

        assert agent.entered.wait(timeout=SCHEDULING_GUARD_SECONDS)
        assert not release.is_set()
        assert not agent.returned.is_set(), (
            "_teardown_cron_agent waited for the hung agent.close() instead of abandoning it"
        )
    finally:
        release.set()
        agent.returned.wait(timeout=SCHEDULING_GUARD_SECONDS)


def test_detached_worker_teardown_waits_for_future():
    """A timed-out worker keeps its agent and SessionDB until its Future completes."""
    future = Future()
    fake_db = MagicMock()
    agent = MagicMock()

    with patch("cron.scheduler._finalize_cron_session") as finalize, \
         patch("cron.scheduler._teardown_cron_agent") as teardown_agent:
        assert defer_teardown_to_running_worker(
            future, fake_db, agent, "detached-worker", "detached worker", "cron_detached-worker") is True
        finalize.assert_not_called()
        teardown_agent.assert_not_called()

        future.set_result({"final_response": "late"})

        finalize.assert_called_once_with(fake_db, agent, "detached-worker", "detached worker",
                                         "cron_detached-worker", workdir=None)
        teardown_agent.assert_called_once_with(agent, "detached-worker")
    assert defer_teardown_to_running_worker(
        future, fake_db, agent, "detached-worker", "detached worker", "cron_detached-worker") is False


def test_dispatch_guard_releases_after_sessiondb_finalization_hang(tmp_path):
    """A second scheduler tick can fire the same job after cleanup times out."""
    import cron.scheduler as sched

    release = threading.Event()
    # Each fire needs its own witness: reusing the first entered Event could
    # hide a second tick that skips run_job entirely.
    fake_dbs = [HangingSessionDB(release), HangingSessionDB(release)]
    for db in fake_dbs:
        db.db_path = tmp_path / "state.db"
    fake_db = fake_dbs[0]  # rebound per fire below; ``admitted`` and ``acquire`` read the current one
    job = {
        "id": "cleanup-guard-hang",
        "name": "cleanup-guard-hang",
        "prompt": "hello",
        "schedule": "every 5m",
        "enabled": True,
        "next_run_at": "2020-01-01T00:00:00",
        "deliver": "local",
    }
    from cron import jobs

    def admitted(fired, **kwargs):
        with _owner_execution(fake_db, fired, kwargs.get("execution_id")):
            return run_job(fired, **kwargs)

    sched._parallel_pools.clear()
    sched._parallel_pool_max_workers.clear()
    sched._running_job_ids.clear()

    # The due-job fixture is not persisted. Pair it with a successful fire
    # claim or tick returns 1 for a lost claim without ever constructing an agent.
    try:
        with jobs.use_cron_store(tmp_path), \
             patch("cron.scheduler_authority.run_canonical_job", side_effect=admitted), \
             patch("cron.scheduler_authority.reconcile_pending"), \
             patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("hermes_state_registry.acquire", side_effect=lambda *_a, **_k: fake_db), \
             patch("hermes_cli.runtime_provider.resolve_runtime_provider", return_value=_RUNTIME), \
             patch("run_agent.AIAgent") as mock_agent_cls, \
             patch("cron.scheduler._cron_cleanup_timeout_seconds", return_value=0.02), \
             patch.object(sched, "get_due_jobs", return_value=[job]), \
             patch.object(sched, "claim_job_for_fire", return_value=job), \
             patch.object(sched, "advance_next_runs"), \
             patch.object(sched, "save_job_output", return_value="/tmp/out"), \
             patch.object(sched, "mark_job_run"), \
             patch.object(sched, "_deliver_result", return_value=None):
            mock_agent = MagicMock()
            mock_agent.run_conversation.return_value = {"final_response": "ok"}
            mock_agent_cls.return_value = mock_agent

            for fire, fake_db in enumerate(fake_dbs, start=1):
                assert sched.tick(verbose=False) == 1
                assert mock_agent_cls.call_count == fire
                assert mock_agent.run_conversation.call_count == fire
                assert fake_db.entered.wait(timeout=SCHEDULING_GUARD_SECONDS)
                assert not release.is_set()
                assert not fake_db.returned.is_set(), (
                    "tick waited for the hung SessionDB finalizer instead of abandoning it"
                )
                assert job["id"] not in sched.get_running_job_ids()
    finally:
        release.set()
        for fake_db in fake_dbs:
            if fake_db.entered.is_set():
                fake_db.returned.wait(timeout=SCHEDULING_GUARD_SECONDS)
        sched._running_job_ids.discard(sched._inflight_key("cleanup-guard-hang"))
        sched._shutdown_parallel_pool()
