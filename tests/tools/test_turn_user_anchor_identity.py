"""t_b83a6cf7: after a delivery row absorbs this turn's prompt, the turn's user index is the merge survivor,
found by row identity (the staged row object, its uid, or the uid the survivor absorbed), never an older
row with the same text.

Cases A and B drive the REAL loop (``AIAgent.run_conversation`` -> prepare -> assemble -> transport) with
only the provider call and the tool dispatcher patched. On main the index lands on the older verbatim copy.
"""
from __future__ import annotations

import copy
import functools
import json
import logging
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import conversation_loop as CL
from agent import turn_context as TC
from agent.turn_context_compaction import _reanchor
from gateway.platforms.api_server_turn_boundary import response_turn_start_index
from run_agent import AIAgent
from tests.tools.test_delegate_tool_fork_mode import _SEAT, _anthropic_response, _patches, _wire_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

PROMPT = "Check status"
PLUGIN_CTX = "PLUGIN-CTX-7f3a"
DELIVERY = {"role": "user", "content": "[Delegation deleg_ab12cd34 completed]\nrow-4 result: green.",
            "display_kind": "async_delegation_complete", "display_metadata": {"delegation_id": "deleg_ab12cd34"}}
CASES = {   # history, index of this turn's (merged) user row
    "A": ([{"role": "user", "content": PROMPT}, {"role": "assistant", "content": "All green"}, DELIVERY], 2),
    "B": ([{"role": "user", "content": "The Kestrel canary is at 12 percent."},
           {"role": "assistant", "content": "Noted."},
           {"role": "user", "content": PROMPT}, {"role": "assistant", "content": "All green"}, DELIVERY], 4),
}


def _history(case, uids):
    hist = copy.deepcopy(CASES[case][0])
    if uids:   # api_server reload shape: host rows come back with their uids
        for i, row in enumerate(hist):
            row["message_uid"] = f"h{case}{i}"
    return hist


def _tool_use(i):
    return SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id=f"toolu_0{i}", name="read_file", input={"path": f"/nx{i}"})],
        stop_reason="tool_use", stop_sequence=None, model="claude-fable-5-1", usage=None)


def _parent(tmp_path, tag):
    from hermes_state import SessionDB
    with ExitStack() as st:
        _patches(st)
        p = AIAgent(api_key="test-key", base_url="http://127.0.0.1:18810/anthropic", provider="claude-alr",
                    model="claude-fable-5-1", api_mode="anthropic_messages", quiet_mode=True,
                    skip_context_files=True, skip_memory=True, session_id=f"20261209_220000_{tag}",
                    session_db=SessionDB(db_path=Path(tmp_path) / f"{tag}.db"))
    _wire_agent(p)
    p._cache_ttl = "1h"
    p.last_served_by = _SEAT
    p.last_served_at = time.time() - 60
    return p


def _run(parent, history, seq, *, user=PROMPT, on_tool=None, finalize=None):
    """One turn through the real loop. Records the wire requests and the anchor seen at every prepare."""
    rec = {"sent": [], "anchors": [], "idx": []}
    real_prep = CL.prepare_iteration

    @functools.wraps(real_prep)
    def prep(agent, **kw):
        r = real_prep(agent, **kw)
        rec["anchors"].append(getattr(agent, "_turn_user_row", None))
        rec["idx"].append(r.current_turn_user_idx)
        return r

    def create(kwargs, **_kw):
        rec["sent"].append(copy.deepcopy(kwargs["messages"]))
        return seq[len(rec["sent"]) - 1]()

    def tool(*_a, **_k):
        out = on_tool(parent) if on_tool else None
        return out if isinstance(out, str) else "no such file"

    with ExitStack() as st:
        _patches(st)
        st.enter_context(patch.object(TC, "_collect_pre_llm_call_context", return_value=PLUGIN_CTX))
        st.enter_context(patch.object(CL, "prepare_iteration", prep))
        if finalize is not None:
            st.enter_context(patch.object(CL, "finalize_turn", finalize))
        st.enter_context(patch.object(parent, "_create_request_anthropic_client", return_value=MagicMock()))
        st.enter_context(patch.object(parent, "_anthropic_messages_create", side_effect=create))
        st.enter_context(patch.object(parent, "_save_trajectory"))
        st.enter_context(patch.object(parent, "_cleanup_task_resources"))
        st.enter_context(patch("tools.calls.handle_function_call", side_effect=tool))
        rec["result"] = parent.run_conversation(user, conversation_history=copy.deepcopy(history),
                                                persist_user_timestamp=1796880000.0, persist_user_platform_id="plat-42")
    return rec


