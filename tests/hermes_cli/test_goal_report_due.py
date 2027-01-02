"""The goal status floor (t_10c90cbc, t_c03b3649): when a status is asked for, what the prompt says, what stops it,
and how a wake that finds nothing new stays silent."""
import pytest

from hermes_cli.goals import manager as goals, status_due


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
    assert prompt.startswith(status_due.GOAL_REPORT_PREFIX) and LINE in prompt
    assert goals.is_goal_synthetic_text(prompt)         # not a real event: it re-arms nothing
    assert mgr.is_waiting() and mgr.state.idle_wakes == 0
    assert mgr.idle_wake_prompt() is None               # the next 15 s poll does not repeat it


def test_spent_checkins_do_not_silence_the_report(mgr):
    mgr.state.idle_wakes = 3
    mgr.clock["t"] += 3600
    assert mgr.idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)


def test_a_checkin_due_at_the_same_time_gets_its_own_later_turn(mgr):
    """The judge skips a report turn; a check-in turn is judged, and a report in it could pause the goal."""
    mgr.clock["t"] += 3600
    assert mgr.idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)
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
    assert goals.GoalManager("sess").idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)


def test_a_paused_goal_and_an_abandoned_goal_are_not_woken(mgr):
    mgr.clock["t"] += goals.status_due.IDLE_WAKE_HORIZON_S + 60
    assert mgr.idle_wake_prompt() is None
    mgr.clock["t"] -= goals.status_due.IDLE_WAKE_HORIZON_S - 3600
    mgr.pause()
    assert mgr.idle_wake_prompt() is None


def test_a_park_longer_than_the_idle_horizon_still_ends(mgr):
    """A goal parked to a dated read a day out was taken for an abandoned one and never woken (t_949fdec4)."""
    mgr.set_report_minutes(0)
    mgr.wait_for_seconds(24 * 3600, reason="the dated read")
    mgr.clock["t"] += 24 * 3600 - 1
    assert mgr.idle_wake_prompt() is None
    mgr.clock["t"] += goals.status_due.IDLE_WAKE_HORIZON_S + 2
    assert goals.GoalManager("sess").idle_wake_prompt() is None     # nobody polled for 6 h after it: abandoned
    mgr.clock["t"] -= goals.status_due.IDLE_WAKE_HORIZON_S
    assert goals.GoalManager("sess").idle_wake_prompt()


def _race(mgr, monkeypatch, write):
    """Run ``write`` (another process) between the scan's read of the row and its claim."""
    orig = goals.uuid4
    monkeypatch.setattr(goals, "uuid4", lambda: (write(goals.GoalManager("sess")), orig())[1])


@pytest.mark.parametrize("wake", ["report", "check-in", "expired park", "long park"])
def test_a_wake_never_overwrites_a_goal_replaced_since_the_scan_read_it(mgr, monkeypatch, wake):
    """Prism c86eb7ab6577: every idle wake claims compare-and-set against the row it was decided on."""
    if wake != "report":
        mgr.set_report_minutes(0)
    if wake == "expired park":
        mgr.wait_for_seconds(60, reason="CI")
    if wake == "long park":
        mgr.state.waiting_on_session, mgr.state.waiting_since = "proc_x", mgr.clock["t"]
        mgr._save()
    mgr.clock["t"] += 3600
    scan = goals.GoalManager("sess")
    _race(mgr, monkeypatch, lambda other: other.set("a newer goal"))
    assert scan.idle_wake_prompt() is None
    assert goals.load_goal("sess").goal == "a newer goal"
    assert scan.state.goal == "a newer goal"


def test_a_report_lost_to_an_edit_of_the_same_goal_is_asked_on_the_next_poll(mgr, monkeypatch):
    mgr.clock["t"] += 3600
    scan = goals.GoalManager("sess")
    with monkeypatch.context() as m:
        _race(mgr, m, lambda other: other.add_subgoal("docs too"))
        assert scan.idle_wake_prompt() is None
    assert goals.load_goal("sess").subgoals == ["docs too"]
    assert goals.GoalManager("sess").idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)


