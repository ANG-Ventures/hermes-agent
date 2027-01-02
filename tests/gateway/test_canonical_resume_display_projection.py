"""A resumed canonical session renders through main's display projection (TUI parity, PR #106742).

Main's TUI sidecar answered ``session.resume`` with ``tui_gateway.session_history._history_to_messages``:
compaction handoffs stripped, ``/steer`` rows unwrapped to the user's words, tool rows labelled from the
paired assistant ``tool_calls``. The canonical snapshot carries raw stored rows (the controls need their
``content``/``row_id``), so a client that renders asks for ``display_projection`` and receives the same
projection main produced, alongside the raw rows.
"""
import json
from types import SimpleNamespace

import pytest
from persistence.conversation.messages import ConversationRequest
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session


async def _native(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='owner')
    native = AuthorityConnection(authority, object(), {'provider': 'local', 'user_id': 'native',
        'profile_id': str(tmp_path), 'instance_id': 'owner'})
    return store.persistence, native


def _seed(db):
    from agent.context_compressor import SUMMARY_PREFIX
    from agent.prompt_builder import steer_user_row
    seed_session(db, 'old-tui', 'tui', model='fake-model')
    seed_messages(db, 'old-tui', {'role': 'user', 'content': SUMMARY_PREFIX
                                  + '\nUser Messages (verbatim, newest first)\nEND OF CONTEXT SUMMARY'})
    seed_messages(db, 'old-tui', {'role': 'user', 'content': 'run the tool'})
    seed_messages(db, 'old-tui', {'role': 'assistant', 'content': '', 'tool_calls': [{
        'id': 'call_1', 'type': 'function',
        'function': {'name': 'read_file', 'arguments': json.dumps({'path': 'notes.txt'})}}]})
    seed_messages(db, 'old-tui', {'role': 'tool', 'content': 'file body', 'tool_name': 'read_file',
                                  'tool_call_id': 'call_1'})
    steer = steer_user_row('focus on the numbers', agent=None)
    seed_messages(db, 'old-tui', {'role': 'user', 'content': steer['content'], 'display_kind': steer['display_kind']})
    seed_messages(db, 'old-tui', {'role': 'assistant', 'content': 'done'})
    db.sessions.end('old-tui', 'tui_shutdown')


@pytest.mark.asyncio
async def test_resume_display_projection_matches_main(tmp_path, monkeypatch):
    db, native = await _native(tmp_path, monkeypatch)
    _seed(db)
    reply = await native.dispatch({'id': 1, 'method': 'session.resume',
                                   'params': {'session_id': 'old-tui', 'display_projection': True}})
    assert 'result' in reply, reply
    result = reply['result']
    shown = result['display_messages']
    # Main's projection, byte-for-byte, over the same stored rows.
    from tui_gateway import server
    raw = conversation(db, 'old-tui', ConversationRequest(include_row_ids=True))
    assert shown == server._history_to_messages(raw, profile_home=str(tmp_path))
    texts = json.dumps(shown)
    assert 'CONTEXT COMPACTION' not in texts and 'END OF CONTEXT SUMMARY' not in texts
    assert 'OUT-OF-BAND' not in texts
    steer = [m for m in shown if m.get('display_kind') == 'steer']
    assert [m['text'].strip() for m in steer] == ['focus on the numbers']
    tool = next(m for m in shown if m['role'] == 'tool')
    assert (tool['name'], tool['context']) == ('read_file', 'notes.txt')
    # The raw rows stay for rewind targeting (content + row_id).
    assert all('row_id' in m for m in result['messages'])
    assert result['message_count'] == len(result['messages'])


@pytest.mark.asyncio
async def test_resume_without_projection_is_unchanged(tmp_path, monkeypatch):
    db, native = await _native(tmp_path, monkeypatch)
    _seed(db)
    reply = await native.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 'old-tui'}})
    assert 'result' in reply, reply
    assert 'display_messages' not in reply['result']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('writer', ['human', 'wake', 'continuation'])
@pytest.mark.parametrize('joined', [True, False])
async def test_resume_names_the_request_a_retry_sends_again(tmp_path, monkeypatch, mode, writer, joined):
    """Only while ``records.message_origin`` is on. The rewind to it hands back the same text."""
    from session_rules import origin, turns
    db, native = await _native(tmp_path, monkeypatch)
    monkeypatch.setattr(native.authority.runner, '_evict_cached_agent', lambda route: None, raising=False)
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: mode)
    asked, head = 'card t_1 is done', f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}'
    row = {'role': 'user', 'content': asked, 'origin': writer}
    if joined:
        row = {'role': 'user', 'content': f'{head}\n\n{asked}', turns.COMPRESSED_SUMMARY_METADATA_KEY: True,
               'display_metadata': {'origin_spans': [['summary', None, len(head)], [writer, None, len(asked)]]}}
    answer = {'role': 'assistant', 'content': 'an answer'}
    seed_session(db, 'chat', 'tui', model='fake-model')
    ids = seed_messages(db, 'chat', {'role': 'user', 'content': 'old ask', 'origin': 'human'}, answer, row, answer)
    db.sessions.end('chat', 'tui_shutdown')
    params = {'session_id': 'chat', 'display_projection': True}
    result = (await native.dispatch({'id': 1, 'method': 'session.resume', 'params': params}))['result']
    if mode != 'on':
        assert 'retry_target' not in result
        return
    assert result['retry_target'] == {'row_id': ids[2], 'content': asked}
    omitted = (await native.dispatch({'id': 3, 'method': 'session.resume',
                                      'params': {**params, 'omit_messages': True}}))['result']
    assert 'retry_target' not in omitted
    rewound = (await native.dispatch({'id': 2, 'method': 'session.mutate', 'params': {
        'session_id': result['session_id'], 'request_id': 'r', 'expected_revision': result['revision'],
        'expected_generation': result['execution_generation'], 'operation': 'rewind',
        'payload': {'target_message_id': ids[2]}}}))['result']
    assert rewound['target_message']['content'] == asked


