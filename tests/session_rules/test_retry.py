"""What ``/retry`` and a transcript leave out of a request the compressor restated, and of one a reload joined to a note."""
import pytest

from agent.context_compressor import ContextCompressor
from agent.message_metadata import replay_metadata_fields
from session_rules import origin, retry, turns

LINE = turns._INFLIGHT_TASK_REPLAY_HEADER
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
ANSWER = {"role": "assistant", "content": "an answer"}


def _part(text):
    return {"type": "text", "text": text}


SUMMARY = f"{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}"
TEXT, PARTS = "what is this?", [_part("what is this?"), IMAGE]
# The same requests, sent by a person who pasted the compressor's line into them.
PASTED = [f"{LINE}\n{TEXT}", f"why do I see\n{LINE}\nhere?", LINE, [_part(LINE + "\n"), *PARTS],
          [_part(LINE + "\n"), _part(LINE + "\n"), *PARTS], [_part(f"{LINE}\n{TEXT}"), IMAGE],
          [_part(LINE + "\n"), IMAGE], [IMAGE, _part(LINE + "\n"), _part(TEXT)]]


@pytest.fixture(params=["off", "shadow", "on"])
def mode(request, monkeypatch):
    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    return request.param


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: "on")


def _restated(row, times=1, *, tail=ANSWER, reload=False, writer="summary"):
    """*row* restated by the compressor's own step. Behind a *tail* that ends on a user row it joins the summary."""
    compressor = ContextCompressor(model="fake-model", config_context_length=100_000, quiet_mode=True)
    for _ in range(times):
        summary = {"role": "user", "content": SUMMARY, turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
                   **({"origin": writer} if writer else {})}
        rows = compressor._reappend_inflight_user_task([summary, *([tail] if tail else [])], row)
        row = rows[-1]
        if reload:
            row = {"role": "user", "content": row["content"], "origin": "human", **replay_metadata_fields(row)}
    return row


def _sent(row):
    """What the rewind receipt and ``retry_target`` both name."""
    view = turns.history_before_user_originated_turn([row], 0, requests=True)[1]
    return retry.without_replay_frame(view["content"], row)


@pytest.mark.parametrize("asked", [TEXT, PARTS, *PASTED])
@pytest.mark.parametrize("times, reload", [(0, False), (1, False), (3, False), (3, True)])
def test_a_retry_sends_what_the_person_sent(on, asked, times, reload):
    row = _restated({"role": "user", "content": asked, "origin": "human"}, times, reload=reload)
    assert _sent(row) == asked


@pytest.mark.parametrize("asked", [TEXT, *[text for text in PASTED if isinstance(text, str)]])
@pytest.mark.parametrize("writer", ["summary", None])
def test_a_request_joined_to_its_summary_keeps_the_pasted_line(on, asked, writer):
    """Twice: the second time the compressor reads the request back from behind the first summary."""
    row = {"role": "user", "content": asked, "origin": "human"}
    joined = _restated(row, tail=None, writer=writer)
    assert joined["content"] == f"{SUMMARY}\n\n{LINE}\n{asked}"
    again = _restated(joined, tail=None, writer=writer)
    assert again["content"] == joined["content"]
    if writer:
        assert _sent(again) == asked


@pytest.mark.parametrize("asked", [PARTS, *[parts for parts in PASTED if isinstance(parts, list)]])
def test_a_compaction_by_code_that_does_not_know_the_count_leaves_it_right(on, asked):
    """After a rollback: the older code puts one more line in front and carries the row's metadata as it is."""
    row = _restated({"role": "user", "content": asked, "origin": "human"}, 2)
    older = {**row, "content": [_part(LINE + "\n"), *row["content"]]}
    assert _sent(older) == asked


@pytest.mark.parametrize("metadata", [{}, *({retry.OWN_FRAMES: bad} for bad in (3, -1, "1", True, None))])
def test_a_request_whose_count_is_missing_or_impossible_loses_every_line(on, metadata):
    """Never the compressor's own line sent on as the person's. No such row is written."""
    row = {"role": "user", "content": [_part(LINE + "\n")] * 3 + PARTS, "origin": "human",
           "display_metadata": {turns.INFLIGHT_TASK_RESTATEMENT: True, **metadata}}
    assert _sent(row) == PARTS
    assert retry.OWN_FRAMES not in _restated({**row, "display_metadata": {turns.INFLIGHT_TASK_RESTATEMENT: True}})[
        "display_metadata"]


def test_a_transcript_shows_a_twice_restated_request_as_it_was_sent(mode):
    """Off and in shadow it still takes one line away, as before."""
    row = _restated({"role": "user", "content": PARTS, "origin": "human"}, 2)
    shown = turns.project_compaction_message_for_display(row)["content"]
    assert shown == (PARTS if mode == "on" else [_part(LINE + "\n"), *PARTS])


@pytest.mark.parametrize("asked", PASTED)
@pytest.mark.parametrize("times", [0, 2])
def test_a_transcript_keeps_the_line_a_person_pasted(on, asked, times):
    row = _restated({"role": "user", "content": asked, "origin": "human"}, times)
    assert turns.project_compaction_message_for_display(row)["content"] == asked


def test_switched_off_the_compressor_restates_text_as_before(monkeypatch):
    for value in ("off", "shadow"):
        monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: value)
        row = _restated({"role": "user", "content": PASTED[1], "origin": "human"})
        assert row["content"] == f"{LINE}\nhere?"


@pytest.mark.parametrize("stored, lengths", [
    ("  \n ship X\n\nLIST", [6, 4]), ("ship X\n\nLIST \n", [6, 4]), (" \n\n\nship X\n\nLIST", [6, 4])])
def test_a_layout_fits_the_text_a_load_stripped(mode, stored, lengths):
    first, _, last = stored.rpartition("\n\n")
    metadata = {"kept": 1, origin.ORIGIN_SPANS: [["human", "u", len(first)], ["context_note", None, len(last)]]}
    loaded = origin.layout_as_loaded(metadata, stored.strip(), stored)
    if mode != "on":
        assert loaded is metadata
        return
    assert loaded == {"kept": 1, origin.ORIGIN_SPANS: [["human", "u", lengths[0]], ["context_note", None, lengths[1]]]}
    assert origin.parts_of({"content": stored.strip(), "display_metadata": loaded})[0].text == "ship X"
    assert origin.layout_as_loaded(metadata, "other text", stored) is metadata


def test_a_chats_retry_sends_the_recovery_note_without_the_prompt_it_repeats(mode):
    note = "[System note: Your previous turn was interrupted mid-run:]\n\nship X"
    rows = [{"role": "user", "content": "ship X", "origin": "human", "message_uid": "a"},
            {"role": "user", "content": note, "origin": "continuation", "display_kind": "auto_continue", "message_uid": "b"},
            ANSWER]
    history = [dict(row) for row in rows]
    turns.repair_message_sequence(None, history)
    assert len(history) == 2
    replay, index, kept = retry.plan_retry(history, rows)
    assert kept == []
    assert [row["content"] for row in replay[:index + 1]] == (
        ["ship X", note] if mode == "on" else [f"ship X\n\n{note}"])
