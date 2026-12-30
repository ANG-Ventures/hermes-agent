"""t_e2e44436: a fork cut from a MID-TURN parent takes the finished-turn rows the parent's own request is
built from, by object identity (``agent._fork_turn_prefix``, set by ``prepare_iteration`` after repair and
re-anchor; design note t_4566dedd section C/E).

Every test drives the REAL loop (``AIAgent.run_conversation`` -> prepare -> assemble -> transport) with only
the provider call and the tool dispatcher patched. Forks are built INSIDE the tool round, where a foreground
``delegate_task`` or a busy-parent wake cuts its prefix.
"""
from __future__ import annotations

import copy
import functools
import json
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import conversation_loop as CL
from agent.fork_ext.relay_headers import _POOL_SERVED_BY_HEADER, note_main_turn_served_by
from agent.conversation_loop import _INTERRUPT_SCAFFOLD_MARKER
from gateway import kanban_boomerang_wake as ah
from run_agent import AIAgent
from tools import delegate_tool_fork as fork
from agent.subagents.child_run import DETACHED_FROM_PARENT_TURN
from tests.tools import test_delegate_tool_fork_mode as _fork_mode
from tests.tools.test_delegate_tool_fork_mode import (
    _SEAT, _anthropic_response, _build, _child_first_request, _patches, _wire_agent,
)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_GOAL_TEXT = "Fork a child to verify the canary."
_IN_FLIGHT_SENTENCE = "A turn is in flight in the parent and its content is not visible to you."

HIST = {
    # api_server reload shape: a delivery row and the next user row come back as two rows with uids, and
    # the parent's repair merges them every turn (puppet 6c).
    "merge": [
        {"role": "user", "content": "The Kestrel canary is at 12 percent.", "message_uid": "u1"},
        {"role": "assistant", "content": "Noted.", "message_uid": "u2"},
        {"role": "user", "content": "[Delegation deleg_fd0433aa completed]\nrow-4 result: green.", "message_uid": "u3",
         "display_kind": "async_delegation_complete", "display_metadata": {"delegation_id": "deleg_fd0433aa"}},
        {"role": "user", "content": "Good. What about the Heron?", "message_uid": "u4"},
        {"role": "assistant", "content": "Heron is fine.", "message_uid": "u5"},
    ],
    "ghost": [
        {"role": "user", "content": "The Kestrel canary is at 12 percent."},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": "Check the Heron."},
        {"role": "assistant", "content": _INTERRUPT_SCAFFOLD_MARKER, "display_kind": "hidden"},
        {"role": "assistant", "content": "Heron is fine."},
    ],
    # Prism f865c598ce1c: a compaction carrier that already holds a merged "B", then the user sends "B" again.
    "carrier_repeat": [
        {"role": "user", "content": "[CONTEXT COMPACTION] handoff\n\nA\n\nB", "_compressed_summary": True,
         "_merged_turn_prefix": "A", "_absorbed_message_uids": ["uB_old"], "message_uid": "uA"},
        {"role": "user", "content": "B", "message_uid": "uB_new"},
        {"role": "assistant", "content": "ok", "message_uid": "u9"},
    ],
    "control": [
        {"role": "user", "content": "The Kestrel canary is at 12 percent."},
        {"role": "assistant", "content": "Noted."},
    ],
}


def _strip_cc(o):
    if isinstance(o, dict):
        return {k: _strip_cc(v) for k, v in o.items() if k != "cache_control"}
    return [_strip_cc(v) for v in o] if isinstance(o, list) else o


def _marked_rows(messages):
    """Indexes of the wire messages that hold a cache breakpoint: where the provider writes an entry."""
    return [i for i, m in enumerate(messages) if '"cache_control"' in json.dumps(m, default=str)]


def _row_hash(row):
    return json.dumps(row, sort_keys=True, default=str)


def _tool_use(i):
    return SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id=f"toolu_0{i}", name="read_file", input={"path": f"/nonexistent{i}"})],
        stop_reason="tool_use", stop_sequence=None, model="claude-fable-5-1", usage=None)


_EMPTY = SimpleNamespace(content=[], stop_reason="end_turn", stop_sequence=None, model="claude-fable-5-1", usage=None)


def _parent(tmp_path, case, db=True):
    from hermes_state import SessionDB
    session_db = SessionDB(db_path=Path(tmp_path) / case / "state.db") if db else None
    with ExitStack() as st:
        _patches(st)
        parent = AIAgent(api_key="test-key", base_url="http://127.0.0.1:18810/anthropic", provider="claude-alr",
                         model="claude-fable-5-1", api_mode="anthropic_messages", quiet_mode=True,
                         skip_context_files=True, skip_memory=True, session_id=f"20261209_190000_{case}",
                         session_db=session_db)
    _wire_agent(parent)
    parent._cache_ttl = "1h"
    parent.last_served_by = _SEAT
    parent.last_served_at = time.time() - 60
    parent._last_cache_creation_split = {"1h": 1000, "5m": 0}
    return parent


def _drive(parent, history, seq, *, user=_GOAL_TEXT, on_tool=None, compact_after_round=None,
           tool_result="no such file"):
    """Run one parent turn. ``seq`` is the list of provider responses (callables). At every tool round a
    delegate fork child and a busy-wake view are cut from the live parent. Returns a record."""
    rec = {"sent": [], "marks": [], "rounds": [], "captures": [], "first_capture_hashes": None, "hash_checks": []}
    real_prep = CL.prepare_iteration

    def _check_first_capture(where):
        first = rec["captures"][0] if rec["captures"] else None
        if first is None or rec["first_capture_hashes"] is None:
            return
        now = [_row_hash(r) for r in first]
        rec["hash_checks"].append((where, now == rec["first_capture_hashes"],
                                   [i for i, (a, b) in enumerate(zip(now, rec["first_capture_hashes"])) if a != b]))

    @functools.wraps(real_prep)
    def prep(agent, **kw):
        r = real_prep(agent, **kw)
        cap = getattr(agent, "_fork_turn_prefix", None)
        rec["captures"].append(cap)
        if rec["first_capture_hashes"] is None and isinstance(cap, list):
            rec["first_capture_hashes"] = [_row_hash(x) for x in cap]
        _check_first_capture(f"prepare#{len(rec['captures'])}")
        # identity: the capture is a new list holding the loop's own row objects, never the live list
        if isinstance(cap, list):
            assert cap is not r.messages
            assert all(a is b for a, b in zip(cap, r.messages))
        return r

    def create(kwargs, **_kw):
        rec["sent"].append(_strip_cc(copy.deepcopy(kwargs["messages"])))
        rec["marks"].append(_marked_rows(kwargs["messages"]))
        return seq[len(rec["sent"]) - 1]()

    def tool(*a, **k):
        rnd = len(rec["rounds"]) + 1
        snap = {"round": rnd, "after_request": len(rec["sent"]),
                "capture_is_list": isinstance(getattr(parent, "_fork_turn_prefix", None), list),
                "published": copy.deepcopy(parent._session_messages)}
        _check_first_capture(f"tool#{rnd}")
        child = _build(parent)   # the real delegate_task fork path, cut now, mid-turn
        snap["child"] = child
        snap["child_mode"] = child._inherit_mode
        view = ah._busy_fork_parent(parent)
        snap["view"] = view
        rec["rounds"].append(snap)
        if on_tool:
            on_tool(parent, rnd)
        return tool_result

    cc = parent.context_compressor
    real_should = cc.should_compress

    def should(tokens, *a, **k):
        if compact_after_round is not None and len(rec["rounds"]) == compact_after_round and not rec.get("compacted"):
            rec["compacted"] = True
            return True
        return False if compact_after_round is not None else real_should(tokens, *a, **k)

    with ExitStack() as st:
        _patches(st)
        st.enter_context(patch.object(CL, "prepare_iteration", prep))
        st.enter_context(patch.object(parent, "_create_request_anthropic_client", return_value=MagicMock()))
        st.enter_context(patch.object(parent, "_anthropic_messages_create", side_effect=create))
        st.enter_context(patch.object(parent, "_save_trajectory"))
        st.enter_context(patch.object(parent, "_cleanup_task_resources"))
        st.enter_context(patch("tools.calls.handle_function_call", side_effect=tool))
        if compact_after_round is not None:
            st.enter_context(patch.object(cc, "should_compress", side_effect=should))
            st.enter_context(patch.object(cc, "_generate_summary", lambda *a, **k: "Summarized the earlier work."))
            st.enter_context(patch("agent.auxiliary_client.get_text_auxiliary_client",
                                   lambda *a, **k: (object(), "test/model")))
        rec["result"] = parent.run_conversation(user, conversation_history=copy.deepcopy(history))
    _check_first_capture("after_turn")
    rec["prefix_after_turn"] = getattr(parent, "_fork_turn_prefix", None)
    return rec