async def _retried(tmp_path, monkeypatch, mode, *rows):
    """Resume a chat of *rows* and rewind to its last user row: ``(retry_target or its absence, receipt, kept texts)``."""
    from session_rules import origin
    db, native = await _native(tmp_path, monkeypatch)
    monkeypatch.setattr(native.authority.runner, '_evict_cached_agent', lambda route: None, raising=False)
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: mode)
    seed_session(db, 'chat', 'tui', model='fake-model')
    ids = seed_messages(db, 'chat', {'role': 'user', 'content': 'old ask', 'origin': 'human'}, ANSWER, *rows)
    db.sessions.end('chat', 'tui_shutdown')
    params = {'session_id': 'chat', 'display_projection': True}
    result = (await native.dispatch({'id': 1, 'method': 'session.resume', 'params': params}))['result']
    rewound = (await native.dispatch({'id': 2, 'method': 'session.mutate', 'params': {
        'session_id': result['session_id'], 'request_id': 'r', 'expected_revision': result['revision'],
        'expected_generation': result['execution_generation'], 'operation': 'rewind',
        'payload': {'target_message_id': ids[2]}}}))['result']
    target = result.get('retry_target', 'absent')
    kept = [m['content'] for m in conversation(db, 'chat', ConversationRequest(include_row_ids=True))]
    return target if target == 'absent' else target['content'], rewound['target_message']['content'], kept


ANSWER, WAKE = {'role': 'assistant', 'content': 'an answer'}, 'card t_1 is done'


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['internal_notification', 'process_complete'])
@pytest.mark.parametrize('joined', [True, False])
async def test_a_retry_sends_a_wake_stored_with_its_display_kind(tmp_path, monkeypatch, kind, joined):
    """Every wake a gateway stores has one. The rewind keeps the summary a compaction joined to it."""
    from session_rules import turns
    head = f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}'
    row = {'role': 'user', 'content': WAKE, 'origin': 'wake', 'display_kind': kind}
    if joined:
        row.update(content=f'{head}\n\n{WAKE}', **{turns.COMPRESSED_SUMMARY_METADATA_KEY: True},
                   display_metadata={'origin_spans': [['summary', None, len(head)], ['wake', None, len(WAKE)]]})
    target, sent, kept = await _retried(tmp_path, monkeypatch, 'on', row, ANSWER)
    assert target == sent == WAKE
    assert kept == ['old ask', 'an answer', *([head] if joined else [])]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('writer', ['human', 'wake', None])
@pytest.mark.parametrize('joined', [True, False])
async def test_a_retry_leaves_out_the_compressors_words_in_front_of_a_restated_request(
        tmp_path, monkeypatch, mode, writer, joined):
    """Written by the compressor itself. Switched off, the receipt is what it was."""
    from agent.message_metadata import mark_inflight_restatement
    from agent.session_persistence import record_restatement
    from session_rules import turns
    frame = turns._INFLIGHT_TASK_REPLAY_HEADER + '\n'
    head = f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}'
    asked = {'role': 'user', 'content': '  indented\nask', **({'origin': writer} if writer else {})}
    if joined:
        from session_rules.origin import Part
        row = {'role': 'user', 'content': f"{head}\n\n{frame}{asked['content']}", turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
        record_restatement(row, asked, frame, asked['content'], [Part('summary', None, head)])
    else:
        row = {**asked, 'content': frame + asked['content']}
        record_restatement(row, asked, frame, asked['content'], [])
        mark_inflight_restatement(row)
    target, sent, _kept = await _retried(tmp_path, monkeypatch, mode, row, ANSWER)
    if mode == 'on':
        assert target == sent == asked['content']
    else:
        assert target == 'absent' and sent == frame + asked['content']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,times,quoted,replayed', [
    *((mode, times, 0, False) for mode in ('off', 'shadow', 'on') for times in (1, 2, 3)),
    ('off', 1, 1, False), ('shadow', 1, 1, False), ('on', 1, 1, False), ('on', 3, 2, True)])
