"""Regression: completed work between two interruptions is not a replay."""
import asyncio

import pytest

from gateway.auto_resume import assess_interrupted_turn, describe_inflight_tool_calls
from gateway.run_turn_runner import TurnRunner
from tests.gateway.test_boot_resume_attempt_cap import _runner as dispatch_runner
from gateway.turn_context import TurnContext
from session_rules.recovery import DANGLING_NOTICES
from tests.gateway.test_auto_continue_interrupted_turns import (
    _runner, _entry, _seed_session, _mark_pending, _tool_call,
)


@pytest.mark.parametrize("content", [DANGLING_NOTICES[0], '{"status":"timeout"}', '{"code":"transport_outcome_unknown"}',
                                     '{"outcome_uncertain":true}'])
def test_unknown_write_is_never_credited_or_hidden(content):
    history = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
               {"id": 2, "role": "user", "content": ""},
               {"id": 3, "role": "assistant", "tool_calls": [_tool_call("write_file", "save")]},
               {"id": 4, "role": "tool", "tool_call_id": "save", "content": content}]
    decision = assess_interrupted_turn(history)
    assert not decision.auto_eligible and decision.turn_rowid == 1
    assert "check its effect" in (describe_inflight_tool_calls(history) or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "always"])
@pytest.mark.parametrize("result", ["read receipt", DANGLING_NOTICES[0], "[Command interrupted]",
                                     '{"status":"cancelled"}', '{"exit_code":124}', None])
async def test_progress_not_empty_recovery_renews_once(tmp_path, monkeypatch, mode, result):
    (tmp_path / "config.yaml").write_text("agent:\n  auto_resume_max_attempts_per_turn: 1\n", encoding="utf-8")  # one credit per checkpoint
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    first, _, db = _runner(tmp_path, monkeypatch)
    entry = _entry(first)
    sid, key = entry.session_id, entry.session_key
    _seed_session(db, entry, [
        {"role": "user", "content": "finish my games"},
        {"role": "assistant", "content": "", "finish_reason": "interrupt_close"},
    ])
    _mark_pending(first, entry, "shutdown_timeout")
    assert await first._prepare_auto_resume_decisions() == 1
    assert first._schedule_resume_pending_sessions() == 1
    assert first._startup_resume_modes[key]["mode"] == "auto"
    await asyncio.gather(*first._background_tasks)
    db.append_message(sid, "user", "")
    db.append_message(sid, "assistant", "", tool_calls=[_tool_call("read_file", "step")])
    if result is not None:
        db.append_message(sid, "tool", result, tool_call_id="step")
    db.append_message(sid, "assistant", "", tool_calls=[_tool_call("read_file", "wait")])
    db.close()
    for expected in ["auto" if result == "read receipt" else "prompt", "prompt"]:
        fresh, _, db = _runner(tmp_path, monkeypatch)
        fresh.session_store._ensure_loaded()
        assert await fresh._prepare_auto_resume_decisions() == 1
        assert fresh._schedule_resume_pending_sessions() == 1
        assert fresh._startup_resume_modes[key]["mode"] == expected
        await asyncio.gather(*fresh._background_tasks)
        db.append_message(sid, "user", "")
        db.append_message(sid, "assistant", "", finish_reason="interrupt_close")
        db.close()


@pytest.mark.parametrize("mode,blocked", [("always", None), ("prompt", None), ("always", "stop"),
                                         ("always", "veto"), ("always", "suspended")])
def test_human_arrives_before_synthetic_dispatch(tmp_path, monkeypatch, mode, blocked):
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    runner, _, db = _runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    _mark_pending(runner, entry, "shutdown_timeout")
    if blocked == "stop":
        entry.user_stopped_at = 1
    if blocked == "suspended":
        entry.suspended = True
    if blocked == "veto":
        runner._startup_resume_modes = {entry.session_key: {"mode": "prompt", "reason": "credit spent"}}
    history = [{"role": "user", "content": "build it"},
               {"role": "assistant", "content": "", "finish_reason": "interrupt_close"}]
    ctx = TurnContext(source=entry.origin, session_id=entry.session_id, session_key=entry.session_key,
                      history=history, message="status?", inbound_message_id="42", user_config={})
    turn = TurnRunner(runner, ctx)
    turn._resume_note_interactive = lambda: True
    raw, _ = turn._prepare_turn_message(history)
    assert ctx.message is not None
    assert raw == "status?" and ctx.message.endswith("\n\nstatus?")
    assert "NEW message below FIRST" in ctx.message
    assert ("CONTINUE that work unless" in ctx.message) == (mode == "always" and blocked is None)
    db.close()


@pytest.mark.asyncio
async def test_restart_dispatches_once_and_names_only_unfinished_action(tmp_path, monkeypatch):
    """Two disk reloads through actual startup dispatch, with transport captured at handle_message."""
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", "always")
    monkeypatch.setenv("HERMES_AUTO_RESUME_MAX_ATTEMPTS", "2")
    initial, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(initial)
    key, sid = entry.session_key, entry.session_id
    _seed_session(db, entry, [{"role": "user", "content": "finish the project"},
                              {"role": "assistant", "content": "", "finish_reason": "interrupt_close"}])
    _mark_pending(initial, entry, "shutdown_timeout")
    db.close()
    for generation in range(3):
        runner, adapter, db = dispatch_runner(tmp_path, monkeypatch)
        runner.session_store._ensure_loaded()
        assert await runner._prepare_auto_resume_decisions() == 1
        notes = []

        async def capture(event):
            history = await runner._stored_message_rows(sid)
            ctx = TurnContext(source=event.source, session_id=sid, session_key=key,
                              history=history, message=event.text, user_config={})
            turn = TurnRunner(runner, ctx)
            turn._resume_note_interactive = lambda: True
            raw, _ = turn._prepare_turn_message(history)
            assert raw == ""
            notes.append(ctx.message)

        adapter.handle_message = capture
        count = runner._schedule_resume_pending_sessions()
        await asyncio.gather(*list(runner._background_tasks))
        if generation == 2:
            assert count == 0 and not notes  # independent session cap still holds
            db.close()
            break
        assert count == 1 and len(notes) == 1
        assert "continue your interrupted work now" in notes[0]
        assert runner._schedule_resume_pending_sessions() == 0
        if generation:
            assert "still-pending" in notes[0] and "already-saved" not in notes[0]
            assert "check its effect" in notes[0]
        db.append_message(sid, "user", "")
        call_id = f"saved-{generation}"
        db.append_message(sid, "assistant", "", tool_calls=[
            _tool_call("write_file", call_id, '{"path":"already-saved"}')])
        db.append_message(sid, "tool", "saved", tool_call_id=call_id)
        db.append_message(sid, "assistant", "", tool_calls=[
            _tool_call("terminal", f"wait-{generation}", '{"command":"still-pending"}')])
        runner.session_store.mark_resume_pending(key, "shutdown_timeout")
        db.close()
