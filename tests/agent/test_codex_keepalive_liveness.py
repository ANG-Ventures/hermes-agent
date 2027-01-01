"""Which Codex stream frames are progress for the delegate hung-child limit, and which only show a live connection."""
from types import SimpleNamespace

import pytest

from agent.codex_runtime import run_codex_stream
from run_agent import AIAgent


@pytest.mark.parametrize("frame, progress", [
    ({"type": "keepalive"}, False),
    ({"type": "response.in_progress", "response": {"id": "r"}}, False),
    ({"type": "response.queued", "response": {"id": "r"}}, False),
    ({"type": "response.output_text.delta", "delta": ""}, False),
    ({"type": "response.output_text.delta", "delta": "hi"}, True),
    ({"type": "response.function_call_arguments.delta", "delta": "{"}, True),
    ({"type": "response.custom_tool_call_input.delta", "delta": "x"}, True),
    ({"type": "response.output_item.added", "item": {"type": "reasoning", "id": "rs"}}, True),
    ({"type": "response.output_item.done", "item": {"type": "reasoning", "id": "rs"}}, True),
    ({"type": "response.web_search_call.searching"}, True),
])
def test_codex_frame_moves_the_progress_clock_only_with_model_work(frame, progress):
    agent = AIAgent(api_key="test-key", base_url="https://example.com/v1", model="test/model",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
    seen = {}

    def events(**_kw):
        agent._last_activity_ts = agent._last_progress_ts = agent._last_progress_event_ts = 0.0
        yield frame
        seen.update(agent.get_activity_summary(), kanban=agent._last_progress_ts)
        yield {"type": "response.output_text.delta", "delta": "done"}
        yield {"type": "response.completed", "response": {"id": "r", "status": "completed"}}

    client = SimpleNamespace(base_url="https://example.com/v1", responses=SimpleNamespace(create=events))
    run_codex_stream(agent, {"model": "test/model", "input": []}, client=client)
    assert seen["last_activity_ts"] > 0 and seen["kanban"] > 0  # liveness, as for an Anthropic ping
    assert (seen["last_progress_event_ts"] > 0) is progress
