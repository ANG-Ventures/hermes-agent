"""``records.turn_facts``: a turn that ends early keeps why it was stopped (ontology G1-14)."""
import asyncio
import json
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway import lifecycle_ledger
from gateway.fork_ext import unclean_restart_notice
from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket
from tests.gateway.restart_test_helpers import make_restart_runner
from tests.gateway.test_prompt_queued_controls import Agent, interactive
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
from tests.gateway.test_turn_facts_live import _rows, _switch
from tests.waiting import async_wait_until


class Running:
    """One claimed turn whose agent runs until ``release``, on a runner whose drain runs out at once."""

    def __init__(self, tmp_path, monkeypatch, switch='on'):
        from gateway import session_finite
        self.home, self.release, self.agent = tmp_path, asyncio.Event(), Agent()
        self.db, self.authority = _authority(tmp_path, monkeypatch)
        interactive(self.authority.persistence)
        _switch(tmp_path, switch)
        self.runner, adapter = make_restart_runner()
        adapter.disconnect = AsyncMock()
        self.runner._restart_drain_timeout = 0.05
        self.runner.session_authority = self.authority
        self.authority.runner = self.runner
        self.agent.interrupt = MagicMock()
        claimed = asyncio.Event()

        async def execute(authority, ref, row):
            from gateway.session_ingress import executing_session
            token = executing_session.set(authority.sessions['s'])
            authority.adopt_agent('s', row['generation'], self.agent)
            claimed.set()
            try:
                await self.body()
            finally:
                executing_session.reset(token)
            return 'done'
        monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
        self.claimed = claimed

    async def body(self):
        await asyncio.wait_for(self.release.wait(), 30)

    async def start(self):
        await _submit(self.authority, 'turn')
        await asyncio.wait_for(self.claimed.wait(), 10)
        self.runner._running_agents['route'] = self.agent
        return self.authority._handle(REF).execution_generation

    def stopped(self):
        return [(row['stop_cause'], row['restart_id']) for row in _rows(self.home, 'turn_facts')]

    async def noted(self):
        await async_wait_until(lambda: self.stopped()[0][0], what='the stop cause')
        return self.stopped()

    async def drain(self):
        """The part of a shutdown that cuts what is still running."""
        from gateway.run_shutdown import GatewayShutdownMixin
        ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
        ctx.started_at = time.monotonic()
        _snapshot, ctx.timed_out = await self.runner._drain_active_agents(0.05)
        assert ctx.timed_out
        started = time.monotonic()
        with patch('gateway.status.publish_runtime_status'):
            await self.runner._stop_interrupt_remaining_work(ctx)
        return time.monotonic() - started

    async def end(self):
        self.runner._running_agents.clear()
        self.release.set()
        await asyncio.wait_for(self.authority.sessions['s'].task, 30)


@pytest.fixture(autouse=True)
def no_teardown_sweep(monkeypatch):
    """The sweep of tool processes, browsers and cron jobs reaches past this test."""
    from gateway.run import GatewayRunner
    monkeypatch.setattr(GatewayRunner, '_stop_kill_tool_subprocesses_off_loop', AsyncMock(return_value=[]))


def _asked_restart(home, monkeypatch, token):
    monkeypatch.setenv('HERMES_HOME', str(home))
    lifecycle_ledger.record_startup(home)
    assert unclean_restart_notice.record_in_band_restart('slash', home=home, restart_id=token)


@pytest.mark.asyncio
async def test_a_drain_that_runs_out_stores_restart_and_its_id(tmp_path, monkeypatch):
    turn = Running(tmp_path, monkeypatch)
    _asked_restart(tmp_path, monkeypatch, 'restart-1')
    with turn.db:
        await turn.start()
        await turn.drain()
        assert await turn.noted() == [('restart', 'restart-1')]
        await turn.end()
    assert turn.stopped() == [('restart', 'restart-1')]


