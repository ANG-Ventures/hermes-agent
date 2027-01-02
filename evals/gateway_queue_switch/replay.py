"""Offline, text-free queue comparison. Run as python -m evals.gateway_queue_switch.replay."""
import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile


# Where a kill meets the fresh message that follows a Stop: in its turn, with its answer in the transcript but the
# turn not settled, settled with the send just begun, and with the answer out but the stopped messages not released yet.
# A truncated answer is delivered, but it did not complete the turn: the stopped messages stay held.
HELLO_CUTS = ('hello-turn', 'hello-answered', 'hello-truncated', 'hello-send', 'hello-release')
# Each with the boot after it: True blocks the resend of the answer past the recovery of the chat.
HELLO_BOOTS = tuple((cut, cut == 'hello-send') for cut in HELLO_CUTS) + (('hello-answered', True),)


def read_day(lines, day):
    """Arrival schedule, not an expected queue. A line for a message already seen that starts its turn is a clock
    tick at the time it was logged; only an arrival is dated back by ``entered_ago_s``."""
    records = []
    for line in lines:
        if not line.startswith(day + ' ') or 'inbox_disposition disposition=' not in line:
            continue
        fields = dict(re.findall(r'(\w+)=(\S+)', line.split('inbox_disposition ', 1)[1]))
        if fields['platform'] in ('local', 'webhook', 'api_server'):
            continue
        at = datetime.strptime(line[:23], '%Y-%m-%d %H:%M:%S,%f')
        records.append((at, float(fields.get('entered_ago_s', 0)), fields['session'], fields['msg_id'],
                        fields['disposition'], fields['path']))
    sessions, seen, day_events = {}, set(), []
    for at, ago, key, mid, disposition, path in sorted(records, key=lambda row: row[0]):
        chat = str(sessions.setdefault(key, len(sessions)))
        tick = disposition == 'became-next-turn'
        if mid != '-' and (chat, mid) in seen and not tick:
            continue
        if mid == '-':
            mid = f'anonymous-{len(day_events)}'
        action = 'start' if tick else 'busy'
        if tick and (chat, mid) in seen:
            action = 'advance'
        elif path in ('steer', 'steer_command', 'steer_behind_queued', 'steer_queued'):
            action = 'steer'
        seen.add((chat, mid))
        if action != 'advance':
            at -= timedelta(seconds=ago)
        day_events.append([at.isoformat(), chat, mid, action])
    return sorted(day_events, key=lambda row: datetime.fromisoformat(row[0]))


def child(home, phase, events=(), memory=False, platform='telegram'):
    config = f'records: {{turn_facts: "on"}}\ngateway: {{chat_queue_in_process: {str(memory).lower()}}}\ndisplay: {{busy_input_mode: steer}}\n'
    (home / 'config.yaml').write_text(config)
    (home / 'schedule').write_text(json.dumps(events))
    env = {'HOME': str(home), 'HERMES_HOME': str(home), 'PATH': os.environ['PATH'],
           'HERMES_DISABLE_LAZY_INSTALLS': '1', 'TELEGRAM_ALLOWED_USERS': 'fixture-user',
           'HERMES_GATEWAY_BUSY_ACK_ENABLED': 'false',  # compare commands, not unsolicited steer notices
           'PYTHONPATH': str(Path(__file__).resolve().parents[2])}
    run = subprocess.run([sys.executable, '-m', 'evals.gateway_queue_switch.replay', '--worker', phase, '--platform', platform],
                         env=env, cwd=home, stdin=subprocess.DEVNULL, stdout=None if phase == 'reconnect' else subprocess.DEVNULL, timeout=330)
    assert run.returncode == (-signal.SIGKILL if phase in ('cut', 'stop', 'send-cut', *HELLO_CUTS) else 0), (phase, run.returncode)
    print(phase, (home / 'pid').read_text(), 'exit', run.returncode, flush=True)
    if run.returncode == 0:
        return json.loads((home / 'result').read_text())


def compare(day):
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        return child(Path(a), 'day', day, True), child(Path(b), 'day', day)


