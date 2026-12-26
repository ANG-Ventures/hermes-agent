"""Fork canary: the host lines the LCM context engine depends on (audit item P03).

The engine is vendored under ``plugins/context_engine/lcm`` and well tested on its own; these are the lines
in host files that connect it, which stayed unguarded when each was removed in turn:

* ``agent/tool_executor.py`` routes a context-engine tool call to the engine. Without it the model is offered
  ``lcm_grep`` and every call comes back as an unknown tool.
* ``agent/agent_init.py`` starts the engine's session with the platform and chat. Without it every message is
  stored as source ``unknown`` and a search by platform or chat finds nothing.
* The API server's chat completions, ``hermes chat -Q --resume`` and the CLI's undo load the transcript with
  ``include_timestamp=True``. Without it a resumed conversation enters the engine's store stamped with the
  moment of the resume, so a search says last month's message was sent just now. (The gateway, API session and
  ACP loaders pass it too; existing tests go red for those.)

Each test runs a real ``AIAgent`` turn with ``context.engine: lcm``; only the model call is scripted.
"""

import json
from datetime import datetime, timezone

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

SESSION = "canary-lcm"
FACT = "The Dunmore locker code word is heliotrope."
SENT_AT = datetime(2025, 3, 4, 9, 30, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def db(tmp_path, monkeypatch):
    from hermes_state import SessionDB
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    session_db = SessionDB(db_path=home / "state.db")
    yield session_db
    session_db.close()


def _model_reply(output):
    from openai.types.responses import Response
    return Response.model_validate({
        "id": "resp_1", "object": "response", "created_at": 1.0, "model": "test-model", "status": "completed",
        "usage": None, "error": None, "incomplete_details": None, "instructions": None, "metadata": {},
        "parallel_tool_calls": True, "temperature": None, "tool_choice": "auto", "tools": [], "top_p": None,
        "output": [output]})


def _search_in_a_turn(db, monkeypatch, history, search=None, **agent_kwargs):
    """One user turn in which the model calls ``lcm_grep``; returns what the model got back."""
    from run_agent import AIAgent
    offered = []
    script = [
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "status": "completed", "name": "lcm_grep",
         "arguments": json.dumps({"query": "heliotrope", "role": "user", **(search or {})})},
        {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "phase": "final_answer",
         "content": [{"type": "output_text", "text": "It is heliotrope.", "annotations": []}]},
    ]

    def model_call(kwargs, **_):
        offered.append({tool.get("name") for tool in kwargs["tools"]})
        return _model_reply(script.pop(0))

    agent = AIAgent(
        api_key="test-key", base_url="http://127.0.0.1:1/v1", provider="openai-compat", model="test-model",
        api_mode="codex_responses", max_iterations=4, quiet_mode=True, skip_context_files=True, skip_memory=True,
        save_trajectories=False, session_db=db, session_id=SESSION, **agent_kwargs)
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", model_call)
    monkeypatch.setattr(agent, "_interruptible_api_call", model_call)
    try:
        result = agent.run_conversation("What was the locker word?", conversation_history=history)
    finally:
        agent.close()
    (answer,) = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert "lcm_grep" in offered[0], "context.engine=lcm no longer offers its tools to the model"
    found = json.loads(answer)
    assert "results" in found, f"lcm_grep did not reach the engine: {found}"
    return found


def test_the_model_can_search_the_conversation_with_lcm_grep(db, monkeypatch):
    # RED if tool_executor stops routing context-engine tools, or the engine/tools are no longer attached.
    answer = _search_in_a_turn(
        db, monkeypatch, [{"role": "user", "content": FACT}, {"role": "assistant", "content": "Noted."}])
    (hit,) = answer["results"]
    assert "heliotrope" in hit["snippet"]


def test_lcm_grep_in_a_turn_asks_the_central_copy_when_the_profile_is_on_the_fabric(db, tmp_path, monkeypatch):
    # RED if the agent stops handing the engine its host, or the engine stops keeping it: the search is local, unsaid.
    (tmp_path / "hermes-home" / "config.yaml").write_text(
        "context:\n  engine: lcm\nplacement:\n  sessions: fabric\n", encoding="utf-8")
    answer = _search_in_a_turn(
        db, monkeypatch, [{"role": "user", "content": FACT}, {"role": "assistant", "content": "Noted."}],
        search={"session_scope": "all"})
    assert len(answer["results"]) == 1 and "fabric.central_copy is not set" in answer["central_copy"]


def test_a_discord_message_is_found_by_its_platform_and_chat(db, monkeypatch):
    # RED if agent_init stops calling the engine's on_session_start: rows are stored as source "unknown", no chat.
    chat = "agent:main:discord:group:1"
    answer = _search_in_a_turn(
        db, monkeypatch, [{"role": "user", "content": FACT}, {"role": "assistant", "content": "Noted."}],
        search={"source": "discord"}, platform="discord", gateway_session_key=chat)
    assert len(answer["results"]) == 1, f"a search limited to Discord missed a Discord message: {answer}"
    assert answer["results"][0]["conversation_id"] == chat


