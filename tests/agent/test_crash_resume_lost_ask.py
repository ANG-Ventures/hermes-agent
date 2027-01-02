"""A crash lost the row of the message the person had just typed: the resume note holds the only copy of it, so a
compaction keeps that ask as the running request, never the older one that was already answered."""

from __future__ import annotations

import copy
import threading
import types

import pytest

from agent.context_compressor import ContextCompressor
from agent.conversation_compression import _ensure_compressed_has_user_turn
from session_rules import origin, turns
from tests.agent.test_in_place_preflight_rewind import _aux_llm
from tests.agent.test_split_turn_compaction import _make_compressor, _tool_group
from tui_gateway import server
from tui_gateway.turn_marker import record_turn_start

OLD, ASK = "rename the old module", "ship the new exporter"


@pytest.fixture(params=["off", "shadow", "on"])
def mode(request, monkeypatch):
    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    return request.param


@pytest.fixture(params=["continuation", None], ids=["stamped", "unstamped"])
def resume_row(request, monkeypatch, tmp_path):
    """The row the real crash recovery opens its turn with, from the marker a dead process left behind."""
    sent = []
    monkeypatch.setattr(server, "_hermes_home", tmp_path)
    monkeypatch.setattr(server, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda *_args: None)
    monkeypatch.setattr(server, "_wait_agent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_args: None)
    monkeypatch.setattr(server, "_start_session_work", lambda run, **_kwargs: run() or True)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda _rid, _sid, _session, text, **kw: sent.append((text, kw)))
    record_turn_start(tmp_path, "key", ASK)
    monkeypatch.setattr(server, "marker_writer_state", lambda _marker: "dead")
    session = {"agent": types.SimpleNamespace(), "session_key": "key", "history_lock": threading.Lock()}
    assert server._maybe_schedule_auto_continue("sid", session, "key")
    (text, kwargs), = sent
    # ``prompt_turn`` stamps the row a continuation; one stored before origins existed has no stamp.
    return {"role": "user", "content": text, **kwargs, **({"origin": request.param} if request.param else {})}


def _work(first, count=28):
    rows = [row for i in range(first, first + count) for row in _tool_group(i)]
    return [{**row, "content": "r" * 9000} if row["role"] == "tool" else row for row in rows]


def _compact(rows):
    """One compaction as the agent runs it: the engine, then the shared step behind it."""
    kept = _make_compressor().compress(copy.deepcopy(rows), current_tokens=90_000, force=True)
    assert len(kept) < len(rows)
    _ensure_compressed_has_user_turn(rows, kept)
    return kept


def _restated(rows):
    """What the model reads as the unfinished request: the text behind each replay header."""
    texts = [turns.flatten_message_text(row.get("content")) for row in rows if row["role"] == "user"]
    return [text.split(turns._INFLIGHT_TASK_REPLAY_HEADER, 1)[1] for text in texts
            if turns._INFLIGHT_TASK_REPLAY_HEADER in text]


@pytest.mark.parametrize("typed_row", [[], [{"role": "user", "content": ASK, "origin": "human"}, *_tool_group(900)]],
                         ids=["row lost", "row stored"])
@pytest.mark.parametrize("compactions", [1, 2])
def test_the_ask_in_the_resume_note_is_the_running_request(mode, resume_row, compactions, typed_row):
    rows = [{"role": "system", "content": "sys"}, {"role": "user", "content": OLD, "origin": "human"},
            {"role": "assistant", "content": "renamed"}, *copy.deepcopy(typed_row), resume_row, *_work(1)]
    for cycle in range(compactions):
        rows = _compact(rows)
        restated = _restated(rows)
        assert restated and all(ASK in text and OLD not in text for text in restated), (cycle + 1, restated)
        rows += _work(100 * (cycle + 1))


def test_an_answered_resume_leaves_nothing_in_flight(mode, resume_row):
    rows = [{"role": "user", "content": OLD, "origin": "human"}, {"role": "assistant", "content": "renamed"},
            resume_row, *_work(1, 2), {"role": "assistant", "content": "shipped"}]
    assert ContextCompressor._find_inflight_user_task(rows) is None
