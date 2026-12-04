"""ACP shutdown vs the auto-title daemon thread (t_af257407).

Main CI e2e parity cell graceful_exit (runs 46846890304, 47269719318): after stdin EOF the title thread called
the session-title callback against the closed loop, leaked an unawaited coroutine, and its RuntimeWarning ran in a
daemon thread as finalization began. The thread froze holding the warnings lock and the main thread's shutdown GC
(a ResourceWarning) waited on it until the harness SIGABRT'd the host 30 s later.
"""

import asyncio
import gc
import threading
import time
import warnings
from types import SimpleNamespace
from unittest.mock import MagicMock

import acp

from acp_adapter import entry
from acp_adapter.server import HermesACPAgent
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


def _title_callback(tmp_path):
    """The session-title callback _run_agent_turn installs, plus the loop it targets."""
    acp_agent = HermesACPAgent(session_manager=MagicMock())
    acp_agent._conn = MagicMock()
    sent = []

    async def fake_send(session_id, **kwargs):
        sent.append(session_id)

    acp_agent._send_session_info_update = fake_send
    fake = SimpleNamespace(_on_session_title=None)
    fake.run_conversation = lambda **kwargs: {"final_response": "", "messages": []}
    state = SimpleNamespace(agent=fake, cwd=str(tmp_path), history=[])
    loop = asyncio.new_event_loop()
    acp_agent._run_agent_turn(state=state, session_id="s1", user_text="hi", user_content="hi", conn=acp_agent._conn,
                              loop=loop, approval_cb=None, edit_approval_requester=None)
    return fake._on_session_title, loop, sent


def test_title_callback_after_loop_close_leaks_no_coroutine(tmp_path):
    callback, loop, sent = _title_callback(tmp_path)
    loop.close()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            callback("A title", "llm")
        except RuntimeError:
            pass  # the title generator's _safe_callback swallows this; the leak is what matters
        gc.collect()
    leaked = [str(w.message) for w in caught if "never awaited" in str(w.message)]
    assert leaked == []
    assert sent == []


def test_title_callback_on_open_loop_still_sends(tmp_path):
    callback, loop, sent = _title_callback(tmp_path)
    try:
        callback("A title", "llm")
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()
    assert sent == ["s1"]