def test_quiet_called_in_a_real_turn_outlives_that_turn_only(mgr):
    """Prism ae20b454afb9: the hook runs after the tools, so the event that opened the turn is older than the quiet."""
    started = mgr.clock["t"]
    mgr.clock["t"] += 30
    goals.GoalManager("sess").quiet_reports()           # selfgoal.py, another process
    mgr.evaluate_after_turn("ok, quiet", user_spoke=True, real_event=True, turn_started_at=started)
    assert goals.load_goal("sess").report_quiet
    mgr.clock["t"] += 30
    mgr.evaluate_after_turn("new work", user_spoke=True, real_event=True, turn_started_at=mgr.clock["t"])
    assert not goals.load_goal("sess").report_quiet


def _surface_turn(surface, mgr, monkeypatch, text, started, joined_at=0.0):
    """One finished turn through the surface's real post-turn hook."""
    import queue
    from types import SimpleNamespace

    agent = SimpleNamespace(session_id="sess", _current_turn_timestamp=started, _turn_input_joined_at=joined_at)
    history = [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}]
    if surface == "cli":
        from hermes_cli import cli_loops_mixin
        monkeypatch.setattr(cli_loops_mixin, "_print_decision_message", lambda d: True)
        cli_loops_mixin.CLILoopsMixin._maybe_continue_goal_after_turn(SimpleNamespace(
            _get_goal_manager=lambda: mgr, _pending_input=queue.Queue(), session_id="sess", agent=agent,
            conversation_history=history, _last_assistant_response_text=lambda: "ok"))
    else:
        from tui_gateway import server             # runs prompt_turn.py's hook in its own namespace
        monkeypatch.setattr(server, "_active_goal_manager", lambda s, **_: mgr)
        monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
        server._goal_followup_after_turn(
            "ui", {"session_key": "sess", "agent": agent},
            {"final_response": "ok", "messages": history, "completed": True}, "complete", "ok")
    return goals.load_goal("sess")


@pytest.mark.parametrize("surface", ["cli", "tui"])
def test_cli_and_tui_keep_a_quiet_made_in_the_turn_they_just_ran(mgr, monkeypatch, surface):
    started = mgr.clock["t"]
    mgr.clock["t"] += 30
    mgr.quiet_reports()
    state = _surface_turn(surface, mgr, monkeypatch, "stop the reports until there is new work", started)
    assert state.turns_used == 1 and state.report_quiet
    assert not _surface_turn(surface, mgr, monkeypatch, "here is new work", mgr.clock["t"] + 1).report_quiet


@pytest.mark.parametrize("surface", ["cli", "tui"])
def test_a_quality_gate_retry_is_the_loops_own_turn(mgr, monkeypatch, surface):
    """Prism 44332e22d7bb: the retry prompt has its own header; as a real event it ended the quiet."""
    monkeypatch.setattr(goals, "gate_workspace", lambda: (None, None))
    monkeypatch.setattr(goals, "run_gate", lambda gate, cwd=None: (False, 1, "red"))
    mgr.add_gate("make test")
    mgr.quiet_reports()
    retry = mgr.evaluate_after_turn("did a step")["continuation_prompt"]
    assert "a quality gate failed" in retry and goals.is_goal_synthetic_text(retry)
    assert _surface_turn(surface, mgr, monkeypatch, retry, mgr.clock["t"] + 1).report_quiet


@pytest.mark.parametrize("surface", ["cli", "tui"])
@pytest.mark.parametrize("joined, quiet", [(10, True), (60, False)])
def test_cli_and_tui_end_the_quiet_for_a_message_that_joined_after_it(mgr, monkeypatch, surface, joined, quiet):
    started = mgr.clock["t"]
    mgr.clock["t"] += 30
    mgr.quiet_reports()
    state = _surface_turn(surface, mgr, monkeypatch, "look at the docs too", started, joined_at=started + joined)
    assert state.report_quiet is quiet


@pytest.mark.parametrize("surface", ["cli", "tui"])
@pytest.mark.parametrize("joined, quiet", [(0, True), (60, False)])
def test_a_message_steered_into_the_loops_own_turn_ends_the_quiet(mgr, monkeypatch, surface, joined, quiet):
    """A natively steered turn (Codex app-server) has no row for the message: its newest one is the loop's."""
    started = mgr.clock["t"]
    mgr.clock["t"] += 30
    mgr.quiet_reports()
    state = _surface_turn(surface, mgr, monkeypatch, mgr.next_continuation_prompt(), started,
                          joined_at=joined and started + joined)
    assert state.report_quiet is quiet


