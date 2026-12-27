"""Fork canary: the fork's own mem0 memory provider ships in the tree and loads (audit item MEM0).

Upstream removed its bundled mem0 plugin. A merge can delete ``plugins/memory/mem0/plugin.yaml`` with no
conflict, and can delete the whole directory if a conflict is resolved toward upstream. The other mem0
tests import the provider class directly, so none of them reads the manifest or goes through the loader.

Here ``memory.provider: mem0`` in config.yaml is all that selects the provider, a real AIAgent loads it,
and a loopback server plays the self-hosted mem0 store.
"""

import json
from pathlib import Path

import pytest

import hermes_yaml as yaml
from tests.fork_canaries._fake_mem0 import FakeMem0, assert_queue_in_temp_home, wait_until, write_home

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "plugins" / "memory" / "mem0"


@pytest.fixture
def store():
    s = FakeMem0()
    yield s
    s.close()


@pytest.fixture
def home(tmp_path, monkeypatch, store):
    path = tmp_path / "user" / ".hermes"
    write_home(path, monkeypatch, store.url, capture="off", prefetch_on_current_turn=True, prefetch_wait_s=5)
    return path


def test_manifest_is_in_the_tree_and_the_setup_surfaces_read_it(home):
    # RED if plugins/memory/mem0/plugin.yaml is gone: the picker row loses its text and
    # `hermes memory setup mem0` stops asking for the mem0 dependency extra.
    from hermes_cli.memory_setup import memory_provider_dependency_inputs
    from plugins.memory import discover_memory_providers

    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "mem0"

    rows = {name: (description, available) for name, description, available in discover_memory_providers()}
    assert "mem0" in rows, "mem0 is no longer a selectable memory provider"
    description, available = rows["mem0"]
    assert description and description == manifest["description"]
    assert available, "the self-hosted config (host + admin_api_key) no longer counts as configured"

    meta, inputs = memory_provider_dependency_inputs("mem0")
    assert meta.get("name") == "mem0"
    assert inputs.get("extras") == ["mem0"]