_TWO_ROUNDS = [lambda: _tool_use(1), lambda: _anthropic_response("done")]


# ── cases A and B: readers 1 (wire), 2 (finalizer stamp), 4 (exported boundary), 5 (API response start) ──


@pytest.mark.parametrize("uids", [False, True], ids=["no-history-uids", "history-uids"])
@pytest.mark.parametrize("case", ["A", "B"])
def test_merge_survivor_is_the_turn_row_for_every_reader(tmp_path, case, uids, caplog):
    hist, want = _history(case, uids), CASES[case][1]
    parent = _parent(tmp_path, f"{case}{int(uids)}")
    try:
        with caplog.at_level(logging.INFO):
            rec = _run(parent, hist, _TWO_ROUNDS)
        result, msgs = rec["result"], rec["result"]["messages"]
        assert msgs[want]["role"] == "user" and msgs[want]["content"].endswith("\n\n" + PROMPT)
        assert rec["idx"] == [want, want]
        # 1. wire: the plugin context rides THIS turn's row, never the historical copy.
        for sent in rec["sent"]:
            assert [i for i, m in enumerate(sent) if PLUGIN_CTX in json.dumps(m)] == [want]
        # 2. finalizer: this turn's timestamp and platform id land on the survivor only.
        stamped = [i for i, m in enumerate(msgs)
                   if m.get("platform_message_id") == "plat-42" or m.get("timestamp") == 1796880000.0]
        assert stamped == [want]
        # 4. export: the survivor, found by identity, is the proven boundary.
        assert result.get("current_turn_user_idx") == want and result.get("turn_id")
        # 5. API server: this turn's output starts after the survivor; the old answer is not re-emitted.
        assert response_turn_start_index(copy.deepcopy(hist), PROMPT, result) == want + 1
        assert "All green" not in json.dumps(msgs[want + 1:])
        # The stale check accepts the survivor; no text fallback was needed.
        logs = [r.getMessage() for r in caplog.records]
        assert not [m for m in logs if "Re-anchored stale" in m], logs
        assert not [m for m in logs if "no identity match" in m], logs
    finally:
        parent.close()


# ── mid-turn compaction: the rebuilt list holds copies; the anchor is found through the uid ──


def test_compaction_copy_keeps_the_anchor_by_uid():
    anchor = {"role": "user", "content": PROMPT, "message_uid": "u-turn"}
    survivor = {"role": "user", "content": DELIVERY["content"] + "\n\n" + PROMPT, "message_uid": "u-dlv",
                "_merged_turn_prefix": DELIVERY["content"], "_absorbed_message_uids": ["u-turn"]}
    live = [{"role": "user", "content": PROMPT, "message_uid": "u-old"},
            {"role": "assistant", "content": "All green"}, survivor,
            {"role": "assistant", "content": "", "tool_calls": []}]
    rebuilt = copy.deepcopy(live)   # compaction rebuilds the list with fresh copies (identity fields kept)
    agent = SimpleNamespace(_turn_user_row=anchor, session_id="s-compact", _persist_user_message_idx=None)
    assert _reanchor(agent, rebuilt, PROMPT) == 2
    assert agent._persist_user_message_idx == 2
    # A copy that carries the turn's own uid (no merge) is found the same way.
    rebuilt[2] = dict(anchor, content="[CONTEXT COMPACTION] note\n\n" + PROMPT)
    assert _reanchor(agent, rebuilt, PROMPT) == 2


def test_without_object_or_uid_text_is_the_fallback_and_logs(caplog):
    anchor = {"role": "user", "content": PROMPT}   # session DB off: never flushed, so no uid
    rebuilt = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"},
               copy.deepcopy(anchor)]
    agent = SimpleNamespace(_turn_user_row=anchor, session_id="s-nodb", _persist_user_message_idx=None)
    with caplog.at_level(logging.INFO, logger="agent.turn_context"):
        assert _reanchor(agent, rebuilt, PROMPT) == 2
    lines = [r.getMessage() for r in caplog.records if "no identity match" in r.getMessage()]
    assert lines == ["current turn user row: no identity match, text lookup gave 2 (session=s-nodb)"]


def test_text_fallback_log_states_its_outcome(caplog):   # Prism a9435099a7f6: logged after the search
    with caplog.at_level(logging.INFO, logger="agent.turn_context"):
        assert TC.reanchor_current_turn_user_idx([{"role": "assistant", "content": "x"}], PROMPT, None, "s-none") == -1
    assert [r.getMessage() for r in caplog.records if "no identity match" in r.getMessage()] == [
        "current turn user row: no identity match, text lookup gave -1 (session=s-none)"]


