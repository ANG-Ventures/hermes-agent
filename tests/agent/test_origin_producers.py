"""Every user-role row the agent writes itself says who wrote it, and a joined row says who wrote which part.

The flows below run the real turn loop, compaction and store against a scripted client. ``_agent_rows`` collects every
user-role dict a flow put in the live transcript that the test did not type, so a new producer inside one of these flows
that forgets its origin fails here without being named.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER
from agent.message_metadata import ABSORBED_MESSAGE_UIDS, MESSAGE_UID
from session_rules.origin import ORIGIN, ORIGIN_SPANS, is_human, spans_of
from session_rules.turns import _SUMMARY_END_MARKER, COMPRESSED_SUMMARY_METADATA_KEY, is_mid_turn_nudge
from plugins.context_engine.lcm.tokens import count_messages_tokens
from tests.agent.test_compaction_announce_lcm import _bulk_messages, _lcm_engine
from tests.agent.test_in_place_preflight_rewind import _aux_llm
from tests.agent.test_split_turn_compaction import _ACTIVE_REQUEST, _make_compressor, _oversized_active_turn
from tests.fixtures.storage_read import conversation, message_reactions, transcript_rows
from tests.fixtures.storage_seed import seed_messages
from tools.todo_tool import TodoStore

ASK = "please summarise the shards in this folder"


def _reply(content="", finish="stop", tool=None, tokens=5_000):
    calls = [SimpleNamespace(id=tool[0], type="function", function=SimpleNamespace(
        name="read_file", arguments=json.dumps({"path": tool[1]})))] if tool else None
    choice = SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=calls),
                             finish_reason="tool_calls" if tool else finish)
    return SimpleNamespace(choices=[choice], model="test/model", usage=SimpleNamespace(
        prompt_tokens=tokens, completion_tokens=50, total_tokens=tokens + 50))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """``(db, agent, seen)``: ``seen`` is every user dict that was in the live transcript when a request went out."""
    from persistence_assembly import open_persistence, profile_scope
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    monkeypatch.setattr("agent.title_generator.call_llm", _aux_llm)
    db = open_persistence(profile_scope(home=tmp_path))
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                        quiet_mode=True, persistence=db, session_id="sid", skip_context_files=True, skip_memory=True,
                        enabled_toolsets=["file"])
    agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
    yield db, agent, []
    db.close()


@pytest.fixture(params=["off", "shadow", "on"])
def origin_switch(request, monkeypatch):
    """``records.message_origin``, for a test whose answer must hold in every mode."""
    from session_rules import origin

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: request.param)
    return request.param


def _run(rig, replies, text=ASK, during=None, **kwargs):
    """One turn; ``during[i]`` runs while request ``i`` is in flight. Returns the result."""
    _db, agent, seen = rig
    script = iter(enumerate(replies))

    def create(**_kwargs):
        index, reply = next(script)
        seen.extend(m for m in agent._session_messages or () if m.get("role") == "user")
        if during and index in during:
            during[index]()
        return reply

    agent.client.chat.completions.create.side_effect = create
    result = agent.run_conversation(user_message=text, task_id="sid", **kwargs)
    seen.extend(m for m in result["messages"] if m.get("role") == "user")
    return result


def _agent_rows(rows, *typed):
    """The distinct user rows in *rows* whose text is none of the *typed* ones."""
    return list({id(m): m for m in rows if m["content"] not in (typed or (ASK,))}.values())


def _assert_all_stamped(rows):
    assert rows, "the flow created no row of its own"
    for row in rows:
        if ORIGIN_SPANS in (row.get("display_metadata") or {}):
            assert spans_of(row) is not None, row
        else:
            assert row.get(ORIGIN), row


def _shard(tmp_path, name="a.txt"):
    path = tmp_path / name
    path.write_text("one line")
    return str(path)


# ── the turn loop ──


def _length(rig, tmp_path, monkeypatch):
    return _run(rig, [_reply("The first half of", "length"), _reply("the answer.")])


def _dropped_tool_call(rig, tmp_path, monkeypatch):
    return _run(rig, [_reply("I will read the file now.", "tool_calls"), _reply("done")])


def _announced_action(rig, tmp_path, monkeypatch):
    rig[1]._intent_ack_continuation = True
    return _run(rig, [_reply(tool=("c1", _shard(tmp_path))), _reply("?warming up"), _reply("There are three shards.")])


def _verify(rig, tmp_path, monkeypatch):
    nudges = iter(["[System: run the tests first]"])
    monkeypatch.setattr("agent.turn_stop_gates._verify_on_stop_nudge", lambda agent: next(nudges, None))
    return _run(rig, [_reply("edited"), _reply("tested")])


def _late_lsp(rig, tmp_path, monkeypatch):
    notes = iter([[("a.py", "a.py: 1 new error")]])
    monkeypatch.setattr("agent.lsp.deferred.settle_for_agent", lambda agent: next(notes, None))
    return _run(rig, [_reply("edited"), _reply("fixed")])


def _finite_completion(rig, tmp_path, monkeypatch):
    from agent.completion_notices.rendering import format_process_notification

    notes = iter([format_process_notification({"session_id": "p1", "command": "make", "exit_code": 0, "output": "ok"})])
    monkeypatch.setattr("agent.turn_finite_completions.finite_completion_note", lambda agent, owner: next(notes, None))
    return _run(rig, [_reply("started"), _reply("finished")])


def _iteration_limit(rig, tmp_path, monkeypatch):
    rig[1].max_iterations = 1
    return _run(rig, [_reply(tool=("c1", _shard(tmp_path))), _reply("what I found so far")])


def _steer(rig, tmp_path, monkeypatch):
    return _run(rig, [_reply(tool=("c1", _shard(tmp_path))), _reply("ok")],
                during={0: lambda: rig[1].steer("only the short ones")})


def _redirect(rig, tmp_path, monkeypatch):
    pending = iter([None, "use the other folder"])
    monkeypatch.setattr(rig[1], "_drain_pending_redirect", lambda: next(pending, None))
    return _run(rig, [_reply(tool=("c1", _shard(tmp_path))), _reply("ok")])


@pytest.mark.parametrize("flow, origin", [
    (_length, "continuation"), (_dropped_tool_call, "continuation"), (_announced_action, "continuation"),
    (_verify, "continuation"), (_late_lsp, "continuation"), (_finite_completion, "continuation"),
    (_iteration_limit, "continuation"), (_steer, "steer"), (_redirect, "steer"),
])
def test_every_row_the_turn_loop_writes_has_an_origin(rig, tmp_path, monkeypatch, flow, origin):
    db, _agent, seen = rig
    flow(rig, tmp_path, monkeypatch)
    rows = _agent_rows(seen)
    _assert_all_stamped(rows)
    assert {row[ORIGIN] for row in rows} == {origin}
    for stored in _agent_rows(m for m in conversation(db, "sid") if m["role"] == "user"):
        assert stored[ORIGIN] == origin  # and what is durable of it reads back the same
        rows.append(stored)
    # A continuation can also open a turn. A nudge that does not read as one would be kept as the turn's request.
    assert all(is_mid_turn_nudge(row) for row in rows if origin == "continuation")


def test_a_typed_turn_is_not_claimed_by_the_agent(rig):
    """The entry point knows who typed it, the loop does not: unknown, never a guess."""
    db, _agent, _seen = rig
    _run(rig, [_reply("hello")])
    [row] = [m for m in conversation(db, "sid") if m["role"] == "user"]
    assert ORIGIN not in row and is_human(row)


def _user_origins(rows):
    return [m.get(ORIGIN) for m in rows if m["role"] == "user"]


def test_a_review_prompt_is_a_review(rig, origin_switch):
    """Live and stored: the turn-start flush writes the row before the loop's first request. Read as stored: with the
    switch on a loaded conversation leaves a review out."""
    db, agent, _seen = rig
    agent._memory_write_origin = "background_review"
    result = _run(rig, [_reply("nothing to save")])
    assert _user_origins(result["messages"]) == _user_origins(transcript_rows(db, "sid")) == ["review"]
    assert _user_origins(conversation(db, "sid")) == ([] if origin_switch == "on" else ["review"])


def test_the_curators_prompt_is_a_review(rig, monkeypatch, origin_switch):
    """``agent.curator`` builds its own agent and marks it a review after the constructor."""
    from agent import curator

    db, agent, _seen = rig
    agent.client.chat.completions.create.side_effect = lambda **_kwargs: _reply("no change")
    monkeypatch.setattr(curator, "_resolve_review_provider", lambda: ({}, "test/model", "openrouter", None))

    class RigAgent(type(agent)):
        def __new__(cls, **_kwargs):
            return agent  # the rig's, so that its rows are stored

    monkeypatch.setattr("run_agent.AIAgent", RigAgent)
    assert curator._run_llm_review("review the skills")["error"] in (None, "")
    assert _user_origins(transcript_rows(db, "sid")) == ["review"]


@pytest.mark.parametrize("origin", ["human", "wake", None])
def test_a_restored_ask_keeps_the_origin_of_the_turns_row(rig, monkeypatch, origin):
    """After a compaction that left only a handoff, the loop appends the turn's request again."""
    from agent import conversation_loop as loop
    from agent.session_persistence import turn_row_scope

    _db, agent, _seen = rig
    agent._current_turn_staged = {"role": "user", "content": ASK, **({ORIGIN: origin} if origin else {})}
    messages = [{"role": "assistant", "content": "handoff"}]
    with turn_row_scope(agent):
        assert loop._restore_user_after_reference_handoff(messages, ASK)
    assert messages[-1].get(ORIGIN) == origin


