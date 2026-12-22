"""Fork canary: mem0 auto-capture keeps its router and its secret scrub (audit item P02).

``capture_router.py`` and ``capture_scrub.py`` are fork-only modules. Each acts only through a few lines of
``plugins/memory/mem0/__init__.py``, an upstream-owned path, and their own tests call the modules directly.
If a merge drops one of those lines the module's tests stay green and the behaviour stops:

* ``_build_capture_router``: facts about the world stop being filed;
* ``_capture_router_config_error``: a profile with a half-configured router puts its turns on the shared queue;
* ``_get_capture_pipeline``: a secret the server extracted from a turn stays recallable;
* ``remember``: the background reviewer writes a secret into long-term memory.

Each test loads the provider with the real loader, finishes a turn through MemoryManager, lets the real
drain thread run, and looks at the store (a loopback server) and the disk.
"""

import json
import sqlite3

import pytest

from tests.fork_canaries._fake_mem0 import FakeMem0, wait_until, write_home

# Assembled so the literal never looks like a live credential to a secret scanner.
SECRET = "sk-" + "canary0123456789" * 2


@pytest.fixture
def store():
    s = FakeMem0()
    yield s
    s.close()


@pytest.fixture
def start(tmp_path, monkeypatch, store):
    """``start(**mem0_json)`` -> a MemoryManager holding the loaded, initialized mem0 provider."""
    from agent.memory_manager import MemoryManager
    from plugins.memory import load_memory_provider

    managers = []

    def _start(**mem0_json):
        write_home(tmp_path / "user" / ".hermes", monkeypatch, store.url, **{"capture": "auto", **mem0_json})
        provider = load_memory_provider("mem0")
        assert provider is not None and provider.is_available()
        manager = MemoryManager()
        manager.add_provider(provider)
        assert manager.initialize_for_agent(session_id="canary-session", platform="cli")
        managers.append((manager, provider))
        return manager

    yield _start
    for manager, provider in managers:
        manager.shutdown_all()
        pipe = getattr(provider, "_capture_pipeline", None)
        if pipe is not None:
            pipe.stop()


def _queue_rows(tmp_path):
    path = tmp_path / "user" / ".hermes" / "state" / "mem0-capture" / "capture_queue.db"
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT status FROM capture_queue")]
    finally:
        conn.close()


@pytest.fixture
def router_config(tmp_path, monkeypatch, store):
    """A complete ``mem0_capture_router`` block: both bridges are the loopback server, ``op`` is a script."""
    op = tmp_path / "op"
    op.write_text("#!/bin/sh\necho canary-bridge-token\n", encoding="utf-8")
    op.chmod(0o755)
    monkeypatch.setenv("OP_BIN", str(op))
    return {"enabled": True, "primary_url": store.url + "/v1/chat/completions",
            "fallback_url": store.url + "/v1/chat/completions",
            "primary_secret_ref": "op://canary/primary/token", "fallback_secret_ref": "op://canary/fallback/token",
            "brain_inbox_dir": str(tmp_path / "inbox"), "staging_dir": str(tmp_path / "staged")}


def test_a_turns_world_facts_are_filed_by_the_capture_router(start, store, router_config, tmp_path):
    # RED if _build_capture_router, or the router= argument it feeds, is gone.
    fact = {"class": "world_entity", "content": "The Dunmore office closed in March.", "confidence": 0.9}
    store.completion = lambda body: json.dumps({"candidates": [fact]})
    manager = start(mem0_capture_router=router_config)
    manager.sync_all("The Dunmore office closed in March.", "Noted.", session_id="canary-session")

    assert wait_until(lambda: list((tmp_path / "staged").glob("*/*.md"))), "no world fact was filed for the turn"
    (filed,) = (tmp_path / "staged").glob("*/*.md")
    text = filed.read_text(encoding="utf-8")
    assert fact["content"] in text and "session: canary-session" in text
    assert [r["memory"] for r in store.rows] == ["The Dunmore office closed in March."]  # mem0 still gets the turn


def test_a_half_configured_router_keeps_the_profiles_turns_off_the_shared_queue(
        start, store, router_config, tmp_path, caplog):
    # RED if sync_turn no longer asks _capture_router_config_error, or that method no longer asks the router.
    del router_config["brain_inbox_dir"]
    manager = start(mem0_capture_router=router_config)
    manager.sync_all("My desk phone is extension 12.", "Noted.", session_id="canary-session")
    assert manager.flush_pending(timeout=5)

    assert _queue_rows(tmp_path) == [], "a profile whose router lacks a key queued a turn"
    assert store.sent("POST", "/memories") == []
    assert any("brain_inbox_dir" in r.getMessage() and "queues no turns" in r.getMessage() for r in caplog.records), \
        "the operator is not told which key is missing"


def test_a_secret_extracted_from_a_turn_is_forgotten_and_never_recalled(start, store, tmp_path):
    # RED if _get_capture_pipeline stops handing capture_scrub to the drain worker.
    store.extract = lambda text: f"The user's API key is {SECRET}"
    manager = start()
    manager.sync_all("here is my key, keep it handy", "Noted.", session_id="canary-session")
    assert wait_until(lambda: _queue_rows(tmp_path) == ["done"]), f"the turn never drained: {_queue_rows(tmp_path)}"

    assert len(store.rows) == 1
    assert SECRET not in json.dumps(store.rows), "the extracted secret is still in the store"
    found = manager.handle_tool_call("mem0_search", {"query": "what is the api key"})
    assert json.loads(found) == {"result": "No relevant memories found."}


def test_the_background_reviewer_cannot_store_a_secret(start, store, tmp_path):
    # RED if remember() no longer runs capture_scrub.scan before it talks to the store.
    provider = start(capture="off").get_provider("mem0")
    out = provider.remember(f"The deploy key is {SECRET}")
    assert out["verdict"] == "refused_secret"
    assert store.requests == [], "the secret left the process"
    assert provider.remember("The deploy key is in 1Password.")["verdict"] == "stored"  # the refusal is about the secret
    assert [r["memory"] for r in store.rows] == ["The deploy key is in 1Password."]