def _child_prefix(child):
    """The child's first request rows minus the trailing frame row."""
    cm = _strip_cc(_child_first_request(child))["messages"]
    return cm[:-1], cm[-1]


_real_build = _build


def _wire_blocks(messages):
    """``[(role, block json)]``: the content blocks a prompt cache matches on, row boundaries flattened."""
    out = []
    for m in messages:
        content = m["content"]
        for b in [{"type": "text", "text": content}] if isinstance(content, str) else content:
            out.append((m["role"], json.dumps(b, sort_keys=True)))
    return out


def _close(rec, parent):
    for s in rec["rounds"]:
        s["child"].close()
    parent.close()


SEQ_RETRY = [lambda: _tool_use(1), lambda: _EMPTY, lambda: _tool_use(2), lambda: _tool_use(3),
             lambda: _anthropic_response("done")]


def _bytes_equal_to_parent_request(prefix, sent):
    a = json.dumps(prefix, sort_keys=True)
    b = json.dumps(sent[: len(prefix)], sort_keys=True)
    return a == b, len(a.encode()), len(b.encode())


# ── note F: api_server merge shape, delegate fork in tool round 1 ─────────────────────────────────────────


def test_api_server_merge_shape_delegate_fork_in_round_1_is_the_parent_request_prefix(tmp_path):
    """revert-fails: on main the child prefix is 375 B against the parent's 344 B (survivor + absorbed row)."""
    parent = _parent(tmp_path, "merge_r1")
    rec = _drive(parent, HIST["merge"], [lambda: _tool_use(1), lambda: _anthropic_response("done")])
    try:
        rnd = rec["rounds"][0]
        assert rnd["capture_is_list"] and rnd["child_mode"] == "fork"
        prefix, _ = _child_prefix(rnd["child"])
        eq, child_b, parent_b = _bytes_equal_to_parent_request(prefix, rec["sent"][0])
        assert eq, (child_b, parent_b)
        assert json.dumps(prefix).count("What about the Heron?") == 1
    finally:
        _close(rec, parent)


# ── addition 6 + Prism 138a972aef56: rounds 2 and 3 after an empty-response retry ────────────────────────


@pytest.mark.parametrize("case", ["merge", "control"])
def test_forks_after_an_empty_retry_never_take_the_turn_in_flight(tmp_path, case):
    """Tool round 1, an empty reply (retry), tool rounds 2 and 3. Every fork prefix (delegate child and busy
    wake view) holds finished turns only: no current-turn row, no synthetic "(empty)" row, and it equals the
    parent's own request prefix. revert-fails: round 3 on main hands over the turn in flight (the published
    list was rebound at the end of round 2 and holds "(empty)"; the role scan cuts there)."""
    from agent.conversation_loop import _EMPTY_TOOL_RESPONSE_NUDGE

    parent = _parent(tmp_path, f"retry_{case}")
    rec = _drive(parent, HIST[case], SEQ_RETRY)
    try:
        # the retry really happened: the nudge rides the request only, no "(empty)" row is stored (upstream 8edd3120da8)
        assert len(rec["rounds"]) == 3 and _EMPTY_TOOL_RESPONSE_NUDGE in json.dumps(rec["sent"], ensure_ascii=False)
        for rnd in rec["rounds"]:
            prefix, _ = _child_prefix(rnd["child"])
            blob = json.dumps(prefix)
            assert _GOAL_TEXT not in blob and "(empty)" not in blob, rnd["round"]
            assert _bytes_equal_to_parent_request(prefix, rec["sent"][0])[0], rnd["round"]
            view_blob = json.dumps(rnd["view"]._session_messages, default=str)
            assert _GOAL_TEXT not in view_blob and "(empty)" not in view_blob, rnd["round"]
    finally:
        _close(rec, parent)


# ── Prism f865c598ce1c: the carrier with a repeated closing text loses no row ────────────────────────────


def test_carrier_with_a_repeated_closing_text_loses_no_row(tmp_path):
    parent = _parent(tmp_path, "carrier")
    rec = _drive(parent, HIST["carrier_repeat"], [lambda: _tool_use(1), lambda: _tool_use(2),
                                                  lambda: _anthropic_response("done")])
    try:
        for rnd in rec["rounds"]:
            prefix, _ = _child_prefix(rnd["child"])
            eq, child_b, parent_b = _bytes_equal_to_parent_request(prefix, rec["sent"][0])
            assert eq, (rnd["round"], child_b, parent_b)
            parent_prefix = rec["sent"][0][: len(prefix)]
            assert json.dumps(prefix).count("B") == json.dumps(parent_prefix).count("B")
    finally:
        _close(rec, parent)


# ── addition 1: no later step of the turn writes into a captured row ─────────────────────────────────────


def _steer_once(parent, rnd):
    if rnd == 1:
        assert parent.steer("STEER_MARKER also look at the Heron")


# What the session flush writes on a row once it is on disk; none of it reaches the wire (the test checks the bytes).
# v0.21.6 added the row ids and the snapshot, consumes the two repair notes when it settles the row, and copies the
# stored row's timestamp back onto a live row that had none (``sync_flushed_message_markers``). "ghost" hits the last
# one: the repair rewrites row 3 before the capture, so its first flush is in the middle of the turn.
_FLUSH_STAMPS = {"_db_persisted", "_db_persisted_row_id", "_db_row_snapshot", "_row_id", "message_uid",
                 "_retired_durable_rows", "_unnamed_durable_rows", "timestamp"}


