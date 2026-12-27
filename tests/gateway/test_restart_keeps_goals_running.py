"""A gateway restart leaves every goal running and resumes a cut turn without asking (t_edecf89e).

Live drill 2026-12-27: a goal turn cut by the drain queued a continuation, the draining gateway refused
it, and the refusal was ledgered as the turn's answer, so the next boot cleared ``resume_pending`` and
nothing resumed. A resumed turn cut again before any tool call finished asked the user, and a goal whose
resume fell back to asking sat idle until its check-in.
"""

import asyncio
from unittest.mock import patch

import pytest

from gateway import delivery_ledger
from gateway.auto_resume import InterruptedTurnAssessment
from gateway.fork_ext import restart_followups
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.turn_context import TurnContext
from tests.gateway.test_auto_continue_interrupted_turns import (
    _entry, _mark_pending, _rowid_credits, _runner, _seed_session, _tool_call,
)
from tests.gateway.test_turn_lease_flush_window import SESSION_ID, _msg, _Rig, _wait_for
from hermes_cli.goals import GoalManager, manager as goals
from hermes_cli.loops import LoopManager

_CUT = {"final_response": "Operation interrupted.", "messages": [], "api_calls": 3, "history_offset": 0,
        "completed": False, "interrupted": True}
_FINISHED = {"final_response": "step done", "messages": [], "api_calls": 3, "history_offset": 0, "completed": True}
_CUT_TAIL = [
    {"role": "user", "content": "run the migration"},
    {"role": "assistant", "content": "", "tool_calls": [_tool_call("terminal", arguments='{"command":"./migrate.sh"}')]},
    {"role": "assistant", "content": "Operation interrupted.", "finish_reason": "interrupt_close"},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    goals._DB_CACHE.clear()
    assert goals._get_session_db() is not None  # warm outside the loop, see test_goal_verdict_send.py
    yield tmp_path
    goals._DB_CACHE.clear()


@pytest.fixture
def ledgered(monkeypatch):
    rows = []
    real = delivery_ledger.record_obligation

    def record(**kwargs):
        rows.append(kwargs["content"])
        return real(**kwargs)

    monkeypatch.setattr(delivery_ledger, "record_obligation", record)
    return rows


def _drain_rig(monkeypatch, home, result):
    """Real handler, adapter and post-turn hooks; a plain stop begins draining while the turn runs."""
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "-1001")  # no set-a-home-channel hint among the sends
    rig = _Rig(monkeypatch, home)
    runner = rig.runner
    runner.chat_queue_in_process = True
    runner.session_store.lookup_by_session_key.return_value = None  # no /stop on record
    del runner._run_post_turn_hooks

    async def run_agent(message, **kwargs):
        rig.calls.append(message)
        runner._draining = True
        runner._release_running_agent_state(kwargs["session_key"], run_generation=kwargs["run_generation"])
        return dict(result)

    runner._run_agent = run_agent
    return rig


async def _goal_turn(rig):
    await asyncio.to_thread(GoalManager(SESSION_ID).set, "land the queue")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "more to do", False, None, False)):
        await rig.adapter.handle_message(_msg("start"))
        await _wait_for(lambda: rig.calls and not rig.adapter._active_sessions, "the turn to end", timeout=20)


@pytest.mark.asyncio
async def test_goal_turn_cut_by_the_drain_sends_and_ledgers_nothing(home, monkeypatch, ledgered):
    rig = _drain_rig(monkeypatch, home, _CUT)
    await _goal_turn(rig)
    assert rig.adapter.sent == []
    assert ledgered == []  # a row here makes the next boot clear resume_pending
    rig.runner.session_store.clear_resume_pending.assert_not_called()
    assert restart_followups.take_followups()[0] == []  # the boot resume continues it, once
    state = await asyncio.to_thread(goals.load_goal, SESSION_ID)
    assert state.status == "active" and state.turns_used == 0


