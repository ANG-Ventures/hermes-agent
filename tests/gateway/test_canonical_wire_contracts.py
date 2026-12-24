"""Canonical RPC validation must not reuse the independently shipped serve wire."""
from types import SimpleNamespace

import pytest

from gateway.session_authority import LiveSession, SessionAuthority
from gateway.session_controls import AuthorityConnection
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tui_gateway.contracts.registry import CANONICAL_METHODS, METHODS, ContractViolation, validate_params


@pytest.mark.asyncio
async def test_canonical_resume_rejects_unknown_keys_and_validates_real_snapshot(tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    viewer = None
    try:
        seed_session(db, 's', 'test')
        epoch = db.runtime.begin_epoch(instance_id='test')
        authority = SessionAuthority(SimpleNamespace(), profile_id='test', instance_id='test', epoch=epoch,
                                     persistence=db)
        authority.sessions['s'] = LiveSession(None, 'route')
        viewer = AuthorityConnection(authority, object(), {'user_id': 'human'})
        refused = await viewer.dispatch({'id': 1, 'method': 'session.resume', 'params': {
            'session_id': 's', 'execution_generaton': 100}})
        assert refused['error']['data']['reason'] == 'invalid_params'
        malformed = await viewer.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': ['s']}})
        assert malformed['error']['data']['reason'] == 'invalid_params'
        assert viewer.subscriptions == {}
        result = await viewer.dispatch({'id': 2, 'method': 'session.resume', 'params': {'session_id': 's'}})
        snapshot = CANONICAL_METHODS['session.resume'].result.model_validate(result['result'])
        assert snapshot.subscription_id == viewer.subscriptions['s']
        assert snapshot.revision == 0 and snapshot.pending == []
        assert snapshot.info.desktop_protocol == 'hermes-gateway-v1'
    finally:
        if viewer is not None:
            await viewer.close()
        db.close()


def test_canonical_admission_and_creation_models_leave_legacy_wire_unchanged():
    canonical = CANONICAL_METHODS['prompt.submit']
    params = {'session_id': 's', 'input_id': 'input', 'text': 'hello', 'finite': True}
    assert validate_params(canonical, params)[1] is None
    assert validate_params(METHODS['prompt.submit'], params)[1] is not None
    legacy_edit = {'session_id': 's', 'text': 'edit', 'truncate_before_row_id': 3, 'confirm_truncate': True}
    assert validate_params(METHODS['prompt.submit'], legacy_edit)[1] is None
    assert validate_params(canonical, legacy_edit)[1] is not None
    assert 'execution_generation' in CANONICAL_METHODS['approval.respond'].params.model_fields
    assert 'execution_generation' not in METHODS['approval.respond'].params.model_fields
    assert CANONICAL_METHODS['session.create'].params.model_validate({'ignore_rules': True}).ignore_rules


@pytest.mark.asyncio
async def test_canonical_result_validation_catches_a_handler_contract_violation(tmp_path, monkeypatch):
    from tui_gateway.contracts import registry
    monkeypatch.setattr(registry, 'STRICT', True)
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        authority = SessionAuthority(SimpleNamespace(), profile_id='test', instance_id='test', persistence=db,
                                     epoch=db.runtime.begin_epoch(instance_id='test'))
        viewer = AuthorityConnection(authority, object(), {'user_id': 'human'})

        async def broken_ping(ref, params):
            return {'not_pong': True}

        monkeypatch.setattr(viewer, 'ping', broken_ping)
        with pytest.raises(ContractViolation, match='ping'):
            await viewer.dispatch({'id': 1, 'method': 'ping', 'params': {}})
    finally:
        db.close()


@pytest.mark.asyncio
async def test_resume_during_a_pending_telegram_approval_matches_the_contract(tmp_path, monkeypatch):
    """A client that attaches while a Telegram turn waits on a command approval gets the card's
    ``runs_on`` and ``boundary`` (approval/gate.py), and the snapshot is valid under its contract."""
    import asyncio

    from approval import gate
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import SessionSource
    from gateway.turn_context import TurnContext
    from tests.gateway.test_local_viewer_events_submit import _gateway_runner, _RecordingAgent
    from tests.gateway.test_surface_admission import _authority
    from tui_gateway.contracts import registry

    monkeypatch.setattr(registry, 'STRICT', False)  # compare the response itself, as production sends it
    monkeypatch.setenv('HERMES_GATEWAY_SESSION', '1')
    monkeypatch.setattr('approval.context._get_approval_mode', lambda: 'manual')
    asked, verdicts = asyncio.Event(), []

    class Chat:
        def pause_typing_for_chat(self, chat_id):
            pass

        async def send(self, chat_id, text, **kwargs):
            return SimpleNamespace(success=True, message_id='card')

    class CommandAgent(_RecordingAgent):
        def run_conversation(self, message, **kwargs):
            verdicts.append(gate.check_all_command_guards('chmod 777 build', 'local'))
            return super().run_conversation(message, **kwargs)

    async def answer(event):
        turn_runner = _gateway_runner()
        turn_runner.session_authorities, turn_runner.session_authority = None, authority
        ctx = TurnContext(
            source=SessionSource(platform=Platform.TELEGRAM, chat_id='c', user_id='u'), message=event.text, history=[],
            session_id='s', session_key='s', user_config={}, AIAgent=CommandAgent,
            resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
            _hooks_ref=SimpleNamespace(loaded_hooks=False), _loop_for_step=asyncio.get_running_loop(),
            _status_adapter_pinned=Chat(), _status_chat_id='c')
        await asyncio.to_thread(TurnRunner(turn_runner, ctx).run_sync)
        return 'ok'

    authority = await _authority(tmp_path, monkeypatch, answer)
    register = authority.register_approval

    def registered(*args, **kwargs):
        register(*args, **kwargs)
        loop.call_soon_threadsafe(asked.set)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(authority, 'register_approval', registered)
    first = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    second = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    try:
        await first.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        sent = await first.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': 'turn', 'text': 'open the build folder up'}})
        assert sent['result']['status'] == 'queued', sent
        await asyncio.wait_for(asked.wait(), 30)
        resumed = await second.dispatch({'id': 3, 'method': 'session.resume', 'params': {'session_id': 's'}})
        [prompt] = resumed['result']['prompts']
        approved = await second.dispatch({'id': 4, 'method': 'approval.respond', 'params': {
            'session_id': 's', 'execution_generation': prompt['execution_generation'],
            'prompt_id': prompt['prompt_id'], 'choice': 'once'}})
        assert approved['result']['status'] == 'resolved', approved
        await asyncio.wait_for(authority.sessions['s'].task, 30)
        assert verdicts[0]['approved'] is True, verdicts
        snapshot = CANONICAL_METHODS['session.resume'].result.model_validate(resumed['result'])
        assert snapshot.prompts[0].runs_on == 'local'
        assert snapshot.prompts[0].boundary.model_dump(exclude_none=True) == prompt['boundary']
    finally:
        gate.resolve_gateway_approval('s', 'deny', resolve_all=True)
        await first.close()
        await second.close()
        authority.persistence.close()
