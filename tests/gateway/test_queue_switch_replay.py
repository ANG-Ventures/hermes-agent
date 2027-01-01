"""The switch gate must catch both a changed claim order and a lost continuation."""
import pytest

from evals.gateway_queue_switch import replay


def test_day(capsys):
    def line(second, mid, path, disposition='queued'):
        return (f'2026-12-24 01:00:{second:02},000 INFO inbox_disposition disposition={disposition} '
                f'session=private platform=telegram msg_id={mid} depth=- path={path} secret-body')

    day = replay.read_day([line(1, '1', 'turn_start', 'became-next-turn'),
                           line(2, '2', 'fifo'), line(3, '3', 'fifo'),
                           line(4, '2', 'followup', 'became-next-turn')], '2026-12-24')
    left, right = replay.compare(day)
    assert left['turns'] == right['turns'] == [['1'], ['2'], ['3']]
    assert left['verbs'] and left['verbs'] == right['verbs']
    assert not replay.differences(left, right)
    right['turns'].reverse()
    assert replay.differences(left, right) == {'1': {'turns'}, '3': {'turns'}}
    assert 'secret-body' not in capsys.readouterr().out


def test_a_late_turn_start_line_is_a_tick_when_it_was_logged():
    def line(second, mid, path, disposition, ago=''):
        return (f'2026-12-24 01:00:{second:02},000 INFO inbox_disposition disposition={disposition} '
                f'session=private platform=telegram msg_id={mid} depth=- path={path}{ago}')

    day = replay.read_day([line(3, 'A', 'turn_start', 'became-next-turn', ' entered_ago_s=2.0'),
                           line(4, 'B', 'fifo', 'queued'), line(6, 'C', 'fifo', 'queued'),
                           line(9, 'B', 'turn_start', 'became-next-turn', ' entered_ago_s=4.0')], '2026-12-24')
    assert [(at[-2:], mid, action) for at, _, mid, action in day] == [
        ('01', 'A', 'start'), ('04', 'B', 'busy'), ('06', 'C', 'busy'), ('09', 'B', 'advance')]


def test_the_order_of_steers_is_compared():
    day = [[f'2026-12-24T01:00:0{i}', '1', str(i), action]
           for i, action in enumerate(('start', 'steer', 'steer'))]
    left, right = replay.compare(day)
    assert [row[2] for row in left['steers']] == [row[2] for row in right['steers']] == ['1', '2']
    assert not replay.differences(left, right)
    right['steers'].reverse()
    assert replay.differences(left, right) == {'1': {'steers'}, '2': {'steers'}}


@pytest.mark.platforms('posix')
def test_a_temp_folder_behind_a_symlink_is_accepted(tmp_path, monkeypatch):
    """As on a Mac, where the temp folder is under /var, a link to /private/var."""
    (tmp_path / 'real').mkdir()
    (tmp_path / 'link').symlink_to(tmp_path / 'real')
    monkeypatch.setattr(replay.tempfile, 'tempdir', str(tmp_path / 'link'))
    left, right = replay.compare([['2026-12-24T01:00:00', '1', '1', 'start']])
    assert left['turns'] == right['turns'] == [['1']]


def test_steer_waits_for_older_queue_entry():
    day = [[f'2026-12-24T01:00:0{i}', '1', str(i), action]
           for i, action in enumerate(('start', 'busy', 'steer'))]
    left, right = replay.compare(day)
    assert left['held'] == right['held'] == [['1', 1, '2', 'held']]
    assert left['turns'] == right['turns'] == [['0'], ['1'], ['2']]


@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason='three gateway processes, one after another, on a loaded host')
@pytest.mark.parametrize('phase, blocked', replay.HELLO_BOOTS)
def test_a_cut_fresh_turn_still_releases_the_stopped_messages(tmp_path, phase, blocked):
    replay.hello_cut(tmp_path, phase, blocked)


@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason='six gateway processes, one after another, on a loaded host')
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
