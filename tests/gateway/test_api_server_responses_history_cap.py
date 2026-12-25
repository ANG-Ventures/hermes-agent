"""Opt-in byte cap on tool outputs in the stored /v1/responses conversation history.

The persisted snapshot embeds the cumulative transcript with every tool output verbatim, so a
few large tool outputs made one response_store.db write ~677 KB (#82513). The cap is opt-in
(``gateway.api_server.history_tool_output_max_chars``, 0 = verbatim) because the stored
history is what the model is replayed on the next chained turn.
"""

import json
from unittest.mock import patch

from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.base import PlatformConfig

BIG = "x" * 20_000
PRIOR = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]


def _result():
    return {"messages": [
        *PRIOR,
        {"role": "user", "content": "read it", "timestamp": 1.0},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "write_file", "arguments": json.dumps({"path": "/tmp/f", "content": BIG})}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "write_file", "content": BIG},
        {"role": "assistant", "content": "done " + BIG},
    ]}


def test_default_stores_tool_outputs_verbatim():
    with patch("hermes_cli.config.load_config", return_value={}):
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"port": 0}))
    assert adapter._history_tool_output_max_chars == 0
    result = _result()
    history = adapter._build_response_conversation_history(
        PRIOR, "read it", result, "done", tool_output_max_chars=adapter._history_tool_output_max_chars)
    assert history[4]["content"] == BIG
    assert json.loads(history[3]["tool_calls"][0]["function"]["arguments"])["content"] == BIG


def test_cap_trims_only_tool_rows_and_leaves_agent_transcript_intact():
    cfg = {"gateway": {"api_server": {"history_tool_output_max_chars": 1000}}}
    with patch("hermes_cli.config.load_config", return_value=cfg):
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"port": 0}))
    assert adapter._history_tool_output_max_chars == 1000
    result = _result()
    history = adapter._build_response_conversation_history(
        PRIOR, "read it", result, "done", tool_output_max_chars=adapter._history_tool_output_max_chars)
    tool_row = history[4]
    assert tool_row["content"].startswith("x" * 1000) and tool_row["content"].endswith("...[19000 more chars]")
    assert len(tool_row["content"]) < 1100
    args = json.loads(history[3]["tool_calls"][0]["function"]["arguments"])
    assert args["path"] == "/tmp/f" and args["content"].endswith("...[19000 more chars]")
    # Non-tool rows are untouched, and the agent's own transcript rows were copied, not mutated.
    assert history[5]["content"] == "done " + BIG
    assert result["messages"][4]["content"] == BIG
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant", "tool", "assistant"]


def test_cap_also_holds_for_the_bytes_replayed_from_a_sidecar():
    """Replay sends a tool row's ``api_content`` in place of ``content`` (t_f8274214)."""
    from agent.turn_context import substitute_api_content
    from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs

    rows = [{"role": "tool", "tool_call_id": "c", "content": content, "api_content": sidecar}
            for content, sidecar in ((BIG, "S" * 20_000), (BIG, "spill reference"), ("short", "S" * 20_000))]
    small = {"role": "tool", "tool_call_id": "c", "content": "short", "api_content": "sent live"}
    *capped, untouched = _cap_history_tool_outputs([*rows, small], 1000)
    for row in capped:
        assert len(json.dumps(row)) < 2200  # both texts are capped
        substitute_api_content(row)
    # What was sent live still replays, cut to the cap; only the bytes past the cap are gone.
    assert [row["content"][:5] for row in capped] == ["SSSSS", "spill", "SSSSS"]
    assert untouched is small and rows[0]["api_content"] == "S" * 20_000


def test_cap_keeps_the_path_of_a_spilled_output():
    """A spilled result's row holds the full output; only its sidecar names the file (t_f8274214)."""
    from agent.turn_context import substitute_api_content
    from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs
    from tools.results import _build_persisted_message, extract_persisted_path

    for preview in ("p" * 100, "p" * 5_000):  # the reference fits the cap / is itself over it
        sent = _build_persisted_message(preview, True, len(BIG), "/cache/spillover/c.txt")
        [row] = _cap_history_tool_outputs(
            [{"role": "tool", "tool_call_id": "c", "content": BIG, "api_content": sent}], 1000)
        substitute_api_content(row)
        assert extract_persisted_path(row["content"]) == "/cache/spillover/c.txt"
        assert len(row["content"]) < 1100


def test_no_cap_leaves_a_wrong_spill_path():
    """The cut must not fall inside the path line, which a wrapped external result has further in (t_f8274214)."""
    from agent.tool_dispatch_helpers import make_tool_result_message
    from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs
    from tools.results import _build_persisted_message

    line = "Full output saved to: /home/u/.hermes/cache/spillover/call_abc_0123456789ab.txt"
    block = _build_persisted_message("p" * 5_000, True, len(BIG), line.split(": ")[1])
    wrapped = make_tool_result_message("web_extract", block, "c")["content"]
    assert wrapped.index(line) > 300  # the wrapper is in front of the block
    for sent in (block, wrapped):
        end = sent.index(line) + len(line)
        for cap in (1, *range(end - len(line) - 1, end + 3), 1000):
            history = [{"role": "tool", "tool_call_id": "c", "content": BIG, "api_content": sent}]
            for _ in range(3):  # the stored history is capped again on every chained turn
                history = _cap_history_tool_outputs(history, cap)
                replayed = history[0]["api_content"]
                paths = [row for row in replayed.splitlines() if row.startswith("Full output")]
                assert paths == [line], (cap, paths)
                assert len(replayed) < cap + 150


def test_a_long_line_that_looks_like_a_spill_path_is_still_capped():
    """Any tool output can hold a "Full output saved to:" line of any length (t_f8274214)."""
    from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs

    fake = "Full output saved to: " + "x" * 1_000_000
    real = "Full output saved to: /cache/spillover/c.txt"
    for text, path_lines in ((fake, []), (f"{fake}\n{real}", [real])):
        history = [{"role": "tool", "tool_call_id": "c", "content": text, "api_content": text}]
        for _ in range(3):  # the stored history is capped again on every chained turn
            history = _cap_history_tool_outputs(history, 1000)
            for key in ("content", "api_content"):
                assert len(history[0][key]) < 1100
                assert [row for row in history[0][key].splitlines() if row == real] == path_lines


def test_capping_a_capped_history_again_changes_nothing():
    """Every chained turn caps the stored rows again: the second pass must not re-cut what the model was sent."""
    from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs

    spilled = "h" * 5000 + "\nFull output saved to: /tmp/spill/call_1.txt\n" + "t" * 5000
    args = json.dumps({"content": BIG})
    rows = [{"role": "assistant", "content": "", "tool_calls": [{"id": "c", "function": {"arguments": args}}]},
            *({"role": "tool", "tool_call_id": "c", "content": text, "api_content": text} for text in (BIG, spilled))]
    once = _cap_history_tool_outputs(rows, 1000)
    assert "/tmp/spill/call_1.txt" in once[2]["content"] and len(once[2]["content"]) < 1200
    assert _cap_history_tool_outputs(once, 1000) == once
    # A lowered cap still cuts an old row, and output that only looks capped is not let through whole.
    assert len(_cap_history_tool_outputs(once, 500)[1]["content"]) < 600
    fake = {"role": "tool", "tool_call_id": "c", "content": BIG + "...[5 more chars]"}
    assert len(_cap_history_tool_outputs([fake], 1000)[0]["content"]) < 1100
