"""Behaviour that exists only because the fork's and upstream's turn code were merged (parity s3 lane 28).

Usage: upstream's ledger-only bookings (``accepted=False``, held receipts, ownership-bearing MoA entries)
next to the fork's UNKNOWN flags, Blackbox rows and parked billed responses. Context: upstream's uid turn
identity next to the fork's relabelled staged row and in-place sidecar rule. Steer: upstream's append-only
tail rule next to the fork's nudge exception and steer references.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import turn_context as tc
from agent import turn_usage as tu
from agent.usage_pricing import CanonicalUsage

FLAGS = ("input_tokens_unknown", "output_tokens_unknown", "cache_read_tokens_unknown",
         "cache_write_tokens_unknown", "usage_unknown")


class _DB:
    def __init__(self):
        self.queued = []

    def queue_token_counts(self, session_id, **kwargs):
        self.queued.append((session_id, kwargs))


class _Compressor:
    threshold_tokens = 50_000
    context_length = 200_000
    awaiting_real_usage_after_compression = False
    _verify_compaction_cleared_threshold = False

    def __init__(self):
        self.updates = []

    def update_from_response(self, usage):
        self.updates.append(dict(usage))


def _agent(**extra):
    counters = {f"session_{k}": 0 for k in (
        "api_calls", "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")}
    return SimpleNamespace(**{
        "model": "live-model", "provider": "custom", "requested_provider": "custom", "base_url": "http://x/v1",
        "api_mode": "chat_completions", "api_key": "k", "platform": "cli", "session_id": "s1", "log_prefix": "",
        "verbose_logging": False, "quiet_mode": True, "client": None, "context_compressor": _Compressor(),
        "_session_db": _DB(), "_session_db_created": True, **counters, "session_estimated_cost_usd": 0.0,
        "session_cost_status": "unknown", "session_cost_source": "none", "_turn_route_task": "",
        "_vprint": lambda *a, **k: None, **extra})


def _response(prompt=1000, completion=20, **extra):
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion,
                            prompt_tokens_details=None, completion_tokens_details=None)
    return SimpleNamespace(**{"id": "r1", "model": "m", "usage": usage, **extra})


def _record(agent, response, **kw):
    return tu.record_response_usage(agent, response, **{
        "messages": [{"role": "user", "content": "hi"}], "api_call_count": 1, "api_duration": 0.1,
        "compression_attempts": 0, "max_compression_attempts": 3, **kw})


# --- usage -------------------------------------------------------------------------------------------


def test_a_dropped_reply_is_one_marked_row_and_never_the_window():
    agent, calls = _agent(), []
    refused = _response(completion=500)
    agent._billed_unaccounted = [{"response": refused}]
    _record(agent, refused, accepted=False, turn_calls=calls, call_route={"provider": "p", "model": "m", "base_url": "u"})

    assert agent.session_api_calls == 1 and agent.session_output_tokens == 500
    assert agent._billed_unaccounted == []  # consumed: the next attempt must not settle it a second time
    assert [(c["accepted"], c["model"], c["output_tokens"]) for c in calls] == [(False, "m", 500)]
    assert "context_input_tokens" not in calls[0]
    assert agent.context_compressor.updates == []
    assert not hasattr(agent, "last_turn_usage")
    (_, row), = agent._session_db.queued
    assert not [k for k in row if k.startswith("last_turn_")]


def test_an_accepted_reply_stamps_the_window_and_the_last_turn_snapshot():
    agent, calls = _agent(), []
    _record(agent, _response(), turn_calls=calls)
    assert agent.context_compressor.updates[0]["prompt_tokens"] == 1000
    assert "accepted" not in calls[0] and calls[0]["context_input_tokens"] == 1000
    (_, row), = agent._session_db.queued
    assert row["last_turn_input_tokens"] == 1000 and row["last_turn_usage_unknown"] is False
    assert {k: row[k] for k in FLAGS} == dict.fromkeys(FLAGS, False)


def test_a_reply_without_usage_is_unknown_not_zero():
    agent, calls = _agent(), []
    _record(agent, _response(usage=None), turn_calls=calls)
    (_, row), = agent._session_db.queued
    assert row["api_call_count"] == 1 and all(row[k] is True for k in FLAGS)
    assert row["last_turn_input_tokens"] is None and row["last_turn_usage_unknown"] is None
    assert agent.session_usage_unknown is True and calls[0]["usage_unknown"] is True
    assert agent._usage_gap_pending is True and agent.context_compressor.updates == []


def test_a_held_receipt_leaves_live_state_alone():
    parked = {"response": _response()}
    agent = _agent(_billed_unaccounted=[parked], _usage_gap_pending=True)
    agent.client = MagicMock()
    _record(agent, _response(), accepted=False, receipt_route=("old-model", "old-provider", "http://old", "chat_completions"),
            receipt_task="voice")
    (_, row), = agent._session_db.queued
    assert (row["model"], row["billing_provider"], row["billing_base_url"], row["task"]) == (
        "old-model", "old-provider", "http://old", "voice")
    assert agent._billed_unaccounted == [parked] and agent._usage_gap_pending is True
    agent.client.consume_reference_usage.assert_not_called()


def test_a_settled_stub_drops_only_its_own_parked_entry():
    from hermes_constants import PARTIAL_STREAM_STUB_ID

    stub = _response(id=PARTIAL_STREAM_STUB_ID, _usage_already_settled=tu._USAGE_ALREADY_SETTLED_SENTINEL)
    older = {"response": _response()}
    agent = _agent(_billed_unaccounted=[older, {"response": stub}])
    _record(agent, stub, accepted=False)
    assert agent.session_api_calls == 0 and agent._session_db.queued == []
    assert agent._billed_unaccounted == [older]


def test_an_unmeasured_advisor_marks_the_bill_but_not_the_window():
    class _Duck:
        def __init__(self):
            self.pending = (CanonicalUsage.fully_unknown(), None)

        def consume_reference_usage(self):
            out, self.pending = self.pending, (None, None)
            return out

    agent = _agent(client=_Duck())
    _record(agent, _response())
    assert agent.context_compressor.updates[0]["prompt_tokens"] == 1000
    assert agent.context_compressor.updates[0]["usage_unknown"] is False
    assert agent.session_usage_unknown is True


def test_priced_advisors_beside_an_unmeasured_aggregator_are_a_partial_cost():
    """The aggregator's own spend is missing from the total, so the session label must not read complete."""
    class _Duck:
        def __init__(self):
            self.pending = (CanonicalUsage(input_tokens=12_000, output_tokens=500), 0.12)

        def consume_reference_usage(self):
            out, self.pending = self.pending, (None, None)
            return out

    agent = _agent(client=_Duck())
    _record(agent, _response(usage=None))
    assert agent.session_estimated_cost_usd == pytest.approx(0.12)
    assert agent.session_cost_status == "partial"
    assert [row["api_call_count"] for _, row in agent._session_db.queued] == [1, 0]


