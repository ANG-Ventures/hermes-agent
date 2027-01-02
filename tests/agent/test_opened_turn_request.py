"""The row that opened the running turn is the request a compaction keeps, whoever wrote it (``records.message_origin``
on). Readers that name an author still do not take it for a person's: ``tests/session_rules/test_origin_readers.py``."""

from __future__ import annotations

import copy

import pytest

from agent.context_compressor import ContextCompressor
from agent.context_compressor_handoff_drive import reference_handoff_would_drive_next_model_call
from agent.conversation_compression import _ensure_compressed_has_user_turn
from plugins.context_engine.lcm.tokens import count_messages_tokens
from session_rules import origin, turns
from session_rules.retry import plan_retry
from tests.agent.test_compaction_announce_lcm import _bulk_messages, _lcm_engine, _real_agent_with_lcm
from tests.agent.test_in_place_preflight_rewind import _aux_llm
from tests.agent.test_split_turn_compaction import (
    _actionable_user_text, _make_compressor, _oversized_active_turn, _tool_group)

OLD, WAKE = "old ask", "card t_1 is done, read it"
SUMMARY = {"role": "assistant", "content": "summary", turns.COMPRESSED_SUMMARY_METADATA_KEY: True}


@pytest.fixture(autouse=True)
def switch(monkeypatch):
    def set_mode(mode):
        monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: mode)

    set_mode("on")
    return set_mode


def _row(text, by, **extra):
    return {"role": "user", "content": text, "origin": by, **extra}


def _chat(*opening, answered=False):
    return [_row(OLD, "human"), {"role": "assistant", "content": "old answer"}, *opening, *_tool_group(1),
            *([{"role": "assistant", "content": "done"}] if answered else [])]


def _kept(chat, tail):
    """What the shared step after any engine leaves, for a summary and the last *tail* rows of *chat*."""
    compressed = [dict(SUMMARY), *copy.deepcopy(chat[len(chat) - tail:])]
    outcome = _ensure_compressed_has_user_turn(chat, compressed)
    return outcome, [m["content"] for m in compressed if m["role"] == "user"]


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("by", ["wake", "continuation"])
def test_the_row_that_opened_the_turn_is_its_request(switch, mode, by):
    switch(mode)
    chat = _chat(_row(WAKE, by))
    assert ContextCompressor._find_inflight_user_task(chat) is chat[2]
    assert _kept(chat, 3) == ("already_present", [WAKE])
    assert _kept(chat, 2) == ("inserted", [WAKE])
    assert not reference_handoff_would_drive_next_model_call([dict(SUMMARY), chat[2]])


@pytest.mark.parametrize("opening", [
    _row("[IMPORTANT: Background process p1 exited (exit code 0).]", "wake"),
    _row(WAKE, "wake", display_kind="internal_notification"),
    _row("go on with the goal", "continuation", display_kind="auto_continue"),
], ids=["harness wording", "gateway kind", "resume"])
def test_the_stamp_decides_not_the_wording_or_the_display_kind(opening):
    chat = _chat(opening)
    assert ContextCompressor._find_inflight_user_task(chat) is opening
    assert _kept(chat, 2) == ("inserted", [opening["content"]])


@pytest.mark.parametrize("by", ["human", "wake"])
@pytest.mark.parametrize("nudge", [
    _row(turns.LATE_LSP_NOTE_OPENING + "]", "continuation"),
    _row(turns.ONE_SHOT_STILL_RUNNING_OPENING + "]", "continuation"),
    _row("[IMPORTANT: Background process p1 exited (exit code 0).]", "continuation"),
    _row(turns._CODEX_ACK_CONTINUATION_NUDGE, "continuation"),
    _row("check your work", "continuation", _pre_verify_synthetic=True),
    _row("an approval came in", "wake", display_kind="gateway_notice"),
    _row("the task list", "context_note"),
], ids=["lsp", "one-shot", "completion", "ack", "verify", "gateway notice", "note"])
def test_a_nudge_in_the_turn_is_not_its_request(nudge, by):
    asked = _row("the request", by)
    chat = [*_chat(asked), {"role": "assistant", "content": "a held answer"}, nudge, *_tool_group(2)]
    assert ContextCompressor._find_inflight_user_task(chat) is asked
    outcome, users = _kept(chat, 3)
    assert outcome in ("inserted", "merged") and "the request" in "\n".join(users) and OLD not in "\n".join(users)