# ---- a conversation resumed on each surface keeps the time each message was sent ----


async def _api_chat_completions(db):
    """The history the API server hands to the agent for a request that names an existing session."""
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "sk-canary"}))
    adapter._session_db = db._store  # the API server reads through a storage interface handle
    seen = []

    async def run_agent(**kwargs):
        seen.append(kwargs["conversation_history"])
        return {"final_response": "ok", "messages": [], "api_calls": 1}, {
            "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

    adapter._run_agent = run_agent
    app = web.Application()
    app.router.add_post("/v1/chat/completions", adapter._handle_chat_completions)
    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/v1/chat/completions", headers={"Authorization": "Bearer sk-canary", "X-Hermes-Session-Id": SESSION},
            json={"model": "hermes-agent", "messages": [{"role": "user", "content": "hi"}]})
        assert response.status == 200, await response.text()
    return seen[0]


async def _cli_resume(db):
    from cli import HermesCLI
    cli = HermesCLI.__new__(HermesCLI)
    cli.session_id, cli._session_db, cli.conversation_history = SESSION, db, []
    cli._resumed, cli.tool_progress_mode, cli.agent = True, "off", None
    cli._explicit_model_override = True  # as with ``-m``: keep the launch model
    assert cli._load_resumed_history_late()
    return cli.conversation_history


async def _cli_after_undo(db):
    from cli import HermesCLI
    cli = HermesCLI.__new__(HermesCLI)
    cli.session_id, cli._session_db, cli.conversation_history, cli.agent = SESSION, db, [], None
    cli._reload_active_history_after_rewind()
    return cli.conversation_history


@pytest.mark.asyncio
@pytest.mark.parametrize("load", [_api_chat_completions, _cli_resume, _cli_after_undo])
async def test_a_resumed_message_is_found_under_the_day_it_was_sent(db, monkeypatch, load):
    # RED for the one surface whose loader stops asking state.db for timestamps.
    db.create_session(SESSION, source="acp", model="test-model")
    db.append_message(SESSION, "user", FACT, timestamp=SENT_AT)
    db.append_message(SESSION, "assistant", "Noted.", timestamp=SENT_AT + 5)
    history = await load(db)
    assert [m["content"] for m in history] == [FACT, "Noted."]

    answer = _search_in_a_turn(db, monkeypatch, history)
    (hit,) = answer["results"]
    found_at = datetime.fromtimestamp(hit["timestamp"], tz=timezone.utc)
    assert found_at.date().isoformat() == "2025-03-04", f"the search dates a 2025-03-04 message {found_at:%Y-%m-%d}"


# ---- the host's two "did this tool change anything?" tables know the engine's tools ----


@pytest.fixture
def lcm_calls(db):
    """One in-flight call per tool the engine offers."""
    from agent.memory_manager import normalize_tool_schema
    from plugins.context_engine import load_context_engine
    engine = load_context_engine("lcm")
    try:
        names = sorted(normalize_tool_schema(schema)["name"] for schema in engine.get_tool_schemas())
    finally:
        engine.shutdown()
    assert "lcm_grep" in names
    return [{"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
            for i, name in enumerate(names)]


def test_a_restart_during_an_lcm_search_tells_the_agent_to_run_it_again(db, lcm_calls):
    # RED if gateway/auto_resume.py drops the lcm_* names from its read-only list.
    from gateway.auto_resume import assess_interrupted_turn, describe_inflight_tool_calls
    db.create_session(SESSION, source="discord", model="test-model")
    db.append_message(SESSION, "user", "find the locker word")
    db.append_message(SESSION, "assistant", "", tool_calls=lcm_calls)
    rows = db.get_messages_as_conversation(SESSION)
    note = describe_inflight_tool_calls(rows)
    assert "lcm_" in note and "may have taken effect" not in note, note
    assessment = assess_interrupted_turn(db.get_messages(SESSION))
    assert assessment.auto_eligible, assessment


def test_a_turn_that_only_searched_lcm_does_not_restart_the_goal_loop(db, lcm_calls, monkeypatch):
    # RED if hermes_cli/goal_turn_effects.py drops the lcm_* rows: a search counts as a write.
    from hermes_cli.goals import manager as goals
    from hermes_cli.goal_turn_effects import turn_effect_for_result
    monkeypatch.setattr(goals, "_DB_CACHE", {})
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more to do", False, None, False))
    goal = goals.GoalManager(SESSION)
    goal.set("land the queue")
    messages = [{"role": "user", "content": "[kanban] card changed"},
                {"role": "assistant", "content": "", "tool_calls": lcm_calls}]
    decision = goal.evaluate_after_turn("seen", turn_effect=turn_effect_for_result({"history_offset": 1}, messages))
    assert not decision["should_continue"], f"a read-only turn queued another goal turn: {decision}"