@pytest.mark.asyncio
async def test_a_turn_that_ends_while_the_routes_are_marked_was_not_cut(tmp_path, monkeypatch):
    from gateway.run import GatewayRunner
    turn = Running(tmp_path, monkeypatch)
    stored = []
    monkeypatch.setattr('gateway.run_runtime._store_stops', lambda _authority, turns, cause, *_: stored.append((turns, cause)))

    async def ends_meanwhile(_runner, *_args, **_kwargs):
        await turn.end()
        return []
    with turn.db:
        await turn.start()
        monkeypatch.setattr(GatewayRunner, '_mark_running_sessions_resume_pending', ends_meanwhile)
        await turn.drain()
    assert not stored


@pytest.mark.asyncio
async def test_a_stop_before_the_drain_runs_out_stays_the_persons(tmp_path, monkeypatch):
    turn = Running(tmp_path, monkeypatch)
    _asked_restart(tmp_path, monkeypatch, 'restart-1')
    with turn.db:
        await turn.authority.interrupt(ACTOR, REF, await turn.start())
        await turn.drain()
        await turn.noted()
        await turn.end()
    assert turn.stopped() == [('user_stop', None)]


@pytest.mark.asyncio
@pytest.mark.parametrize('watchdog_first', [False, True])
async def test_an_idle_cut_stores_timeout(tmp_path, monkeypatch, watchdog_first):
    """The poll cuts the turn, or the watchdog thread already did and the agent came back interrupted."""
    from gateway.turn_context import TurnContext
    turn = Running(tmp_path, monkeypatch)
    results = []

    async def cut():
        done = asyncio.get_running_loop().create_future()
        done.set_result({'interrupted': True})
        fired = threading.Event()
        fired.set()
        worker = SimpleNamespace(agent_timeout=60, timeout_fired=fired,
                                 executor_task=done if watchdog_first else asyncio.get_running_loop().create_future())
        context = TurnContext(session_key='route')
        context.agent_holder[0] = turn.agent
        with patch('gateway.run_turn.asyncio.wait', AsyncMock(return_value=({done} if watchdog_first else set(), set()))):
            results.append(await turn.runner._run_agent_await_turn_worker(worker, context, asyncio.Event(), None))
        assert await turn.noted() == [('timeout', None)]
    turn.body = cut
    with turn.db:
        await turn.start()
        await turn.end()
    assert results and turn.stopped() == [('timeout', None)]


@pytest.mark.asyncio
async def test_a_turn_cut_before_its_agent_is_built_stores_timeout(tmp_path, monkeypatch):
    from gateway.run_turn_setup_guard import PreagentSetupTimeout, preagent_setup_guard
    turn = Running(tmp_path, monkeypatch)
    monkeypatch.setenv('HERMES_AGENT_TIMEOUT', '0.05')

    async def setup():
        with pytest.raises(PreagentSetupTimeout):
            async with preagent_setup_guard(turn.runner, 'route'):
                await asyncio.sleep(30)
    turn.body = setup
    with turn.db:
        await turn.start()
        await turn.end()
    assert turn.stopped() == [('timeout', None)]


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['refuses', 'hangs'])
async def test_a_store_that_does_not_take_the_write_does_not_delay_the_exit(tmp_path, monkeypatch, caplog, fault):
    turn = Running(tmp_path, monkeypatch)
    asked, answer = threading.Event(), threading.Event()

    def write(**_kwargs):
        asked.set()
        if fault == 'hangs':
            answer.wait(60)
        raise OSError('database is locked')
    monkeypatch.setattr(type(turn.authority.persistence.turn_facts), 'stop_running', lambda self, **kw: write(**kw))
    turn.agent.interrupt.side_effect = lambda *a, **k: turn.runner._running_agents.clear()
    turn.runner._signal_interrupt_grace_timeout = 0
    try:
        with turn.db:
            await turn.start()
            # The turn unwinds as its agent is interrupted; only the store is still busy.
            monkeypatch.setattr('gateway.run_shutdown.managed_turn_count', lambda _runner: 0)
            took = await turn.drain()
            assert await asyncio.to_thread(asked.wait, 10)
            assert turn.agent.interrupt.called and took < 10
            if fault == 'refuses':
                await async_wait_until(lambda: 'not stored' in caplog.text, what='the refused write in the log')
            await turn.end()
        assert turn.stopped() == [(None, None)]
    finally:
        answer.set()