@pytest.mark.parametrize("case", ["merge", "ghost", "carrier_repeat", "control"])
def test_captured_rows_are_not_written_for_the_rest_of_the_turn(tmp_path, case):
    """Hash every row of the FIRST capture at capture time, then at every later prepare, every tool round and
    after the turn: tool rounds, an empty-response retry and a steer. Without a session DB nothing changes.
    With one, the ONLY write is the flush stamping ``_db_persisted`` on a row the repair rewrote (merge
    survivor); that key never reaches the wire (the child prefix stays byte-equal) and main's published list
    holds the same dict, so a concurrent deepcopy sees the same RuntimeError exposure as on main."""
    for with_db in (False, True):
        parent = _parent(tmp_path, f"hash_{case}_{with_db}", db=with_db)
        rec = _drive(parent, HIST[case], SEQ_RETRY, on_tool=_steer_once)
        try:
            assert any("STEER_MARKER" in json.dumps(s) for s in rec["sent"])   # the steer landed mid-turn
            assert len(rec["hash_checks"]) >= 8
            changed = [h for h in rec["hash_checks"] if not h[1]]
            if not with_db:
                assert changed == []
                continue
            first = rec["captures"][0]
            for i, (row, before) in enumerate(zip(first, rec["first_capture_hashes"])):
                after = {k: v for k, v in row.items() if k not in _FLUSH_STAMPS}
                assert _row_hash(after) == _row_hash({k: v for k, v in json.loads(before).items()
                                                      if k not in _FLUSH_STAMPS}), (case, i)
            for rnd in rec["rounds"]:
                prefix, _ = _child_prefix(rnd["child"])
                assert _bytes_equal_to_parent_request(prefix, rec["sent"][0])[0]
            # The parent's own prompt-cache prefix: every later request repeats the rows sent before the stamps.
            n = len(prefix)
            assert n and len(rec["sent"]) >= 3
            assert len({json.dumps(s[:n], sort_keys=True) for s in rec["sent"]}) == 1
        finally:
            _close(rec, parent)


def test_surrogate_recovery_rewrites_a_captured_row_but_not_the_wire(tmp_path):
    """F98 finding: after a UnicodeEncodeError, ``_recover_unicode_encode_error`` (agent/turn_recovery.py,
    ``_sanitize_messages_surrogates(messages)``) rewrites a live prefix row in place: the captured dict
    changes. The request builder (turn_request_assembly, ``_sanitize_messages_surrogates(api_messages)``)
    applies the same strip to every request copy, so the bytes on the wire are equal before and after: the
    parent's request prefix and a fork child's prefix cut before and after the rewrite are byte-equal."""
    hist = [{"role": "user", "content": "The Kestrel canary is at 12 percent \ud800 pasted."},
            {"role": "assistant", "content": "Noted."}]
    raised = []

    def _encode_error():
        raised.append(1)
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")

    parent = _parent(tmp_path, "surrogate", db=False)
    seq = [lambda: _tool_use(1), _encode_error, lambda: _tool_use(2), lambda: _anthropic_response("done")]
    rec = _drive(parent, hist, seq)
    try:
        assert raised and len(rec["rounds"]) == 2
        changed = [h for h in rec["hash_checks"] if not h[1]]
        assert changed and all(h[2] == [0] for h in changed)          # only the surrogate row was rewritten
        assert "\ud800" not in rec["captures"][0][0]["content"]       # ... in place, in the captured dict
        before, _ = _child_prefix(rec["rounds"][0]["child"])           # cut before the rewrite
        after, _ = _child_prefix(rec["rounds"][1]["child"])            # cut after it
        assert json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
        n = len(before)
        wire = [json.dumps(s[:n], sort_keys=True) for s in rec["sent"]]
        assert len(set(wire)) == 1                                      # every parent request, before and after
        assert _bytes_equal_to_parent_request(after, rec["sent"][-1])[0]
    finally:
        _close(rec, parent)


# ── addition 3: mid-turn compaction ──────────────────────────────────────────────────────────────────────


def test_mid_turn_compaction_child_gets_a_finished_turn_prefix_either_side(tmp_path):
    """Compaction after tool round 1. A fork cut before it gets the pre-compaction finished rows (= the
    parent's pre-compaction request prefix); a fork cut after it gets the post-compaction finished rows
    (= the parent's post-compaction request prefix). Compaction builds new rows and never writes into the
    captured ones."""
    hist = []
    for i in range(12):
        hist += [{"role": "user", "content": f"turn {i} " + "content " * 300},
                 {"role": "assistant", "content": f"reply {i} " + "answer " * 300}]
    parent = _parent(tmp_path, "compact")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4
    seq = [lambda: _tool_use(1), lambda: _tool_use(2), lambda: _tool_use(3), lambda: _anthropic_response("done")]
    rec = _drive(parent, hist, seq, compact_after_round=1)
    try:
        assert rec.get("compacted") and len(rec["sent"][1]) < len(rec["sent"][0])
        assert [h for h in rec["hash_checks"] if not h[1]] == []
        pre, _ = _child_prefix(rec["rounds"][0]["child"])
        assert _bytes_equal_to_parent_request(pre, rec["sent"][0])[0]
        for rnd in rec["rounds"][1:]:
            post, _ = _child_prefix(rnd["child"])
            assert len(post) < len(pre)
            assert _bytes_equal_to_parent_request(post, rec["sent"][1])[0], rnd["round"]
            assert _GOAL_TEXT not in json.dumps(post)
            assert post[-1]["role"] == "assistant" and not post[-1].get("tool_calls")
            assert not fork._has_orphan_tool_calls(post)
    finally:
        _close(rec, parent)


def test_first_request_after_a_mid_turn_compaction_writes_a_cache_entry_at_the_fork_cut(tmp_path):
    """t_444f25a0 (16 misses on 12-25 and 12-26): a provider writes a cache entry only at a breakpoint. The first request
    after a mid-turn compaction must hold one at the row a fork is cut at.
    revert-fails: that request marks only its last rows, and the child's breakpoint finds nothing."""
    hist = []
    for i in range(12):
        hist += [{"role": "user", "content": f"turn {i} " + "content " * 300},
                 {"role": "assistant", "content": f"reply {i} " + "answer " * 300}]
    parent = _parent(tmp_path, "compact_marks")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4

    def reply(i):
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: _SEAT})
        return _tool_use(i)

    seq = [functools.partial(reply, i) for i in range(1, 5)] + [lambda: _anthropic_response("done")]
    rec = _drive(parent, hist, seq, compact_after_round=2)
    try:
        assert rec.get("compacted") and len(rec["sent"][2]) < len(rec["sent"][1])
        child_request = _child_first_request(rec["rounds"][2]["child"])   # cut after the compacted request was served
        cut = len(child_request["messages"]) - 2
        assert _strip_cc(child_request["messages"][: cut + 1]) == rec["sent"][2][: cut + 1]
        assert cut in _marked_rows(child_request["messages"])
        assert rec["marks"][2] == [cut, len(rec["sent"][2]) - 1]
        assert len(rec["marks"][1]) == 2
        assert "_fork_cut_row" not in json.dumps(rec["sent"])
    finally:
        _close(rec, parent)


