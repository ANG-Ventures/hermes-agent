"""lcm_expand_query never hands the agent a cut-off or refused answer as a complete one (t_39fe90b6)."""
import json
from types import SimpleNamespace

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine


@pytest.fixture
def ask(tmp_path, monkeypatch):
    """Run the tool on one stored summary with the model's reply faked; returns (result, call kwargs)."""
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")), hermes_home=str(tmp_path))
    engine.on_session_start("s1")
    node_id = engine._dag.add_node(SummaryNode(
        session_id="s1", depth=0, summary="the owner is Ada", token_count=5, source_token_count=50,
        source_ids=[], source_type="messages"))

    def run(text, finish_reason, **args):
        sent = {}

        def call_llm(**kw):
            sent.update(kw)
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=text), finish_reason=finish_reason)])
        monkeypatch.setattr("agent.auxiliary_client.call_llm", call_llm)
        out = engine.handle_tool_call("lcm_expand_query", {"prompt": "who?", "node_ids": [node_id], **args})
        return json.loads(out), sent

    yield run
    engine.shutdown()


def test_a_whole_answer_is_unchanged_and_the_default_cap_leaves_room_for_thinking(ask):
    out, sent = ask("Ada.", "stop")
    assert out["answer"] == "Ada." and "truncated" not in out and "degraded" not in out
    assert sent["max_tokens"] >= 16_000


def test_a_cut_off_answer_says_so(ask):
    out, sent = ask("The owner is", "length", max_tokens=900)
    assert out["answer"] == "The owner is" and out["truncated"] is True
    assert sent["max_tokens"] == 900 and "900" in out["truncated_note"]


def test_a_cap_spent_on_thinking_is_reported_as_the_cap_not_only_as_empty(ask):
    out, _ = ask("", "length", max_tokens=1200)
    assert out["degraded"] is True and out["truncated"] is True and "answer" not in out


def test_a_refused_answer_is_degraded(ask):
    out, _ = ask("The owner", "content_filter")
    assert out["degraded"] is True and "refused" in out["error"] and "answer" not in out


def test_a_schema_failed_answer_is_degraded(ask):
    out, _ = ask("The owner", "schema_enforcement_failed")
    assert out["degraded"] is True and "schema_enforcement_failed" in out["error"] and "answer" not in out
