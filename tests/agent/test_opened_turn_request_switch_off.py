"""With ``records.message_origin`` off or in shadow, keeping the row that opened a turn changes no answer,
but for a crash recovery's row.

``_base_*`` are the two functions as they were before that change (6a693e9b64f). Each is compared with today's, row for
row, over the kinds of row a transcript stores. Both go when the switch does."""

from __future__ import annotations

import copy
import itertools

import pytest

from agent import conversation_compression as compression
from agent.context_compressor import ContextCompressor, _fresh_compaction_message_copy
from agent.conversation_compression_reply_anchor import _is_todo_snapshot_row
from agent.message_metadata import append_message
from session_rules import origin, turns
from tests.agent.test_split_turn_compaction import _tool_group
from tools.todo_tool import TODO_INJECTION_HEADER

WAKE = "card t_1 is done, read it"
HEAD = f"{turns.SUMMARY_PREFIX}\nwork so far\n\n{turns._SUMMARY_END_MARKER}"
MERGED = f"{turns._MERGED_PRIOR_CONTEXT_HEADER}\n{WAKE}\n\n{turns._MERGED_SUMMARY_DELIMITER}\n{HEAD}"
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}

CONTENTS = {
    "plain": WAKE, "blank": "  ", "none": None,
    "completion": "[IMPORTANT: Background process p1 exited (exit code 0).]",
    "goal": "[Continuing toward your standing goal]\nship it",
    "marker": turns.COMPRESSION_CONTINUATION_USER_CONTENT,
    "ack nudge": turns._CODEX_ACK_CONTINUATION_NUDGE,
    "system note": "[System note: the language server reported problems in files you edited this turn]",
    "todo": f"{TODO_INJECTION_HEADER}\n- [ ] one",
    "steer": "[OUT-OF-BAND USER MESSAGE]\nalso the docs\n[/OUT-OF-BAND USER MESSAGE]",
    "summary": HEAD, "old summary": f"{turns.LEGACY_SUMMARY_PREFIX} old work",
    "summary and request": f"{HEAD}\n\n{WAKE}", "request and summary": MERGED,
    "image": [{"type": "text", "text": WAKE}, IMAGE],
    "summary and image": [{"type": "text", "text": f"{HEAD}\n\n{WAKE}"}, IMAGE],
}
# The ones that ask something when a crash recovery's row holds them.
RESUMED_REQUESTS = {"plain", "goal", "system note", "steer", "image", "summary and request", "request and summary",
                    "summary and image"}
EXTRAS = {
    "": {}, "summary flag": {turns.COMPRESSED_SUMMARY_METADATA_KEY: True},
    "notice": {"display_kind": "internal_notification"}, "gateway notice": {"display_kind": "gateway_notice"},
    "resume": {"display_kind": "auto_continue"},
    "stored resume": {"display_kind": "auto_continue", "api_content": "as sent", "timestamp": 5.0, "_row_id": 7}, "hidden": {"display_kind": "hidden"},
    "steer": {"display_kind": turns.STEER_DISPLAY_KIND},
    "nudge flag": {"_pre_verify_synthetic": True}, "sidecar": {"api_content": "as sent", "timestamp": 5.0},
    "joined": {turns.MERGED_TURN_PREFIX: "first"}, "broken layout": {"display_metadata": {"origin_spans": [["wake", None, 1]]}},
}


def _layouts():
    """Rows the host joined from parts: a summary and a request, two events, an event and a person's words."""
    for first, second in itertools.product(("summary", "wake", "continuation", "human", None), repeat=2):
        text = HEAD if first == "summary" else "go on with the goal"
        yield {"role": "user", "content": f"{text}\n\n{WAKE}", "origin": first, "display_metadata": {
            "origin_spans": [[first, None, len(text)], [second, None, len(WAKE)]]}}


def rows(writers=(*origin.ORIGINS, None)):
    for content, by, extra in itertools.product(CONTENTS.values(), writers, EXTRAS.values()):
        yield {"role": "user", "content": content, **({"origin": by} if by else {}), **extra}
    yield from _layouts()