def test_a_seat_move_inside_a_turn_writes_a_cache_entry_at_the_fork_cut(tmp_path):
    """t_fd6a681f (17 misses on 12-29): the pool moves a conversation to another seat between two calls of one turn. The
    new seat holds nothing, so the call that lands there is the only one that can cache the fork cut, and nobody knows
    before it is sent that it will. Every later request of a turn on a pooled lane holds a breakpoint at the cut.
    revert-fails: request 3 marks only its two newest rows and the fork pinned to the new seat reads the head alone."""
    parent = _parent(tmp_path, "seat_move")
    seats = [_SEAT, _SEAT, "sub-vps-9", "sub-vps-9"]

    def reply(i):
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: seats[i - 1]})
        return _tool_use(i)

    rec = _drive(parent, HIST["control"], [functools.partial(reply, i) for i in range(1, 5)]
                 + [lambda: _anthropic_response("done")])
    try:
        for moved in (2, 3):   # a fork taken right after the move, and one a call later
            child = rec["rounds"][moved]["child"]
            assert child._first_request_extra_headers["x-hermes-pin-sub"] == "sub-vps-9"
            request = _child_first_request(child)["messages"]
            cut = len(request) - 2
            assert cut in _marked_rows(request)
            assert _strip_cc(request[: cut + 1]) == rec["sent"][2][: cut + 1]
            assert cut in rec["marks"][2]   # the entry the new seat wrote
        # The parent's own cache: same number of breakpoints, the newest row always one of them.
        assert all(len(m) == 2 and m[-1] == len(sent) - 1 for m, sent in zip(rec["marks"], rec["sent"]))
    finally:
        _close(rec, parent)


def test_a_seat_move_after_a_compaction_that_left_no_finished_answer_writes_a_cache_entry_at_the_fork_cut(tmp_path):
    """t_13861fa4 (Prism a8a15e9f12ab): the compaction folded every finished answer, so a fork is cut at the compacted rows
    (a closed tool round). A seat move after that row left the two newest breakpoints must still cache it.
    revert-fails: the request on the new seat marks only its two newest rows."""
    parent = _parent(tmp_path, "compact_seat_move")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4
    parent.context_compressor.protect_first_n = 0
    compact_at, moved_at, rounds = 8, 12, 13

    def reply(i):
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: _SEAT if i < moved_at else "sub-vps-9"})
        return _tool_use(i)

    def build(agent, **kw):   # before the compaction this turn has nothing to fork from
        try:
            return _real_build(agent, **kw)
        except fork.ForkRefused as exc:
            return SimpleNamespace(_inherit_mode=exc.reason, close=lambda: None)

    with patch.dict(globals(), {"_build": build}):
        rec = _drive(parent, [], [functools.partial(reply, i) for i in range(1, rounds + 1)]
                     + [lambda: _anthropic_response("done")], compact_after_round=compact_at, tool_result="r " * 400)
    try:
        child = rec["rounds"][moved_at - 1]["child"]
        assert rec.get("compacted") and child._fork_cut_compacted
        assert child._first_request_extra_headers["x-hermes-pin-sub"] == "sub-vps-9"
        request, landed = _child_first_request(child)["messages"], rec["sent"][moved_at - 1]
        cut = len(request) - 1   # the closing tool result shares the last wire row with the fork's frame
        assert _wire_blocks(_strip_cc(request))[:-1] == _wire_blocks(landed[: cut + 1])
        assert cut < len(landed) - 3 and rec["marks"][moved_at - 1] == [cut, len(landed) - 1]
    finally:
        _close(rec, parent)


_ELR_FACE = "http://127.0.0.1:18821/face/claude-elr/anthropic"


@pytest.mark.parametrize("provider, base_url, seat, anchored", [
    ("claude-alr", None, _SEAT, True), ("anthropic", None, None, False), ("claude-alr-3", None, _SEAT, False),
    # t_13861fa4 (Prism 082c077934ac): the credit pool moves a conversation too; a URL that names the key does not.
    ("claude-elr", _ELR_FACE, "credit:sub-vps-6", True),
    ("claude-elr", "http://127.0.0.1:18821/pin/sub-vps-6/anthropic", "credit:sub-vps-6", False),
])
def test_only_a_lane_whose_seat_can_move_anchors_every_request(provider, base_url, seat, anchored):
    """A direct key or a pinned face cannot move inside a turn, and keeps both breakpoints on its newest rows."""
    parent = SimpleNamespace(provider=provider, base_url=base_url, last_served_by=seat, last_served_at=time.time(),
                             last_served_on=None)
    rows = [*HIST["control"], {"role": "user", "content": "next"}]
    marked = [i for i, r in enumerate(fork.mark_fork_cut(parent, rows, 2)) if fork.FORK_CUT_KEY in r]
    assert marked == ([1] if anchored else [])


def test_busy_wake_waits_while_a_compaction_has_the_prompt_and_the_rows_apart(tmp_path):
    """t_444f25a0: a compaction rebuilds the system prompt (a skill's index line changed on disk) before the next
    request captures the compacted rows. A wake in between took the old rows under the new prompt, which no cache
    holds. revert-fails: the view is cut there."""
    from agent import conversation_compression as CC

    parent = _parent(tmp_path, "compact_race")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4
    real, during = CC._rebuild_system_prompt_at_boundary, []

    @functools.wraps(real)
    def rebuild(agent, *a, **kw):
        agent._cached_system_prompt = real(agent, *a, **kw) + "\n- new-skill: appeared on disk."
        during.append(ah._busy_fork_parent(agent))
        return agent._cached_system_prompt

    def reply(i):
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: _SEAT})
        return _tool_use(i)

    hist = [{"role": r, "content": f"{r} {i} " + "content " * 300} for i in range(12) for r in ("user", "assistant")]
    with patch.object(CC, "_rebuild_system_prompt_at_boundary", rebuild):
        rec = _drive(parent, hist, [functools.partial(reply, i) for i in (1, 2, 3)] + [lambda: _anthropic_response("done")],
                     compact_after_round=1)
    try:
        assert rec.get("compacted") and during == [None]
        assert [r["view"] is not None for r in rec["rounds"]] == [True, True, True]   # before it, and once served
        assert "new-skill" in rec["rounds"][1]["view"]._cached_system_prompt
    finally:
        _close(rec, parent)


@pytest.mark.parametrize("prompt_changes", [True, False])
def test_busy_wake_waits_out_a_compaction_that_opens_the_turn(tmp_path, prompt_changes):
    """t_13861fa4 (20261229_104452_227b52, 20261229_141440_121fd1): the compaction ran before the turn's first request, so
    no row was captured yet. A wake took the last turn's rows under the rebuilt prompt and read the fixed head alone.
    revert-fails: a view is cut between the compaction and the first request."""
    from agent import conversation_compression as CC

    parent = _parent(tmp_path, f"compact_open_{prompt_changes}")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4
    hist = [{"role": r, "content": f"{r} {i} " + "content " * 300} for i in range(12) for r in ("user", "assistant")]

    def reply(i):
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: _SEAT})
        return _tool_use(i) if i else _anthropic_response("done")

    first = _drive(parent, hist, [functools.partial(reply, 1), functools.partial(reply, 0)])
    idle = ah._busy_fork_parent(parent)
    real_rebuild, real_prep, views = CC._rebuild_system_prompt_at_boundary, CL.prepare_iteration, []

    @functools.wraps(real_rebuild)
    def rebuild(agent, *a, **kw):
        prompt = real_rebuild(agent, *a, **kw)
        if prompt_changes:
            prompt = agent._cached_system_prompt = prompt + "\n- new-skill: appeared on disk."
        return prompt

    @functools.wraps(real_prep)
    def before_prepare(agent, **kw):
        if not views:
            assert agent._fork_turn_prefix is None and agent._fork_compaction_pending
            views.append(ah._busy_fork_parent(agent))
        return real_prep(agent, **kw)

    with patch.object(CC, "_rebuild_system_prompt_at_boundary", rebuild), patch.object(CL, "prepare_iteration", before_prepare):
        rec = _drive(parent, first["result"]["messages"], [functools.partial(reply, 1), functools.partial(reply, 0)],
                     user="And now the Heron.", compact_after_round=0)
    try:
        assert idle is not None and rec.get("compacted")
        assert views == [None]
        assert rec["rounds"][0]["view"] is not None   # the compacted request was served: the wake forks then
    finally:
        for s in first["rounds"]:
            s["child"].close()
        _close(rec, parent)


