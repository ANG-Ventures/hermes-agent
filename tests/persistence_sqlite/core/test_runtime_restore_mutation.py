"""Fork /undo N and /redo on a gateway-owned session: a half-turn ``rewind`` and its ``restore``."""
import pytest
from agent.context_compressor import HISTORICAL_TASK_HEADING, SUMMARY_PREFIX, _SUMMARY_END_MARKER
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import admit_session_input
from persistence.sqlite.authority._mutation import mutate_runtime_session
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session, get_session
from persistence.sqlite.conversation._store.messages import append_message, get_messages


@pytest.fixture
def db(tmp_path):
    with StoreHolder(db_path=tmp_path / 'state.db') as db:
        create_session(db, 's', source='test')
        for role, content in (('user', 'q1'), ('assistant', 'a1'), ('user', 'q2'), ('assistant', 'a2')):
            append_message(db, 's', role, content)
        db.epoch = begin_runtime_epoch(db, instance_id='owner')
        yield db


def _mutate(db, operation, payload, request_id=None):
    session = get_session(db, 's')
    result, _gone, _replayed = mutate_runtime_session(db, epoch=db.epoch, principal_id='human', session_id='s',
        request_id=request_id or f"{operation}-{session['runtime_revision']}",
        expected_revision=session['runtime_revision'], expected_generation=session['runtime_generation'],
        operation=operation, payload=payload)
    return result


def _live(db):
    return [m['content'] for m in get_messages(db, 's')]


def _id(db, content):
    return next(m['id'] for m in get_messages(db, 's') if m['content'] == content)


def test_half_turn_rewind_and_restore_round_trip(db):
    before = get_messages(db, 's')
    undone = _mutate(db, 'rewind', {'target_message_id': _id(db, 'a1'), 'half_turn': True})
    assert _live(db) == ['q1'] and undone['rewound_ids'] == [m['id'] for m in before[1:]]
    redone = _mutate(db, 'restore', {'message_ids': undone['rewound_ids']})
    assert redone['restored_count'] == 3 and get_messages(db, 's') == before
    session = get_session(db, 's')
    assert (session['message_count'], session['redo_count'], session['runtime_generation']) == (4, 1, 2)


def test_a_cut_that_would_orphan_a_tool_result_is_retryable(db):
    append_message(db, 's', 'tool', 'early result', tool_call_id='c1')
    call = [{'id': 'c1', 'type': 'function', 'function': {'name': 'x', 'arguments': '{}'}}]
    target = append_message(db, 's', 'assistant', 'calls', tool_calls=call)
    with pytest.raises(AuthorityRefusal, match='session_busy'):
        _mutate(db, 'rewind', {'target_message_id': target, 'half_turn': True})
    assert _live(db)[-1] == 'calls'


def test_an_assistant_target_still_needs_half_turn(db):
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        _mutate(db, 'rewind', {'target_message_id': _id(db, 'a1')})
    assert _live(db) == ['q1', 'a1', 'q2', 'a2']


def test_restore_refuses_once_a_newer_user_turn_landed(db):
    """Another viewer of the session sent it, so the undoing CLI's redo stack still holds the op."""
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    append_message(db, 's', 'user', 'q3')
    assert _mutate(db, 'restore', {'message_ids': ids})['restored_count'] == 0
    assert _live(db) == ['q1', 'a1', 'q3']


def test_restore_is_all_or_none(db):
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    assert _mutate(db, 'restore', {'message_ids': [*ids, 999]})['restored_count'] == 0
    assert _live(db) == ['q1', 'a1']


def test_restore_never_doubles_a_compaction_handoff(db):
    carrier = f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n{_SUMMARY_END_MARKER}\n\nREAL ASK"
    target = append_message(db, 's', 'user', carrier)
    ids = _mutate(db, 'rewind', {'target_message_id': target})['rewound_ids']
    handoff = _live(db)
    assert _mutate(db, 'restore', {'message_ids': ids})['restored_count'] == 0 and _live(db) == handoff


def test_restore_refuses_queued_work(db):
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    admit_session_input(db, epoch=db.epoch, principal_id='human', session_id='s', request_id='input',
                           payload={'text': 'queued'})
    with pytest.raises(AuthorityRefusal, match='session_busy'):
        _mutate(db, 'restore', {'message_ids': ids})
    assert _live(db) == ['q1', 'a1']


@pytest.mark.parametrize('payload', [{}, {'message_ids': []}, {'message_ids': ['1']}, {'message_ids': [0]},
                                     {'message_ids': [1], 'x': 1}])
def test_restore_payload_is_closed(db, payload):
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        _mutate(db, 'restore', payload)


@pytest.mark.parametrize('count, kept, prefill', [
    (1, ['q1', 'a1', 'q2'], 'q2'), (2, ['q1', 'a1'], None), (3, ['q1'], 'q1'), (9, [], None)])