@pytest.mark.asyncio
async def test_a_turn_that_ends_at_once_still_keeps_its_cause(tmp_path, monkeypatch):
    """The idle cut's turn ends right after its note: the cause is written before the end, however slow its thread is."""
    turn = Running(tmp_path, monkeypatch)
    facts = type(turn.authority.persistence.turn_facts)
    write = facts.stop_running

    def slow(self, **kwargs):
        time.sleep(0.5)
        return write(self, **kwargs)
    monkeypatch.setattr(facts, 'stop_running', slow)
    with turn.db:
        await turn.authority.interrupt(ACTOR, REF, await turn.start())
        await turn.end()
    assert turn.stopped() == [('user_stop', None)]


@pytest.mark.asyncio
async def test_a_stop_goes_out_when_no_thread_can_start(tmp_path, monkeypatch):
    turn = Running(tmp_path, monkeypatch)
    with turn.db:
        generation = await turn.start()
        with monkeypatch.context() as patched:
            patched.setattr('agent.memory_provider.spawn_context_thread', MagicMock(side_effect=RuntimeError('no thread')))
            await turn.authority.interrupt(ACTOR, REF, generation)
        assert turn.agent.interrupt.called
        await turn.end()


@pytest.mark.asyncio
async def test_with_the_switch_off_nothing_is_written(tmp_path, monkeypatch):
    turn = Running(tmp_path, monkeypatch, switch='off')
    monkeypatch.setattr(type(turn.authority.persistence.turn_facts), 'stop_running',
                        MagicMock(side_effect=AssertionError('written with the switch off')))
    failures = []
    monkeypatch.setattr('gateway.run_runtime.logger.warning', lambda *a, **k: failures.append(a))
    with turn.db:
        await turn.authority.interrupt(ACTOR, REF, await turn.start())
        await async_wait_until(lambda: not any(t.name == 'turn-stop-cause' for t in threading.enumerate()),
                               what='the writer thread to end')
        await turn.end()
    assert turn.stopped() == [] and not failures


async def _by_command(turn, _execution):
    await turn.runner._hm_stop_owner_turn('route')


async def _by_command_from_a_sibling_key(turn, _execution):
    """/stop reaches a run under another key of the chat without asking that run's authority."""
    from gateway.run import GatewayRunner
    from tests.gateway.restart_test_helpers import make_restart_source
    runner, event = turn.runner, MagicMock(source=make_restart_source(), _relay_arrival=None)
    runner._running_agents = {}
    runner.session_store.get_or_create_session.return_value = SimpleNamespace(session_key='own', session_id='own')
    runner._chat_scoped_run_keys = lambda _source, runs: list(runs)
    runner._sibling_thread_run_keys = lambda _source, runs: list(runs)
    runner._authorize_source_prepared = AsyncMock(return_value=True)
    runner._interrupt_and_clear_session = AsyncMock()
    runner._hm_stop_owner_turn = AsyncMock()

    def find(_source, _key):
        runner._running_agents['route'] = turn.agent
        return {'route': turn.agent}
    runner._same_chat_runs = find
    await GatewayRunner._handle_stop_command(runner, event)
    assert [call.args[0] for call in runner._interrupt_and_clear_session.await_args_list] == ['route']


