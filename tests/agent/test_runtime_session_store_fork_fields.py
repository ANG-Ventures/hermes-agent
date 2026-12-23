"""The fork's extra SessionDB keywords and methods, through the worker store and the owner's real receipts.

The agent flush passes ``row_ids_out`` / ``recompute_last_active`` on every write, so a worker whose store
rejects them fails its first flush (parity slice 2, lane 21).
"""
import pytest

from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError
from hermes_state import SessionDB
from hermes_state_runtime import begin_runtime_epoch, mutate_worker_execution, register_worker_execution


@pytest.fixture
def pair(tmp_path):
    db = SessionDB(tmp_path / 'state.db')
    db.create_session('s', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='fixture')
    scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
    register_worker_execution(db, **scope, kind='compute', adoption_secret='secret')
    store = RuntimeSessionStore(lambda method, **p: mutate_worker_execution(db, **p), scope, tmp_path / 'outbox')
    yield db, store
    store.close()
    db.close()


def _row(db, row_id):
    return dict(db._read_one('SELECT * FROM messages WHERE id=?', (row_id,)))


def test_append_reports_row_ids_and_recomputes_last_active(pair):
    db, store = pair
    ids = []
    messages = [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'a'}]
    assert store.append_messages_batch('s', messages, row_ids_out=ids, recompute_last_active=True) == 2
    assert ids == [r[0] for r in db._read_all('SELECT id FROM messages ORDER BY id')]
    assert [m['_row_id'] for m in messages] == ids
    last = db._read_one('SELECT effective_last_active FROM sessions WHERE id=?', ('s',))[0]
    assert last == pytest.approx(_row(db, ids[-1])['timestamp'])


def test_append_with_a_custom_lease_ttl_reports_row_ids_too(pair):
    db, store = pair
    ids = []
    assert store.append_messages_batch('s', [{'role': 'user', 'content': 'q'}], turn_lease_ttl_seconds=60.0,
                                       row_ids_out=ids, recompute_last_active=True) == 1
    assert ids == [db._read_one('SELECT MAX(id) FROM messages')[0]]


def test_system_prompt_keeps_its_split_length(pair):
    db, store = pair
    store.update_system_prompt('s', 'static|suffix', static_prefix_len=7)
    assert db._read_one('SELECT system_prompt_static_len FROM sessions WHERE id=?', ('s',))[0] == 7
    store.update_system_prompt('s', 'other')
    assert db._read_one('SELECT system_prompt_static_len FROM sessions WHERE id=?', ('s',))[0] is None


def test_row_backfills_merge_metadata_and_clear_the_sidecar(pair):
    db, store = pair
    ids = []
    store.append_messages_batch('s', [{'role': 'user', 'content': 'q', 'display_metadata': {'a': 1}}], row_ids_out=ids)
    row_id = ids[0]
    assert store.set_message_api_content('s', row_id, 'q', 'wire q', display_metadata_patch={'b': 2}) == 1
    assert _row(db, row_id)['api_content'] == 'wire q'
    assert db._decode_display_metadata(_row(db, row_id)['display_metadata']) == {'a': 1, 'b': 2}
    assert store.set_user_message_content('s', row_id, 'q2', display_metadata_patch={'c': 3}, clear_api_content=True) == 1
    row = _row(db, row_id)
    assert row['api_content'] is None
    assert db._decode_display_metadata(row['display_metadata']) == {'a': 1, 'b': 2, 'c': 3}
    # A guard miss writes neither half.
    assert store.set_message_api_content('s', row_id, 'stale text', 'x', display_metadata_patch={'z': 9}) == 0
    assert 'z' not in db._decode_display_metadata(_row(db, row_id)['display_metadata'])


def test_flush_row_reads_answer_like_the_owner(pair):
    db, store = pair
    ids = []
    store.append_messages_batch('s', [{'role': 'user', 'content': 'q', 'message_uid': 'uid-1'},
                                      {'role': 'assistant', 'content': 'a'}], row_ids_out=ids)
    store.update_message_finish_reason('s', ids[1], 'interrupt_close')
    assert _row(db, ids[1])['finish_reason'] == 'interrupt_close'
    for row_id in (*ids, 10**6, 0):
        assert store.resolve_active_row_id('s', row_id) == db.resolve_active_row_id('s', row_id)
    uid = _row(db, ids[0])['message_uid']
    assert store.active_user_row_by_message_uid('s', uid) == db.active_user_row_by_message_uid('s', uid)
    assert store.active_user_row_by_message_uid('s', 'nope') is None


def test_a_replaced_tool_result_reaches_its_row(pair):
    db, store = pair
    ids = []
    store.append_messages_batch('s', [{'role': 'user', 'content': 'q'},
                                      {'role': 'tool', 'tool_call_id': 'c1', 'content': 'full'}], row_ids_out=ids)
    assert store.set_tool_row_api_content('s', ids[1], 'reference') == 1
    assert (_row(db, ids[1])['content'], _row(db, ids[1])['api_content']) == ('full', 'reference')
    assert store.set_tool_row_api_content('s', ids[0], 'x') == 0  # not a tool row
    assert _row(db, ids[0])['api_content'] is None


def test_an_unanswerable_lease_owner_read_never_blocks_later_writes(pair):
    _db, store = pair
    with pytest.raises(WorkerPersistenceError):
        store.get_session_turn_lease_holder('s')
    assert store.append_messages_batch('s', [{'role': 'user', 'content': 'still writable'}]) == 1


def test_half_turn_rewind_reaches_an_assistant_row(tmp_path):
    db = SessionDB(tmp_path / 'state.db')
    try:
        db.create_session('s', 'cli')
        db.append_messages_batch('s', [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'a'}])
        user_id, assistant_id = [r[0] for r in db._read_all('SELECT id FROM messages ORDER BY id')]
        with pytest.raises(ValueError, match='user'):
            db.rewind_to_message('s', assistant_id)
        db.rewind_to_message('s', assistant_id, require_user_role=False)
        assert [r[0] for r in db._read_all('SELECT id FROM messages WHERE active=1')] == [user_id]
    finally:
        db.close()


def test_a_usage_report_carries_the_last_turn_split_and_the_unknown_flags(pair):
    """Every main report has these keys; a refused one stays pending and ends the turn as unconfirmed."""
    db, store = pair
    store.queue_token_counts('s', source='cli', model='m', input_tokens=10, output_tokens=5, api_call_count=1, task='',
                             last_turn_input_tokens=10, last_turn_output_tokens=5, last_turn_usage_unknown=False,
                             input_tokens_unknown=False, usage_unknown=True)
    store.record_auxiliary_usage('s', 'vision', model='m', input_tokens=1, usage_unknown=True)
    store.flush_token_counts()
    row = dict(db._read_one('SELECT * FROM sessions WHERE id=?', ('s',)))
    assert (row['input_tokens'], row['last_turn_input_tokens'], row['usage_unknown']) == (10, 10, 1)
    with pytest.raises(Exception, match='invalid_params'):
        store.queue_token_counts('s', usage_unknown='yes')
    store.journal = dict(store.journal, pending=[])
    store.failure = None