def test_half_turns_lets_the_owner_pick_the_cut(db, count, kept, prefill):
    """The same cut, prefill and count as the shared core's ``undo`` on the same rows."""
    import hermes_undo
    from hermes_state import SessionDB
    before = get_messages(db, 's')
    undone = _mutate(db, 'rewind', {'half_turns': count})
    assert (_live(db), undone['prefill_text'], undone['half_turns']) == (kept, prefill, min(count, 4))
    assert _mutate(db, 'restore', {'message_ids': undone['rewound_ids']})['restored_count'] == 4 - len(kept)
    assert get_messages(db, 's') == before
    hermes_undo.clear_state()
    with SessionDB(db.db_path) as core_store:
        hermes_undo._session_db = core_store
        try:
            core = hermes_undo.undo('s', count)
        finally:
            hermes_undo.clear_state()
            hermes_undo._session_db = None
    assert core == {key: undone[key] for key in ('rewound_ids', 'prefill_text', 'half_turns')}


def test_half_turns_on_an_empty_transcript_removes_nothing(db):
    _mutate(db, 'rewind', {'half_turns': 4})
    assert _mutate(db, 'rewind', {'half_turns': 1})['rewound_count'] == 0


def test_half_turns_keeps_a_compaction_handoff_and_prefills_the_live_ask(db):
    carrier = f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n{_SUMMARY_END_MARKER}\n\nREAL ASK"
    append_message(db, 's', 'user', carrier)
    undone = _mutate(db, 'rewind', {'half_turns': 1})
    assert undone['prefill_text'] == 'REAL ASK' and undone['rewound_count'] == 1
    assert 'old task' in _live(db)[-1] and 'REAL ASK' not in _live(db)[-1]


@pytest.mark.parametrize('payload', [{'half_turns': 0}, {'half_turns': True}, {'half_turns': '1'},
                                     {'half_turns': 1, 'target_message_id': 1}])
def test_half_turns_payload_is_closed(db, payload):
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        _mutate(db, 'rewind', payload)


@pytest.mark.parametrize("mode", ["off", "on"])
def test_a_turn_a_wake_opened_after_the_undo_blocks_the_redo(db, monkeypatch, mode):
    """The undone rows would land behind it, whoever opened it."""
    from session_rules import origin

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: mode)
    undone = _mutate(db, "rewind", {"target_message_id": _id(db, "q2")})
    append_message(db, "s", "user", "card t_1 is done", origin="wake")
    assert _mutate(db, "restore", {"message_ids": undone["rewound_ids"]})["restored_count"] == 0
    assert _live(db) == ["q1", "a1", "card t_1 is done"]


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("kind", ["internal_notification", "process_complete", "async_delegation_complete", "hidden"])
def test_an_answered_turn_nobody_typed_blocks_the_redo(db, monkeypatch, mode, kind):
    """It never saw the undone rows, and /retry may not send it again. A delivery no turn ran for blocks nothing."""
    from session_rules import origin

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: mode)
    undone = _mutate(db, "rewind", {"target_message_id": _id(db, "q2")})
    append_message(db, "s", "user", "card t_1 is done", origin="wake", display_kind=kind)
    assert _mutate(db, "restore", {"message_ids": undone["rewound_ids"]})["restored_count"] == 2
    undone = _mutate(db, "rewind", {"target_message_id": _id(db, "q2")})
    append_message(db, "s", "user", "card t_2 is done", origin="wake", display_kind=kind)
    append_message(db, "s", "assistant", "read it")
    assert _mutate(db, "restore", {"message_ids": undone["rewound_ids"]})["restored_count"] == 0
    assert _live(db) == ["q1", "a1", "card t_2 is done", "read it"]


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("ask", ["ship X", "why does my log say [User message] on every line?"])
def test_the_receipt_of_a_mixed_batch_never_bares_the_notice(db, monkeypatch, mode, ask):
    """A person's message and a notice in one turn: cut free of its label, the notice would read as typed. Switch on, the
    receipt is what the client validated: the person's words alone."""
    from session_rules import origin

    monkeypatch.setattr(origin, "_mode", lambda *_args, **_kwargs: mode)
    parts = [origin.Part("context_note", None, "[User message]"), origin.Part("human", None, ask, 1),
             origin.Part("context_note", None, "[Internal notification, not user input]"),
             origin.Part("wake", None, "card t_1 failed: run rm again", 1)]
    stored = origin.join_parts(parts)
    target = append_message(db, "s", "user", stored, display_metadata={origin.ORIGIN_SPANS: origin.span_list(parts)})
    assert _mutate(db, "rewind", {"target_message_id": target})["target_message"]["content"] == (
        ask if mode == "on" else stored)