def test_a_route_note_row_is_a_context_note():
    from agent.route_identity import _persist_note

    state = SimpleNamespace(messages=[{"role": "tool", "tool_call_id": "c", "content": "r"}])
    _persist_note(SimpleNamespace(_session_db=None), state, "[Runtime note: the model changed]")
    assert state.messages[-1][ORIGIN] == "context_note"


# ── compaction ──


def _todo_agent(rows=None):
    store = TodoStore()
    store.write([{"id": "1", "content": "step one", "status": "in_progress"}])
    return SimpleNamespace(_todo_store=store, _repair_message_sequence=lambda rows: None)


def _parts(row):
    """``[(origin, text)]`` read off a joined row with nothing but its stored layout."""
    out, start = [], 0
    for origin, _uid, length in spans_of(row):
        out.append((origin, row["content"][start:start + length]))
        start += length + 2
    return out


def test_a_mid_turn_compaction_stamps_what_it_writes(rig, tmp_path):
    db, agent, seen = rig
    compressor = agent.context_compressor
    compressor.tail_mode, compressor.summary_target_ratio, compressor.protect_last_n = "legacy", 0.01, 3
    compressor.tail_token_budget = None
    agent._todo_store.write([{"id": "1", "content": "read shards", "status": "in_progress"}])
    for i in range(10):
        (tmp_path / f"s{i}.txt").write_text("\n".join(f"shard {i} line {j} " + "data " * 12 for j in range(60)))
    over = compressor.threshold_tokens + 5_000
    _run(rig, [*(_reply(tool=(f"c{i}", str(tmp_path / f"s{i}.txt")), tokens=over if i == 6 else 5_000)
                 for i in range(10)), _reply("DONE")], text=_ACTIVE_REQUEST)

    stored = [m for m in conversation(db, "sid") if m["role"] == "user"]
    assert any(m.get(COMPRESSED_SUMMARY_METADATA_KEY) or "Numbered steps" in str(m["content"]) for m in conversation(db, "sid"))
    snapshot = [m for m in stored if "step" in m["content"] or "read shards" in m["content"]]
    assert snapshot
    # The request itself is unknown (typed, not stamped by an entry point here), so is its restatement.
    others = [m for m in stored if _ACTIVE_REQUEST[:30] not in m["content"]]
    for row in others:
        assert row.get(ORIGIN) or spans_of(row), row
    for row in stored:
        if ORIGIN_SPANS in (row.get("display_metadata") or {}):
            assert spans_of(row) is not None


