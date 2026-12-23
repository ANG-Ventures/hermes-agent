"""ACP shutdown vs the auto-title daemon thread (t_af257407).

Main CI e2e parity cell graceful_exit (runs 46846890304, 47269719318): after stdin EOF the title thread called
the session-title callback against the closed loop, leaked an unawaited coroutine, and its RuntimeWarning ran in a
daemon thread as finalization began. The thread froze holding the warnings lock and the main thread's shutdown GC
(a ResourceWarning) waited on it until the harness SIGABRT'd the host 30 s later.
"""

import threading
import time

import acp

from acp_adapter import entry
from agent import title_generator


def test_main_joins_inflight_title_threads_before_returning(monkeypatch):
    done = threading.Event()

    def title_upgrade():
        time.sleep(1.0)
        done.set()

    async def fake_run_agent(agent, **kwargs):
        thread = threading.Thread(target=title_upgrade, daemon=True)
        thread.start()
        title_generator._UPGRADE_THREADS.add(thread)

    monkeypatch.setattr(entry, "_setup_logging", lambda: None)
    monkeypatch.setattr(entry, "_load_env", lambda: None)
    monkeypatch.setenv("HERMES_ACP_SKIP_CONFIGURED_MCP", "1")
    monkeypatch.setattr(acp, "run_agent", fake_run_agent)

    entry.main([])

    assert done.is_set(), "entry.main returned while an auto-title thread was still running"
