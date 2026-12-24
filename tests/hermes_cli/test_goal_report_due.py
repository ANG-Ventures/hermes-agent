"""Recurring owner report on a goal (t_10c90cbc): when it is due, what the prompt says, what stops it."""
import pytest

from hermes_cli.goals import manager as goals


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    from pathlib import Path
    home = tmp_path / ".hermes"; home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(goals.time, "time", lambda: clock["t"])
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more to do", False, None, False))
    goals._DB_CACHE.clear()
    m = goals.GoalManager("sess")
    m.set("land the wave")
    m.set_report_minutes(60)
    m.clock = clock
    yield m
    goals._DB_CACHE.clear()


LINE = goals.GOAL_REPORT_LINE


def _prompt_after_turn(m, **kw):
    return m.evaluate_after_turn("did a step", user_spoke=True, **kw)["continuation_prompt"]


def test_continuation_asks_for_the_report_only_once_it_is_due(mgr):
    assert LINE not in _prompt_after_turn(mgr)
    mgr.clock["t"] += 59 * 60
    assert LINE not in _prompt_after_turn(mgr)
    mgr.clock["t"] += 60
    assert LINE in _prompt_after_turn(mgr)
    assert LINE not in _prompt_after_turn(mgr)          # asked: the next one is an hour out
    assert goals.load_goal("sess").last_report_at == mgr.clock["t"]


def test_zero_is_off_and_a_plain_goal_never_reports(mgr):
    mgr.set_report_minutes(0)
    mgr.clock["t"] += 5 * 3600
    assert LINE not in _prompt_after_turn(mgr)
    assert mgr.idle_wake_prompt(checkin_minutes=0) is None


def test_a_parked_goal_is_woken_for_the_report_and_stays_parked(mgr):
    mgr.wait_for_seconds(4 * 3600, reason="workers")
    mgr.clock["t"] += 59 * 60
    assert mgr.idle_wake_prompt() is None
    mgr.clock["t"] += 60
    prompt = mgr.idle_wake_prompt()
    assert prompt.startswith(goals.GOAL_REPORT_PREFIX) and LINE in prompt
    assert goals.is_goal_synthetic_text(prompt)         # not a real event: it re-arms nothing
    assert mgr.is_waiting() and mgr.state.idle_wakes == 0
    assert mgr.idle_wake_prompt() is None               # the next 15 s poll does not repeat it


def test_spent_checkins_do_not_silence_the_report(mgr):
    mgr.state.idle_wakes = 3
    mgr.clock["t"] += 3600
    assert mgr.idle_wake_prompt().startswith(goals.GOAL_REPORT_PREFIX)


def test_a_checkin_due_at_the_same_time_gets_its_own_later_turn(mgr):
    """The judge skips a report turn; a check-in turn is judged, and a report in it could pause the goal."""
    mgr.clock["t"] += 3600
    assert mgr.idle_wake_prompt().startswith(goals.GOAL_REPORT_PREFIX)
    prompt = mgr.idle_wake_prompt()
    assert prompt.startswith(goals.GOAL_CHECKIN_PREFIX + " 1/3") and LINE not in prompt


def test_a_person_in_the_classic_cli_ends_the_quiet(mgr, monkeypatch):
    import queue
    from types import SimpleNamespace
    from hermes_cli import cli_loops_mixin

    monkeypatch.setattr(cli_loops_mixin, "_print_decision_message", lambda d: True)
    history = [{"role": "user", "content": mgr.next_continuation_prompt()}, {"role": "assistant", "content": "ok"}]
    cli = SimpleNamespace(
        _get_goal_manager=lambda: mgr, _pending_input=queue.Queue(), session_id="sess", agent=None,
        conversation_history=history, _last_assistant_response_text=lambda: "ok")
    turn = lambda: cli_loops_mixin.CLILoopsMixin._maybe_continue_goal_after_turn(cli)  # noqa: E731
    mgr.quiet_reports()
    turn()
    assert goals.load_goal("sess").report_quiet            # the loop's own continuation is not an event
    cli._pending_input.get_nowait()
    history[0]["content"] = "please also fix the docs"
    turn()
    assert not goals.load_goal("sess").report_quiet


def test_quiet_stops_reports_until_a_real_event(mgr):
    mgr.quiet_reports()
    mgr.clock["t"] += 2 * 3600
    mgr.wait_for_seconds(4 * 3600, reason="nothing out")
    assert mgr.idle_wake_prompt() is None
    mgr.evaluate_after_turn("dispatched a worker", user_spoke=True, real_event=True)
    assert mgr.idle_wake_prompt() is None               # the hour starts at the event
    mgr.clock["t"] += 3600
    assert LINE in mgr.idle_wake_prompt()


def test_an_undispatched_report_wake_is_given_back(mgr):
    mgr.wait_for_seconds(4 * 3600, reason="workers")
    mgr.clock["t"] += 3600
    before = mgr.idle_wake_snapshot()
    assert mgr.idle_wake_prompt()
    assert goals.undo_idle_wake("sess", before, mgr.idle_wake_snapshot())
    assert goals.GoalManager("sess").idle_wake_prompt().startswith(goals.GOAL_REPORT_PREFIX)


def test_a_paused_goal_and_an_abandoned_goal_are_not_woken(mgr):
    mgr.clock["t"] += goals._IDLE_WAKE_HORIZON_S + 60
    assert mgr.idle_wake_prompt() is None
    mgr.clock["t"] -= goals._IDLE_WAKE_HORIZON_S - 3600
    mgr.pause()
    assert mgr.idle_wake_prompt() is None