def differences(left, right):
    def index(trace):
        values = defaultdict(list)
        positions = defaultdict(int)
        for lane, group in zip(trace['lanes'], trace['turns'], strict=True):
            for mid in group:
                values[mid, 'turns'].append((lane, positions[lane], group))
            positions[lane] += 1
        for field in ('verbs', 'held', 'refused', 'steered', 'steers'):
            # Each entry with its place in its chat and the turn it met there: the order is part of the result.
            places = defaultdict(int)
            for lane, turn, mid, value in trace[field]:
                values[mid, field].append((lane, turn, places[lane], value))
                places[lane] += 1
        return values
    a, b = index(left), index(right)
    diff = defaultdict(set)
    for mid, field in a.keys() | b.keys():
        if a[mid, field] != b[mid, field]:
            diff[mid].add(field)
    return dict(diff)


async def reconnect(chat, patch):
    from tests.gateway.test_chat_resend_order import failed
    from tests.gateway.test_chat_reply_order import _stored
    from tests.waiting import async_wait_until
    from gateway.config import Platform
    from gateway.obligation_resend import LINE_DEADLINE_SECONDS

    runner, wire = chat.runner, chat.adapter
    runner._running = wire._running = True
    send = wire.send
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def transport(chat_id, content, **kwargs):
        if content.endswith('old-X') and not blocked.is_set():
            blocked.set()
            await release.wait()
        return await send(chat_id, content, **kwargs)

    patch.setattr(wire, 'send', transport)
    for key in ('X', 'Y'):
        failed('old-' + key, key)
    await runner._redeliver_failed_obligations_for_platform(Platform.TELEGRAM)
    await asyncio.wait_for(blocked.wait(), 15)
    await async_wait_until(lambda: any(s.endswith('old-Y') for s in wire.sent), timeout=15)
    await chat.say('new-X', chat='X')
    await chat.say('new-Y', chat='Y')
    await async_wait_until(lambda: 'new-Y' in wire.replies and 'new-X' in chat.ran, timeout=15)
    assert 'new-X' not in wire.replies
    print('Y recovered and answered while X blocked', flush=True)
    await async_wait_until(lambda: 'resend timed out' in _stored('delivery_obligations', 'last_error'),
                           timeout=LINE_DEADLINE_SECONDS + 15, what='resend timeout', interval=0.5)
    assert 'failed' in _stored('delivery_obligations', 'state')
    release.set()
    await async_wait_until(lambda: any('Recovered reply' in s and s.endswith('old-X') for s in wire.sent),
                           timeout=140, what='marked retry', interval=0.5)
    print('timeout and marked retry', flush=True)


