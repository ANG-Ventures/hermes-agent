"""The switch gate must catch both a changed claim order and a lost continuation."""
import pytest

from evals.gateway_queue_switch import replay

# Recorded on G1-26 (15847ec9c972), where both queues gave the same replies.
_LIST = '/queue rm N · /queue rm all · /queue edit N <text> · /queue move A B · /queue clear · /queue run'
_FIRST = ["⏳ Queued: you're next after the running turn (started under a minute ago). Send it without /q to steer it in now.",
          'Queue (1 pending):\n1. item1x\n' + _LIST]
_SECOND = ['⏳ Queued after the running turn (started under a minute ago) (1 of your messages ahead). '
           'Send it without /q to steer it in now.', 'Queue (2 pending):\n1. item1x\n2. item2x\n' + _LIST]


def recorded(day, tmp_path, lane, ids, verbs, held):
    left = dict(lanes=[lane] * 3, turns=[[mid] for mid in ids], verbs=verbs, held=held, refused=[], steered=[])
    right = replay.child(tmp_path, 'day', day)
    assert right['sent'] == ['item0x', 'item1x', 'item2x']
    assert not replay.differences(left, right)
    return left, right

def test_day(capsys, tmp_path):
    def line(second, mid, path, disposition='queued'):
        return (f'2026-12-24 01:00:{second:02},000 INFO inbox_disposition disposition={disposition} '
                f'session=private platform=telegram msg_id={mid} depth=- path={path} secret-body')

    day = replay.read_day([line(1, '1', 'turn_start', 'became-next-turn'),
                           line(2, '2', 'fifo'), line(3, '3', 'fifo'),
                           line(4, '2', 'followup', 'became-next-turn')], '2026-12-24')
    left, right = recorded(day, tmp_path, '0', '123', [['2', _FIRST], ['3', _SECOND]], [])
    assert left['turns'] == right['turns'] == [['1'], ['2'], ['3']]
    assert left['verbs'] and left['verbs'] == right['verbs']
    assert not replay.differences(left, right)
    right['turns'].reverse()
    assert replay.differences(left, right) == {'1': {'turns'}, '3': {'turns'}}
    assert 'secret-body' not in capsys.readouterr().out


def test_steer_waits_for_older_queue_entry(tmp_path):
    day = [[f'2026-12-24T01:00:0{i}', '1', str(i), action]
           for i, action in enumerate(('start', 'busy', 'steer'))]
    left, right = recorded(day, tmp_path, '1', '012', [['1', _FIRST]], [['2', 'held']])
    assert left['held'] == right['held'] == [['2', 'held']]
    assert left['turns'] == right['turns'] == [['0'], ['1'], ['2']]


@pytest.mark.platforms('posix')
def test_restart(tmp_path):
    result, original = replay.drill(tmp_path)
    runs = result['runs']
    runs[1], runs[2] = runs[2], runs[1]
    with pytest.raises(AssertionError):
        replay.check_recovery(result, original)
    runs[1], runs[2] = runs[2], runs[1]
    runs[0][3] = None
    with pytest.raises(AssertionError):
        replay.check_recovery(result, original)