@pytest.mark.asyncio
async def test_goal_turn_finished_in_the_drain_continues_after_the_boot(home, monkeypatch, ledgered):
    rig = _drain_rig(monkeypatch, home, _FINISHED)
    await _goal_turn(rig)
    assert rig.adapter.sent == ["step done"] and ledgered == ["step done"]
    records, _stale = restart_followups.take_followups()
    assert [r["text"].splitlines()[0] for r in records] == ["[Continuing toward your standing goal]"]
    assert records[0]["event"]["internal"] is True and records[0]["event"]["_goal_round"]


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [False, True])
async def test_drain_refusal_is_never_a_turns_answer(home, monkeypatch, ledgered, internal):
    rig = _drain_rig(monkeypatch, home, _FINISHED)
    rig.runner._draining = True
    await rig.adapter.handle_message(_msg("hello", internal=internal))
    await _wait_for(lambda: not rig.adapter._active_sessions, "the refusal", timeout=20)
    assert rig.calls == [] and ledgered == []
    assert [("not accepting new work" in text) for text in rig.adapter.sent] == ([] if internal else [True])


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [False, True])
async def test_busy_drain_notice_goes_to_people_only(home, monkeypatch, internal):
    rig = _drain_rig(monkeypatch, home, _FINISHED)
    rig.runner._draining = True
    await rig.runner._send_busy_drain_notice(_msg("hello", internal=internal), "k", "interrupt")
    assert len(rig.adapter.sent) == (0 if internal else 1)


async def _boot(home, monkeypatch, *, cut_again=False):
    """One boot over the stored session: its resume mode, after the resumed turn was cut again."""
    runner, _adapter, db = _runner(home, monkeypatch)
    entry = _entry(runner)
    if not cut_again:
        _seed_session(db, entry, _CUT_TAIL)
        _mark_pending(runner, entry, "shutdown_timeout")
    assert await runner._prepare_auto_resume_decisions() == 1
    assert runner._schedule_resume_pending_sessions() == 1
    await asyncio.gather(*runner._background_tasks)
    db.append_message(entry.session_id, "user", "")
    db.append_message(entry.session_id, "assistant", "Operation interrupted.", finish_reason="interrupt_close")
    db.close()
    return runner._startup_resume_modes[entry.session_key]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,bound,autos", [("always", None, 3), ("always", 1, 1), ("always", 2, 2), ("auto", None, 0)])
async def test_cut_turn_resumes_up_to_the_per_turn_bound(tmp_path, monkeypatch, mode, bound, autos):
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    if bound:
        (tmp_path / "config.yaml").write_text(
            f"agent:\n  auto_resume_max_attempts_per_turn: {bound}\n", encoding="utf-8")
    boots = [await _boot(tmp_path, monkeypatch, cut_again=n > 0) for n in range(autos + 1)]
    assert [b["mode"] for b in boots] == ["auto"] * autos + ["prompt"]
    assert len(_rowid_credits(tmp_path)) == autos
    if mode == "always":
        assert "already auto-continued" in boots[-1]["reason"]


def _resume_note(runner, entry, message=""):
    history = [{"role": "user", "content": "run the migration"},
               {"role": "assistant", "content": "", "finish_reason": "interrupt_close"}]
    ctx = TurnContext(source=entry.origin, session_id=entry.session_id, session_key=entry.session_key,
                      history=history, message=message, user_config={})
    turn = TurnRunner(runner, ctx)
    turn._resume_note_interactive = lambda: True
    agent = type("Agent", (), {"_resume_summary_only": False})()
    turn._prepare_turn_message(history, agent)
    return ctx.message, agent._resume_summary_only


@pytest.mark.parametrize("standing", ["goal", "loop", "paused goal", None])
def test_prompt_fallback_asks_only_without_a_goal_or_loop(home, monkeypatch, standing):
    runner, _adapter, db = _runner(home, monkeypatch)
    assert isinstance(runner, GatewayRunner)
    entry = _entry(runner)
    _mark_pending(runner, entry, "shutdown_timeout")
    runner._startup_resume_modes = {entry.session_key: {
        "mode": "prompt", "reason": "credit spent", "always_credit_spent": True}}
    if standing == "loop":
        LoopManager(entry.session_id).set("check the deploy", interval_seconds=300)
    elif standing:
        GoalManager(entry.session_id).set("land the queue")
        if standing == "paused goal":
            GoalManager(entry.session_id).pause()
    note, tools_blocked = _resume_note(runner, entry)
    continues = standing in ("goal", "loop")
    assert ("wait for the user" in note) is not continues
    assert ("check the effect of any unanswered action" in note) is continues
    assert tools_blocked is not continues
    note, _ = _resume_note(runner, entry, "status?")
    assert note.endswith("\n\nstatus?")
    assert ("offer to pick it up" in note) is not continues
    db.close()