# ── a compaction restatement carries the turn's uid: the ORIGINAL row stays the anchor (Prism d572f92617b1) ──


def test_prism_repro_restatement_after_tool_rows_is_not_the_boundary():
    from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER

    orig = {"role": "user", "content": PROMPT, "message_uid": "q" * 26}
    msgs = [orig, {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c", "content": "result"},
            {"role": "user", "content": _INFLIGHT_TASK_REPLAY_HEADER + "\n" + PROMPT, "message_uid": "q" * 26},
            {"role": "assistant", "content": "done"}]
    for anchor in (orig, dict(orig)):   # the staged object, and a uid-only copy of it
        res = TC.export_current_turn_boundary(
            SimpleNamespace(_current_turn_id="t", _turn_user_row=anchor, session_id="s"), {"messages": msgs}, PROMPT)
        assert res["current_turn_user_idx"] == 0
        assert response_turn_start_index([], PROMPT, res) == 1   # call c and its result stay in the response


def test_real_compressor_fold_keeps_the_turn_row_as_the_anchor():
    from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER, ContextCompressor

    orig = {"role": "user", "content": PROMPT, "message_uid": "q" * 26}
    pairs = []
    for i in range(40):
        pairs += [{"role": "assistant", "content": f"step {i}",
                   "tool_calls": [{"id": f"c{i}", "function": {"name": "terminal", "arguments": "{}"}}]},
                  {"role": "tool", "tool_call_id": f"c{i}", "content": ("tool output " * 200) + f" {i}"}]
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = "## Summary\nRan terminal steps for: " + PROMPT
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        comp = ContextCompressor(model="test", quiet_mode=True, protect_first_n=2, protect_last_n=2)
    comp.tail_token_budget = 500
    with patch("agent.context_compressor.call_llm", return_value=resp):
        out = comp.compress([{"role": "system", "content": "sys"}, orig, *pairs], current_tokens=200_000, force=True)
    # v0.21.6 folds the original row and its restatement into the summary row, which records the turn's uid as
    # absorbed (the fork kept the original as its own row before that). Prism's shape above can still come from
    # stored transcripts; from the live compressor the summary row is the anchor.
    replay = [i for i, m in enumerate(out) if _INFLIGHT_TASK_REPLAY_HEADER in str(m.get("content"))]
    assert len(replay) == 1 and out[replay[0]]["_absorbed_message_uids"] == [orig["message_uid"]]
    assert not [m for m in out if m.get("message_uid") == orig["message_uid"]]   # one durable row per uid
    first = replay[0]
    assert any(m.get("role") == "tool" for m in out[first + 1:])
    agent = SimpleNamespace(_current_turn_id="t", _turn_user_row=orig, session_id="s", _persist_user_message_idx=None)
    assert _reanchor(agent, out, PROMPT) == first
    res = TC.export_current_turn_boundary(agent, {"messages": out}, PROMPT)
    assert res["current_turn_user_idx"] == first
    assert response_turn_start_index([], PROMPT, res) == first + 1   # this turn's retained tool rows are kept


# ── the anchor is set for the turn and cleared on every exit; turn N never serves turn N+1 ──


def _anchor_is_this_turns(rec, user=PROMPT):
    return rec["anchors"] and all(isinstance(a, dict) and a.get("content") == user for a in rec["anchors"])


def test_anchor_cleared_after_a_finished_turn_and_never_serves_the_next(tmp_path):
    parent = _parent(tmp_path, "next")
    try:
        rec1 = _run(parent, _history("A", False), _TWO_ROUNDS)
        assert _anchor_is_this_turns(rec1) and parent._turn_user_row is None
        rec2 = _run(parent, rec1["result"]["messages"], _TWO_ROUNDS, user="And the Heron?")
        assert _anchor_is_this_turns(rec2, "And the Heron?") and parent._turn_user_row is None
    finally:
        parent.close()


def test_anchor_cleared_on_interrupt(tmp_path):
    parent = _parent(tmp_path, "interrupt")
    try:
        rec = _run(parent, _history("A", False), [lambda: _tool_use(1), lambda: _tool_use(2), _TWO_ROUNDS[1]],
                   on_tool=lambda p: p.interrupt("stop"))
        assert rec["result"].get("interrupted") or not rec["result"].get("completed", True)
        assert _anchor_is_this_turns(rec) and parent._turn_user_row is None
    finally:
        parent.close()


def test_anchor_cleared_on_truncation(tmp_path):
    trunc = lambda: SimpleNamespace(content=[SimpleNamespace(type="text", text="partial")], stop_reason="max_tokens",
                                    stop_sequence=None, model="claude-fable-5-1", usage=None)
    parent = _parent(tmp_path, "trunc")
    try:
        rec = _run(parent, _history("A", False), [lambda: _tool_use(1)] + [trunc] * 8 + [_TWO_ROUNDS[1]])
        assert rec["result"].get("partial") and not rec["result"].get("completed")   # the truncation return
        assert _anchor_is_this_turns(rec) and parent._turn_user_row is None
    finally:
        parent.close()


def test_anchor_cleared_when_teardown_raises_after_the_turn_returned(tmp_path):   # Prism e77267c60495
    parent = _parent(tmp_path, "teardown")
    try:
        with patch("agent.fallback_cause.flush_banner", side_effect=RuntimeError("banner")):
            with pytest.raises(RuntimeError, match="banner"):
                _run(parent, _history("A", False), _TWO_ROUNDS)
        assert parent._turn_user_row is None
    finally:
        parent.close()


def test_anchor_cleared_when_the_turn_raises(tmp_path):
    parent = _parent(tmp_path, "error")

    @functools.wraps(CL.finalize_turn)   # the loop passes finalize_turn's parameters by its signature
    def _boom(agent, **_kw):
        assert isinstance(getattr(agent, "_turn_user_row", None), dict)   # mid-turn the anchor is set
        raise RuntimeError("boom")

    try:
        with pytest.raises(RuntimeError, match="boom"):
            _run(parent, _history("A", False), _TWO_ROUNDS, finalize=_boom)
        assert parent._turn_user_row is None
    finally:
        parent.close()


# ── compaction in the MIDDLE of the turn, real loop and real compressor ──
#
# v0.21.6 folds the prompt row into the summary row when the prompt opened the window (the fork kept both). The
# summary row then IS this turn's user row: every reader must find it there, however often the turn compacts.


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "rotated"])
@pytest.mark.parametrize("compactions", [1, 2, 3])
def test_the_folded_prompt_row_stays_the_turn_row_for_every_reader(tmp_path, compactions, in_place):
    parent = _parent(tmp_path, f"fold{compactions}{int(in_place)}")
    parent.compression_in_place = in_place
    cc = parent.context_compressor
    cc.tail_token_budget, cc.protect_first_n, cc.protect_last_n = 200, 2, 2
    per, state = 15, {"tools": 0, "done": 0}
    rounds = per * compactions + 1

    def should(*_a, **_k):
        if state["done"] < compactions and state["tools"] >= per * (state["done"] + 1):
            state["done"] += 1
            return True
        return False

    def on_tool(_p):
        state["tools"] += 1
        return "tool output " * 300

    seq = [functools.partial(_tool_use, i) for i in range(rounds)] + [lambda: _anthropic_response("FINAL ANSWER")]
    try:
        with patch.object(cc, "should_compress", side_effect=should), \
                patch.object(cc, "_generate_summary", lambda *a, **k: "Summarized the earlier work."), \
                patch("agent.auxiliary_client.get_text_auxiliary_client", lambda *a, **k: (object(), "test/model")):
            rec = _run(parent, [], seq, on_tool=on_tool)
        result, msgs = rec["result"], rec["result"]["messages"]
        assert state["done"] == compactions and len(msgs) < rounds      # it did compact
        holders = [i for i, m in enumerate(msgs) if m["role"] == "user" and str(m["content"]).endswith(PROMPT)]
        assert len(holders) == 1, holders                               # the request is there once
        want = holders[0]
        assert msgs[want].get("_compressed_summary")                    # folded: the summary row carries it
        # wire: the plugin context rides the row that holds the request.
        assert [i for i, m in enumerate(rec["sent"][-1]) if PLUGIN_CTX in json.dumps(m)] == [want]
        # hosts that settle by index (webui) get the boundary; without the uid nothing is exported.
        assert result.get("current_turn_user_idx") == want and result.get("turn_id")
        # API server: the tool rows kept after the compaction and the answer are this turn's output.
        assert response_turn_start_index([], PROMPT, result) == want + 1
        # restart redelivery: the session that goes on knows this platform message was taken, so the platform
        # sending it again does not start a second turn (a second answer).
        db = parent._session_db
        assert (parent.session_id == f"20261209_220000_fold{compactions}{int(in_place)}") is in_place
        assert db.has_platform_message_id(parent.session_id, "plat-42")
        active = [r for r in db.get_messages(parent.session_id) if r.get("platform_message_id") == "plat-42"]
        assert [r["role"] for r in active] == ["user"]
    finally:
        parent.close()
