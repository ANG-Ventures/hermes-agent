"""A goal that only waits on its owner is not woken by the clock, and a status that finds no change makes the next
one come later (t_4a94f8cc)."""
import pytest

from hermes_cli.goals import manager as goals, status_due

H = 3600
ITEMS = "t_aa Pick the lamp; t_bb Press the key"
STATUS = "⊙ goal status\nWaiting on you: the lamp"


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    from pathlib import Path
    home = tmp_path / ".hermes"
    (home / "state").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(goals.time, "time", lambda: clock["t"])
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more to do", False, None, False))
    goals._DB_CACHE.clear()
    m = goals.GoalManager("sess")
    m.set("land the wave")
    m.set_report_minutes(60)
    m.clock, m.switch = clock, home / status_due.OFF_SWITCH
    yield m
    goals._DB_CACHE.clear()


def wakes(mgr, hours, *, reply="", unchanged=False):
    """Poll the idle scan once a minute; each wake's turn ends with ``reply``. -> [(hours in, prompt)]"""
    found, start = [], mgr.clock["t"]
    while mgr.clock["t"] < start + hours * H:
        mgr.clock["t"] += 60
        m = goals.GoalManager("sess")
        prompt = m.idle_wake_prompt()
        if prompt is None:
            continue
        found.append(((mgr.clock["t"] - start) / H, prompt))
        if prompt.startswith(status_due.GOAL_REPORT_PREFIX):
            if unchanged:
                m.note_report_read(False)
            m.note_status_turn(STATUS, True)
        else:
            m.evaluate_after_turn(reply)
    return found


def test_one_status_with_his_items_then_silence(mgr):
    mgr.wait_on_owner(ITEMS)
    found = wakes(mgr, 48)
    assert len(found) == 1 and found[0][0] < 0.1
    assert found[0][1].startswith(status_due.GOAL_REPORT_PREFIX) and ITEMS in found[0][1]
    assert goals.GoalManager("sess").is_waiting()


def test_a_status_in_the_parking_turn_is_that_one_status(mgr):
    mgr.wait_on_owner(ITEMS)
    decision = mgr.evaluate_after_turn(STATUS)
    assert not decision["should_continue"] and not decision["message"]
    assert wakes(mgr, 48) == []


def test_a_wake_that_sent_no_status_still_owes_it_one_interval_later(mgr):
    mgr.wait_on_owner(ITEMS)
    mgr.clock["t"] += 60
    assert ITEMS in mgr.idle_wake_prompt()
    mgr.note_status_turn("NO_REPLY", True)
    mgr.wait_on_owner(ITEMS)                               # that turn parked again: no wake a minute later
    found = wakes(mgr, 48)
    assert [round(at) for at, _ in found] == [1] and ITEMS in found[0][1]


def test_periodic_reports_off_still_gives_the_one_status(mgr):
    mgr.set_report_minutes(0)
    mgr.wait_on_owner(ITEMS)
    assert len(wakes(mgr, 48)) == 1


def test_the_same_list_owes_no_second_status_and_a_new_list_does(mgr):
    mgr.wait_on_owner(ITEMS)
    mgr.evaluate_after_turn(STATUS)
    mgr.wait_on_owner(ITEMS)
    assert wakes(mgr, 5) == []
    mgr = _again(mgr)
    mgr.wait_on_owner(ITEMS + "; t_cc Sign the form")
    assert len(wakes(mgr, 5)) == 1


def _again(old):
    m = goals.GoalManager("sess")
    m.clock, m.switch = old.clock, old.switch
    return m


def test_only_dated_steps_left_owes_no_status_and_wakes_at_the_date(mgr):
    mgr.wait_on_owner("", mgr.clock["t"] + 20 * H)
    found = wakes(mgr, 20)
    assert [round(at) for at, _ in found] == [20]
    assert status_due.GOAL_OWNER_DATED_LINE in found[0][1]


def test_the_date_wakes_also_with_check_ins_off(mgr):
    mgr.set_checkin_minutes(0)
    mgr.set_report_minutes(0)
    mgr.wait_on_owner("", mgr.clock["t"] + 2 * H)
    assert [round(at) for at, _ in wakes(mgr, 5)] == [2]


def test_the_date_wakes_with_check_ins_off_for_the_whole_gateway(mgr):
    mgr.wait_on_owner("", at := mgr.clock["t"] + 2 * H)
    assert mgr.idle_wake_prompt(at - 1, checkin_minutes=0) is None
    assert status_due.GOAL_OWNER_DATED_LINE in mgr.idle_wake_prompt(at, checkin_minutes=0)


def test_a_silent_turn_at_the_date_does_not_start_the_wait_again(mgr):
    mgr.wait_on_owner("", mgr.clock["t"] + 2 * H)
    wakes(mgr, 2)
    assert _again(mgr).state.waiting_on_owner is None
    assert wakes(mgr, 1)                                   # the ordinary check-ins are back