def compactions(writers=("wake", "continuation", "human", "summary", None)):
    """``(original, compressed)``: each row opens the last turn, which is running or was answered, and the engine kept
    it or not, behind a summary in either role."""
    before = [{"role": "user", "content": "old ask", "origin": "human"}, {"role": "assistant", "content": "old answer"}]
    todo = {"role": "user", "content": CONTENTS["todo"], "_todo_snapshot_synthetic": True, "origin": "context_note"}
    done = {"role": "assistant", "content": "done"}
    endings = [_tool_group(1), [*_tool_group(1), done], [done, todo]]
    for row, asked_before, ending, role, kept in itertools.product(
            rows(writers), (True, False), endings, ("assistant", "user"), (True, False)):
        summary = {"role": role, "content": HEAD, "origin": "summary", turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
        original = [*(before if asked_before else ()), row, *ending]
        yield original, [summary, *([row] if kept else ()), *ending]


def _base_split_user_originated_turn(message):
    facts = origin.reader(message)
    if not facts:
        return turns._split_turn(message)
    new = turns._split_turn(message, facts)
    return new if facts.mode == "on" else turns._split_turn(message)


def _base_continuation_marker_outcome(original_messages, compressed):
    for message in reversed(original_messages):
        if _is_todo_snapshot_row(message):
            continue
        if (
            not isinstance(message, dict) or message.get("role") != "assistant"
            or message.get("tool_calls") or turns.is_compaction_summary_message(message)
        ):
            break
        if compression._message_text(message).strip():
            return "nothing_in_flight"
    append_message(compressed, {"role": "user", "content": turns.COMPRESSION_CONTINUATION_USER_CONTENT})
    return "placeholder_appended"


def _base_ensure_compressed_has_user_turn(original_messages, compressed):
    if (any(compression._is_real_user_message(message) for message in compressed)
            or compression._compressed_has_busy_steer(compressed)):
        return "already_present"
    if any(ContextCompressor._has_merged_inflight_replay(message) for message in compressed):
        return "already_present"
    for message in reversed(original_messages):
        if compression._is_real_user_message(message):
            return compression._insert_real_user_anchor(compressed, _fresh_compaction_message_copy(message))
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        steer_text = compression._extract_steer_text_from_message(message)
        if steer_text:
            return compression._insert_real_user_anchor(
                compressed, {"role": "user", "content": steer_text, "origin": "steer"})
    outcome = _base_continuation_marker_outcome(original_messages, compressed)
    if outcome == "placeholder_appended":
        origin.stamp(compressed[-1], "continuation")
    return outcome


def split_answer(split, row):
    """What *split* returns, and the row as it left it."""
    row = copy.deepcopy(row)
    return split(row), row


def compaction_answer(ensure, original, compressed):
    """What *ensure* returns, and both transcripts as it left them (but for the clock on a marker it added)."""
    original, compressed = copy.deepcopy(original), copy.deepcopy(compressed)
    outcome = ensure(original, compressed)
    if outcome == "placeholder_appended":
        compressed[-1].pop("timestamp")
    return outcome, compressed, original


def _split_differences():
    return [row for row in rows() if split_answer(_base_split_user_originated_turn, row)
            != split_answer(lambda m: turns.split_user_originated_turn(m, requests=True), row)]


def _compaction_differences():
    return [pair for pair in compactions() if compaction_answer(_base_ensure_compressed_has_user_turn, *pair)
            != compaction_answer(compression._ensure_compressed_has_user_turn, *pair)]


@pytest.fixture
def mode(request, monkeypatch):
    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    return request.param


@pytest.mark.parametrize("mode", ["off", "shadow"], indirect=True)
def test_only_a_crash_recoverys_row_changes(mode):
    """It opened a turn with its request in it, and /retry passed over it in every mode (Prism 033c013211c2). To a reader
    of requests it is the same row without its kind; to a reader of authors, and for any other row, nothing changes."""
    changed = set()
    for row in rows():
        before, _row = split_answer(_base_split_user_originated_turn, row)
        assert split_answer(turns.split_user_originated_turn, row) == (before, row)
        resumed = row.get("display_kind") == "auto_continue"
        plain = {key: value for key, value in row.items() if not (resumed and key == "display_kind")}
        expected, _row = split_answer(_base_split_user_originated_turn, plain)
        assert split_answer(lambda m: turns.split_user_originated_turn(m, requests=True), row) == (expected, row)
        if expected != before:
            assert resumed
            changed.add(next(name for name, content in CONTENTS.items() if content == row["content"]))
    assert changed == RESUMED_REQUESTS
    assert _compaction_differences() == []


@pytest.mark.parametrize("mode", ["off", "shadow"], indirect=True)
def test_no_summary_is_a_real_user_message(mode):
    """So the "restated and answered since" stop in ``_ensure_compressed_has_user_turn`` is never reached."""
    found = [row for row in rows() if turns.is_compaction_summary_message(row)]
    assert found and not any(compression._is_turn_request(row) for row in found)


@pytest.mark.parametrize("mode", ["on"], indirect=True)
def test_the_rows_tell_the_two_apart_when_the_switch_is_on(mode):
    assert _split_differences()
    outcomes = {(compaction_answer(_base_ensure_compressed_has_user_turn, *pair)[0],
                 compaction_answer(compression._ensure_compressed_has_user_turn, *pair)[0])
                for pair in _compaction_differences()}
    assert ("inserted", "already_present") in outcomes  # a wake in the kept tail is the request
    assert ("inserted", "nothing_in_flight") in outcomes  # a restated request, answered since