def _resume_notes():
    from gateway.run import _build_resume_pending_message, build_resume_recovery_note

    def build(**how):
        return _build_resume_pending_message(agent_history=[], message="", reason_phrase="a gateway restart", **how)[0]

    return {"auto": build(resume_mode="auto"), "ask": build(inflight_note="Calls: [terminal]."), "goal": build(standing_work=True),
            "sibling": build(resume_mode="auto", resume_kind="sibling"), "recovery": build_resume_recovery_note("restart_timeout"),
            "unattended": build_resume_recovery_note("restart_timeout", interactive=False),
            "self": build(resume_kind="self", resume_handoff="verify the deploy")}


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("by", ["human", "wake"])
@pytest.mark.parametrize("note", ["auto", "ask", "goal", "sibling", "recovery", "unattended"])
def test_a_resume_note_leaves_the_request_the_restart_cut(switch, mode, by, note):
    """The note only points at that request, so the request is what a compaction keeps."""
    switch(mode)
    cut = _row("ship X", by)
    chat = [*_chat(cut), _row(_resume_notes()[note], "continuation", display_kind="internal_notification"), *_tool_group(2)]
    assert ContextCompressor._find_inflight_user_task(chat) is cut
    if mode == "on":  # switched off, this second step keeps the note, as it always did
        outcome, users = _kept(chat, 2)
        assert outcome in ("inserted", "merged") and "ship X" in "\n".join(users)


def test_a_handoff_a_session_wrote_for_itself_is_the_request():
    handoff = _row(_resume_notes()["self"], "continuation", display_kind="internal_notification")
    assert ContextCompressor._find_inflight_user_task(_chat(handoff)) is handoff


def test_a_retried_wake_goes_without_the_saved_task_list():
    from agent.session_persistence import replace_context_note
    from gateway.written import of_row

    row = _row(WAKE, "wake")
    replace_context_note(row, WAKE, f"{WAKE}\n\nthe task list", "the task list")
    text = turns.user_originated_turn_view(row, requests=True)["content"]
    assert text == WAKE and [part.origin for part in of_row(row, text)] == ["wake"]


