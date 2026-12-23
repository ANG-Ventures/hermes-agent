"""Fork canary: the measured per-request composition is recorded, and /compress counts it (A46).

Surfaces: ``agent/turn_request_assembly.py::assemble_api_request`` (``compose_request_breakdown`` over the exact
payload) and ``gateway/slash_commands.py::_handle_compress_command_inner`` (``_resolve_fixed_overhead``).

* Turn: the breakdown of the last request (system, tool schemas, history, ...) lands on the turn's row in the
  Blackbox store. Assembly swallows a missing breakdown, so its loss leaves NULL columns and no error.
* /compress: the before/after request size includes the resident agent's real system prompt and tool schemas. The
  temporary compression agent has neither, so without the lookup the reply under-reports by the whole fixed cost
  (the 56,965 -> 3,436 case).
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_constants import get_hermes_home
from tests.agent.test_413_compression import _mock_response, _new_test_agent
from tests.gateway.test_footer_command_mid_run import _make_event, _make_runner, _session_entry

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def test_turn_row_records_what_the_last_request_contained(monkeypatch):
    """RED-PROVABLE: in ``assemble_api_request`` replace the ``compose_request_breakdown(...)`` call with
    ``None``: every ``comp_*`` column reads NULL."""
    import plugins.blackbox as blackbox
    from hermes_cli.plugins import get_plugin_manager

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("blackbox:\n  enabled: true\n", encoding="utf-8")
    monkeypatch.setitem(get_plugin_manager()._hooks, "on_session_end", [blackbox._on_session_end])

    agent = _new_test_agent()
    agent._cached_system_prompt = "S" * 7_000
    agent.client.chat.completions.create.return_value = _mock_response(
        content="done", usage={"prompt_tokens": 5000, "completion_tokens": 5, "total_tokens": 5005})
    with patch.object(agent, "_save_trajectory"), patch.object(agent, "_cleanup_task_resources"):
        assert agent.run_conversation("U" * 14_000)["final_response"] == "done"

    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        rows = conn.execute(
            "SELECT comp_sys_tokens, comp_tool_schema_tokens, comp_history_tokens FROM turns").fetchall()
    assert len(rows) == 1
    system, tools, history = rows[0]
    # chars per token is tunable (3 to 5); the buckets must track the payload, not match an exact divisor.
    assert system is not None and 7_000 / 5 <= system <= 7_000 / 2, rows
    assert tools, rows
    assert 14_000 / 5 <= history <= 14_000 / 2, rows


@pytest.mark.asyncio
async def test_compress_reply_counts_the_live_system_prompt_and_tools(monkeypatch):
    """RED-PROVABLE: in ``_handle_compress_command_inner`` replace
    ``self._resolve_fixed_overhead(session_key)`` with ``("", None)``."""
    entry = _session_entry()
    runner, _adapter = _make_runner(entry)
    history = [{"role": r, "content": f"{r} {i} " + "x" * 200}
               for i in range(4) for r in ("user", "assistant")]
    runner.session_store.load_transcript.return_value = history
    runner._session_db = None
    runner._session_model_overrides = {}
    runner._rehydrate_session_model_override = lambda *a, **k: None
    resident = SimpleNamespace(
        _cached_system_prompt="S" * 80_000,
        tools=[{"type": "function", "function": {"name": "t", "description": "D" * 40_000, "parameters": {}}}])
    runner._agent_cache = OrderedDict({entry.session_key: (resident, "sig")})
    runner._agent_cache_lock = threading.Lock()

    temp = MagicMock()
    temp._cached_system_prompt, temp.tools, temp.session_id = "", None, entry.session_id
    temp._compression_skipped_due_to_lock = False
    temp.context_compressor.has_content_to_compress.return_value = True
    temp.context_compressor._last_compress_aborted = False
    for attr in ("_last_summary_error", "_last_aux_model_failure_model", "_last_aux_model_failure_error"):
        setattr(temp.context_compressor, attr, None)

    def compress(*_a, **_k):
        temp.session_id = "sess-2"  # rotated: the stored transcript was rewritten
        return [history[0], {"role": "assistant", "content": "summary"}, history[-1]], ""

    temp._compress_context.side_effect = compress
    with (
        patch("gateway.run._resolve_runtime_agent_kwargs", return_value={"api_key": "k", "provider": "p"}),
        patch("gateway.run._resolve_gateway_model", return_value="test-model"),
        patch("run_agent.AIAgent", return_value=temp),
    ):
        reply = await runner._handle_message(_make_event("/compress"))

    match = re.search(r"Full request size: ~([\d,]+) → ~([\d,]+) tokens", reply)
    assert match, reply
    before, after = (int(n.replace(",", "")) for n in match.groups())
    fixed_floor = 120_000 // 5
    assert before > after >= fixed_floor, reply
    assert "excludes system prompt" not in reply, reply