async def _by_new(turn, _execution):
    runner = turn.runner
    runner._session_key_for_source = lambda _source: 'route'
    runner._invalidate_session_run_generation = MagicMock(side_effect=InterruptedError)
    with pytest.raises(InterruptedError):  # past the Stop; the reset itself is not under test
        await runner._reset_session_command(MagicMock(_relay_arrival=None))


async def _by_client_input(turn, execution):
    from gateway.session_busy_controls import accept_person_input
    request = SimpleNamespace(ref=REF, interrupt_admission_id=execution['admission_id'])
    await accept_person_input(turn.authority, ACTOR, request, stops=0, kept=True)


async def _by_chat_message(turn, _execution):
    from tests.gateway.test_telegram_fifo_grace import _busy_telegram_turn
    chat, event, source, key = _busy_telegram_turn()
    chat.session_authority, turn.authority.sessions['s'].route = turn.authority, key
    chat._retry_authority_refusal = lambda _source: None
    chat._resolve_busy_steer_or_redirect = AsyncMock(return_value=SimpleNamespace(
        steered=False, redirected=False, effective_mode='interrupt'))
    with patch('gateway.run_inbound.time.time', return_value=105.0):
        assert await chat._hm_busy_preempt(event, source, key) is False


@pytest.mark.asyncio
async def test_a_takeover_is_not_noted_on_the_turn_that_came_after(tmp_path, monkeypatch):
    """The turn the message meant to end is over once the FIFO answered; the chat now runs the next one."""
    from tests.gateway.test_telegram_fifo_grace import _busy_telegram_turn
    turn = Running(tmp_path, monkeypatch)
    chat, event, source, key = _busy_telegram_turn()
    chat._resolve_busy_steer_or_redirect = AsyncMock(return_value=SimpleNamespace(
        steered=False, redirected=False, effective_mode='interrupt'))

    def next_turn_starts(_source):
        chat._peek_session_state(key).turn.agent = turn.agent
    chat._retry_authority_refusal = next_turn_starts
    with turn.db:
        await turn.start()
        chat.session_authority, turn.authority.sessions['s'].route = turn.authority, key
        with patch('gateway.run_inbound.time.time', return_value=105.0):
            assert await chat._hm_busy_preempt(event, source, key) is False
        assert turn.authority.sessions['s'].stop_cause is None
        await turn.end()


async def _by_absence(turn, execution):
    turn.authority.client_gone_turns.add(execution['admission_id'])  # as ``_stop_client_gone`` does before its Stop
    await turn.authority.interrupt(ACTOR, REF, execution['execution_generation'])


@pytest.mark.asyncio
@pytest.mark.parametrize(('stop', 'cause'), [
    (_by_command, 'user_stop'), (_by_command_from_a_sibling_key, 'user_stop'), (_by_new, 'user_reset'),
    (_by_client_input, 'superseded'), (_by_chat_message, 'superseded'), (_by_absence, 'client_gone')])
async def test_each_way_to_stop_a_turn_stores_its_own_cause(tmp_path, monkeypatch, stop, cause):
    turn = Running(tmp_path, monkeypatch)
    turn.runner.session_store.peek_session_id = lambda _key: 's'
    with turn.db:
        await turn.start()
        await stop(turn, dict(turn.authority.sessions['s'].event_stream.execution))
        assert await turn.noted() == [(cause, None)]
        await turn.end()


