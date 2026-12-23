"""Fork canary C13: ``model=auto`` pins a cron job to the model of the agent that creates it (round 2, item A5).

``tools/cronjob_tools.py`` resolves "auto" from ``_current_agent_model``. Its tests set that variable by hand, so
they stay green when nobody publishes it any more; the job is then stored with no model and runs on the gateway's
primary. There are two publishers: the start of a turn, and the tool executor around the call.

Here a real AIAgent, told by its model to call ``cronjob_manage``, creates the job; the check is the stored row.

RED: drop the ``_current_agent_model.set(...)`` binding in ``_execute_with_agent_model`` together with the
``_publish_cron_auto_model(agent)`` call in ``agent/turn_context.py`` (both rows; either one alone still publishes), or
``_resolve_create_model(a)`` in ``_action_create`` (the ``config-default-auto`` row; the job store resolves a literal
"auto" a second time).
"""

from __future__ import annotations

import contextvars
import json
from unittest.mock import MagicMock, patch

import pytest

from tests.run_agent._run_agent_helpers import _mock_response, _mock_tool_call

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def _create_job_from_a_turn(monkeypatch, tmp_path, *, config="", **job_args):
    """The stored job after a turn whose model calls cronjob_manage(action=create, ...)."""
    from cron import jobs
    from run_agent import AIAgent
    from tools import cronjob_tools
    from tools.registry import invalidate_check_fn_cache

    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(  # no search bridge: the model calls cronjob_manage directly
        "tools:\n  tool_search:\n    enabled: 'off'\n" + config, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.setattr(cronjob_tools, "_current_agent_model", contextvars.ContextVar(  # nothing published yet
        "canary_creating_agent_model", default=(None, None)))
    invalidate_check_fn_cache()  # an earlier test's "no cron tool here" is cached for 30 s
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
                        provider="openrouter", model="canary/creator-model", enabled_toolsets=["cronjob"],
                        quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.client = MagicMock()
    call = {"action": "create", "prompt": "Check the canary", "schedule": "every 6h", "deliver": "local", **job_args}
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call("cronjob_manage", json.dumps(call), "c1")]),
        _mock_response(content="done"),
    ]
    with patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
         patch.object(agent, "_cleanup_task_resources"):
        result = agent.run_conversation("schedule it")
    replies = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    with jobs.use_cron_store(home):
        stored = jobs.load_jobs()
    assert len(stored) == 1, f"no job was stored: {replies}"
    return stored[0]


@pytest.mark.parametrize("config,job_args", [
    ("", {"model": "auto"}),
    ("cron:\n  default_model: auto\n", {}),
], ids=["model-auto", "config-default-auto"])
def test_auto_stores_the_creating_agents_own_model(monkeypatch, tmp_path, config, job_args):
    job = _create_job_from_a_turn(monkeypatch, tmp_path, config=config, **job_args)
    assert (job["provider"], job["model"]) == ("openrouter", "canary/creator-model"), \
        "the job is not pinned to its creator's model"