def test_a_cut_whose_parent_moves_on_while_it_is_copied_is_dropped(tmp_path):
    """Prism 9795864dcbac: the prompt is checked against the rows' own capture. The parent compacts, sends and is served
    while the old rows are being copied. revert-fails: the old rows ride under the new prompt."""
    parent = _parent(tmp_path, "copy_race", db=False)
    parent._cached_system_prompt = parent._fork_turn_prompt = "old prompt"
    parent._fork_turn_prefix = copy.deepcopy(HIST["control"])
    real = copy.deepcopy

    def slow_copy(rows, *a):
        parent._cached_system_prompt = parent._fork_turn_prompt = "new prompt"
        parent._fork_compacted_at = parent.last_served_at = time.time()
        return real(rows, *a)

    try:
        assert ah._busy_fork_parent(parent) is not None
        with patch.object(ah.copy, "deepcopy", slow_copy):
            assert ah._busy_fork_parent(parent) is None
    finally:
        parent.close()


@pytest.mark.parametrize("history", ["no_finished_answer", "finished_answer"])
def test_busy_wake_after_a_compaction_that_left_no_finished_answer_is_a_fork(tmp_path, history):
    """t_cba09fbc: one long tool-calling turn is compacted and the summary swallows the turn's opening ask, so no
    finished answer is left to cut at. The wake resolver still gets a fork, cut at the compacted rows of the
    parent's first request after the compaction, and that cut does not move for the rest of the turn.
    revert-fails: on main resolve_parent waits out its bound ("live parent not forkable").
    ``finished_answer`` is the control: a surviving answer keeps the finished-turn cut."""
    import asyncio

    rounds, compact_at = 12, 8
    parent = _parent(tmp_path, f"compact_{history}")
    parent.compression_in_place = True
    parent.context_compressor.protect_last_n = 4
    parent.context_compressor.protect_first_n = 0
    hist = [] if history == "no_finished_answer" else HIST["control"]
    resolved, children, unserved = {}, [], []

    def reply(i):
        # Runs while the parent's request i is out. The first one after the compaction has cached nothing yet.
        if i == compact_at + 1:
            unserved.append(ah._busy_fork_parent(parent))
        # The stubbed transport has no HTTP response to read the seat header from: record the serve directly.
        note_main_turn_served_by(parent, parent.provider, {_POOL_SERVED_BY_HEADER: _SEAT})
        return _tool_use(i)

    seq = [functools.partial(reply, i) for i in range(1, rounds + 1)] + [lambda: _anthropic_response("done")]

    def on_tool(agent, rnd):
        if rnd <= compact_at:
            return
        home = SimpleNamespace(session_key="k", session_id=agent.session_id)
        with patch.object(ah, "resolve_home", lambda *a: home), \
                patch.object(ah, "_live_agent", lambda *a: (agent, True)), \
                patch.object(ah, "_gateway_stopping", lambda runner: False):
            resolved[rnd] = asyncio.run(ah.resolve_parent(SimpleNamespace(), {}, wait_s=2))

    # ``_drive`` also cuts a delegate fork each round; before the compaction the control-less turn has none.
    def build(agent, **kw):
        try:
            return _real_build(agent, **kw)
        except fork.ForkRefused as exc:
            return SimpleNamespace(_inherit_mode=exc.reason, close=lambda: None)

    with patch.dict(globals(), {"_build": build}):
        rec = _drive(parent, hist, seq, on_tool=on_tool, compact_after_round=compact_at, tool_result="r " * 400)
    try:
        assert rec.get("compacted") and sorted(resolved) == list(range(compact_at + 1, rounds + 1))
        modes = [r["child_mode"] for r in rec["rounds"]]
        assert unserved == [None]   # t_444f25a0: nor for a surviving answer, whose rows moved under the summary
        if history == "no_finished_answer":
            assert modes[:compact_at] == ["turn_complete"] * compact_at   # nothing finished, nothing compacted
        assert modes[compact_at:] == ["fork"] * (rounds - compact_at)
        cuts = []
        for rnd, (view, mode) in resolved.items():
            assert mode == "fork" and view._fork_turn_in_flight is True
            child = _wake_child(view)
            children.append(child)
            assert child._inherit_mode == "fork" and not fork._has_orphan_tool_calls(child._fork_history)
            frame, _ = fork.fork_run_inputs(child, "verify the canary")
            mid = "The turns above stop partway through a turn the parent is still running"
            compacted = history == "no_finished_answer"
            assert (mid in frame, _IN_FLIGHT_SENTENCE in frame) == (compacted, not compacted)
            # Block by block: a cut that ends on a tool result shares its last user row with the frame.
            blocks = _wire_blocks(_strip_cc(_child_first_request(child))["messages"])
            assert frame in json.loads(blocks[-1][1])["text"]
            sent = _wire_blocks(rec["sent"][compact_at])   # the parent's first request after the compaction
            assert len(blocks) > 1 and blocks[:-1] == sent[:len(blocks) - 1], rnd
            cuts.append(blocks[:-1])
        assert all(c == cuts[0] for c in cuts)
        if history == "no_finished_answer":
            assert "Summarized the earlier work." in json.dumps(cuts[0])
        assert parent._fork_compacted_prefix is None   # cleared at turn end, as the finished-turn capture is
    finally:
        for c in children:
            c.close()
        _close(rec, parent)


def test_wake_forks_the_turn_an_adapter_restart_detached(tmp_path):
    """t_71436b28 (2026-12-24 06:22): a Discord adapter restart cancelled the gateway side of a running turn. The
    turn ran on and kept the session's lease; the next message put a new agent in the running slot, which waited
    for that lease with no history. The wake forks the turn that holds the lease.
    revert-fails: on main resolve_parent polls the waiting agent until its bound."""
    import asyncio

    from agent.turn_facade_lease import turn_owner

    parent = _parent(tmp_path, "detached")
    sid = parent.session_id
    waiting = SimpleNamespace(_session_messages=[], _fork_turn_prefix=None)   # what the new turn's agent holds
    resolved, children = [], []

    def on_tool(agent, _rnd):
        with patch.object(ah, "resolve_home", lambda *a: SimpleNamespace(session_key="k", session_id=sid)), \
                patch.object(ah, "_live_agent", lambda *a: (waiting, True)), \
                patch.object(ah, "_gateway_stopping", lambda runner: False):
            resolved.append(asyncio.run(ah.resolve_parent(SimpleNamespace(), {}, wait_s=2)))

    rec = _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _anthropic_response("done")], on_tool=on_tool)
    try:
        [(view, mode)] = resolved
        assert mode == "fork" and view.session_id == sid
        note_main_turn_served_by(view, view.provider, {_POOL_SERVED_BY_HEADER: _SEAT})
        children.append(_wake_child(view))
        assert _bytes_equal_to_parent_request(_child_prefix(children[0])[0], rec["sent"][0])[0]
        assert turn_owner(sid) is None   # released with the lease: a finished turn is no parent
    finally:
        for c in children:
            c.close()
        _close(rec, parent)