@pytest.mark.parametrize("reply", ["on it", ""])
def test_a_real_event_ends_the_wait_also_after_days(mgr, reply):
    mgr.wait_on_owner(ITEMS)
    wakes(mgr, 72)
    m = _again(mgr)
    m.evaluate_after_turn(reply, real_event=True, turn_started_at=mgr.clock["t"])
    assert m.state.waiting_on_owner is None and not m.is_waiting()
    assert wakes(mgr, 1)                                   # not taken for an abandoned goal


def test_a_wait_set_in_the_events_own_turn_stays(mgr):
    started = mgr.clock["t"]
    mgr.clock["t"] += 60
    mgr.wait_on_owner(ITEMS)
    mgr.evaluate_after_turn(STATUS, real_event=True, turn_started_at=started)
    assert mgr.is_waiting() and wakes(mgr, 24) == []


def test_the_loops_own_turn_does_not_end_the_wait(mgr):
    mgr.wait_on_owner(ITEMS)
    mgr.clock["t"] += 60
    mgr.evaluate_after_turn(STATUS, turn_started_at=mgr.clock["t"])
    assert mgr.is_waiting()


def test_the_interval_doubles_up_to_eight_hours_while_nothing_changes(mgr):
    mgr.wait_for_seconds(100 * H, reason="workers")
    found = [at for at, _ in wakes(mgr, 32, unchanged=True)]
    assert [round(b - a) for a, b in zip([0, *found], found)] == [1, 2, 4, 8, 8, 8]


@pytest.mark.parametrize("change", ["read", "event"])
def test_any_change_sets_the_interval_back(mgr, change):
    mgr.wait_for_seconds(100 * H, reason="workers")
    wakes(mgr, 7, unchanged=True)
    m = _again(mgr)
    if change == "read":
        m.note_report_read(True)
        m.note_status_turn(STATUS, True)
    else:
        mgr.clock["t"] += 60
        m.evaluate_after_turn("read the handback", real_event=True, turn_started_at=mgr.clock["t"])
    assert m.state.report_unchanged == 0
    assert round(wakes(mgr, 2)[0][0]) == 1


def test_a_second_read_in_the_same_status_counts_once(mgr):
    for _ in range(3):
        mgr.note_report_read(False)
        mgr.clock["t"] += 60
    assert mgr.state.report_unchanged == 1


def test_the_switch_turns_both_off_also_for_a_goal_already_waiting(mgr):
    mgr.wait_on_owner(ITEMS)
    mgr.evaluate_after_turn(STATUS)
    mgr.note_report_read(False)
    mgr.switch.touch()
    assert not _again(mgr).is_waiting()
    assert [at for at, p in wakes(mgr, 1.5) if p.startswith(status_due.GOAL_REPORT_PREFIX)] == [1.0]


@pytest.mark.parametrize("dated", [0, 24 * H])
@pytest.mark.parametrize("read", [True, False])            # a reader of the wait, or only the idle scan
def test_the_switch_ends_a_long_wait_and_the_check_ins_come_back(mgr, dated, read):
    mgr.wait_on_owner("", dated and mgr.clock["t"] + dated)
    wakes(mgr, 10)
    mgr.switch.touch()
    if read:
        assert not _again(mgr).is_waiting()
    found = wakes(mgr, 2)
    assert found and not any(status_due.GOAL_OWNER_DATED_LINE in p for _, p in found)
    assert _again(mgr).state.waiting_on_owner is None


def test_a_stale_reader_with_the_switch_on_disk_keeps_the_newer_goal(mgr):
    mgr.wait_on_owner(ITEMS)
    _again(mgr).set("review the budget")
    mgr.switch.touch()
    assert not mgr.is_waiting()
    assert _again(mgr).state.goal == "review the budget"


def test_the_switch_is_read_before_the_date(mgr):
    mgr.wait_on_owner("", mgr.clock["t"] + 1200)
    mgr.switch.touch()
    mgr.clock["t"] += 1200
    assert status_due.GOAL_OWNER_DATED_LINE not in (mgr.idle_wake_prompt() or "")


def test_a_second_read_after_a_change_does_not_double(mgr):
    mgr.note_report_read(True)
    mgr.clock["t"] += 60
    mgr.note_report_read(False)
    assert mgr.state.report_unchanged == 0


def test_an_undispatched_owner_status_is_given_back(mgr):
    mgr.wait_on_owner(ITEMS)
    before = mgr.idle_wake_snapshot()
    assert ITEMS in mgr.idle_wake_prompt()
    assert goals.undo_idle_wake("sess", before, mgr.idle_wake_snapshot())
    assert ITEMS in _again(mgr).idle_wake_prompt()
