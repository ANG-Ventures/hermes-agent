"""Fork /undo N and /redo on a gateway-owned session: a half-turn ``rewind`` and its ``restore``."""
import pytest
from agent.context_compressor import HISTORICAL_TASK_HEADING, SUMMARY_PREFIX, _SUMMARY_END_MARKER
from hermes_state import SessionDB
import hermes_state_runtime as rt


@pytest.fixture
def db(tmp_path):
    with SessionDB(db_path=tmp_path / 'state.db') as db:
        db.create_session('s', source='test')
        for role, content in (('user', 'q1'), ('assistant', 'a1'), ('user', 'q2'), ('assistant', 'a2')):
            db.append_message('s', role, content)
        db.epoch = rt.begin_runtime_epoch(db, instance_id='owner')
        yield db


def _mutate(db, operation, payload, request_id=None):
    session = db.get_session('s')
    return rt.mutate_runtime_session(db, epoch=db.epoch, principal_id='human', session_id='s',
        request_id=request_id or f"{operation}-{session['runtime_revision']}",
        expected_revision=session['runtime_revision'], expected_generation=session['runtime_generation'],
        operation=operation, payload=payload)


def _live(db):
    return [m['content'] for m in db.get_messages('s')]


def _id(db, content):
    return next(m['id'] for m in db.get_messages('s') if m['content'] == content)


def test_half_turn_rewind_and_restore_round_trip(db):
    before = db.get_messages('s')
    undone = _mutate(db, 'rewind', {'target_message_id': _id(db, 'a1'), 'half_turn': True})
    assert _live(db) == ['q1'] and undone['rewound_ids'] == [m['id'] for m in before[1:]]
    redone = _mutate(db, 'restore', {'message_ids': undone['rewound_ids']})
    assert redone['restored_count'] == 3 and db.get_messages('s') == before
    session = db.get_session('s')
    assert (session['message_count'], session['redo_count'], session['runtime_generation']) == (4, 1, 2)


def test_a_cut_that_would_orphan_a_tool_result_is_retryable(db):
    db.append_message('s', 'tool', 'early result', tool_call_id='c1')
    call = [{'id': 'c1', 'type': 'function', 'function': {'name': 'x', 'arguments': '{}'}}]
    target = db.append_message('s', 'assistant', 'calls', tool_calls=call)
    with pytest.raises(rt.RuntimeStoreError, match='session_busy'):
        _mutate(db, 'rewind', {'target_message_id': target, 'half_turn': True})
    assert _live(db)[-1] == 'calls'


def test_an_assistant_target_still_needs_half_turn(db):
    with pytest.raises(rt.RuntimeStoreError, match='invalid_params'):
        _mutate(db, 'rewind', {'target_message_id': _id(db, 'a1')})
    assert _live(db) == ['q1', 'a1', 'q2', 'a2']


def test_restore_refuses_once_a_newer_user_turn_landed(db):
    """Another viewer of the session sent it, so the undoing CLI's redo stack still holds the op."""
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    db.append_message('s', 'user', 'q3')
    assert _mutate(db, 'restore', {'message_ids': ids})['restored_count'] == 0
    assert _live(db) == ['q1', 'a1', 'q3']


def test_restore_is_all_or_none(db):
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    assert _mutate(db, 'restore', {'message_ids': [*ids, 999]})['restored_count'] == 0
    assert _live(db) == ['q1', 'a1']


def test_restore_never_doubles_a_compaction_handoff(db):
    carrier = f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nold task\n\n{_SUMMARY_END_MARKER}\n\nREAL ASK"
    target = db.append_message('s', 'user', carrier)
    ids = _mutate(db, 'rewind', {'target_message_id': target})['rewound_ids']
    handoff = _live(db)
    assert _mutate(db, 'restore', {'message_ids': ids})['restored_count'] == 0 and _live(db) == handoff


def test_restore_refuses_queued_work(db):
    ids = _mutate(db, 'rewind', {'target_message_id': _id(db, 'q2')})['rewound_ids']
    rt.admit_session_input(db, epoch=db.epoch, principal_id='human', session_id='s', request_id='input',
                           payload={'text': 'queued'})
    with pytest.raises(rt.RuntimeStoreError, match='session_busy'):
        _mutate(db, 'restore', {'message_ids': ids})
    assert _live(db) == ['q1', 'a1']


@pytest.mark.parametrize('payload', [{}, {'message_ids': []}, {'message_ids': ['1']}, {'message_ids': [0]},
                                     {'message_ids': [1], 'x': 1}])
def test_restore_payload_is_closed(db, payload):
    with pytest.raises(rt.RuntimeStoreError, match='invalid_params'):
        _mutate(db, 'restore', payload)