# ── addition 2: every exit clears the capture; turn N never serves turn N+1 ─────────────────────────────


def _assert_main_path(parent):
    assert getattr(parent, "_fork_turn_prefix", None) is None
    assert fork._parent_history(parent) is parent._session_messages


def test_capture_cleared_after_a_finished_turn_and_never_serves_the_next_turn(tmp_path):
    parent = _parent(tmp_path, "next_turn")
    rec1 = _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _anthropic_response("FIRST_ANSWER")])
    try:
        _assert_main_path(parent)
        hist2 = rec1["result"]["messages"]
        rec2 = _drive(parent, hist2, [lambda: _tool_use(2), lambda: _anthropic_response("done")],
                      user="And now the Heron.")
        _assert_main_path(parent)
        prefix, _ = _child_prefix(rec2["rounds"][0]["child"])
        assert "FIRST_ANSWER" in json.dumps(prefix) and "And now the Heron." not in json.dumps(prefix)
        assert _bytes_equal_to_parent_request(prefix, rec2["sent"][0])[0]
        for s in rec2["rounds"]:
            s["child"].close()
    finally:
        _close(rec1, parent)


def test_capture_cleared_on_interrupt(tmp_path):
    parent = _parent(tmp_path, "interrupt")
    rec = _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _tool_use(2),
                                           lambda: _anthropic_response("done")],
                 on_tool=lambda p, r: p.interrupt("stop"))
    try:
        assert rec["rounds"][0]["capture_is_list"]
        assert rec["result"].get("interrupted") or not rec["result"].get("completed", True)
        _assert_main_path(parent)
    finally:
        _close(rec, parent)


def test_capture_cleared_on_truncation(tmp_path):
    trunc = lambda: SimpleNamespace(content=[SimpleNamespace(type="text", text="partial")], stop_reason="max_tokens",
                                    stop_sequence=None, model="claude-fable-5-1", usage=None)
    parent = _parent(tmp_path, "trunc")
    rec = _drive(parent, HIST["control"], [lambda: _tool_use(1)] + [trunc] * 8 + [lambda: _anthropic_response("done")])
    try:
        assert rec["rounds"][0]["capture_is_list"]
        _assert_main_path(parent)
    finally:
        _close(rec, parent)


def test_capture_cleared_when_the_turn_raises(tmp_path):
    parent = _parent(tmp_path, "error")

    @functools.wraps(CL.finalize_turn)
    def _boom(agent, **kw):
        assert isinstance(getattr(agent, "_fork_turn_prefix", None), list)   # mid-turn the capture is set
        raise RuntimeError("boom")

    with patch.object(CL, "finalize_turn", _boom):
        with pytest.raises(RuntimeError, match="boom"):
            _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _anthropic_response("done")])
    try:
        _assert_main_path(parent)
    finally:
        parent.close()


def test_session_resets_between_turns_take_mains_path(tmp_path):
    """/new, /reset, a model switch and a resumed session all happen between turns, where the capture is
    already None; each then rebinds ``_session_messages`` (or builds a new agent) and a fork follows it."""
    parent = _parent(tmp_path, "reset")
    rec = _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _anthropic_response("done")])
    try:
        _assert_main_path(parent)
        parent._session_messages = []                                   # /new, /reset (gateway, CLI)
        _assert_main_path(parent)
        resumed = copy.deepcopy(HIST["merge"])                          # a session resumed from the store
        parent._session_messages = resumed
        assert fork._parent_history(parent) is resumed
        parent.model = "claude-fable-5-1"                               # a model switch touches no history
        _assert_main_path(parent)
    finally:
        _close(rec, parent)


def test_no_turn_anchor_leaves_the_fork_on_mains_path(tmp_path):
    """addition 4: a None or -1 index (reanchor's "no user row") never captures; the fork reads the
    published list, as on main."""
    from agent.turn_iteration_prep import prepare_iteration
    parent = _parent(tmp_path, "noanchor", db=False)
    try:
        rows = copy.deepcopy(HIST["control"]) + [{"role": "user", "content": "now"}]
        for idx in (None, -1):
            parent._fork_turn_prefix = ["stale"]
            prepare_iteration(parent, messages=rows, api_call_count=1, user_message=None, current_turn_user_idx=idx)
            _assert_main_path(parent)
        prepare_iteration(parent, messages=rows, api_call_count=1, user_message=None, current_turn_user_idx=2)
        assert parent._fork_turn_prefix == rows[:2] and parent._fork_turn_prefix is not rows
        assert all(a is b for a, b in zip(parent._fork_turn_prefix, rows))
    finally:
        parent.close()


# ── addition 5: the in-flight sentence (#816) on a wake fork; the delegate fork frame as on main ─────────


from tests.tools.test_boomerang_busy_parent_fork import _strip_cap  # noqa: E402


def _frame_before(goal, parent_session_id, delegation_id):
    from tests.tools.test_boomerang_busy_parent_fork import _frame_before as fb
    return fb(goal, parent_session_id, delegation_id)


def _wake_child(view):
    token = DETACHED_FROM_PARENT_TURN.set(view)
    try:
        return _build(view)
    finally:
        DETACHED_FROM_PARENT_TURN.reset(token)


@pytest.mark.parametrize("case", ["merge", "control"])
def test_busy_wake_fork_is_byte_equal_and_says_the_turn_is_in_flight(tmp_path, case):
    """A wake cut from the parent mid-turn (tool rounds 1-3, after an empty retry) is a fork whose prefix is
    the parent's request prefix byte for byte, and whose frame carries the #816 sentence exactly once.
    revert-fails on main: merge round 1 375 vs 344 B; round 3 takes the turn in flight."""
    parent = _parent(tmp_path, f"wake_{case}")
    children = []
    rec = _drive(parent, HIST[case], SEQ_RETRY)
    try:
        for rnd in rec["rounds"]:
            view = rnd["view"]
            assert view is not None and view._fork_turn_in_flight is True and getattr(view, "_fork_turn_prefix", None) is None
            child = _wake_child(view)
            children.append(child)
            assert child._inherit_mode == "fork"
            frame, _ = fork.fork_run_inputs(child, "verify the canary")
            assert frame.count(_IN_FLIGHT_SENTENCE) == 1
            assert _strip_cap(frame).replace(_IN_FLIGHT_SENTENCE + "\n", "", 1) == _frame_before(
                "verify the canary", child._fork_parent_session_id, getattr(child, "_delegation_id", None))
            prefix, last = _child_prefix(child)
            assert _IN_FLIGHT_SENTENCE in json.dumps(last) and _IN_FLIGHT_SENTENCE not in json.dumps(prefix)
            assert _bytes_equal_to_parent_request(prefix, rec["sent"][0])[0], rnd["round"]
    finally:
        for c in children:
            c.close()
        _close(rec, parent)


