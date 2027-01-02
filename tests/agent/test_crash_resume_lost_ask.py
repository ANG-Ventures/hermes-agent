"""A crash lost the row of the message the person had just typed. The resume stores it again in front of its note, so a
compaction keeps that ask as the running request, never the older one that was already answered."""

from __future__ import annotations

import copy
import types

import pytest

from agent.context_compressor import ContextCompressor
from agent.conversation_compression import _ensure_compressed_has_user_turn
from persistence_assembly import open_persistence, profile_scope
from session_rules import origin, turns
from tests.agent.test_in_place_preflight_rewind import _aux_llm
from tests.agent.test_split_turn_compaction import _make_compressor, _tool_group
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages
from tests.tui_gateway.test_submit_time_user_row import _desktop_session
from tui_gateway import server
from tui_gateway.turn_marker import read_turn_marker

OLD, ASK = "rename the old module", "ship the new exporter"
ANSWERED = [{"role": "user", "content": OLD, "origin": "human"}, {"role": "assistant", "content": "renamed"}]


@pytest.fixture(params=["off", "shadow", "on"])
def mode(request, monkeypatch):
    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    return request.param


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    """A real store and marker file behind a desktop session; ``crash`` is a turn cut after its marker was written."""
    db = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(server, "_hermes_home", tmp_path)
    monkeypatch.setattr(server, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda *_args: None)
    monkeypatch.setattr(server, "_wait_agent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_args: None)
    monkeypatch.setattr(server, "_start_session_work", lambda run, **_kwargs: run() or True)
    sid, key = _desktop_session(monkeypatch, db)
    session = server._sessions[sid]
    server._ensure_session_db_row(session)

    def crash(*before, stored=(), by="human", text=ASK, author=None):
        if before:
            seed_messages(db, key, *copy.deepcopy(before))
        session["_prompt_origin"] = by
        session.pop("_submit_user_row", None)
        if "submit" in stored:
            server._persist_submit_user_row(session, text, None)
        server._record_turn_marker(session, text, turn_author=author)
        if "turn" in stored:
            seed_messages(db, key, {"role": "user", "content": text, "origin": "human"})
        session.pop("_submit_user_row", None)

    def resume():
        """The transcript the resumed turn starts on, its own note last."""
        sent = []
        session.update(running=False, _auto_continue_scheduled=False,
                       history=server._load_durable_truncation_history(session, repair_alternation=True))
        monkeypatch.setattr(server, "_run_prompt_submit", lambda _r, _s, _session, text, **kw: sent.append((text, kw)))
        assert server._maybe_schedule_auto_continue(sid, session, key)
        (text, kwargs), = sent
        session["_prompt_origin"] = "continuation"
        server._record_turn_marker(session, text)
        return [*copy.deepcopy(session["history"]), {"role": "user", "content": text, **kwargs, "origin": "continuation"}]

    yield types.SimpleNamespace(
        crash=crash, resume=resume, marker=lambda: read_turn_marker(tmp_path, key),
        stored=lambda: [(row["role"], row["content"]) for row in conversation(db, key)])
    server._sessions.pop(sid, None)
    db.close()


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


@pytest.mark.parametrize("stored", [(), ("submit",), ("turn",)], ids=["row lost", "stored at submit", "stored by the turn"])
@pytest.mark.parametrize("compactions", [1, 2])
def test_a_compaction_after_a_crash_resume_keeps_the_new_ask(mode, desktop, compactions, stored):
    desktop.crash(*ANSWERED, stored=stored)
    rows = [{"role": "system", "content": "sys"}, *desktop.resume(), *_work(1)]
    for cycle in range(compactions):
        rows = _compact(rows)
        restated = _restated(rows)
        assert restated and all(ASK in text and OLD not in text for text in restated), (cycle + 1, restated)
        rows += _work(100 * (cycle + 1))


@pytest.mark.parametrize("stored", [(), ("submit",), ("turn",)], ids=["row lost", "stored at submit", "stored by the turn"])
@pytest.mark.parametrize("before", [[], ANSWERED, [{"role": "user", "content": ASK}, {"role": "assistant", "content": "shipped"}]],
                         ids=["first message", "after an answer", "the same words, answered"])
def test_the_lost_message_is_stored_once(desktop, before, stored):
    desktop.crash(*before, stored=stored)
    expected = [*((row["role"], row["content"]) for row in before), ("user", ASK)]
    for _crash in range(2):  # the resumed turn crashes too
        *history, note = desktop.resume()
        assert desktop.stored() == [(row["role"], row["content"]) for row in history] == expected
        assert note["display_kind"] == "auto_continue"


def test_a_message_a_compaction_folded_away_is_not_stored_again(desktop):
    desktop.crash(*ANSWERED)
    uid = desktop.resume()[-2]["message_uid"]
    rows = [{"role": "user", "content": "summary", turns.ABSORBED_MESSAGE_UIDS: [uid]}, {"role": "assistant", "content": "half done"}]
    assert server._typed_row_is_stored(rows, uid, ASK)
    assert not server._typed_row_is_stored(rows, "another", ASK)


@pytest.mark.parametrize("how", [{"by": "wake"}, {"by": None}, {"author": {"id": "bot"}}], ids=["wake", "unknown", "bot"])
def test_what_no_person_typed_is_not_stored_as_theirs(desktop, how):
    desktop.crash(*ANSWERED, **how)
    assert "typed_row" not in desktop.marker()
    desktop.resume()
    assert ("user", ASK) not in desktop.stored()


def test_an_answered_resume_leaves_nothing_in_flight(mode, desktop):
    desktop.crash(*ANSWERED)
    rows = [*desktop.resume(), *_work(1, 2), {"role": "assistant", "content": "shipped"}]
    assert ContextCompressor._find_inflight_user_task(rows) is None