async def test_a_retry_leaves_out_every_line_the_compressor_put_before_a_request_with_an_image(
        tmp_path, monkeypatch, mode, times, quoted, replayed):
    """Restated by the compressor's own step, which puts its line before the parts again each time. The same line sent
    by the person stays, also when a restart reads the row back between two compactions (*replayed*)."""
    from agent.message_metadata import replay_metadata_fields
    from agent.context_compressor import ContextCompressor
    from session_rules import turns
    frame = {'type': 'text', 'text': turns._INFLIGHT_TASK_REPLAY_HEADER + '\n'}
    asked = [*[frame] * quoted, {'type': 'text', 'text': 'what is this?'},
             {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}]
    compressor = ContextCompressor(model='fake-model', config_context_length=100_000, quiet_mode=True)
    summary = {'role': 'user', 'content': f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}',
               turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
    row = {'role': 'user', 'content': asked, 'origin': 'human'}
    for _ in range(times):
        row = compressor._reappend_inflight_user_task([dict(summary), ANSWER], row)[-1]
        if replayed:
            row = {'role': 'user', 'content': row['content'], 'origin': 'human', **replay_metadata_fields(row)}
    assert row['content'] == [frame] * times + asked
    target, sent, _kept = await _retried(tmp_path, monkeypatch, mode, row, ANSWER)
    if mode == 'on':
        assert target == sent == asked
    else:
        assert target == 'absent' and sent == row['content']


@pytest.mark.asyncio
async def test_a_retry_of_a_request_restated_before_its_lines_were_counted_leaves_out_all_of_them(tmp_path, monkeypatch):
    """Nothing in such a row tells the person's line from the compressor's, and a further compaction does not guess."""
    from agent.context_compressor import ContextCompressor
    from session_rules import retry, turns
    frame = {'type': 'text', 'text': turns._INFLIGHT_TASK_REPLAY_HEADER + '\n'}
    asked = [{'type': 'text', 'text': 'what is this?'}]
    row = {'role': 'user', 'content': [frame, frame, *asked], 'origin': 'human',
           'display_metadata': {turns.INFLIGHT_TASK_RESTATEMENT: True}}
    summary = {'role': 'user', 'content': f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}',
               turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
    compressor = ContextCompressor(model='fake-model', config_context_length=100_000, quiet_mode=True)
    again = compressor._reappend_inflight_user_task([summary, ANSWER], row)[-1]
    assert again['content'] == [frame, *row['content']] and retry.OWN_FRAMES not in again['display_metadata']
    target, sent, _kept = await _retried(tmp_path, monkeypatch, 'on', again, ANSWER)
    assert target == sent == asked


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('times', [0, 1, 3])
async def test_a_retry_keeps_the_compressors_line_a_person_pasted_into_a_text(tmp_path, monkeypatch, mode, times):
    """With the switch off the compressor cuts it out of the request, and a retry sends what is stored."""
    from agent.context_compressor import ContextCompressor
    from session_rules import origin, turns
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: mode)
    line = turns._INFLIGHT_TASK_REPLAY_HEADER
    asked = f'{line}\nwhat does this line mean?'
    compressor = ContextCompressor(model='fake-model', config_context_length=100_000, quiet_mode=True)
    summary = {'role': 'user', 'content': f'{turns.SUMMARY_PREFIX}\nwork\n\n{turns._SUMMARY_END_MARKER}',
               turns.COMPRESSED_SUMMARY_METADATA_KEY: True}
    row = {'role': 'user', 'content': asked, 'origin': 'human'}
    for _ in range(times):
        row = compressor._reappend_inflight_user_task([dict(summary), ANSWER], row)[-1]
    target, sent, _kept = await _retried(tmp_path, monkeypatch, mode, row, ANSWER)
    if mode == 'on':
        assert target == sent == asked
    else:
        assert target == 'absent' and sent == row['content'] == asked


@pytest.mark.parametrize('later', [
    {'content': 'a note no turn ran for', 'display_kind': 'internal_notification'},
    {'content': 'handed to the running turn', 'origin': 'wake', 'display_kind': 'gateway_notice'}])
def test_a_notice_that_opened_no_turn_is_not_the_request(monkeypatch, later):
    from gateway.session_controls import retry_target
    from session_rules import origin
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: 'on')
    rows = [{'role': 'user', 'content': 'the ask', 'origin': 'human', 'row_id': 1}, {**ANSWER, 'row_id': 2},
            {'role': 'user', 'row_id': 3, **later}]
    assert retry_target(rows) == {'retry_target': {'row_id': 1, 'content': 'the ask'}}


@pytest.mark.parametrize('rows', [
    [], [{'role': 'assistant', 'content': 'hi', 'row_id': 1}],
    [{'role': 'user', 'content': 'old ask', 'origin': 'human', 'row_id': 1, 'archived': True}]])
def test_resume_names_no_request_when_there_is_none_to_retry(monkeypatch, rows):
    from gateway.session_controls import retry_target
    from session_rules import origin
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: 'on')
    assert retry_target(rows) == {'retry_target': None}