@pytest.mark.parametrize("case", ["merge", "control"])
def test_delegate_fork_of_a_mid_turn_parent_says_the_turn_is_in_flight(tmp_path, case):
    """Fix round (orchestrator 20:12, addition 5): a delegate fork cut from the parent's own turn takes the
    finished turns only, so its frame carries the #816 sentence exactly once, set from the same fact the wake
    uses (the capture is a list). The sentence sits in the frame row after the prefix: the child's prefix rows
    are byte-equal with and without it, and equal the parent's request prefix (tool rounds 1-3, empty retry).
    revert-fails: without the ``isinstance(turns, list)`` term the frame has no sentence (count 0)."""
    parent = _parent(tmp_path, f"deleg_frame_{case}")
    rec = _drive(parent, HIST[case], SEQ_RETRY)
    try:
        for rnd in rec["rounds"]:
            child = rnd["child"]
            assert child._inherit_mode == "fork" and child._fork_turn_in_flight is True, rnd["round"]
            frame, _ = fork.fork_run_inputs(child, "verify the canary")
            assert frame.count(_IN_FLIGHT_SENTENCE) == 1
            assert _strip_cap(frame).replace(_IN_FLIGHT_SENTENCE + "\n", "", 1) == _frame_before(
                "verify the canary", child._fork_parent_session_id, getattr(child, "_delegation_id", None))
            with_sentence, last = _child_prefix(child)
            assert _IN_FLIGHT_SENTENCE in json.dumps(last) and _IN_FLIGHT_SENTENCE not in json.dumps(with_sentence)
            child._fork_turn_in_flight = False
            without_sentence, last_plain = _child_prefix(child)
            assert _IN_FLIGHT_SENTENCE not in json.dumps(last_plain)
            assert json.dumps(with_sentence, sort_keys=True) == json.dumps(without_sentence, sort_keys=True)
            assert _bytes_equal_to_parent_request(with_sentence, rec["sent"][0])[0], rnd["round"]
    finally:
        _close(rec, parent)


# ── idle parent and turn tail: main's path, byte for byte ───────────────────────────────────────────────


def test_idle_parent_fork_is_mains(tmp_path):
    parent = _parent(tmp_path, "idle")
    rec = _drive(parent, HIST["merge"], [lambda: _tool_use(1), lambda: _anthropic_response("IDLE_DONE")])
    try:
        _assert_main_path(parent)
        child = _build(parent)
        try:
            assert child._inherit_mode == "fork" and child._fork_turn_in_flight is False
            assert child._fork_history == fork.fork_prefix_messages(parent._session_messages)
            assert "IDLE_DONE" in json.dumps(child._fork_history, default=str)
            frame, _ = fork.fork_run_inputs(child, "verify the canary")
            assert _strip_cap(frame) == _frame_before("verify the canary", child._fork_parent_session_id,
                                          getattr(child, "_delegation_id", None))
        finally:
            child.close()
    finally:
        _close(rec, parent)


def test_turn_tail_fork_includes_the_finished_turn(tmp_path):
    """Right after the finalizer publishes the final list (the slot is still held), a wake cut takes the
    published list with the final answer, and the frame is main's (nothing hidden)."""
    parent = _parent(tmp_path, "tail")
    seen = {}
    import agent.turn_finalizer as TF
    real_exit = TF._log_turn_exit

    def _exit(agent, *a, **k):
        seen["capture"] = getattr(agent, "_fork_turn_prefix", None)
        seen["view"] = ah._busy_fork_parent(agent)
        return real_exit(agent, *a, **k)

    with patch.object(TF, "_log_turn_exit", _exit):
        rec = _drive(parent, HIST["control"], [lambda: _tool_use(1), lambda: _anthropic_response("TAIL_DONE")])
    try:
        assert seen["capture"] is None
        view = seen["view"]
        assert view._fork_turn_in_flight is False
        assert "TAIL_DONE" in json.dumps(view._session_messages, default=str)
        assert _GOAL_TEXT in json.dumps(view._session_messages, default=str)
    finally:
        _close(rec, parent)


# ── probe_a8bd: the parent's sent, stored and published rows are main's ─────────────────────────────────

_KEEP = ("role", "content", "display_kind", "finish_reason", "tool_call_id", "tool_name", "api_content",
         "_empty_recovery_synthetic")


def _norm(rows):
    out = []
    for m in rows or []:
        r = {k: m.get(k) for k in _KEEP if m.get(k) is not None}
        if m.get("tool_calls"):
            r["tool_calls"] = [(tc.get("function") or {}).get("name") for tc in m["tool_calls"]]
        out.append(r)
    return out


def _parent_side(tmp_path, case, shutdown_flush, capture):
    """One merge/ghost turn (tool round, empty retry, answer) with a delegate fork cut in tool round 1 and,
    optionally, the shutdown-style flush from another thread. ``capture=False`` drops the capture right
    after every prepare: the fork then reads the published list exactly as main does."""
    tag = f"{case}_{int(shutdown_flush)}_{int(capture)}"
    parent = _parent(tmp_path, tag)
    published = []
    real_prep = CL.prepare_iteration

    @functools.wraps(real_prep)
    def prep(agent, **kw):
        published.append(_norm(agent._session_messages))
        r = real_prep(agent, **kw)
        if not capture:
            agent._fork_turn_prefix = None
        published.append(_norm(agent._session_messages))
        return r

    def on_tool(p, rnd):
        if shutdown_flush and rnd == 1:
            def _shutdown():   # gateway/run_shutdown.py _flush_agent_transcript_at_shutdown, another thread
                sm = p._session_messages
                p._drop_trailing_empty_response_scaffolding(sm)
                p._flush_messages_to_session_db(sm)
            t = threading.Thread(target=_shutdown)
            t.start()
            t.join()

    with patch.object(CL, "prepare_iteration", prep):
        rec = _drive(parent, HIST[case], [lambda: _tool_use(1), lambda: _EMPTY, lambda: _anthropic_response("done")],
                     on_tool=on_tool)
    out = {"sent": rec["sent"], "published": published + [_norm(parent._session_messages)],
           "stored": _norm(parent._session_db.get_messages(parent.session_id))}
    for s in rec["rounds"]:
        s["child"].close()
    parent.close()
    return out


@pytest.mark.parametrize("case", ["merge", "ghost"])
@pytest.mark.parametrize("shutdown_flush", [False, True])
def test_parent_sent_stored_and_published_rows_are_mains(tmp_path, case, shutdown_flush):
    with_capture = _parent_side(tmp_path, case, shutdown_flush, capture=True)
    without = _parent_side(tmp_path, case, shutdown_flush, capture=False)
    assert with_capture["sent"] == without["sent"]
    assert with_capture["stored"] == without["stored"]
    assert with_capture["published"] == without["published"]
    assert len(with_capture["stored"]) >= 4



# ── last round (main ruling C item 3): Prism 6ed414290700 after hermes-agent#848 (turn row by identity) ─────


_PROMPT = "Check status"
_DELIVERY = {"role": "user", "content": "[Delegation deleg_ab12cd34 completed]\nrow-4 result: green.",
             "display_kind": "async_delegation_complete", "display_metadata": {"delegation_id": "deleg_ab12cd34"}}
_REPEAT = {
    # Prism's own case: the delivery row absorbs the new prompt, and an OLDER row has the prompt's exact text.
    "case_a": [{"role": "user", "content": _PROMPT}, {"role": "assistant", "content": "All green"}, dict(_DELIVERY)],
    # the general form: one more finished exchange in front, so the older same-text row is not at index 0.
    "case_b": [{"role": "user", "content": "The Kestrel canary is at 12 percent."},
               {"role": "assistant", "content": "Noted."},
               {"role": "user", "content": _PROMPT}, {"role": "assistant", "content": "All green"}, dict(_DELIVERY)],
}


