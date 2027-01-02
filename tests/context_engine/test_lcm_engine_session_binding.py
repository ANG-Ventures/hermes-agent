"""An agent's LCM engine serves that agent's session and no other (t_5bf22b96).

The turn-end hook gets no engine from the host, only a session id. When the registry had lost the session's engine, the
hook took the engine built last, which another agent was using, and bound it to the session that had just ended its
turn. The other agent's next turn was then compared with that session's rows.

Real agents, the real loader and the real hook; only the provider is absent.
"""
import logging
import os
import sqlite3
from unittest.mock import patch

import pytest

from session_rules.turns import MESSAGE_UID
from hermes_constants import get_hermes_home

A, B, C = "20270101_000001_aaaaaaaa", "20270101_000002_bbbbbbbb", "20270101_000003_cccccccc"


def chat(name, n):
    return [{"role": "assistant" if i % 2 else "user", "content": f"{name} says {i}", MESSAGE_UID: f"{name}{i:031d}"}
            for i in range(n)]


@pytest.fixture(params=["shadow", "uid"])
def build(request):
    (get_hermes_home() / "config.yaml").write_text(
        f"context:\n  engine: lcm\nlcm:\n  replay_identity: {request.param}\n", encoding="utf-8")
    built = []

    def make(session_id, **kwargs):
        from run_agent import AIAgent
        with (patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
              patch("tools.schemas.get_tool_definitions", return_value=[]),
              patch("agent.process_bootstrap.OpenAI"),
              patch("agent.model_metadata.fetch_model_metadata", return_value={})):
            agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model",
                            quiet_mode=True, session_id=session_id, skip_context_files=True, skip_memory=True, **kwargs)
        assert agent.context_compressor.name == "lcm"
        assert agent.context_compressor._config.replay_identity == request.param
        built.append(agent)
        return agent

    yield make
    for agent in built:
        if agent.context_compressor is not None:
            agent.context_compressor.shutdown()


def start_turn(agent, messages):
    agent.context_compressor.should_compress_preflight(messages)


def end_turn(agent, messages):
    """What ``agent/turn_finalizer.py`` fires, with the engine left out as it is there."""
    from hermes_cli.plugins import get_plugin_manager
    hook, = [h for h in get_plugin_manager()._hooks["post_llm_call"] if getattr(h, "_lcm_ingest_hook", False)]
    hook(session_id=agent.session_id, platform=agent.platform or "", conversation_history=list(messages))


def stored():
    with sqlite3.connect(get_hermes_home() / "lcm.db") as conn:
        rows = conn.execute("SELECT session_id, content FROM messages ORDER BY store_id").fetchall()
    return {sid: [text for s, text in rows if s == sid] for sid in {s for s, _ in rows}}


def texts(messages):
    return [m["content"] for m in messages]


def test_a_turn_end_does_not_take_the_engine_of_another_chat(build, caplog):
    """The gateway's 2027-01-01 08:08 to 08:16 order of events."""
    caplog.set_level(logging.INFO)
    a = build(A)
    start_turn(a, chat("a", 5))
    build(A).context_compressor.shutdown()  # session hygiene compacts with a second agent on the same session
    b = build(B)  # now the engine built last
    start_turn(b, chat("b", 3))
    end_turn(a, chat("a", 6))
    c = build(C)
    end_turn(b, chat("b", 4))
    start_turn(b, chat("b", 5))
    start_turn(a, chat("a", 7))
    start_turn(c, chat("c", 1))
    assert stored() == {A: texts(chat("a", 7)), B: texts(chat("b", 5)), C: texts(chat("c", 1))}
    assert [agent.context_compressor._session_id for agent in (a, b, c)] == [A, B, C]
    assert "record_mismatch name=lcm" not in caplog.text


def test_a_session_without_an_engine_does_not_take_another_ones(build, caplog):
    b = build(B)
    start_turn(b, chat("b", 3))
    from hermes_cli.plugins import get_plugin_manager
    hook, = [h for h in get_plugin_manager()._hooks["post_llm_call"] if getattr(h, "_lcm_ingest_hook", False)]
    for n in (2, 4):
        hook(session_id=A, platform="", conversation_history=chat("a", n))
    start_turn(b, chat("b", 5))
    assert stored() == {B: texts(chat("b", 5))}
    assert caplog.text.count("was not moved to session=" + A) == 1


def test_an_engine_that_was_never_bound_is_found_by_its_agent(build):
    """A delegate child whose bind was declined has no registry entry; the engine built last is another agent's."""
    a = build(A)
    a.context_compressor._reset_profile_runtime_state()
    b = build(B)
    end_turn(a, chat("a", 2))
    end_turn(b, chat("b", 2))
    assert stored() == {A: texts(chat("a", 2)), B: texts(chat("b", 2))}


def test_the_agent_itself_still_moves_its_engine(build, caplog):
    """/resume, then a compaction that rotates: the same engine follows, and nothing is reported."""
    a = build(A)
    end_turn(a, chat("a", 2))
    a.session_id = B
    a.context_compressor.on_session_start(B, platform="cli")
    end_turn(a, chat("b", 2))
    a.context_compressor.on_session_start("child", boundary_reason="compression", old_session_id=B, platform="cli")
    assert a.context_compressor._session_id == "child"
    assert stored() == {A: texts(chat("a", 2)), B: texts(chat("b", 2))}
    assert "LCM engine" not in caplog.text


def test_a_turn_on_an_engine_bound_elsewhere_warns_once(build, caplog):
    a = build(A)
    a.session_id = B  # nobody told the engine
    start_turn(a, chat("b", 2))
    start_turn(a, chat("b", 3))
    assert caplog.text.count(f"bound to session={A} while its agent runs session={B}") == 1


def test_a_failed_bind_at_agent_start_is_a_warning(build, caplog):
    from plugins.context_engine.lcm.engine import LCMEngine
    with patch.object(LCMEngine, "on_session_start", side_effect=sqlite3.OperationalError("database is locked")):
        build(A)
    assert f"Context engine was not bound to session={A}: database is locked" in caplog.text
