"""A park that names the events it waits on (t_19407403): the names are a record, the clock is the only barrier."""
import json
from pathlib import Path

import pytest

from hermes_cli.goals import manager as goals
from hermes_cli.loops import goal_blocks_loop_tick

EVENTS = ["card:t_1234abcd", "pr:o/r#7"]


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(goals.time, "time", lambda: clock["t"])
    goals._DB_CACHE.clear()
    m = goals.GoalManager("sess")
    m.set("land the wave")
    m.clock = clock
    yield m
    goals._DB_CACHE.clear()


def test_a_park_stores_its_events_and_one_deadline_and_only_the_clock_lifts_it(mgr):
    mgr.wait_on_events([*EVENTS, " card:t_1234abcd "], 7200, reason="a worker and its PR")
    s = goals.load_goal("sess")
    assert (s.waiting_on_events, s.waiting_until, s.waiting_reason) == (EVENTS, mgr.clock["t"] + 7200, "a worker and its PR")
    mgr.clock["t"] += 7199
    assert goals.GoalManager("sess").is_waiting()
    mgr.clock["t"] += 1
    assert not goals.GoalManager("sess").is_waiting()
    assert mgr.idle_wake_prompt()
    assert goals.load_goal("sess").waiting_on_events == []


@pytest.mark.parametrize("park", [lambda m: m.wait_on_events(["card:t_1234abcd"], 86400), lambda m: m.wait_for_seconds(600)])
def test_a_loop_check_leaves_an_expired_park_for_its_expiry_turn(mgr, park):
    """The check-in cap is spent, so the expiry turn is the only wake left; the /loop check must not use the park up."""
    park(mgr)
    assert not goal_blocks_loop_tick("sess")             # parked: the loop may run
    mgr.clock["t"] = mgr.state.waiting_until
    for _ in range(2):
        assert goal_blocks_loop_tick("sess")             # expired: not a barrier, the goal goes first
    assert goals.GOAL_PARK_EXPIRED_LINE in (goals.GoalManager("sess").idle_wake_prompt(max_checkins=0) or "")
    assert goals.GoalManager("sess").idle_wake_prompt(max_checkins=0) is None  # one expiry turn, not one per poll


@pytest.mark.parametrize("completed", [True, False])
def test_a_judged_or_failed_turn_after_the_deadline_takes_the_park_off(mgr, monkeypatch, completed):
    """Kept by reads, the park must still end with the goal's next turn, or that turn is followed by a second one."""
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more to do", False, None, False))
    mgr.wait_on_events(EVENTS, 7200)
    mgr.clock["t"] += 7200
    assert mgr.evaluate_after_turn("merged one", turn_completed=completed)["should_continue"]
    s = goals.load_goal("sess")
    assert (s.waiting_until, s.waiting_on_events) == (0.0, [])


@pytest.mark.parametrize("read_first", [False, True])
def test_a_24_hour_park_ends_in_a_turn(mgr, read_first):
    """Longer than the 6 h idle horizon: the quiet time counts from the deadline, also after another reader (a /loop
    check) saw the expired park before the idle scan."""
    mgr.wait_on_events(EVENTS, 24 * 3600, reason="a day of work")
    mgr.clock["t"] += 24 * 3600 - 1
    assert goals.GoalManager("sess").idle_wake_prompt() is None
    mgr.clock["t"] += 16
    if read_first:
        assert not goals.GoalManager("sess").is_waiting()
    assert "land the wave" in (goals.GoalManager("sess").idle_wake_prompt() or "")


@pytest.mark.parametrize("events, seconds", [([], 60), ([" "], 60), (EVENTS, 0)])
def test_a_park_without_an_event_or_a_maximum_wait_is_refused(mgr, events, seconds):
    with pytest.raises(ValueError):
        mgr.wait_on_events(events, seconds)
    assert not mgr.is_waiting()


def test_a_later_park_does_not_keep_the_old_events(mgr):
    mgr.wait_on_events(EVENTS, 7200)
    mgr.wait_for_seconds(60, reason="CI")
    assert goals.load_goal("sess").waiting_on_events == []


def test_a_silent_wake_waits_on_the_same_events_again(mgr):
    mgr.wait_on_events(EVENTS, 7200, reason="workers")
    mgr.clock["t"] += 7200
    assert mgr.idle_wake_prompt()
    assert goals.load_goal("sess").waiting_on_events == []
    goals.GoalManager("sess").evaluate_after_turn("", real_event=False)
    s = goals.load_goal("sess")
    assert (s.waiting_on_events, s.waiting_until) == (EVENTS, mgr.clock["t"] + 7200)


def test_an_undispatched_wake_gives_the_events_back(mgr):
    mgr.wait_on_events(EVENTS, 7200)
    mgr.clock["t"] += 7200
    before = mgr.idle_wake_snapshot()
    assert mgr.idle_wake_prompt()
    assert goals.undo_idle_wake("sess", before, mgr.idle_wake_snapshot())
    assert goals.load_goal("sess").waiting_on_events == EVENTS


@pytest.mark.parametrize("write", [lambda m: m.wait_on_events(EVENTS, 60), lambda m: m.set_quiet_schedule([45])])
def test_a_goal_replaced_meanwhile_is_refused_not_overwritten(mgr, write):
    goals.GoalManager("sess").set("new")
    with pytest.raises(RuntimeError, match="Goal changed"):
        write(mgr)
    s = goals.load_goal("sess")
    assert (s.goal, s.waiting_on_events, s.quiet_schedule_minutes) == ("new", [], [])
    write(mgr)  # the refusal read the new goal
    assert goals.load_goal("sess").goal == "new"


def _strip(row, *names):
    return {k: _strip(v, *names) if isinstance(v, dict) else v for k, v in row.items() if k not in names}


def test_a_row_stored_before_these_fields_loads_and_waits_again(mgr):
    mgr.wait_for_seconds(600, reason="CI of #4")
    mgr.clock["t"] += 600
    assert mgr.idle_wake_prompt()                        # the wait is now in woken_from
    old = _strip(json.loads(mgr.state.to_json()), "waiting_on_events", "quiet_schedule_minutes", "quiet_schedule_repeats")
    goals._get_session_db().state_meta.set("goal:sess", json.dumps(old))
    s = goals.load_goal("sess")
    assert (s.waiting_on_events, s.quiet_schedule_minutes, s.quiet_schedule_repeats) == ([], [], False)
    goals.GoalManager("sess").evaluate_after_turn("", real_event=False)
    s = goals.load_goal("sess")
    assert (s.waiting_until, s.waiting_on_events) == (mgr.clock["t"] + 600, [])


def test_the_goals_own_check_schedule_is_stored_and_outlives_a_park(mgr):
    mgr.set_quiet_schedule([45, 45, 58])
    mgr.wait_on_events(EVENTS, 60)
    mgr.stop_waiting()
    s = goals.load_goal("sess")
    assert (s.quiet_schedule_minutes, s.quiet_schedule_repeats) == ([45, 45, 58], False)
    mgr.set_quiet_schedule([58], repeats=True)
    assert goals.load_goal("sess").quiet_schedule_repeats
    for bad in (0, float("nan"), float("inf"), 1.5):
        with pytest.raises(ValueError):
            mgr.set_quiet_schedule([bad])
        assert goals.load_goal("sess").quiet_schedule_minutes == [58]
    mgr.set_quiet_schedule([])
    s = goals.load_goal("sess")
    assert (s.quiet_schedule_minutes, s.quiet_schedule_repeats) == ([], False)