async def worker(home, phase, platform='telegram'):
    from pytest import MonkeyPatch
    from tests.gateway.test_chat_reply_order import HeldAdapter, _chat
    from tests.waiting import async_wait_until
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session_results import claimed_turn, execution_result
    from gateway.run_runtime import recover_profile_native_sessions
    from persistence.conversation.messages import NewMessage
    from gateway import inbox_log

    if home.resolve() != Path(os.environ['HERMES_HOME']).resolve() or not (home / 'schedule').is_file():
        raise RuntimeError('worker requires an isolated replay home')
    (home / 'pid').write_text(str(os.getpid()))
    patch = MonkeyPatch()
    chat = await _chat(patch, adapter=HeldAdapter(platform=Platform(platform)))
    runner, owner, adapter = chat.runner, chat.authority, chat.adapter
    if phase == 'send-cut':
        from tests.gateway.test_chat_reply_order import _sending, _another_chat_is_answered
        await _sending(chat, 'one', texts=('one',))
        await _another_chat_is_answered(chat)
        from tests.gateway.test_chat_reply_order import _ledger_states
        await async_wait_until(lambda: _ledger_states() == ['attempting', 'delivered'], timeout=15)
        os.kill(os.getpid(), signal.SIGKILL)
    if phase == 'send-back':
        runner._running = adapter._running = True
        from tests.gateway.test_chat_reply_order import _ledger_states
        before = _ledger_states()
        count = await runner._redeliver_pending_obligations()
        assert count == 1, (before, count, _ledger_states())
        assert await runner._redeliver_pending_obligations() == 0
        assert len(adapter.sent) == 1 and adapter.sent[0].endswith('reply to one') and not chat.ran
        (home / 'result').write_text('{}')
        return
    if phase == 'reconnect':
        await reconnect(chat, patch)
        (home / 'result').write_text('{}')
        return
    db = owner.persistence
    events = json.loads((home / 'schedule').read_text())
    ids = {f'item{i}x': row[2] for i, row in enumerate(events)}
    trace = dict(lanes=[], turns=[], verbs=[], held=[], refused=[], steered=[], steers=[], runs=[], sent=[])
    gates = {}

    def note(field, lane, mid, value):
        trace[field].append([lane, trace['lanes'].count(lane), mid, value])

    def disposition(kind, key, event, **kwargs):
        if event is not None and kind in ('held', 'refused', 'steered'):
            note(kind, event.source.chat_id, event.message_id, kind)
    patch.setattr(inbox_log, 'log_disposition', disposition)

    class Agent:
        def __init__(self, lane):
            self.lane = lane

        def steer(self, text, **kwargs):
            for token in re.findall(r'item\d+x', text):
                note('steers', self.lane, ids.get(token, token), 'reached the turn')
            return True

        def interrupt(self, *args, **kwargs):
            return True

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        runner._session_state(quick_key).turn.agent = Agent(source.chat_id)
        if phase == 'day':
            runner._session_state(quick_key).turn.started_ts = clock[0]
        trace['lanes'].append(source.chat_id)
        trace['turns'].append([ids.get(token, token) for token in re.findall(r'item\d+x', event.text)])
        if claimed_turn.get():
            fact = db.turn_facts.get(claimed_turn.get()[0])
            trace['runs'].append([event.text, fact.attempt, fact.turn_id, fact.resume_of])
            if phase in ('hello-turn', 'hello-answered', 'hello-truncated') and event.text == 'hello':
                db.messages.append(fact.session_id, NewMessage(role='user', content=event.text))
                if phase != 'hello-turn':
                    db.messages.append(fact.session_id, NewMessage(
                        role='assistant', content='reply to hello',
                        finish_reason='length' if phase == 'hello-truncated' else 'stop'))
                os.kill(os.getpid(), signal.SIGKILL)
            if phase in ('cut', 'stop'):
                db.messages.append(fact.session_id, NewMessage(role='user', content=event.text))
                (home / 'original').write_text(json.dumps([fact.session_id, fact.turn_id]))
        gate = asyncio.Event()
        if phase in ('day', 'cut', 'stop'):
            gates[source.chat_id] = gate
            await gate.wait()
        reply = 'reply to ' + event.text
        if execution_result.get() is not None:
            execution_result.get()['result'] = {'completed': True, 'final_response': reply, 'messages': []}
        if runner.chat_queue_in_process:
            # The fake replaces run_turn, including its recursive drain. Use its actual selector,
            # not the adapter's idle rescue (which cannot see the runner's overflow FIFO).
            while (following := runner._select_and_dequeue(quick_key, adapter, 0)) is not None:
                await adapter.send(source.chat_id, reply)
                reply = await turn(following, source, quick_key, run_generation)
        return reply
    runner._handle_message_with_agent = turn

    async def say(key, mid, text):
        source = adapter.build_source(chat_id=key, chat_type='dm', user_id='fixture-user')
        await asyncio.wait_for(adapter.handle_message(MessageEvent(text=text, source=source, message_id=mid)), 15)

    def done():
        return not adapter._active_sessions and not any(s.task and not s.task.done() for s in owner.sessions.values())

    async def settle(key):
        while True:
            if key in gates:
                gates.pop(key).set()
            await async_wait_until(lambda: key in gates or done(), timeout=20, what='queue drain')
            if key not in gates:
                return

    if phase == 'day':
        import time
        clock = [0.0]
        patch.setattr(time, 'time', lambda: clock[0])
        for key in dict.fromkeys(row[1] for row in events):
            previous = None
            for i, (at, lane, mid, action) in enumerate(events):
                if key != lane:
                    continue
                now = datetime.fromisoformat(at).timestamp()
                if previous is not None and now - previous > 1800:
                    await settle(key)
                previous = clock[0] = now
                if action == 'advance':
                    if key in gates:
                        gates.pop(key).set()
                        await async_wait_until(lambda: key in gates or done(),
                                               timeout=20, what='follow-up')
                    continue
                if action == 'start' or key not in gates:
                    await settle(key)
                    await say(key, mid, f'item{i}x')
                    await async_wait_until(lambda: key in gates, timeout=15, what='turn entry')
                else:
                    before = len(adapter.sent)
                    text = f'item{i}x' if action == 'steer' else f'/queue add item{i}x'
                    await say(key, mid, text)
                    if action != 'steer':
                        await async_wait_until(lambda: len(adapter.sent) > before, timeout=10, what='queue ack')
                        listed = len(adapter.sent)
                        await say(key, 'list-' + str(i), '/queue list')
                        await async_wait_until(lambda: len(adapter.sent) > listed, timeout=10, what='queue list')
                        note('verbs', key, mid, adapter.sent[before:])
            await settle(key)
    elif phase in ('cut', 'stop'):
        await say('42', 'first', 'first')
        await async_wait_until(lambda: '42' in gates, timeout=15)
        sid, _ = json.loads((home / 'original').read_text())
        for i in range(5):
            await say('42', str(i), f'/queue add item{i}x')
        await async_wait_until(lambda: sum(r.status == 'queued' for r in db.admissions.list(session_id=sid)) == 5)
        if phase == 'stop':
            await say('42', 'stop', '/stop')
            rows = db.admissions.list(session_id=sid, pending_only=False)
            print('stop: queued', sum(r.status == 'queued' for r in rows), 'cancelled',
                  sum(r.outcome == 'cancelled' for r in rows), 'held', len(db.admissions.queue_hold(session_id=sid)),
                  file=sys.stderr, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    elif phase == 'back':
        assert runner.chat_queue_in_process
        await say('42', 'back', 'back')
        await async_wait_until(lambda: 'back' in adapter.replies, timeout=15)
    else:
        sid, original = json.loads((home / 'original').read_text())
        # As boot does: the owed replies are claimed first, and recovery does not wait for a slow send of them.
        sent, going = asyncio.Event(), adapter.send
        if phase == 'recover-blocked':
            async def blocked(*args, **kwargs):
                await sent.wait()
                return await going(*args, **kwargs)
            patch.setattr(adapter, 'send', blocked)
            await runner._recover_unclean_sessions()  # ledgers an answer that only the transcript holds
        claimed = await runner._claim_pending_obligations()
        runner._queue_claimed_obligations(claimed)
        sweep = asyncio.create_task(runner._redeliver_claimed_obligations(claimed))

        async def idle():
            await recover_profile_native_sessions(runner, owner)
            await asyncio.gather(*(s.task for s in owner.sessions.values() if s.task))
        if phase == 'recover-blocked':
            await asyncio.wait({asyncio.create_task(idle())}, timeout=15)  # a held turn that started waits for the send
            assert claimed and not trace['lanes'] and len(db.admissions.queue_hold(session_id=sid)) == 5, trace
            sent.set()
            await sweep
            await async_wait_until(lambda: not db.admissions.list(session_id=sid), timeout=20, what='the five')
        await sweep
        await idle()
        trace['hold'] = sorted(db.admissions.queue_hold(session_id=sid))
        trace['pending'] = [r.request_id for r in db.admissions.list(session_id=sid)]
        trace['cause'] = db.turn_facts.get(original).stop_cause
        if phase in HELLO_CUTS:
            async def die(*args, **kwargs):
                os.kill(os.getpid(), signal.SIGKILL)
            if phase == 'hello-send':
                patch.setattr(adapter, 'send', die)
            elif phase == 'hello-release':
                patch.setattr('gateway.session_settlement_recovery.release_hold_of', die)
            await say('42', 'hello', 'hello')
            await asyncio.sleep(60)
        if phase == 'release':
            await say('42', 'hello', 'hello')
            await async_wait_until(lambda: len(adapter.replies) >= 6, timeout=20, what='hello and five held replies')
            assert not db.admissions.list(session_id=sid) and not db.admissions.queue_hold(session_id=sid)
    trace['sent'] = adapter.replies
    trace['resent'] = [text for text in adapter.sent if not text.startswith('reply to ')]
    (home / 'result').write_text(json.dumps(trace))
    runner.session_store.close_all_db_handles()


def check_recovery(result, original):
    expected = ['first'] + [f'item{i}x' for i in range(5)]
    assert result['sent'] == expected and not result['pending'], result
    assert [r[0] for r in result['runs']] == expected
    assert result['runs'][0][1::2] == [2, original]


def hello_cut(root, phase, blocked=False):
    """Five messages stopped, then a fresh one whose turn a kill cuts at *phase*: after one boot it is answered once
    and the five follow it, with no further message. *blocked*: that boot's resend of the answer is slow."""
    home = root / f'{phase}-{blocked}'
    home.mkdir()
    child(home, 'stop')
    child(home, phase)
    result = child(home, 'recover-blocked' if blocked else 'recover')
    five = [f'item{i}x' for i in range(5)]
    if phase == 'hello-truncated':
        assert not result['sent'] and len(result['resent']) == 1 and len(result['hold']) == 5, result
        return
    assert result['sent'] == (['hello'] if phase == 'hello-turn' else []) + five, result
    assert [text.endswith('reply to hello') for text in result['resent']] == [True] * (phase in ('hello-answered', 'hello-send')), result
    assert not result['pending'] and not result['hold'], result


def drill(root):
    for phase in ('cut', 'stop'):
        home = root / phase
        home.mkdir()
        child(home, phase)
        _, original = json.loads((home / 'original').read_text())
        result = child(home, 'recover')
        if phase == 'cut':
            check_recovery(result, original)
            recovered = result, original
            assert child(home, 'back', memory=True)['sent'] == ['back']
        else:
            assert not result['runs'] and not result['sent'] and result['cause'] == 'user_stop', result
            assert result['pending'] == result['hold'] == list('01234'), result
            released = child(home, 'release')
            assert released['sent'] == ['hello'] + [f'item{i}x' for i in range(5)], released
    return recovered


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('queue drills require assertions; run without -O')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    parser.add_argument('--platform', default='telegram', help=argparse.SUPPRESS)
    parser.add_argument('--drill', action='store_true')
    parser.add_argument('--transport', action='store_true')
    parser.add_argument('--day', type=lambda s: datetime.strptime(s, '%Y-%m-%d').date().isoformat())
    parser.add_argument('logs', nargs='*', type=Path)
    args = parser.parse_args()
    if args.worker:
        asyncio.run(worker(Path.cwd(), args.worker, args.platform))
    elif args.transport:
        for memory in (True, False):
            print('chat_queue_in_process', memory, flush=True)
            with tempfile.TemporaryDirectory() as tmp:
                child(Path(tmp), 'send-cut', memory=memory)
                child(Path(tmp), 'send-back', memory=memory)
            with tempfile.TemporaryDirectory() as tmp:
                child(Path(tmp), 'reconnect', memory=memory)
    elif args.drill:
        with tempfile.TemporaryDirectory() as tmp:
            drill(Path(tmp))
            for phase, blocked in HELLO_BOOTS:
                hello_cut(Path(tmp), phase, blocked)
        print('resume=1 queued=5 held=5 rollback=1, as expected after each cut:', *HELLO_CUTS)
    else:
        if not args.day or not args.logs:
            parser.error('provide --day YYYY-MM-DD and gateway log files')
        day = read_day((line for path in args.logs for line in path.read_text().splitlines()), args.day)
        if not day:
            parser.error('no native chat records')
        a, b = compare(day)
        delta = differences(a, b)
        for mid, fields in sorted(delta.items()):
            print('msg_id=', mid, *sorted(fields))
        print(args.day, 'events', len(day), 'ticks', sum(row[3] == 'advance' for row in day), *(
            f'{field} {len(a[field])} {len(b[field])}' for field in ('turns', 'steers', 'held', 'refused', 'verbs')),
              'differences', len(delta))
        sys.exit(bool(delta))