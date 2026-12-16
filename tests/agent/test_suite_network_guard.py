"""The suite-wide guard in tests/conftest.py keeps every test off openrouter.ai and models.dev.

A real AIAgent on the OpenRouter base URL fetches the OpenRouter model catalog and models.dev pricing by itself.
Every request here goes through a proxy that accepts and never answers, i.e. a stalled upstream (main CI
49803790519): with the guard no connection reaches it and the turn finishes at once.
"""

import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _proxy(monkeypatch, answer):
    """A loopback proxy every client is pointed at; ``answer`` False holds each connection open forever."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(64)
    server.settimeout(0.1)
    accepted, held, stop = [], [], threading.Event()

    def _serve():
        while not stop.is_set():
            try:
                conn, _addr = server.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            accepted.append(time.monotonic())
            if answer:
                conn.close()
            else:
                held.append(conn)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.getsockname()[1]}"
    for name in _PROXY_VARS:
        monkeypatch.setenv(name, url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    def _close():
        stop.set()
        thread.join(2)
        server.close()
        for conn in held:
            conn.close()

    return accepted, _close


def _reply():
    message = SimpleNamespace(content="done", tool_calls=None)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], model="test/model")
    response.usage = SimpleNamespace(prompt_tokens=1_000, completion_tokens=10, total_tokens=1_010)
    return response


def test_an_openrouter_turn_reaches_no_upstream_under_a_stalled_proxy(tmp_path, monkeypatch):
    from run_agent import AIAgent
    from hermes_state import SessionDB

    accepted, close = _proxy(monkeypatch, answer=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        started = time.monotonic()
        with patch("agent.process_bootstrap.OpenAI"):
            agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                            quiet_mode=True, session_db=db, session_id="sid", skip_context_files=True,
                            skip_memory=True)
        agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
        agent.client.chat.completions.create.side_effect = [_reply()]
        result = agent.run_conversation(user_message="hello", conversation_history=[], task_id="sid")
        for thread in threading.enumerate():
            if thread.name == "openrouter-prewarm":
                thread.join(15)
        elapsed = time.monotonic() - started
    finally:
        close()
        db.close()
    assert result.get("final_response") == "done"
    assert accepted == [], f"{len(accepted)} connection(s) reached the stalled proxy"
    assert elapsed < 20, f"the turn took {elapsed:.1f}s"


def test_a_tests_own_monkeypatch_undo_keeps_the_guard(monkeypatch):
    """The guard is not on the test's monkeypatch: ``undo()`` restoring some other patch leaves it in place."""
    import httpx

    monkeypatch.setenv("UNRELATED_FOR_THIS_TEST", "1")
    monkeypatch.undo()
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("openrouter.ai", 443)
    with pytest.raises(httpx.ConnectError):
        httpx.HTTPTransport().handle_request(httpx.Request("GET", "https://models.dev/api.json"))


@pytest.mark.allow_network
def test_allow_network_lifts_the_guard(monkeypatch):
    """The opt-out marker restores the real path: the catalog fetch goes out through the proxy."""
    from agent import model_metadata

    accepted, close = _proxy(monkeypatch, answer=True)
    monkeypatch.setattr(model_metadata, "_model_metadata_cache", {})
    try:
        assert model_metadata.fetch_model_metadata(force_refresh=True) == {}
    finally:
        close()
    assert accepted, "the unguarded fetch never reached the proxy"