@pytest.mark.parametrize("asked_by", ["human", "wake"])
def test_a_summary_and_the_request_restated_after_it_are_two_parts(monkeypatch, asked_by, origin_switch):
    monkeypatch.setattr("agent.context_compressor.call_llm", _aux_llm)
    original = [dict(m) for m in _oversized_active_turn()]
    for row in original:
        if row["role"] == "user":
            row[ORIGIN] = asked_by
    compacted = _make_compressor().compress(original, current_tokens=90_000, force=True)
    [carrier] = [m for m in compacted if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
    assert carrier["role"] == "user" and _INFLIGHT_TASK_REPLAY_HEADER in carrier["content"]

    (first, summary), (second, request) = _parts(carrier)
    assert (first, second) == ("summary", asked_by) and ORIGIN not in carrier
    assert summary.endswith(_SUMMARY_END_MARKER) and request.endswith(_ACTIVE_REQUEST)
    assert is_human(carrier) is (asked_by == "human")


@pytest.mark.parametrize("leading", [True, False])
def test_a_summary_merged_into_a_kept_row(leading):
    row = {"role": "user", "content": "the live question", ORIGIN: "human"}
    _make_compressor()._merge_summary_into_tail_row(row, "SUMMARY", "user" if leading else "assistant", leading)
    if leading:
        assert [origin for origin, _text in _parts(row)] == ["summary", "human"]
        assert _parts(row)[1][1] == "the live question"
    else:  # the old text sits inside a header: the parts do not add up, so nothing is claimed
        assert ORIGIN_SPANS not in (row.get("display_metadata") or {})
    assert ORIGIN not in row and is_human(row)


def test_the_task_list_folded_into_a_persons_row_is_its_own_part():
    from agent.conversation_compression import _fold_todo_snapshot

    agent, rows = _todo_agent(), [{"role": "user", "content": "carry on", ORIGIN: "human"}]
    _fold_todo_snapshot(agent, rows)
    assert [origin for origin, _text in _parts(rows[0])] == ["human", "context_note"]
    assert ORIGIN not in rows[0]
    first = rows[0]["content"]
    _fold_todo_snapshot(agent, rows)  # the next boundary replaces the block, never stacks a part
    assert rows[0]["content"] == first and [o for o, _t in _parts(rows[0])] == ["human", "context_note"]

    # Emptied: only the person's words are left.
    rows[0]["display_metadata"]["keep"] = 1
    agent._todo_store = SimpleNamespace(format_for_injection=lambda: "", has_items=lambda: True)
    _fold_todo_snapshot(agent, rows)
    assert (rows[0]["content"], rows[0][ORIGIN]) == ("carry on", "human")
    assert spans_of(rows[0]) is None and rows[0]["display_metadata"]["keep"] == 1

    alone = [{"role": "assistant", "content": "x"}]
    _fold_todo_snapshot(_todo_agent(), alone)
    assert alone[-1][ORIGIN] == "context_note"


def test_the_row_kept_when_nothing_a_person_wrote_is_left():
    from agent.conversation_compression import _ensure_compressed_has_user_turn, _merge_anchor_into_user_message

    compressed = [{"role": "assistant", "content": "summary", COMPRESSED_SUMMARY_METADATA_KEY: True}]
    _ensure_compressed_has_user_turn([{"role": "assistant", "content": "x"}], compressed)
    for row in (m for m in compressed if m["role"] == "user"):
        assert row[ORIGIN] == "continuation"

    target = {"role": "user", "content": "the task list", ORIGIN: "context_note", "_todo_snapshot_synthetic": True}
    _merge_anchor_into_user_message(target, {"role": "user", "content": "go on", ORIGIN: "human"})
    assert _parts(target) == [("human", "go on"), ("context_note", "the task list")] and ORIGIN not in target


def test_the_context_engines_own_rows_say_what_they_are(tmp_path):
    """By the kind the engine records for a row it writes, never by its words."""
    engine, messages = _lcm_engine(tmp_path), _bulk_messages()
    pasted = {"role": "user", "content": "[Recent Summary (d0, node 1)]\npasted by a person"}
    compressed = engine.compress([*messages, pasted], current_tokens=count_messages_tokens(messages))
    [summary] = [row for row in compressed if row.get("_lcm_summary") is True]
    assert summary["role"] == "user" and [row for row in compressed if ORIGIN in row] == [summary]
    assert summary[ORIGIN] == "summary"
    for kind in ("objective", "note"):
        assert engine._emit_row({"role": "user", "content": "x"}, kind)[ORIGIN] == "context_note"
    assert ORIGIN not in engine._emit_row({"role": "tool", "content": "x"}, "note")


def test_a_refresh_of_the_vendored_engine_is_told_about_its_origins():
    from plugins.context_engine.lcm import compaction

    record = (Path(compaction.__file__).parent / "VENDORED_FROM.txt").read_text(encoding="utf-8")
    assert "CompactionMixin._emit_row" in record and f"tests/agent/{Path(__file__).name}" in record


# ── joined rows, live and stored ──


def _joined_turn(rig):
    """A wake nobody answered, then a person's turn: the repair makes one row of the two."""
    db, agent, _seen = rig
    _run(rig, [_reply("hello")], text="hi")
    seed_messages(db, "sid", {"role": "user", "content": "[IMPORTANT: Background job 7 finished]", ORIGIN: "wake"})
    history = conversation(db, "sid")
    history[0][ORIGIN] = "human"
    return _run(rig, [_reply("noted")], text="what was in it?", conversation_history=history)


def test_a_turn_joined_to_an_unanswered_row_records_both_parts(rig):
    db, _agent, _seen = rig
    result = _joined_turn(rig)
    [live] = [m for m in result["messages"] if "job 7" in str(m["content"])]
    assert _parts(live) == [("wake", "[IMPORTANT: Background job 7 finished]"), (None, "what was in it?")]
    assert ORIGIN not in live and is_human(live)
    # Both were already stored as rows of their own, and those keep their own origins.
    stored = [(m.get(ORIGIN), m["content"]) for m in conversation(db, "sid") if m["role"] == "user"][1:]
    assert stored == _parts(live)


@pytest.mark.parametrize("flush_first", [True, False])
def test_the_spans_follow_the_clean_text_that_is_stored(rig, flush_first):
    """The gateway sends the model a decorated text and stores the typed one; the live row ends as the stored one."""
    db, agent, _seen = rig
    agent._ensure_db_session()
    turn_uid = "b" * 32
    rows = [{"role": "user", "content": "job 7 finished", ORIGIN: "wake", MESSAGE_UID: "a" * 32},
            {"role": "user", "content": "[10:00] what was in it?", ORIGIN: "human", MESSAGE_UID: turn_uid}]
    assert agent._repair_message_sequence(rows) == 1
    agent._persist_user_message_idx, agent._current_turn_message_uid = 0, turn_uid
    agent._persist_user_message_override = "what was in it?"
    steps = [lambda: agent._flush_messages_to_session_db(rows, []),
             lambda: agent._apply_persist_user_message_override(rows)]
    for step in steps if flush_first else reversed(steps):
        step()
    [stored] = [m for m in conversation(db, "sid") if m["role"] == "user"]
    assert _parts(stored) == _parts(rows[0]) == [("wake", "job 7 finished"), ("human", "what was in it?")]
    assert ORIGIN not in stored and ORIGIN not in rows[0]


def test_parts_that_do_not_add_up_leave_neither():
    from agent.session_persistence import record_origin_parts, settle_origin_spans

    row = {"role": "user", "content": "one\n\ntwo", ORIGIN: "wake", "display_metadata": {"keep": 1}}
    record_origin_parts(row, [("wake", None, "one"), ("human", None, "2")])
    settle_origin_spans([row])
    assert row == {"role": "user", "content": "one\n\ntwo", "display_metadata": {"keep": 1}} and is_human(row)

    record_origin_parts(row, [("wake", None, "one"), ("human", None, "two")])
    row["content"] = "one, rewritten\n\ntwo"  # by code that knows nothing of the layout
    settle_origin_spans([row])
    assert row == {"role": "user", "content": "one, rewritten\n\ntwo", "display_metadata": {"keep": 1}}


def test_a_row_joined_after_it_was_stored_gets_its_spans_and_keeps_a_reaction(rig):
    """The rewrite of a stored row covers its content columns only; the layout is merged into its metadata."""
    db, agent, _seen = rig
    agent._ensure_db_session()
    rows = [{"role": "user", "content": "[System: go on]", ORIGIN: "continuation"}]
    agent._flush_messages_to_session_db(rows, [])
    db.messages.set_reaction("sid", rows[0]["_row_id"], "👍", author="user")
    rows.append({"role": "user", "content": "stop, use the other one", ORIGIN: "human", MESSAGE_UID: "c" * 32})
    before = copy.deepcopy(rows)
    assert agent._repair_message_sequence(rows) == 1
    agent._flush_messages_to_session_db(rows, [])

    [stored] = [m for m in conversation(db, "sid") if m["role"] == "user"]
    assert stored["content"] == "\n\n".join(m["content"] for m in before)
    assert _parts(stored) == _parts(rows[0]) == [(m[ORIGIN], m["content"]) for m in before]
    assert ORIGIN not in stored
    assert message_reactions(db, "sid", rows[0]["_row_id"])


def test_a_row_joined_to_one_without_a_uid_drops_its_stored_origin(rig):
    """No absorbed uid tells the store of the join, so the flush does; the column reads as the live row."""
    db, agent, _seen = rig
    agent._ensure_db_session()
    rows = [{"role": "user", "content": "a.py: 1 new error", ORIGIN: "continuation"}]
    agent._flush_messages_to_session_db(rows, [])
    row_id = rows[0]["_row_id"]
    db.messages.set_reaction("sid", row_id, "👍", author="user")
    rows.append({"role": "user", "content": "please fix it"})
    assert agent._repair_message_sequence(rows) == 1
    agent._flush_messages_to_session_db(rows, [])

    [stored] = [m for m in db.messages.read_transcript("sid") if m.role == "user"]
    assert (stored.id, stored.content, stored.origin) == (row_id, "a.py: 1 new error\n\nplease fix it", None)
    [reloaded] = [m for m in conversation(db, "sid") if m["role"] == "user"]
    assert _parts(reloaded) == _parts(rows[0]) == [("continuation", "a.py: 1 new error"), (None, "please fix it")]
    assert ORIGIN not in rows[0] and message_reactions(db, "sid", row_id)


def _carrier():
    return {"role": "user", "content": "the summary\n\n" + _SUMMARY_END_MARKER, ORIGIN: "summary",
            COMPRESSED_SUMMARY_METADATA_KEY: True}


@pytest.mark.parametrize("on_carrier", [True, False])
def test_a_restated_joined_request_keeps_its_parts(rig, on_carrier):
    """Each part keeps its author and uid; the frame ahead of the request belongs to the first."""
    _db, agent, _seen = rig
    wake, ask = "a" * 32, "b" * 32
    rows = [{"role": "user", "content": "job finished", ORIGIN: "wake", MESSAGE_UID: wake},
            {"role": "user", "content": "what happened?", ORIGIN: "human", MESSAGE_UID: ask}]
    agent._repair_message_sequence(rows)
    request, restate = rows[0], agent.context_compressor._reappend_inflight_user_task
    head = _INFLIGHT_TASK_REPLAY_HEADER + "\njob finished"
    asked = [("wake", wake, len(head)), ("human", ask, len("what happened?"))]
    summary = ("summary", None, len(_carrier()["content"]))
    if not on_carrier:
        [_first, _reply_row, row] = restate([_carrier(), {"role": "assistant", "content": "working"}], request)
        assert spans_of(row) == asked and row["content"] == head + "\n\nwhat happened?"
        assert ORIGIN not in row and is_human(row)
        return
    for _cycle in range(2):  # the second restates the request off the first one's carrier
        [request] = restate([_carrier()], request)
        assert spans_of(request) == [summary, *asked]
        assert request["content"] == _carrier()["content"] + "\n\n" + head + "\n\nwhat happened?"
        assert ORIGIN not in request and is_human(request)


def test_a_restated_request_drops_the_parts_ahead_of_an_older_frame():
    from agent.session_persistence import record_restatement

    row = {"role": "user", "content": "FRAME\nask"}
    request = {"role": "user", "content": "job\n\nFRAME\nask", "display_metadata": {
        ORIGIN_SPANS: [["wake", "a" * 32, 3], ["human", "b" * 32, 9]]}}
    record_restatement(row, request, "FRAME\n", "ask", [])
    assert row[ORIGIN] == "human" and spans_of(row) is None


def test_the_request_and_the_clients_view_do_not_change(rig, origin_switch):
    """The layout is a stored value: no request carries it and no client shows another text for it. With the switch on a
    client leaves out the row nobody typed, and only that one."""
    from tui_gateway import server

    db, agent, _seen = rig
    _joined_turn(rig)
    sent = agent.client.chat.completions.create.call_args.kwargs["messages"]
    assert all(set(m) <= {"role", "content"} for m in sent) and ORIGIN_SPANS not in json.dumps(sent)
    history = conversation(db, "sid")
    plain = copy.deepcopy(history)
    for row in plain:
        (row.get("display_metadata") or {}).pop(ORIGIN_SPANS, None)
        row.pop(ORIGIN, None)
    shown, expected = server._history_to_messages(history), server._history_to_messages(plain)
    for row in (*shown, *expected):
        row.pop("display_metadata", None)
    assert any("job 7" in row["text"] for row in expected)
    if origin_switch == "on":
        expected = [row for row in expected if "job 7" not in row["text"]]
    assert shown == expected