# --- turn context ------------------------------------------------------------------------------------


def _store_agent(**extra):
    return SimpleNamespace(**{
        "_session_db": MagicMock(), "persistence": SimpleNamespace(read_only=False, messages=MagicMock()),
        "session_id": "s1", "_session_persist_lock": threading.RLock(), "_persist_user_message_override": None,
        "_last_compaction_in_place": False, "_current_turn_message_uid": None, **extra})


def test_in_place_compaction_guards_the_sidecar_on_the_live_bytes():
    """t_1bd794a7 through the storage interface: in-place compaction stored the LIVE content, so a guard on
    the clean persist override would match no row."""
    agent = _store_agent(_persist_user_message_override="clean", _last_compaction_in_place=True)
    tc._stamp_api_content_sidecar(agent, [{"role": "user", "content": "live"}], 0, "", "CTX")
    agent.persistence.messages.set_latest_user_api_content.assert_called_once_with("s1", "live", "live\n\nCTX")
    assert agent._session_db.method_calls == []


@pytest.mark.parametrize("uid_row, expected", [(True, 1), (False, -1)])
def test_a_staged_uid_is_the_only_proof_of_the_turn(uid_row, expected):
    rows = [{"role": "user", "content": "same text"},
            {"role": "user", "content": "rewritten", **({"message_uid": "u1"} if uid_row else {})}]
    assert tc.reanchor_current_turn_user_idx(rows, "same text", "u1") == expected


