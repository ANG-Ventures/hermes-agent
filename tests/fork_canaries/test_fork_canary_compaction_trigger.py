"""Fork canary (A14): when a session compacts, and when it stops trying.

* ``agent/agent_init.py::_compression_threshold`` (fork commit 54fec9b44) reads ``compression.per_model_threshold`` from
  config.yaml. Without the lookup a session starts on the global trigger and compacts far too early or too late until
  the first ``/model`` switch. The re-resolve on a switch (``agent/auxiliary_client.py::resolve_compression_threshold``)
  is guarded by ``tests/agent/test_compaction_threshold_reresolve.py``.
* ``agent/conversation_compression.py::compress_context`` (fork commit b62cb039e) grades every compaction on the whole
  request, so two compactions that free almost nothing stop the automatic retries (the 2026-06-19 thrash).

Each test names the edit that turns it red.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent.model_metadata import estimate_request_tokens_rough
from run_agent import AIAgent
from tests.agent.test_compaction_failed_summary_donepath import _build_real_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

WINDOW = 1_000_000


def _trigger(model):
    agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", provider="openrouter", model=model,
                    quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[])
    try:
        return agent.context_compressor.threshold_tokens
    finally:
        agent.close()


# RED: _compression_threshold: ``_resolve_per_model_threshold(per_model, agent.model)`` -> ``None``.
def test_a_new_session_compacts_at_the_threshold_configured_for_its_model():
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(
        f"model:\n  context_length: {WINDOW}\n"
        "compression:\n  threshold: 0.80\n  threshold_tokens: null\n"
        "  per_model_threshold:\n    test/early-model: 0.60\n", encoding="utf-8")
    assert _trigger("test/early-model") == pytest.approx(WINDOW * 0.60, rel=0.01)
    assert _trigger("test/other-model") == pytest.approx(WINDOW * 0.80, rel=0.01)


def _nearly_incompressible(turn):
    """A short middle that can be summarized and a huge last exchange that must stay."""
    rows = [{"role": role, "content": f"{turn} {i} " + "mid " * 100} for i in range(8) for role in ("user", "assistant")]
    return [*rows, {"role": "user", "content": "recent " * 20_000}, {"role": "assistant", "content": "reply " * 20_000}]


# RED: compress_context: delete the ``record_compaction_effectiveness(...)`` call. No session store here on purpose:
# with one, the strike is not written to the row and the next attempt reads 0 back (reported on t_4c9d48ba).
def test_two_compactions_that_free_nothing_stop_the_automatic_retries():
    agent = _build_real_agent(None, "thrash-canary")
    try:
        compressor = agent.context_compressor
        compressor.protect_last_n = 2
        compressor._generate_summary = lambda *a, **k: "summary of the middle"
        left_alone = []
        for turn in range(3):
            messages = _nearly_incompressible(turn)
            size = estimate_request_tokens_rough(messages, system_prompt="s", tools=agent.tools or None)
            compressor.threshold_tokens = int(size * 0.8)
            after, _prompt = agent._compress_context(messages, "s", approx_tokens=size)
            left_alone.append(len(after) == len(messages))
        assert left_alone == [False, False, True]
    finally:
        agent.close()