def _mains_child(record):
    """``on_tool`` hook: in the same tool round, also cut a fork on main's path (no capture: ``_parent_history``
    reads the published list, the code main runs). A refusal is recorded as its message."""
    def on_tool(p, rnd):
        saved = getattr(p, "_fork_turn_prefix", None)
        p._fork_turn_prefix = None
        try:
            record.append(_fork_mode._build(p))   # the module's own, never a test's patch of ``_build``
        except fork.ForkRefused as exc:
            record.append(str(exc))
        finally:
            p._fork_turn_prefix = saved
    return on_tool


def _repeat_round_1(tmp_path, case):
    parent = _parent(tmp_path, f"repeat_{case}")
    mains = []
    rec = _drive(parent, _REPEAT[case], [lambda: _tool_use(1), lambda: _anthropic_response("done")], user=_PROMPT,
                 on_tool=_mains_child(mains))
    return parent, rec, mains


def _rows(prefix):
    return [(m["role"], m["content"] if isinstance(m["content"], str) else m["content"][0]["text"]) for m in prefix]


def test_repeated_prompt_after_a_delivery_merge_case_a_fork_is_built(tmp_path):
    """Prism 6ed414290700 case A, the capture of run 106506 (attachment 34232). At c199bbed722e the index
    anchored the older "Check status" row (0): capture 0 rows, fork REFUSED (turn_complete). With #848 the
    index is the merge survivor (2): the fork is BUILT from the finished turn, the rows main forks.
    revert-fails: yes -- at c199bbed722e (this branch before main was merged) the round is refused."""
    parent, rec, mains = _repeat_round_1(tmp_path, "case_a")
    try:
        assert len(rec["rounds"]) == 1, "the fork was refused"
        rnd = rec["rounds"][0]
        assert rnd["capture_is_list"] and rnd["child_mode"] == "fork"
        assert [len(c) for c in rec["captures"] if isinstance(c, list)][:1] == [2]
        prefix, _ = _child_prefix(rnd["child"])
        assert _rows(prefix) == [("user", _PROMPT), ("assistant", "All green")]
        assert _bytes_equal_to_parent_request(prefix, rec["sent"][0])[0]
        assert not isinstance(mains[0], str)
        assert prefix == _child_prefix(mains[0])[0]          # main's fork, byte for byte
    finally:
        for c in mains:
            if not isinstance(c, str):
                c.close()
        _close(rec, parent)


def test_repeated_prompt_after_a_delivery_merge_case_b_fork_equals_mains(tmp_path):
    """Prism 6ed414290700 case B. At c199bbed722e the index was the older copy (2): the fork held 2 rows
    and silently lacked the finished turn "Check status"/"All green". With #848 (index 4) the child's prefix
    EQUALS main's 4-row fork. revert-fails: yes -- at c199bbed722e the prefix is the 2 Kestrel rows."""
    parent, rec, mains = _repeat_round_1(tmp_path, "case_b")
    try:
        assert len(rec["rounds"]) == 1
        rnd = rec["rounds"][0]
        assert rnd["capture_is_list"] and rnd["child_mode"] == "fork"
        prefix, _ = _child_prefix(rnd["child"])
        assert _rows(prefix) == [("user", "The Kestrel canary is at 12 percent."), ("assistant", "Noted."),
                                 ("user", _PROMPT), ("assistant", "All green")]
        assert not isinstance(mains[0], str)
        assert prefix == _child_prefix(mains[0])[0]          # main's 4-row fork, byte for byte
        assert _bytes_equal_to_parent_request(prefix, rec["sent"][0])[0]
    finally:
        for c in mains:
            if not isinstance(c, str):
                c.close()
        _close(rec, parent)


@pytest.mark.parametrize("arm", ["new_text", "repeated_text"])
@pytest.mark.parametrize("protect_first_n", [1, 3])
def test_first_compaction_split_without_the_original_prompt_forks_as_main(tmp_path, arm, protect_first_n):
    """#848's named limit as it meets a fork (t_b83a6cf7 comment 591472): the NATIVE compressor, its FIRST
    compaction, splits the oversized active turn; the original prompt row is removed and only a standalone
    restatement (replay header, appended after the retained tool pair) carries the turn. Compaction runs
    after tool round 10; forks are cut in rounds 10, 11 and 12. In every round the fork takes exactly what
    main's path takes from the same parent: the same prefix bytes, or the same refusal.
    Measured on the parity slice 3 tree: the compressor keeps the last finished answer in front of the
    restatement, so the fork holds finished rows after the compaction too (4 rows before and 6 after with
    protect_first_n=3, 2 and 4 with protect_first_n=1; before the slice it was cut to 2 rows, or refused)."""
    from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER

    first = (_PROMPT if arm == "repeated_text" else "Earlier question",
             "All green" if arm == "repeated_text" else "Earlier answer")
    hist = [{"role": "user", "content": first[0]}, {"role": "assistant", "content": first[1]}]
    if protect_first_n == 3:   # the protected head ends on a user row: the restatement is a standalone row
        hist += [{"role": "user", "content": "Second question"}, {"role": "assistant", "content": "Second answer"}]
    parent = _parent(tmp_path, f"split_{arm}_{protect_first_n}")
    parent.compression_in_place = True
    cc = parent.context_compressor
    cc.protect_first_n, cc.protect_last_n = protect_first_n, 2
    real_compress = cc.compress

    def compress(*a, **k):
        cc.tail_token_budget = 500   # small enough to split the active turn (the threshold auto-lower resets it)
        return real_compress(*a, **k)

    mains = []

    def build_or_refusal(p):
        try:
            return _fork_mode._build(p)
        except fork.ForkRefused as exc:
            return SimpleNamespace(_inherit_mode=str(exc), close=lambda: None)

    seq = [(lambda i=i: _tool_use(i)) for i in range(1, 13)] + [lambda: _anthropic_response("done")]
    with patch.object(cc, "compress", compress), patch(f"{__name__}._build", build_or_refusal):
        rec = _drive(parent, hist, seq, user=_PROMPT, compact_after_round=10, on_tool=_mains_child(mains),
                     tool_result="tool output " * 1500)
    try:
        assert rec.get("compacted") and len(rec["rounds"]) == 12 and len(mains) == 12
        after = rec["rounds"][10]["published"]
        assert [m["content"] for m in after if m["role"] == "user"].count(_PROMPT) == int(arm == "repeated_text")
        restated = [i for i, m in enumerate(after) if m["role"] == "user"
                    and _INFLIGHT_TASK_REPLAY_HEADER in str(m["content"])]
        assert len(restated) == 1 and after[restated[0] - 1]["role"] != "user"   # standalone, after the retained rows
        shapes = []
        for rnd, main in zip(rec["rounds"][9:], mains[9:]):
            mine = rnd["child"]
            if isinstance(main, str) or mine._inherit_mode != "fork":
                assert isinstance(main, str) and mine._inherit_mode == main, rnd["round"]   # the same refusal
                shapes.append("refused")
                continue
            prefix = _child_prefix(mine)[0]
            assert prefix == _child_prefix(main)[0], rnd["round"]
            shapes.append(len(prefix))
        expected = {3: [4, 6, 6], 1: [2, 4, 4]}[protect_first_n]
        assert shapes == expected
    finally:
        for c in mains:
            if not isinstance(c, str):
                c.close()
        _close(rec, parent)