def test_without_a_uid_the_relabelled_row_is_found_from_raw_text():
    raw = "[Route note: x restored.]"
    stored = tc.relabel_route_note_content(raw)
    assert stored != raw
    assert tc.reanchor_current_turn_user_idx([{"role": "user", "content": stored}], raw) == 0


def _staged(**extra):
    from agent.context_compressor import _DB_PERSISTED_MARKER
    return {"role": "user", "content": "raw", "_row_id": 7, _DB_PERSISTED_MARKER: True, **extra}, _DB_PERSISTED_MARKER


def test_relabel_rewrites_the_submit_row_through_the_storage_interface():
    agent, (row, marker) = _store_agent(), _staged()
    agent.persistence.messages.resolve_active_row_id.return_value = 9
    agent.persistence.messages.set_user_message_content.return_value = True
    tc._rewrite_relabelled_staged_row(agent, row, "clean")
    agent.persistence.messages.set_user_message_content.assert_called_once_with("s1", 9, "clean")
    assert row["_row_id"] == 9 and row[marker] is True


def test_relabel_hands_a_failed_write_to_the_flush_and_a_gone_row_to_the_append():
    from agent.message_metadata import PENDING_USER_CONTENT_REWRITE

    agent, (row, marker) = _store_agent(), _staged()
    agent.persistence.messages.resolve_active_row_id.side_effect = OSError("locked")
    tc._rewrite_relabelled_staged_row(agent, row, "clean")
    assert row[PENDING_USER_CONTENT_REWRITE] == ("s1", "clean") and row["_row_id"] == 7 and row[marker] is True

    agent, (row, marker) = _store_agent(), _staged()
    agent.persistence.messages.resolve_active_row_id.return_value = None
    tc._rewrite_relabelled_staged_row(agent, row, "clean")
    assert "_row_id" not in row and marker not in row and PENDING_USER_CONTENT_REWRITE not in row


def test_a_quarantined_prompt_leaves_no_copy_of_the_oversized_text_for_replay():
    from agent.message_metadata import OVERSIZED_USER_PROMPT, TYPED_ASK, WITHHELD_PROMPT

    agent = _store_agent()
    agent.persistence.messages.set_user_message_content.return_value = True
    row = {"role": "user", "content": "HUGE", "api_content": "HUGE", "_row_id": 7, "display_metadata": {TYPED_ASK: "HUGE"}}
    assert tc.quarantine_oversized_user_prompt(agent, row, "HUGE", None) is True
    agent.persistence.messages.set_user_message_content.assert_called_once_with(
        "s1", 7, OVERSIZED_USER_PROMPT, {WITHHELD_PROMPT: "HUGE", TYPED_ASK: None})
    assert row["content"] == OVERSIZED_USER_PROMPT and "api_content" not in row
    assert row["display_metadata"] == {WITHHELD_PROMPT: "HUGE"}


# --- steer -------------------------------------------------------------------------------------------


def _steer_agent():
    from agent.interrupt_control import InterruptControlMixin

    class _A(InterruptControlMixin):
        session_id = "s1"

    agent = _A()
    agent._pending_steer, agent._pending_steer_lock = None, threading.Lock()
    agent._commit_steer_refs = MagicMock()
    return agent


_TURN = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "out"}]


@pytest.mark.parametrize("tail, delivered_at", [
    ([], 3),
    ([{"role": "user", "content": "nudge", "_kanban_stop_synthetic": True}], 3),  # never persisted: insert before it
    ([{"role": "assistant", "content": "partial"}, {"role": "user", "content": "correction"}], None),
])
def test_a_pre_api_steer_lands_only_on_a_live_tool_tail(tail, delivered_at):
    from agent.turn_iteration_prep import _deliver_pending_steer_at_tool_tail

    agent, messages = _steer_agent(), [dict(m) for m in (*_TURN, *tail)]
    agent.steer("look left")
    assert _deliver_pending_steer_at_tool_tail(agent, messages, 0) is (delivered_at is not None)
    assert [i for i, m in enumerate(messages) if "look left" in str(m.get("content"))] == (
        [] if delivered_at is None else [delivered_at])
    # t_e74ebaf9: a reference leaves its queue only where the steer is injected now.
    assert agent._commit_steer_refs.call_count == (0 if delivered_at is None else 1)
    assert (agent._pending_steer is None) is (delivered_at is not None)