@pytest.mark.parametrize("wake", ["report", "check-in", "expired park"])
@pytest.mark.parametrize("committed", [True, False])
def test_a_claim_that_commits_and_then_raises_still_wakes(mgr, monkeypatch, wake, committed):
    """The row already spends the wake: started by nobody, it was lost until the next one came due."""
    if wake != "report":
        mgr.set_report_minutes(0)
    if wake == "expired park":
        mgr.wait_for_seconds(60, reason="CI")
    mgr.clock["t"] += 3600
    scan, write = goals.GoalManager("sess"), goals._replace_row

    def raising(*args):
        if committed:
            assert write(*args)
        raise OSError("disk I/O error")
    with monkeypatch.context() as m:
        m.setattr(goals, "_replace_row", raising)
        prompt = scan.idle_wake_prompt()
    assert bool(prompt) is committed
    if committed:                                       # an undispatched one can still be given back
        assert goals.load_goal("sess").idle_wake_attempt == scan.state.idle_wake_attempt
        assert scan.idle_wake_snapshot()["_row"] == goals._load_goal_raw("sess")[1]
    else:
        assert goals.GoalManager("sess").idle_wake_prompt()


STATUS = "⊙ goal status\n- done: nothing new\n- in flight: t_1 running"


def test_the_ask_is_for_one_goal_status_block_and_no_separate_report(mgr):
    mgr.clock["t"] += 3600
    prompt = mgr.idle_wake_prompt()
    assert "one goal status block" in prompt and "report" not in prompt.replace("land the wave", "").lower()


@pytest.mark.parametrize("sent", ["judged turn", "status-due turn", "parked turn"])
def test_a_status_inside_the_interval_moves_the_floor(mgr, sent):
    mgr.clock["t"] += 40 * 60
    if sent == "parked turn":
        mgr.wait_for_seconds(4 * 3600, reason="workers")
    if sent == "status-due turn":
        mgr.note_status_turn(STATUS, True)
    else:
        mgr.evaluate_after_turn(STATUS, real_event=True)
    mgr.wait_for_seconds(4 * 3600, reason="workers")
    mgr.clock["t"] += 59 * 60                            # 99 min after the arming, 59 after the status
    assert goals.GoalManager("sess").idle_wake_prompt() is None
    mgr.clock["t"] += 60
    assert goals.GoalManager("sess").idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)


def test_a_status_in_a_turn_that_did_not_complete_does_not_move_the_floor(mgr):
    mgr.evaluate_after_turn(STATUS, real_event=True, turn_completed=False)
    mgr.note_status_turn(STATUS, False)
    assert goals.load_goal("sess").last_status_at == 0.0


def test_a_reply_without_the_block_does_not_move_the_floor(mgr):
    mgr.clock["t"] += 3600
    mgr.evaluate_after_turn("the goal status is unchanged", real_event=True, turn_effect="read")
    assert goals.load_goal("sess").last_status_at == 0.0
    assert goals.GoalManager("sess").idle_wake_prompt().startswith(status_due.GOAL_REPORT_PREFIX)


@pytest.mark.parametrize("reply, carries", [
    (STATUS, True), ("Merged #4.\n\n**⊙ Goal status**\n- done: x", True), ("### goal status", True),
    ("NO_REPLY", False), ("see the goal status above", False), (None, False)])
def test_what_counts_as_a_goal_status(reply, carries):
    from hermes_cli.goals import has_goal_status
    assert has_goal_status(reply) is carries


def test_checkins_ask_for_silence_when_nothing_changed(mgr):
    mgr.set_report_minutes(0)
    mgr.wait_for_seconds(600, reason="CI of #4")
    mgr.clock["t"] += 600
    assert "reply with only NO_REPLY" in mgr.idle_wake_prompt()              # an expired park
    mgr.clock["t"] += 3600
    assert "reply with only NO_REPLY" in mgr.idle_wake_prompt()              # a plain check-in
    mgr.state.waiting_on_session, mgr.state.waiting_since = "proc_x", mgr.clock["t"]
    mgr._save()
    mgr.clock["t"] += 3600
    assert "reply with only NO_REPLY" in mgr.idle_wake_prompt()              # a long park