@pytest.mark.asyncio
@pytest.mark.parametrize(('person', 'cause'), [(False, 'client_gone'), (True, 'user_stop')])
async def test_a_oneshot_whose_client_died_is_not_a_persons_stop(tmp_path, monkeypatch, person, cause):
    from gateway import session_finite
    from gateway.session_local import create_local_session
    from tests.gateway.test_local_session_orphan_end import _attach, _capture_timers, _owner, _viewer
    _capture_timers(monkeypatch)
    _switch(tmp_path, 'shadow')
    authority, _ = await _owner(tmp_path, monkeypatch)
    ref = create_local_session(authority, _viewer(authority).actor, {
        'request_id': 'run', 'source': 'oneshot', 'cwd': str(tmp_path), 'model': 'm', 'toolsets': []})
    viewer, _ = await _attach(authority, ref.session_id)
    agent, claimed, stopped = Agent(), asyncio.Event(), threading.Event()
    agent.interrupt = lambda *_args, **_kwargs: stopped.set()

    async def execute(authority, ref, row):
        authority.adopt_agent(ref.session_id, row['generation'], agent)
        claimed.set()
        assert await asyncio.to_thread(stopped.wait, 30)
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    authority.persistence.admissions.admit(
        epoch=authority.epoch, principal_id=authority.sessions[ref.session_id].source.user_id,
        session_id=ref.session_id, request_id='r1', payload={'text': 'long turn'})
    authority._schedule(ref)
    await asyncio.wait_for(claimed.wait(), 10)
    task = authority.sessions[ref.session_id].task
    if person:
        reply = await viewer.dispatch({'id': 2, 'method': 'session.interrupt', 'params': {
            'session_id': ref.session_id, 'execution_generation': authority._handle(ref).execution_generation}})
        assert 'result' in reply, reply
    await viewer.close()  # after a person's Stop too: the first cause stays
    await asyncio.wait_for(task, 30)
    assert [row['stop_cause'] for row in _rows(tmp_path, 'turn_facts')] == [cause]


async def _interrupt(turn, execution):
    await turn.authority.interrupt(ACTOR, REF, execution['execution_generation'])
    assert turn.agent.interrupt.called


async def _interrupt_a_worker(turn, execution):
    from gateway.session_managed_worker import interrupt_managed
    worker = SimpleNamespace(handed_off=False, control=MagicMock())
    turn.authority._managed_workers = {'s': worker}
    assert interrupt_managed(turn.authority, ACTOR, REF, execution['execution_generation'])
    turn.authority._managed_workers.clear()
    worker.control.assert_called_once_with({'type': 'stop'})


async def _interrupt_by_message(turn, execution):
    with patch('gateway.run.GatewayRunner._busy_interrupt_and_ack', AsyncMock()):
        await _by_chat_message(turn, execution)


async def _idle_cut(turn, _execution):
    from gateway.turn_context import TurnContext
    context = TurnContext(session_key='route')
    context.agent_holder[0] = turn.agent
    result = turn.runner._run_agent_timeout_result(SimpleNamespace(agent_timeout=60), context)
    assert result['failed'] and turn.agent.interrupt.called


async def _drain(turn, _execution):
    await turn.drain()
    assert turn.agent.interrupt.called


def _broken(*_args, **_kwargs):
    raise LookupError('broken note')


@pytest.mark.asyncio
@pytest.mark.parametrize(('stop', 'broken'), [
    (_interrupt, 'gateway.run_runtime._first_stop'), (_interrupt_a_worker, 'gateway.run_runtime._first_stop'),
    (_drain, 'gateway.run_runtime._first_stop'), (_interrupt_by_message, 'gateway.session_runtime_workers.executing_sessions'),
    (_by_command_from_a_sibling_key, 'gateway.session_runtime_workers.executing_sessions'),
    (_idle_cut, 'gateway.session_runtime_workers.executing_sessions')])
async def test_a_note_that_raises_never_holds_up_the_stop(tmp_path, monkeypatch, caplog, stop, broken):
    turn = Running(tmp_path, monkeypatch)
    turn.agent.interrupt.side_effect = lambda *a, **k: turn.runner._running_agents.clear()
    turn.runner._signal_interrupt_grace_timeout = 0
    monkeypatch.setattr('gateway.run_shutdown.managed_turn_count', lambda _runner: 0)
    with turn.db:
        await turn.start()
        with monkeypatch.context() as patched:
            patched.setattr(broken, _broken)
            await stop(turn, dict(turn.authority.sessions['s'].event_stream.execution))
        await turn.end()
    assert len([r for r in caplog.records if r.name == 'gateway.run_runtime' and r.exc_info]) == 1
    assert turn.stopped() == [(None, None)]