def test_configured_prompt_mode_still_asks_with_a_goal(home, monkeypatch):
    """``resume_interrupted_turns: prompt`` is the operator's choice to be asked, not a fallback."""
    runner, _adapter, db = _runner(home, monkeypatch)
    entry = _entry(runner)
    _mark_pending(runner, entry, "shutdown_timeout")
    runner._startup_resume_modes = {entry.session_key: {"mode": "prompt", "reason": None}}
    GoalManager(entry.session_id).set("land the queue")
    note, tools_blocked = _resume_note(runner, entry)
    assert "wait for the user" in note and tools_blocked
    db.close()


_UNFINISHED_WRITE = [
    {"role": "user", "content": "run the migration"},
    {"role": "assistant", "content": "", "tool_calls": [_tool_call("write_file")]},
    {"role": "assistant", "content": "Operation interrupted.", "finish_reason": "interrupt_close"},
]
_SAFE_TAIL = [_CUT_TAIL[0], _CUT_TAIL[2]]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,standing,case,reason,continues", [
    ("always", "goal", "spent", "already auto-continued", True),
    ("auto", "goal", "spent", "already auto-continued", False),
    ("auto", "loop", "unfinished write", "incomplete mutating tool call: write_file", False),
    ("always", "goal", "unclassified", "not classified at schedule time", False),
    ("always", "goal", "no rowid", "no stable assistant rowid", False),
    ("always", "goal", "unrecorded", "could not be recorded", False),
    ("always", "goal", "ledger lost", "already auto-continued", False),  # has_attempt fails closed
])
async def test_only_always_with_spent_credit_skips_the_ask(tmp_path, monkeypatch, mode, standing, case, reason, continues):
    """Prism P1 on #1815: standing work answers a spent ``always`` credit, never a safety refusal."""
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    runner, _adapter, db = _runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    _seed_session(db, entry, _UNFINISHED_WRITE if case == "unfinished write" else _SAFE_TAIL)
    _mark_pending(runner, entry, "shutdown_timeout")
    assert await runner._prepare_auto_resume_decisions() == 1
    decisions, store = runner._auto_resume_decisions, runner._get_auto_resume_attempt_store()
    rowid = decisions[entry.session_key].turn_rowid
    store.path.parent.mkdir(parents=True, exist_ok=True)
    arrange = {
        "spent": lambda: [store.consume(entry.session_key, rowid, 3) for _ in range(3)],
        "unclassified": decisions.clear,
        "no rowid": lambda: decisions.update(
            {entry.session_key: InterruptedTurnAssessment(turn_rowid=None, auto_eligible=True)}),
        "unrecorded": lambda: monkeypatch.setattr(store, "consume", lambda *_a: False),
        "ledger lost": lambda: store.path.write_text("{torn", encoding="utf-8"),
    }
    arrange.get(case, lambda: None)()
    if standing == "loop":
        await asyncio.to_thread(LoopManager(entry.session_id).set, "check the deploy", interval_seconds=300)
    else:
        await asyncio.to_thread(GoalManager(entry.session_id).set, "land the queue")
    assert runner._schedule_resume_pending_sessions() == 1
    await asyncio.gather(*runner._background_tasks)
    disposition = runner._startup_resume_modes[entry.session_key]
    assert disposition["mode"] == "prompt" and reason in disposition["reason"]
    note, summary_only = await asyncio.to_thread(_resume_note, runner, entry)
    assert ("wait for the user" in note) is not continues
    assert ("do NOT stop to ask" in note) is continues
    assert summary_only is not continues
    db.close()