def test_a_silent_expired_park_waits_again_and_spends_a_turn(mgr):
    """The judge re-parked on the reply's text; a silent reply has none, and the wait would never be polled again."""
    mgr.set_report_minutes(0)
    mgr.wait_for_seconds(600, reason="CI of #4")
    mgr.clock["t"] += 600
    assert mgr.idle_wake_prompt()
    decision = mgr.evaluate_after_turn("", real_event=False)
    s = goals.load_goal("sess")
    assert not decision["should_continue"] and not decision["message"]
    assert (s.waiting_until, s.waiting_reason, s.turns_used) == (mgr.clock["t"] + 600, "CI of #4", 1)
    mgr.state.max_turns = 2                              # the budget still ends an endless wait
    mgr._save()
    mgr.clock["t"] += 600
    assert mgr.idle_wake_prompt()
    assert mgr.evaluate_after_turn("", real_event=False)["status"] == "paused"


@pytest.mark.parametrize("target", ["waiting_on_session", "waiting_on_pid"])
def test_a_silent_checkin_on_a_live_process_keeps_the_wait(mgr, monkeypatch, target):
    """Prism e9b4909c75c0: the check-in's claim takes the barrier off; NO_REPLY must put the same one back."""
    monkeypatch.setattr(goals, "_session_waiting", lambda _s: True)
    monkeypatch.setattr(goals, "_pid_alive", lambda _p: True)
    monkeypatch.setattr(goals, "_require_completion_turn", lambda **_kw: None)
    mgr.set_report_minutes(0)
    mgr.wait_on_session("proc_x", reason="the build") if target == "waiting_on_session" else mgr.wait_on(4242, reason="the build")
    held = getattr(mgr.state, target)
    for n, minutes in ((1, 30), (2, 60)):                # the check-ins back off
        mgr.clock["t"] += minutes * 60
        woken = goals.GoalManager("sess")                # the wake and the turn's end are separate loads
        assert f"check-in {n}/3: parked" in woken.idle_wake_prompt() and not woken.is_waiting()
        goals.GoalManager("sess").evaluate_after_turn("", real_event=False)
        s = goals.GoalManager("sess")
        assert s.is_waiting() and (getattr(s.state, target), s.state.waiting_reason, s.state.waiting_since) == (held, "the build", mgr.clock["t"])
        assert s.state.turns_used == 0 and s.state.idle_wakes == n


def test_a_silent_checkin_that_dropped_the_wait_itself_stays_unparked(mgr, monkeypatch):
    monkeypatch.setattr(goals, "_session_waiting", lambda _s: True)
    monkeypatch.setattr(goals, "_require_completion_turn", lambda **_kw: None)
    mgr.set_report_minutes(0)
    mgr.wait_on_session("proc_x")
    mgr.clock["t"] += 1800
    assert mgr.idle_wake_prompt()
    goals.GoalManager("sess").stop_waiting()             # /goal unwait, another process
    mgr.evaluate_after_turn("", real_event=False)
    assert not goals.GoalManager("sess").is_waiting()


def test_a_silent_real_event_does_not_restart_an_expired_wait(mgr):
    """Prism a4c2437c686e: quiet worker results pushed the check out and spent the budget."""
    mgr.set_report_minutes(0)
    mgr.wait_for_seconds(600, reason="CI of #4")
    mgr.clock["t"] += 600
    assert mgr.idle_wake_prompt()
    for real in (True, False):                           # the claim is used up by the first finished turn
        mgr.evaluate_after_turn("", real_event=real)
        s = goals.load_goal("sess")
        assert (s.waiting_until, s.turns_used) == (0.0, 0)


def test_a_park_the_silent_turn_set_itself_is_kept(mgr):
    mgr.set_report_minutes(0)
    mgr.wait_for_seconds(600, reason="CI of #4")
    mgr.clock["t"] += 600
    assert mgr.idle_wake_prompt()
    goals.GoalManager("sess").wait_for_seconds(1800, reason="the train")     # selfgoal.py park, another process
    mgr.evaluate_after_turn("", real_event=False)
    s = goals.load_goal("sess")
    assert (s.waiting_until, s.waiting_reason) == (mgr.clock["t"] + 1800, "the train")
