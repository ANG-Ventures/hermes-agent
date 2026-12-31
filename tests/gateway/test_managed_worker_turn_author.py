"""A managed worker's turn carries its author so memory providers attribute it like the owner path."""
import json
import os
from types import SimpleNamespace

import pytest


def _policy(tmp_path):
    from gateway.session_local import _bypass_policy
    return _bypass_policy({'cwd': str(tmp_path), 'model': 'safe-fixture', 'provider': 'custom',
                           'base_url': 'http://127.0.0.1:9/v1', 'ignore_user_config': True}, private_secrets={})


def test_bootstrap_frame_carries_the_admitted_author(tmp_path, monkeypatch):
    from gateway import session_managed_worker as smw
    from agent.managed_worker import validate_bootstrap

    monkeypatch.setattr('gateway.session_policy.launch_key', lambda authority, policy: None)
    live = SimpleNamespace(source=SimpleNamespace(user_id='u', chat_id='c'), route='route')
    authority = SimpleNamespace(sessions={'sid': live}, runner=None, profile_id=str(tmp_path))
    ref = SimpleNamespace(session_id='sid')
    scope = {'profile_id': str(tmp_path), 'session_id': 'sid', 'execution_id': 'x', 'generation': 1,
             'pid': os.getpid(), 'birth': 0, 'secret': 's', 'epoch': 1}
    author = {'id': 'bot-7', 'name': 'Seven', 'is_bot': True}
    row = {'payload': {'text': 'hi', 'local_automation_v1': {'turn_author': author}}}
    frame = smw._bootstrap(authority, ref, row, _policy(tmp_path), scope)
    assert frame['turn_author'] == author
    wire = json.loads(json.dumps(frame))
    assert validate_bootstrap(wire) is wire
    plain = smw._bootstrap(authority, ref, {'request_id': 'r', 'payload': {'text': 'hi'}}, _policy(tmp_path), scope)
    assert plain['turn_author'] is None
    assert validate_bootstrap(json.loads(json.dumps(plain)))['turn_author'] is None
    for bad in ('bot-7', {}, {'is_bot': True}):
        with pytest.raises(ValueError):
            validate_bootstrap({**wire, 'turn_author': bad})


def test_worker_turn_frames_the_quote_for_the_model_only():
    from gateway.session_display import display_turn_scope
    from gateway.session_kanban import run_worker_turns

    seen = []
    agent = SimpleNamespace(run_conversation=lambda text, **kw: seen.append((text, kw)) or {'final_response': 'ok'})
    reply = {'author': 'assistant', 'excerpt': 'earlier', 'message_id': 'a1'}
    with display_turn_scope('admission-1', {'reply_to': reply}):
        run_worker_turns(agent, {'policy': {'kanban_json': None}, 'text': 'why?', 'turn_author': None}, [])
    text, kw = seen[0]
    assert text.startswith('[Reply context]') and text.endswith('why?')
    assert kw['persist_user_message'] == 'why?'
    assert kw['persist_user_display_metadata'] == {'reply_to': reply}


def test_worker_turn_passes_the_author_to_run_conversation():
    from gateway.session_kanban import run_worker_turns

    seen = []
    agent = SimpleNamespace(run_conversation=lambda text, **kw: seen.append((text, kw)) or {'final_response': 'ok'})
    author = {'id': 'alice', 'name': 'alice', 'is_bot': True}
    run_worker_turns(agent, {'policy': {'kanban_json': None}, 'text': 'hello', 'turn_author': author}, [])
    run_worker_turns(agent, {'policy': {'kanban_json': None}, 'text': 'again', 'turn_author': None}, [])
    assert seen == [('hello', {'conversation_history': [], 'turn_author': author}),
                    ('again', {'conversation_history': []})]


def _stored_rows(tmp_path, monkeypatch, row, text=None):
    """The user row the child stores for *row*, through the real bootstrap frame and its checks."""
    from agent.managed_worker import validate_bootstrap
    from agent.turn_context import _stage_turn_user_message
    from gateway import session_managed_worker as smw
    from gateway.session_kanban import run_worker_turns

    monkeypatch.setattr('gateway.session_policy.launch_key', lambda authority, policy: None)
    live = SimpleNamespace(source=SimpleNamespace(user_id='u', chat_id='c'), route='route')
    authority = SimpleNamespace(sessions={'sid': live}, runner=None, profile_id=str(tmp_path))
    scope = {'profile_id': str(tmp_path), 'session_id': 'sid', 'execution_id': 'x', 'generation': 1,
             'pid': os.getpid(), 'birth': 0, 'secret': 's', 'epoch': 1}
    frame = smw._bootstrap(authority, SimpleNamespace(session_id='sid'), row, _policy(tmp_path), scope, text)
    frame = validate_bootstrap(json.loads(json.dumps(frame)))
    rows = []
    agent = SimpleNamespace(platform='cli')
    agent.run_conversation = lambda sent, **kw: rows.append(
        _stage_turn_user_message(agent, sent, None, None, None, None, None)[0]) or {'final_response': 'ok'}
    run_worker_turns(agent, frame, [])
    [stored] = rows
    return stored, frame


def _admitted(text='same', request_id='r', **payload):
    return {'request_id': request_id, 'admission_id': text, 'principal_id': 'ace', 'seq': 1, 'payload': {'text': text, **payload}}


def test_a_managed_turn_stores_who_wrote_it(tmp_path, monkeypatch):
    from gateway.session_queue_batch import compile_claim

    typed = _admitted()
    notice = _admitted('done', '["completion", 1]', local_automation_v1={'identity': 'job'})
    cases = [(typed, 'human'), (_admitted(finite=True), None), (notice, 'wake'),
             (_admitted(cli_turn_v1={'host_prompt': {'origin': 'continuation'}}), 'continuation'),
             (dict(typed, resumed_writer=('continuation',)), 'continuation')]
    assert [_stored_rows(tmp_path, monkeypatch, row)[0].get('origin') for row, _ in cases] == [o for _, o in cases]
    assert _stored_rows(tmp_path, monkeypatch, typed, 'same, with its file read in')[0]['origin'] == 'human'

    both = compile_claim(typed, [typed, notice])
    stored, frame = _stored_rows(tmp_path, monkeypatch, both)
    assert 'origin' not in stored
    assert [span[0] for span in stored['display_metadata']['origin_spans']] == ['context_note', 'human', 'context_note', 'wake']

    # An ``@`` reference's content is added behind the batch: it has no known writer, the parts before it keep theirs.
    read_in = both['payload']['text'] + '\n\n--- Attached Context ---\n\nnotes'
    stored, _ = _stored_rows(tmp_path, monkeypatch, both, read_in)
    assert stored['content'] == read_in
    assert [span[0] for span in stored['display_metadata']['origin_spans']] == [
        'context_note', 'human', 'context_note', 'wake', None]

    from gateway.session_kanban import run_worker_turns
    request = json.loads(frame['policy']['request_json'])
    request['turn_v1']['origin'] = 'boss'
    with pytest.raises(ValueError, match='invalid_managed_worker_bootstrap'):
        run_worker_turns(SimpleNamespace(), {**frame, 'policy': {**frame['policy'], 'request_json': json.dumps(request)}}, [])