@pytest.fixture
def agent(home, tmp_path, monkeypatch):
    """A real AIAgent whose only stub is the model call; ``agent.model_requests`` holds what it was sent."""
    from openai.types.responses import Response

    from run_agent import AIAgent
    from hermes_state import SessionDB

    # Upstream's shape fetches a missing provider from its plugin catalog. The fork's must never need it.
    def _no_catalog(name):
        raise AssertionError(f"memory provider {name!r} did not load from the tree")

    monkeypatch.setattr("hermes_cli.memory_provider_migration.recover_at_startup", _no_catalog)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    requests = []

    def respond(kwargs, **unused):
        requests.append(kwargs)
        return Response.model_validate({
            "id": "resp_canary", "object": "response", "created_at": 1.0, "model": "test-model",
            "status": "completed", "usage": None, "error": None, "incomplete_details": None,
            "instructions": None, "metadata": {}, "parallel_tool_calls": True, "temperature": None,
            "tool_choice": "auto", "tools": [], "top_p": None,
            "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "Noted.", "annotations": []}]}]})

    db = SessionDB(db_path=tmp_path / "state.db")
    a = AIAgent(
        api_key="test-key", base_url="http://127.0.0.1:1/v1", provider="openai-compat", model="test-model",
        api_mode="codex_responses", max_iterations=2, enabled_toolsets=["memory"], quiet_mode=True,
        skip_context_files=True, save_trajectories=False, session_db=db, session_id="canary-session")
    monkeypatch.setattr(a, "_interruptible_streaming_api_call", respond)
    monkeypatch.setattr(a, "_interruptible_api_call", respond)
    a.model_requests = requests
    yield a
    if a._memory_manager is not None:
        a._memory_manager.shutdown_all()
    db.close()


def test_configured_provider_is_the_forks_and_recall_reaches_the_model(agent, store):
    manager = agent._memory_manager
    assert manager is not None, "memory.provider=mem0 gave the agent no memory provider"
    provider = manager.get_provider("mem0")
    import sys
    assert Path(sys.modules[type(provider).__module__].__file__).resolve() == PLUGIN_DIR / "__init__.py"
    assert {"mem0_profile", "mem0_search", "mem0_conclude"} <= agent.valid_tool_names

    store.rows.append({"id": "seed", "memory": "The NAS lives at 192.168.1.50.", "metadata": {}, "score": 0.9})
    result = agent.run_conversation("which address does the storage server have", conversation_history=[])
    assert result["completed"]
    assert "The NAS lives at 192.168.1.50." in json.dumps(agent.model_requests[0], default=str), \
        "the recalled memory was not in the request sent to the model"
    (search,) = store.sent("POST", "/search")
    assert search["user_id"] == "canary"


def test_head_start_waits_for_a_fresh_sessions_policy(agent, store, monkeypatch):
    from hermes_cli import lifecycle

    monkeypatch.setattr(agent._memory_manager.get_provider("mem0"), "prefetch_head_start", True)
    denied, events = set(), []

    def hook(name, **kwargs):
        if name == "on_session_start":
            events.append(name)
            denied.add(kwargs["session_id"])
        if name == "pre_llm_call":
            events.append(name)
            if kwargs["session_id"] in denied:
                return [{"action": "block", "message": "blocked by session policy"}]
        return []

    monkeypatch.setattr(lifecycle, "invoke_hook", hook)
    result = agent.run_conversation("When does the workshop open?", conversation_history=[])
    assert events == ["on_session_start", "pre_llm_call"]
    assert result["final_response"] == "blocked by session policy"
    assert not store.sent("POST", "/search") and not agent.model_requests


def test_head_start_has_a_search_on_the_wire_during_warm_setup(agent, store, monkeypatch):
    import agent.turn_context as tc

    provider = agent._memory_manager.get_provider("mem0")
    monkeypatch.setattr(provider, "prefetch_head_start", True)
    monkeypatch.setattr(tc, "_prompt_may_be_vetoed", lambda _: True)
    store.rows.append({"id": "seed", "memory": "The workshop opens Tuesday.", "metadata": {}, "score": 0.9})
    first = agent.run_conversation("hello", conversation_history=[])
    assert first["completed"] and not store.sent("POST", "/search")
    agent.model_requests.clear()
    refresh = tc._refresh_mcp_tools_between_turns

    def during_setup(*args):
        assert wait_until(lambda: store.sent("POST", "/search")), "search did not overlap tool setup"
        refresh(*args)

    monkeypatch.setattr(tc, "_refresh_mcp_tools_between_turns", during_setup)
    result = agent.run_conversation("When does the workshop open?", conversation_history=first["messages"])
    assert result["completed"] and len(store.sent("POST", "/search")) == 1
    assert "The workshop opens Tuesday." in json.dumps(agent.model_requests[0], default=str)


def test_a_fact_saved_while_the_store_is_down_is_queued_and_lands_later(agent, store, home, monkeypatch):
    from plugins.memory.mem0 import capture_pipeline
    monkeypatch.setattr(capture_pipeline, "_CONCLUDE_FIRST_DRAIN_DELAY_S", 0.0)  # 15 s in production

    store.fail_adds = 1
    reply = json.loads(agent._memory_manager.handle_tool_call(
        "mem0_conclude", {"conclusion": "Ace keeps the spare key at the office."}))
    assert reply.get("queued") is True, f"the fact was lost instead of queued: {reply}"
    assert_queue_in_temp_home(agent._memory_manager.get_provider("mem0"), home)
    assert wait_until(lambda: [r["memory"] for r in store.rows] == ["Ace keeps the spare key at the office."]), \
        "the queued fact never reached the store"
    posts = store.sent("POST", "/memories")
    assert len(posts) == 2, f"expected the refused save and one retry: {posts}"
    landed = posts[-1]
    assert (landed["user_id"], landed["agent_id"], landed["infer"]) == ("canary", "canary-agent", False)