@pytest.mark.asyncio
async def test_a_worker_handed_to_the_next_gateway_is_not_cut(tmp_path, monkeypatch):
    from gateway.run_runtime import note_drain_stops
    turn = Running(tmp_path, monkeypatch)
    with turn.db:
        await turn.start()
        turn.authority._managed_workers = {'s': SimpleNamespace(detachable=True, stop=asyncio.Event())}
        note_drain_stops(turn.runner)
        assert turn.authority.sessions['s'].stop_cause is None
        turn.authority._managed_workers.clear()
        await turn.end()
    assert turn.stopped() == [(None, None)]


@pytest.mark.platforms('posix')
@pytest.mark.live_system_guard_bypass
@pytest.mark.slow_test(240, reason='boots a real gateway daemon twice')
def test_a_real_gateway_tells_a_stop_from_a_restart_and_a_crash(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.requests, peer.blocked, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False}, 'records': {'turn_facts': 'shadow'},
        'agent': {'restart_drain_timeout': 1}, 'model': {'provider': 'custom', 'default': 'local', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}}, 'platform_toolsets': {'cli': []}}))
    env = child_env() | dict(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
                             OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1')

    async def block(ws, name, sid=None):
        """A turn that is waiting for the model, in a new session."""
        if sid is None:
            sid = (await rpc(ws, 'session.create', request_id='new-' + name, source='cli', cwd=str(home), model='local',
                             provider='custom', base_url=url, api_key='loopback-only', toolsets=[],
                             ignore_rules=True))['result']['session_id']
        peer.blocked.clear()
        assert 'result' in await rpc(ws, 'prompt.submit', session_id=sid, submission_id=name, text='BLOCK_STARTED')
        assert await asyncio.to_thread(peer.blocked.wait, 60)
        return sid

    async def stop_then_restart(proc, desc):
        async with websocket(home, desc) as ws:
            sid = await block(ws, 'stopped')
            generation = _rows(home, 'turn_facts')[0]['generation']
            assert 'result' in await rpc(ws, 'session.interrupt', session_id=sid, execution_generation=generation)
            await async_wait_until(lambda: _rows(home, 'turn_facts')[0]['ended_at'], timeout=60, what='the stopped turn')
            await block(ws, 'restarted')
            ledger = unclean_restart_notice._restart_ledger_path(home)
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open('a') as rows:
                rows.write(json.dumps({'event': 'intent', 'token': 'planned-restart', 'pid_before': proc.pid,
                                       'epoch': time.time()}) + '\n')
            os.kill(proc.pid, signal.SIGTERM)
            await asyncio.to_thread(proc.wait, 60)

    async def crash(desc):
        async with websocket(home, desc) as ws:
            await block(ws, 'crashed')
    try:
        with daemon(root, home, env, barrier=False) as (proc, desc):
            asyncio.run(stop_then_restart(proc, desc))
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            asyncio.run(crash(desc))  # leaving ``daemon`` kills it
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()
    names = {row['admission_id']: row['request_id'] for row in _rows(home, 'session_admissions')}
    turns = {names[row['head_admission_id']]: row for row in _rows(home, 'turn_facts')}
    print(json.dumps({name: {key: row[key] for key in ('stop_cause', 'restart_id', 'ended_at')}
                      for name, row in turns.items()}, indent=1))
    assert (turns['stopped']['stop_cause'], turns['stopped']['restart_id']) == ('user_stop', None)
    assert (turns['restarted']['stop_cause'], turns['restarted']['restart_id']) == ('restart', 'planned-restart')
    assert (turns['crashed']['stop_cause'], turns['crashed']['ended_at']) == (None, None)