def test_a_restated_wake_stays_the_wakes():
    carrier = {"role": "user", "content": f"{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}",
               turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
    *_, replay = _make_compressor()._reappend_inflight_user_task(
        [carrier, {"role": "assistant", "content": "working"}], _row(WAKE, "wake"))
    assert replay["content"].endswith(WAKE) and replay["origin"] == "wake"
    assert turns.user_originated_turn_view(replay) is None and turns.opened_turn(replay)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("by", ["human", "wake", "continuation"])
def test_a_request_in_a_summary_row_is_still_the_request(switch, mode, by):
    """The compressor joins its summary to the request and flags the whole row as a summary."""
    switch(mode)
    head = f"{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}"
    carrier = {"role": "user", "content": f"{head}\n\n{WAKE}", turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
               "display_metadata": {"origin_spans": [["summary", None, len(head)], [by, None, len(WAKE)]]}}
    chat = _chat(carrier)
    assert origin.user_indices(chat, requests=True) == [0, 2]  # what /retry counts by
    if mode == "on":  # switched off, no summary row counts as a kept request, a person's neither
        assert _kept(chat, 3) == ("already_present", [carrier["content"]])
    assert turns._strip_context_summary_handoff_message(carrier)["content"] == WAKE


def _carrier(by, text=WAKE):
    head = f"{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}"
    return {"role": "user", "content": f"{head}\n\n{text}", turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
            "display_metadata": {"origin_spans": [["summary", None, len(head)], [by, None, len(text)]]}}


DONE, NEWER = {"role": "assistant", "content": "done"}, "now check the logs"


@pytest.mark.parametrize("by", ["human", "wake", "continuation"])
@pytest.mark.parametrize("joined", [True, False])
@pytest.mark.parametrize("before, kept, placed", [
    (0, [0, 1], 2),  # the older turn survived whole: the newer request follows it
    (0, [0], 1),  # never joined in front of the older request
    (1, [0, 1, 3, 4], 3),  # behind the older turn, before the newer one's own tool round
])
def test_a_kept_older_request_does_not_stand_for_a_newer_one(by, joined, before, kept, placed):
    """No engine here drops the newest request and keeps an older one; the shared step must not hide it if one does."""
    chat = [_carrier(by) if joined else _row(WAKE, by), dict(DONE), _row(NEWER, "human"), *_tool_group(1)]
    compressed = [*[dict(SUMMARY)] * before, *(copy.deepcopy(chat[i]) for i in kept)]
    assert _ensure_compressed_has_user_turn(chat, compressed) == "inserted"
    assert [m["content"] for m in compressed].index(NEWER) == placed
    assert _ensure_compressed_has_user_turn(chat, compressed) == "already_present"


@pytest.mark.parametrize("chat, kept", [
    ([_row(OLD, "human"), DONE, _row(NEWER, "human"), DONE], [0, 1]),  # answered: nothing is owed
    ([_row(OLD, "human"), DONE, _row(NEWER, "human")], [0, 2]),
    ([_row(OLD, "human"), _row("exited", None, display_kind="process_complete")], [0]),  # a typed notice is no request
    ([_row(OLD, "human"), DONE, _row(OLD, "human")], [0, 1]),  # the same words: nothing says which one was kept
])
def test_a_kept_request_is_enough_when_no_newer_one_is_lost(chat, kept):
    compressed = [dict(SUMMARY), *(copy.deepcopy(chat[i]) for i in kept)]
    assert _ensure_compressed_has_user_turn(chat, compressed) == "already_present"
    assert len(compressed) == len(kept) + 1


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_switched_off_any_kept_request_is_enough(switch, mode):
    switch(mode)
    chat = [_row(WAKE, "wake"), dict(DONE), _row(NEWER, "human")]
    assert _ensure_compressed_has_user_turn(chat, compressed := copy.deepcopy(chat[:2])) == "already_present"
    assert compressed == chat[:2]


@pytest.mark.parametrize("by", ["human", "wake", "continuation"])
@pytest.mark.parametrize("summary_words", [10, 1500])
def test_a_summary_joined_to_the_request_is_not_part_of_it(by, summary_words):
    """Its size does not pin the turn, and the next compaction restates the request without it."""
    head = f"{turns.SUMMARY_PREFIX}\n{'oldwork ' * summary_words}\n\n{turns._SUMMARY_END_MARKER}"
    rows = [{"role": "system", "content": "system"}, {
        "role": "user", "content": f"{head}\n\n{WAKE}", turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
        "display_metadata": {"origin_spans": [["summary", None, len(head)], [by, None, len(WAKE)]]}}]
    rows += [row for index in range(30) for row in _tool_group(index)]
    compressor = _make_compressor()
    compressor.tail_token_budget = 1_000
    compressor._generate_summary = lambda *_args, **_kwargs: f"{turns.SUMMARY_PREFIX}\nnew work"
    compressed = compressor.compress(rows, current_tokens=90_000, force=True)
    assert len(rows) - len(compressed) >= 30
    assert _actionable_user_text(compressed).count(WAKE) == 1
    assert not any("oldwork" in str(m["content"]) for m in compressed)


def test_a_nudge_in_a_summary_row_is_still_no_request():
    head, nudge = f"{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}", turns._CODEX_ACK_CONTINUATION_NUDGE
    assert not turns.opened_turn({
        "role": "user", "content": f"{head}\n\n{nudge}", turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
        "display_metadata": {"origin_spans": [["summary", None, len(head)], ["continuation", None, len(nudge)]]}})


@pytest.mark.parametrize("spans", [[[]], [None], {"a": 1}, "x"])
def test_a_rewound_row_with_a_broken_layout_names_no_writer(spans):
    from gateway.written import note_rewound

    prompts = {}
    note_rewound(prompts, {"target_message": {"content": WAKE, "display_metadata": {"origin_spans": spans}}})
    assert prompts == {}


def test_an_answered_request_is_not_put_back():
    assert ContextCompressor._find_inflight_user_task(_chat(_row(WAKE, "wake"), answered=True)) is None


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("by", ["human", "wake", "continuation"])
def test_a_request_a_summary_restated_is_not_put_back_once_answered(switch, monkeypatch, mode, by):
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    switch(mode)
    rows = _oversized_active_turn(WAKE)
    rows[1]["origin"], rows[3]["origin"] = "human", by
    finished = [*_make_compressor().compress(rows, current_tokens=90_000, force=True),
                {"role": "assistant", "content": "Every shard is inspected."}]
    between_turns = _make_compressor().compress(finished, current_tokens=90_000, force=True)
    assert _ensure_compressed_has_user_turn(finished, between_turns) == "nothing_in_flight"


@pytest.mark.parametrize("by", ["wake", "continuation"])
def test_the_request_outlives_two_compactions(monkeypatch, by):
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    rows = _oversized_active_turn(WAKE)
    rows[1]["origin"], rows[3]["origin"] = "human", by
    for cycle in range(2):
        rows = _make_compressor().compress(rows, current_tokens=90_000, force=True)
        asked = _actionable_user_text(rows)
        assert asked.count(WAKE) == 1 and "older request" not in asked, cycle
        for index in range(10):
            rows += _tool_group(100 * (cycle + 1) + index)


@pytest.mark.parametrize("by", ["wake", "continuation"])
def test_a_compaction_by_the_lcm_engine_keeps_it(tmp_path, monkeypatch, by):
    monkeypatch.setattr("plugins.context_engine.lcm.engine.summarize_with_escalation",
                        lambda *_a, **_k: ("Compacted earlier turns.", 1))
    agent = _real_agent_with_lcm(tmp_path, [], engine := _lcm_engine(tmp_path))
    chat = _bulk_messages()
    for row in chat:
        if row["role"] == "user":
            row["origin"] = "human"
    chat += [_row(WAKE, by), *(row for index in range(4) for row in _tool_group(index))]
    compressed, _prompt = agent._compress_context(chat, "You are testing LCM.", approx_tokens=count_messages_tokens(chat))
    assert engine._last_compression_status == "compacted"
    users = "\n".join(str(m["content"]) for m in compressed if m["role"] == "user")
    assert WAKE in users and "user turn 11" not in users


def test_the_gateways_retry_sends_an_untyped_wake_again():
    chat = [{**row, "message_uid": f"{i:032d}"} for i, row in enumerate(_chat(_row(WAKE, "wake"), answered=True))]
    _history, index, _later = plan_retry(chat, chat)
    assert chat[index]["content"] == WAKE


@pytest.mark.parametrize("mode", ["off", "on"])
def test_a_rotated_wake_is_replayed_once(switch, mode):
    """A rotation stores the running request in the parent and again behind the child's summary."""
    from persistence.sqlite.conversation._store.replayed_user import ReplayUserIndex

    switch(mode)
    parent = _row(WAKE, "wake", timestamp=5.0)
    head = f"{turns.SUMMARY_PREFIX}\nwork so far\n\n{turns._SUMMARY_END_MARKER}"
    child = _row(f"{head}\n\n{WAKE}", "summary", timestamp=5.0, display_metadata={
        "origin_spans": [["summary", None, len(head)], ["wake", None, len(WAKE)]]},
        **{turns.COMPRESSED_SUMMARY_METADATA_KEY: True})
    index, kept = ReplayUserIndex(), []
    for row in (parent, child):
        if not index.skip(kept, row):
            kept.append(row)
    assert kept == [child]


def test_undo_of_an_ask_joined_to_an_unanswered_wake(tmp_path):
    """The store checks the first stored row of the joined turn, which is the wake's."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import conversation
    from tests.fixtures.storage_seed import seed_messages, seed_session

    store = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(store, "s", "tui")
        seed_messages(store, "s", _row(OLD, "human"), {"role": "assistant", "content": "ok"}, _row(WAKE, "wake"),
                      _row("what was it?", "human"), {"role": "assistant", "content": "a card"})
        assert store.messages.rewind_user_turn("s", -1).live_text.endswith("what was it?")
        assert [m["content"] for m in conversation(store, "s")] == [OLD, "ok"]
    finally:
        store.close()
