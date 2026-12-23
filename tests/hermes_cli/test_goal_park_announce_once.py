"""One chat line per goal park (owner ruling, Discord 1579537716830404818, 2026-12-07).

A park posts its "⏳ Goal parked" line when it starts. While it stays parked, later turns,
check-ins and re-parks with the same reason (only the duration changed) post nothing; a park
with a different reason posts once. The announcement is stored on the goal row, so a gateway
restart does not re-announce.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    from pathlib import Path

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.goals import manager as goals

    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()


def _wait(seconds: int, reason: str):
    return ("wait", reason, False, {"seconds": seconds}, False)


def _judge_park(mgr, seconds: int, reason: str, text: str = "dispatched the readers"):
    from hermes_cli.goals import manager as goals

    with patch.object(goals, "judge_goal", return_value=_wait(seconds, reason)):
        return mgr.evaluate_after_turn(text)


def _parked_turn(mgr, text: str = "a worker handback arrived"):
    """A turn that ends while the park still holds: the judge must not run."""
    from hermes_cli.goals import manager as goals

    judge = MagicMock()
    with patch.object(goals, "judge_goal", judge):
        decision = mgr.evaluate_after_turn(text)
    judge.assert_not_called()
    assert decision["verdict"] == "waiting"
    return decision


def _new_goal(session_id: str):
    from hermes_cli.goals import GoalManager

    mgr = GoalManager(session_id=session_id, default_max_turns=50)
    mgr.set("work the alerts round to the end")
    return mgr


def test_park_announced_once(hermes_home):
    mgr = _new_goal("park-once")
    first = _judge_park(mgr, 900, "five readers deleg_ca6c465d; fold on their return")
    assert first["verdict"] == "wait"
    assert first["message"].startswith("⏳ Goal parked")
    assert "five readers" in first["message"]
    lines = [first["message"], _parked_turn(mgr)["message"]]
    assert sum(1 for m in lines if m) == 1


def test_same_park_on_later_turns_and_a_checkin_sends_nothing(hermes_home):
    mgr = _new_goal("park-later-turns")
    reason = "detached jobs wait-for-green on #712"
    assert _judge_park(mgr, 900, reason)["message"]
    for _ in range(3):
        assert _parked_turn(mgr)["message"] == ""
    # The fallback check-in: the deadline passes, the idle poller wakes the goal, the judge parks
    # it again on the same thing.
    mgr.state.waiting_until = time.time() - 1
    assert mgr.idle_wake_prompt(checkin_minutes=10) is not None
    again = _judge_park(mgr, 600, reason, text="checked: still running")
    assert again["verdict"] == "wait"
    assert again["message"] == ""
    assert mgr.is_waiting() is True  # the park itself is unchanged


def test_repark_same_reason_new_duration_sends_nothing(hermes_home):
    mgr = _new_goal("park-new-duration")
    assert _judge_park(mgr, 900, "main train 3 queued since about 08:10")["message"]
    mgr.stop_waiting()
    # Same reason, a new duration (and the judge's numbers moved): not a new park.
    d = _judge_park(mgr, 1200, "main train 4 queued since about 08:25")
    assert d["verdict"] == "wait"
    assert d["message"] == ""
    assert mgr.state.waiting_until > time.time() + 1100  # the new deadline is in force


def test_park_with_new_reason_sends_one_line(hermes_home):
    mgr = _new_goal("park-new-reason")
    assert _judge_park(mgr, 900, "worker handbacks on t_aaaa1111")["message"]
    mgr.stop_waiting()
    d = _judge_park(mgr, 900, "CI on hermes-home#16322")
    assert d["message"].startswith("⏳ Goal parked")
    assert "hermes-home#16322" in d["message"]
    assert _parked_turn(mgr)["message"] == ""


def test_no_second_line_after_restart(hermes_home):
    from hermes_cli.goals import GoalManager

    mgr = _new_goal("park-restart")
    assert _judge_park(mgr, 900, "readers deleg_x; fold on their return")["message"]
    # A gateway restart: a fresh manager loads the goal row from state.db.
    reloaded = GoalManager(session_id="park-restart", default_max_turns=50)
    assert reloaded.is_waiting() is True
    assert _parked_turn(reloaded)["message"] == ""


def test_park_after_the_goal_continued_is_a_new_park(hermes_home):
    """Once the goal moved on ("↻ Continuing"), a later park is a new park and posts once."""
    from hermes_cli.goals import manager as goals

    mgr = _new_goal("park-after-continue")
    assert _judge_park(mgr, 900, "readers deleg_x")["message"]
    mgr.stop_waiting()
    with patch.object(goals, "judge_goal", return_value=("continue", "fold the results", False, None, False)):
        cont = mgr.evaluate_after_turn("folded the readers")
    assert cont["message"].startswith("↻ Continuing toward goal")
    assert _judge_park(mgr, 900, "readers deleg_x")["message"].startswith("⏳ Goal parked")


@pytest.fixture
def live_pids():
    import subprocess

    procs = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
    yield [p.pid for p in procs]
    for p in procs:
        p.kill()
        p.wait()


def test_manual_goal_wait_reply_is_the_one_line(hermes_home, live_pids):
    """`/goal wait <pid>` replies "⏳ Goal parked on pid ..."; the turn after it posts nothing."""
    from hermes_cli.goal_command import _wait as goal_wait_command

    mgr = _new_goal("park-manual-wait")
    reply = goal_wait_command(mgr, f"{live_pids[0]} CI")
    assert reply.output.startswith("⏳ Goal parked on pid")
    assert _parked_turn(mgr)["message"] == ""


def test_manual_goal_wait_keeps_a_concurrent_edit(hermes_home, live_pids):
    """The `/goal wait` announcement is saved in the barrier's own write: a `/subgoal add` from another
    manager that lands after the barrier is saved is not erased by a second save of a stale snapshot."""
    from hermes_cli.goals import manager as goals
    from hermes_cli.goal_command import _wait as goal_wait_command

    mgr = _new_goal("park-manual-wait-edit")
    real = goals._require_completion_turn

    def _edit_between(**kw):
        goals.GoalManager(session_id="park-manual-wait-edit").add_subgoal("verify artifacts")
        return real(**kw)

    with patch.object(goals, "_require_completion_turn", side_effect=_edit_between):
        goal_wait_command(mgr, f"{live_pids[0]} CI")
    reloaded = goals.GoalManager(session_id="park-manual-wait-edit")
    assert "verify artifacts" in reloaded._state.subgoals
    assert _parked_turn(reloaded)["message"] == ""


def test_new_pid_same_reason_is_a_new_park(hermes_home, live_pids):
    """A judge park on a different process is a new park even when the reason folds the same."""
    from hermes_cli.goals import manager as goals

    mgr = _new_goal("park-new-pid")
    a, b = live_pids
    with patch.object(goals, "judge_goal", return_value=("wait", f"CI watcher pid {a}", False, {"pid": a}, False)):
        assert mgr.evaluate_after_turn("started CI")["message"].startswith("⏳ Goal parked")
    mgr.stop_waiting()
    with patch.object(goals, "judge_goal", return_value=("wait", f"CI watcher pid {b}", False, {"pid": b}, False)):
        assert mgr.evaluate_after_turn("restarted CI")["message"].startswith("⏳ Goal parked")
    assert _parked_turn(mgr)["message"] == ""


def test_park_after_resume_is_a_new_park(hermes_home):
    mgr = _new_goal("park-after-resume")
    assert _judge_park(mgr, 900, "readers deleg_x")["message"]
    mgr.pause("operator pause")
    mgr.resume()
    assert _judge_park(mgr, 900, "readers deleg_x")["message"].startswith("⏳ Goal parked")
