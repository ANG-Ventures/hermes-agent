"""Regression: completed work between two interruptions is not a replay."""
import asyncio
import json

import pytest

from agent.prompt_builder import steer_user_row
from agent.tool_dispatch_helpers import _maybe_wrap_untrusted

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
async def test_a_saved_steer_does_not_stop_the_turn_it_landed_in_from_resuming(tmp_path, monkeypatch, mode):
    """Killed while the model answers a /steer: the steer is the last row, after a finished tool batch."""
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    runner, _, db = _runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    _seed_session(db, entry, [{"role": "user", "content": "finish my games"}])
    db.append_message(entry.session_id, "assistant", "", tool_calls=[_tool_call("read_file", "step")])
    db.append_message(entry.session_id, "tool", "read receipt", tool_call_id="step")
    steer = steer_user_row("use the other file", agent=None)
    db.append_message(entry.session_id, "user", steer["content"], display_kind=steer["display_kind"])
    _mark_pending(runner, entry, "shutdown_timeout")
    assert await runner._prepare_auto_resume_decisions() == 1
    assert runner._schedule_resume_pending_sessions() == 1
    assert runner._startup_resume_modes[entry.session_key]["mode"] == "auto"
    await asyncio.gather(*runner._background_tasks)


def test_work_done_after_a_steer_in_a_resumed_turn_is_progress():
    steer = {"id": 3, **steer_user_row("use the other file", agent=None)}
    history = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
               {"id": 2, "role": "user", "content": ""}, steer,
               {"id": 4, "role": "assistant", "tool_calls": [_tool_call("read_file", "step")]},
               {"id": 5, "role": "tool", "tool_call_id": "step", "content": "read receipt"}]
    assert assess_interrupted_turn(history).turn_rowid == 4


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


def test_a_marked_chat_whose_turn_already_runs_is_logged_when_it_is_not_scheduled(tmp_path, monkeypatch, caplog):
    runner, _, db = _runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    _mark_pending(runner, entry, "restart_timeout")
    runner._session_state(entry.session_key).turn.agent = object()
    with caplog.at_level("INFO", logger="gateway.run"):
        assert runner._schedule_resume_pending_sessions() == 0
    assert [r.getMessage() for r in caplog.records if "Auto-resume not scheduled" in r.getMessage()] == [
        f"Auto-resume not scheduled for {entry.session_key}: a turn is already running, started by a replayed or "
        "new message"]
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
        db.append_message(sid, "tool", '{"verified":true}', tool_call_id=call_id)
        db.append_message(sid, "assistant", "", tool_calls=[
            _tool_call("terminal", f"wait-{generation}", '{"command":"still-pending"}')])
        runner.session_store.mark_resume_pending(key, "shutdown_timeout")
        db.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [3, 0])
@pytest.mark.parametrize("mode,crash,one_credit,stalled_mode", [
    ("always", False, False, "auto"),  # #1815: another attempt, but NOT another checkpoint
    ("always", False, True, "prompt"),
    ("auto", True, False, "prompt"),
    ("prompt", False, False, "prompt"),
])
async def test_four_cut_turns_then_stalled_goal(tmp_path, monkeypatch, mode, crash, one_credit, stalled_mode, cap):
    from unittest.mock import MagicMock, patch

    from gateway.stuck_loop_counts import read_restart_failure_counts
    from hermes_cli.goals.manager import GoalManager

    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", mode)
    monkeypatch.setenv("HERMES_AUTO_RESUME_MAX_ATTEMPTS", str(cap))
    if one_credit:
        (tmp_path / "config.yaml").write_text("agent:\n  auto_resume_max_attempts_per_turn: 1\n", encoding="utf-8")
    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key, sid = entry.session_key, entry.session_id
    _seed_session(db, entry, [{"role": "user", "content": "finish the project"}])
    await asyncio.to_thread(GoalManager(sid).set, "finish the project", max_turns=20)
    tokens = set()
    observations = []
    for cut in range(1, 7):
        token = runner.session_store.mark_turn_active(key)
        assert token and token not in tokens
        tokens.add(token)
        if cut > 1:
            db.append_message(sid, "user", "")
            call_id = f"step-{cut}"
            args = f'{{"command":"make step-{cut}"}}'
            name = "terminal"
            result = '{"exit_code":0}'
            if crash and cut <= 4:
                name = "web_search"
                args = json.dumps({"query": f"step {cut}"})
                result = _maybe_wrap_untrusted(name, json.dumps({"success": True, "data": {"web": [{"title": str(cut)}]}}))
            elif cut > 4 and mode != "prompt":
                args = json.dumps({"command": "exit 1", "background": cut == 5})
                result = json.dumps({"output": "Background process started", "exit_code": 0,
                                     "pid": cut, "session_id": call_id, "auto_backgrounded": cut == 6})
            elif cut > 4:
                result = '{"exit_code":1}'
            db.append_message(sid, "assistant", "", tool_calls=[_tool_call(name, call_id, args)])
            db.append_message(sid, "tool", result, tool_call_id=call_id)
        db.append_message(sid, "assistant", "", finish_reason="interrupt_close")
        db.close()
        if not crash:
            runner._restart_drain_timeout = 0.01
            agent = MagicMock()
            agent.interrupt.side_effect = lambda *a, **kw: runner._running_agents.clear()
            runner._running_agents = {key: agent}
            with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
                await runner.stop()

        runner, adapter, db = dispatch_runner(tmp_path, monkeypatch)
        runner.session_store._ensure_loaded()
        await runner._recover_unclean_sessions()
        runner._suspend_stuck_loop_sessions()
        suspended = runner.session_store._entries[key].suspended
        await runner._prepare_auto_resume_decisions()
        scheduled = runner._schedule_resume_pending_sessions()
        if scheduled:
            expected = stalled_mode if cut > 4 else ("prompt" if mode == "prompt" else "auto")
            assert runner._startup_resume_modes[key]["mode"] == expected
        await asyncio.gather(*list(runner._background_tasks))
        attempts = runner._get_auto_resume_attempt_store().session_attempt_count(key)
        strikes = read_restart_failure_counts(runner._stuck_loop_counts_path()).get(key, 0)
        observations.append((cut, suspended, scheduled, adapter.handle_message.await_count, strikes, attempts))
        assert await asyncio.to_thread(GoalManager(sid).is_active)
        if cut == 6:
            assert observations[-1] == (6, 1, 0, 0, 0, 2 if cap else 0), observations
            break
        assert observations[-1][1:4] == (0, 1, 1), observations
    assert [row[4:] for row in observations[:-1]] == [(1, 1 if cap else 0)] * 4 + [(2, 2 if cap else 0)]
    db.close()

@pytest.mark.parametrize("result", [
    '{"exit_code":0,"skipped":true}', '{"exit_code":0,"failed":true}', '{"exit_code":1}', '{"error":"failed"}', '{"success":false}', '{"status":"skipped"}',
    '{"exit_code":0}{"error":"failed"}', '{"exit_code":0}\n{"failed":true}',
    '{"outcome_uncertain":true}', '[Tool execution skipped — interrupted]', '{"verified":false}', "", "{}",
])
def test_failed_receipt_never_moves_checkpoint(result):
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [_tool_call("terminal", "x", '{"command":"pwd"}')]},
            {"id": 4, "role": "tool", "tool_call_id": "x", "content": result}]
    assert assess_interrupted_turn(rows).turn_rowid == 1


def test_restart_and_replayed_call_id_do_not_advance_checkpoint():
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for batch, call_id, args in [(3, "x", '{"command":"pwd"}'), (5, "x", '{"command":"pwd"}'),
                                 (6, "copy", '{"command":"pwd"}'),
                                 (7, "y", '{"command":"python3 safe-restart.py"}'),
                                 (9, "z", '{"command":"hermes gateway restart"}')]:
        rows.extend([{"id": batch, "role": "assistant", "tool_calls": [_tool_call("terminal", call_id, args)]},
                     {"id": batch + 1, "role": "tool", "tool_call_id": call_id, "content": '{"exit_code":0}'}])
        assert assess_interrupted_turn(rows).turn_rowid == 3
    rows.extend([{"id": 11, "role": "assistant", "tool_calls": [_tool_call("terminal", "new", '{"command":"pwd"}')]},
                 {"id": 12, "role": "tool", "tool_call_id": "new", "content": '{"exit_code":0,"output":"/changed"}'}])
    # Output alone cannot support unlimited retries. Changing the workdir can.
    assert assess_interrupted_turn(rows).turn_rowid == 3
    moved = _tool_call("terminal", "new", '{"command":"pwd","workdir":"/changed"}')
    rows[-2] = {"id": 11, "role": "assistant", "tool_calls": [moved]}
    assert assess_interrupted_turn(rows).turn_rowid == 11


def test_terminal_replay_cannot_earn_credit_by_changing_timeout_or_receipt_format():
    rows = [
        {"id": 1, "role": "assistant", "tool_calls": [_tool_call("terminal", "original", '{"command":"pwd"}')]},
        {"id": 2, "role": "tool", "tool_call_id": "original", "content": '{"exit_code":0,"output":"/repo"}'},
        {"id": 3, "role": "assistant", "finish_reason": "interrupt_close"},
        {"id": 4, "role": "user", "content": ""},
        {"id": 5, "role": "assistant", "tool_calls": [
            _tool_call("terminal", "retry", '{"command":"pwd","timeout":10}')]},
        {"id": 6, "role": "tool", "tool_call_id": "retry", "content": '{ "output": "/repo", "exit_code": 0 }'},
    ]
    assert assess_interrupted_turn(rows).turn_rowid == 3


@pytest.mark.parametrize("name,payload,expected", [
    ("web_search", {"success": True, "data": {"web": [{"title": "done"}]}}, 3),
    ("web_search", {"success": False, "error": "search failed"}, 1),
    ("web_extract", {"results": [{"content": "page contents", "error": None}]}, 3),
    ("web_extract", {"results": [{"error": "inaccessible page"}]}, 1),
])
def test_web_storage_wrapper(name, payload, expected):
    text = _maybe_wrap_untrusted(name, json.dumps(payload))
    assert text.startswith("<untrusted_tool_result")
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [_tool_call(name, "x")]},
            {"id": 4, "role": "tool", "tool_call_id": "x", "content": text}]
    assert assess_interrupted_turn(rows).turn_rowid == expected
    assert rows[-1]["content"] == text


def test_verified_writes_distinguish_effect_not_call_id():
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for batch, path, expected in [(3, "one", 3), (5, "two", 5), (7, "two", 5), (9, "./two", 5)]:
        args = json.dumps({"path": path, "content": "ok"}, sort_keys=batch == 7)
        call = _tool_call("write_file", str(batch), args)
        rows.extend([{"id": batch, "role": "assistant", "tool_calls": [call]},
                     {"id": batch + 1, "role": "tool", "tool_call_id": str(batch),
                      "content": '{"bytes_written":2,"verified":true}'}])
        assert assess_interrupted_turn(rows).turn_rowid == expected


@pytest.mark.parametrize("command", ["date", "env date", "sh -c 'date'"])
def test_date_poll_is_not_verified_work(command):
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for n in (3, 5, 7):
        call = _tool_call("terminal", str(n), json.dumps({"command": command}))
        rows.extend([{"id": n, "role": "assistant", "tool_calls": [call]},
                     {"id": n + 1, "role": "tool", "tool_call_id": str(n),
                      "content": json.dumps({"exit_code": 0, "output": str(n)})}])
        assert assess_interrupted_turn(rows).turn_rowid == 1


@pytest.mark.parametrize("command", ["uptime", "cat /proc/uptime", "make date", "grep date report.txt"])
def test_repeat_command_output_is_not_another_step(command):
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for n in (3, 5, 7, 9):
        call = _tool_call("terminal", str(n), json.dumps({"command": command}))
        rows.extend([{"id": n, "role": "assistant", "tool_calls": [call]},
                     {"id": n + 1, "role": "tool", "tool_call_id": str(n),
                      "content": json.dumps({"exit_code": 0, "output": str(n)})}])
        assert resume_progress_checkpoint(rows) == 3


@pytest.mark.parametrize("result", [None, '{"outcome_uncertain":true}', '{"verified":false}', '{"success":true}'])
def test_read_does_not_hide_unverified_write(result):
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [
                _tool_call("read_file", "read"), _tool_call("write_file", "save")]},
            {"id": 4, "role": "tool", "tool_call_id": "read", "content": '{"content":"new"}'}]
    if result is not None:
        rows.append({"id": 5, "role": "tool", "tool_call_id": "save", "content": result})
    assert resume_progress_checkpoint(rows) is None
    rows[4:] = [{"id": 5, "role": "tool", "tool_call_id": "save",
                 "content": '{"verified":true,"bytes_written":3}'}]
    assert resume_progress_checkpoint(rows) == 3


@pytest.mark.parametrize("receipt", [None, '{"outcome_uncertain":true}', '{"verified":false}'])
def test_later_batch_cannot_clear_uncertain_write(receipt):
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [_tool_call("write_file", "save")]}]
    if receipt is not None:
        rows.append({"id": 4, "role": "tool", "tool_call_id": "save", "content": receipt})
    rows.extend([{"id": 5, "role": "assistant", "tool_calls": [_tool_call("read_file", "later")]},
                 {"id": 6, "role": "tool", "tool_call_id": "later", "content": '{"content":"fresh"}'}])
    assert resume_progress_checkpoint(rows) is None


def test_read_progress_counts_new_file_ranges_not_changing_output():
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for i, offset, body, expected in [(3, 1, "1|a\n2|b", 3), (5, 1, "1|tick", 3),
                                      (7, 2, "2|b", 3), (9, 3, "3|c", 9)]:
        args = json.dumps({"path": "progress.log", "offset": offset})
        rows.extend([{"id": i, "role": "assistant", "tool_calls": [_tool_call("read_file", str(i), args)]},
                     {"id": i+1, "role": "tool", "tool_call_id": str(i), "content": json.dumps({"content": body})}])
        assert resume_progress_checkpoint(rows) == expected


def test_aliases_and_execution_modes_do_not_renew_command_credit():
    from gateway.auto_resume import _progress_receipts

    def evidence(name, args, result):
        return _progress_receipts(_tool_call(name, "step", json.dumps(args)),
                                  {"role": "tool", "content": json.dumps(result)})

    done = {"exit_code": 0, "output": "ok"}
    step = evidence("terminal", {"command": "make", "workdir": "/repo"}, done)
    assert step and step == evidence("terminal", {"command": "make", "workdir": "/repo/."}, done)
    assert step < evidence("process_manage", {"action": "wait", "session_id": "p"}, done | {
        "command": "make", "cwd": "/repo/./.", "status": "exited", "completion_reason": "exited"})


def test_plain_read_same_range_is_not_progress():
    from gateway.auto_resume import _progress_receipts

    def receipt(limit, body):
        call = _tool_call("read_file", "r", json.dumps({"path": "log", "limit": limit}))
        return _progress_receipts(call, {"role": "tool", "content": body})

    assert receipt(1, "old") == receipt(2, "new") == receipt(1, '{"content":"new"}')


@pytest.mark.parametrize("case,expected", [("landed", None), ("reused", None), ("skipped", 6)])
def test_write_evidence_survives_incomplete_batch(case, expected):
    from gateway.auto_resume import resume_progress_checkpoint

    def save(key):
        return _tool_call("write_file", key, '{"path":"out","content":"x"}')

    landed = '{"verified":true,"bytes_written":1}'
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [_tool_call("read_file", "r"),
                                                         save("r" if case == "reused" else "w")]},
            {"id": 4, "role": "tool", "tool_call_id": "r", "content": '{"error":"missing"}'}]
    if case == "landed":
        rows.append({"id": 5, "role": "tool", "tool_call_id": "w", "content": landed})
    if case == "skipped":
        rows.append({"id": 5, "role": "tool", "tool_call_id": "w", "effect_disposition": "none",
                     "content": '{"skipped":true}'})
    later = save("retry") if case == "landed" else _tool_call("read_file", "retry")
    rows.extend([{"id": 6, "role": "assistant", "tool_calls": [later]},
                 {"id": 7, "role": "tool", "tool_call_id": "retry",
                  "content": landed if case == "landed" else '{"content":"fresh"}'}])
    assert resume_progress_checkpoint(rows) == expected


@pytest.mark.parametrize("kind", ["terminal", "process_manage", "damaged"])
def test_completed_command_or_damaged_batch_cannot_buy_retry(kind):
    from gateway.auto_resume import resume_progress_checkpoint

    args = json.dumps({"command": "make", "action": "wait", "session_id": "p"})
    done = json.dumps({"exit_code": 0, "command": "make", "status": "exited",
                       "completion_reason": "exited", "output": "ok"}) if kind == "process_manage" else '{"exit_code":0}'
    calls = [_tool_call(kind, "one", args), _tool_call("read_file", "missing")]
    rows: list[dict] = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": calls},
            {"id": 4, "role": "tool", "tool_call_id": "one", "content": done},
            {"id": 5, "role": "assistant", "tool_calls": [_tool_call(kind, "two", args)]},
            {"id": 6, "role": "tool", "tool_call_id": "two", "content": done}]
    if kind == "damaged":
        rows[2]["tool_calls"] = {"unparseable": True}
        rows[4]["tool_calls"] = [_tool_call("read_file", "two")]
        rows[5]["content"] = '{"content":"fresh"}'
    assert resume_progress_checkpoint(rows) is None


def test_equivalent_commands_and_moving_tails():
    from gateway.auto_resume import _command_receipt, _progress_receipts

    assert _command_receipt("make test", None) == _command_receipt("make  test", None)
    assert _command_receipt("make # retry 1", None) == _command_receipt("make # retry 2", None)
    assert _command_receipt("echo 'a b'", None) != _command_receipt("echo 'a  b'", None)
    call = _tool_call("read_file", "r", '{"path":"log","offset":-20}')
    assert _progress_receipts(call, {"content": "a"}) == _progress_receipts(call, {"content": "a\nb"})


def test_contradictory_write_results_cannot_reset_recovery():
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "user", "content": ""},
            {"id": 2, "role": "assistant", "tool_calls": [_tool_call("write_file", "w")]},
            {"id": 3, "role": "tool", "tool_call_id": "w", "content": '{"verified":true,"bytes_written":1}'},
            {"id": 4, "role": "tool", "tool_call_id": "w", "content": '{"outcome_uncertain":true}'}]
    assert resume_progress_checkpoint(rows) is None


def test_failed_batch_does_not_spend_read_receipt():
    from gateway.auto_resume import resume_progress_checkpoint

    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [_tool_call("read_file", "a"), _tool_call("read_file", "b")]},
            {"id": 4, "role": "tool", "tool_call_id": "a", "content": '{"content":"ok"}'},
            {"id": 5, "role": "tool", "tool_call_id": "b", "content": '{"error":"missing"}'},
            {"id": 6, "role": "assistant", "tool_calls": [_tool_call("read_file", "retry")]},
            {"id": 7, "role": "tool", "tool_call_id": "retry", "content": '{"content":"ok"}'}]
    assert resume_progress_checkpoint(rows) == 6


def test_search_can_mention_restart_without_invoking_it():
    from gateway.auto_resume import _work_command

    assert _work_command("grep 'gateway restart' docs.md")
    assert not _work_command("echo start && hermes gateway restart")
    assert not _work_command("hermes gateway restart")


def test_same_content_distinct_files():
    from gateway.auto_resume import _progress_receipts

    def read(path):
        return _progress_receipts(_tool_call("read_file", "r", json.dumps({"path": path})),
                                  {"role": "tool", "content": '{"content":"same"}'})

    assert read("a") == read("./a")
    assert read("a") != read("b")


def test_verified_file_evidence_only():
    from gateway.auto_resume import _progress_receipts

    def evidence(tool, limit, content):
        call = _tool_call(tool, "x", json.dumps({"path": "f", "limit": limit}))
        return _progress_receipts(call, {"role": "tool", "content": json.dumps(content)})

    assert not evidence("write_file", 1, {"success": True})
    for text in ["[1]", "<b>ok</b>", "{x}"]:
        result = {"content": text, "total_lines": 1}
        first = evidence("read_file", 10, result)
        assert first and first == evidence("read_file", 20, result)


def test_reused_wait_id_never_makes_an_unresolved_wait_eligible():
    call = _tool_call("process_manage", "same", '{"action":"wait","session_id":"proc_1"}')
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [call]},
            {"id": 4, "role": "assistant", "tool_calls": [call]},
            {"id": 5, "role": "tool", "tool_call_id": "same", "content": json.dumps({
                "status": "exited", "command": "make", "output": "done", "exit_code": 0,
                "completion_reason": "exited", "session_id": "proc_1"})}]
    assert not assess_interrupted_turn(rows).auto_eligible


@pytest.mark.asyncio
async def test_boot_checks_marks_only_and_preserves_request_dedup(tmp_path, monkeypatch):
    from gateway.stuck_loop_counts import _load, credit_interrupted_progress

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key = entry.session_key
    _seed_session(db, entry, [
        {"role": "user", "content": "work"}, {"role": "assistant", "finish_reason": "interrupt_close"},
        {"role": "user", "content": ""}, {"role": "assistant", "tool_calls": [_tool_call("read_file", "read")]},
        {"role": "tool", "tool_call_id": "read", "content": "receipt"},
    ])
    _mark_pending(runner, entry, "shutdown_timeout")
    runner._get_auto_resume_attempt_store().record_session_attempt(key)
    runner._record_restart_replay_mark(key, request_id="first")
    path = runner._stuck_loop_counts_path()
    assert _load(path)[key]["replay_marks"]
    await credit_interrupted_progress(runner)
    runner._record_restart_replay_mark(key, request_id="first")
    assert not _load(path)[key]["replay_marks"]
    assert _load(path)[key]["replay_request_ids"] == ["first"]
    db.close()


def test_cached_web_evidence_is_spent_even_when_query_and_json_change():
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for batch, query, description, expected in [
        (3, "Hermes gateway", "first result", 3),
        (5, "  HERMES   Gateway ", "first result", 3),
        (7, "Hermes gateway", "new information", 7),
    ]:
        call_id = str(batch)
        payload = {"success": True, "data": {"web": [
            {"title": "Guide", "url": "https://example.org", "description": description, "position": batch},
        ]}}
        rows.extend([
            {"id": batch, "role": "assistant", "tool_calls": [
                _tool_call("web_search", call_id, json.dumps({"query": query}))]},
            {"id": batch + 1, "role": "tool", "tool_call_id": call_id, "content": _maybe_wrap_untrusted(
                "web_search", json.dumps(payload, indent=2 if batch == 5 else None, sort_keys=batch == 5))},
        ])
        assert assess_interrupted_turn(rows).turn_rowid == expected


def test_cached_extract_of_redirected_page_is_the_same_receipt():
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""}]
    for batch, url in [(3, "https://example.org/final"), (5, "https://example.org/redirect")]:
        call_id = str(batch)
        payload = {"results": [{"url": url, "content": "same page", "cached": batch == 5}]}
        rows.extend([
            {"id": batch, "role": "assistant", "tool_calls": [
                _tool_call("web_extract", call_id, '{"urls":["https://example.org/redirect"]}')]},
            {"id": batch + 1, "role": "tool", "tool_call_id": call_id,
             "content": _maybe_wrap_untrusted("web_extract", json.dumps(payload))},
        ])
        assert assess_interrupted_turn(rows).turn_rowid == 3


@pytest.mark.parametrize("action,changes,eligible", [
    ("wait", {}, True),
    ("wait", {"session_id": "other"}, False),
    ("wait", {"status": "timeout"}, False),
    ("wait", {"status": "running"}, False),
    ("wait", {"session_id": None}, False),
    ("wait", {"exit_code": 1}, False),
    ("wait", {"exit_code": None}, False),
    ("wait", {"completion_reason": "handle-lost"}, False),
    ("wait", {"termination_source": "process.kill"}, False),
    ("wait", {"outcome_uncertain": True}, False),
    ("wait", {"output": None}, False),
    ("poll", {}, False),
    ("kill", {}, False),
])
def test_only_finalized_process_wait_credits_new_evidence(action, changes, eligible):
    rows = [{"id": 1, "role": "assistant", "finish_reason": "interrupt_close"},
            {"id": 2, "role": "user", "content": ""},
            {"id": 3, "role": "assistant", "tool_calls": [
                _tool_call("terminal", "launch", '{"command":"make","background":true}')]},
            {"id": 4, "role": "tool", "tool_call_id": "launch",
             "content": '{"output":"Background process started","session_id":"proc_1","exit_code":0}'}]
    assert assess_interrupted_turn(rows).turn_rowid == 1
    for batch, process, output, expected in [(5, "proc_1", "", 5), (7, "proc_1", "duplicate", 5),
                                             (9, "proc_2", "", 5), (11, "proc_3", "new result", 5),
                                             (13, "proc_4", "new step", 13)]:
        call_id = str(batch)
        result = {"status": "exited", "exit_code": 0, "completion_reason": "exited",
                  "termination_source": "", "command": "make test" if batch == 13 else "make",
                  "output": output} | changes
        rows.extend([
            {"id": batch, "role": "assistant", "tool_calls": [
                _tool_call("process_manage", call_id, json.dumps({"action": action, "session_id": process}))]},
            {"id": batch + 1, "role": "tool", "tool_call_id": call_id, "content": json.dumps(result)},
        ])
        decision = assess_interrupted_turn(rows)
        assert decision.turn_rowid == (expected if eligible else 1)
        assert decision.auto_eligible is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ['{"exit_code":0}', '{"exit_code":1}'])
async def test_shutdown_credits_receipt_written_during_drain(tmp_path, monkeypatch, receipt):
    from unittest.mock import MagicMock, patch

    from gateway.stuck_loop_counts import add_restart_failure_counts, read_restart_failure_counts

    monkeypatch.setenv("HERMES_RESTART_LOOP_THRESHOLD", "2")
    monkeypatch.setenv("HERMES_AUTO_RESUME_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", "always")
    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key, sid = entry.session_key, entry.session_id
    _seed_session(db, entry, [{"role": "user", "content": "work"},
                              {"role": "assistant", "finish_reason": "interrupt_close"},
                              {"role": "user", "content": ""}])
    runner._resumed_this_boot.add(key)
    runner._record_restart_replay_mark(key)
    runner._get_auto_resume_attempt_store().record_session_attempt(key)
    add_restart_failure_counts(runner._stuck_loop_counts_path(), {key: (sid, "previous")})
    runner.session_store.mark_turn_active(key)
    agent = MagicMock()
    agent.interrupt.side_effect = lambda *a, **kw: runner._running_agents.clear()
    runner._running_agents[key] = agent

    async def drain(*_args):
        assert runner.session_store._entries[key].resume_pending
        assert not runner.session_store._entries[key].suspended
        db.append_message(sid, "assistant", "", tool_calls=[_tool_call("terminal", "build", '{"command":"make"}')])
        db.append_message(sid, "tool", receipt, tool_call_id="build")
        db.append_message(sid, "assistant", "", finish_reason="interrupt_close")
        return dict(runner._running_agents), True

    monkeypatch.setattr(runner, "_drain_active_agents", drain)
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    db.close()

    booted, _, db = dispatch_runner(tmp_path, monkeypatch)
    booted.session_store._ensure_loaded()
    landed = receipt == '{"exit_code":0}'
    assert booted.session_store._entries[key].suspended is (not landed)
    if landed:
        assert read_restart_failure_counts(booted._stuck_loop_counts_path())[key] == 1
        assert booted._get_auto_resume_attempt_store().session_attempt_count(key) == 0
    await booted._recover_unclean_sessions()
    booted._suspend_stuck_loop_sessions()
    await booted._prepare_auto_resume_decisions()
    assert booted._schedule_resume_pending_sessions() == int(landed)
    await asyncio.gather(*list(booted._background_tasks))
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", [0, 1])
async def test_progress_recovers_between_ledger_writes_without_resetting_again(tmp_path, monkeypatch, newer):
    from gateway.stuck_loop_counts import (
        add_restart_failure_counts, credit_interrupted_progress, read_restart_failure_counts,
    )

    monkeypatch.setenv("HERMES_AUTO_RESUME_MAX_ATTEMPTS", "3")
    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key, sid = entry.session_key, entry.session_id
    _seed_session(db, entry, [
        {"role": "user", "content": "work"}, {"role": "assistant", "finish_reason": "interrupt_close"},
        {"role": "user", "content": ""}, {"role": "assistant", "tool_calls": [_tool_call("read_file", "read")]},
        {"role": "tool", "tool_call_id": "read", "content": "receipt"},
    ])
    _mark_pending(runner, entry, "shutdown_timeout")
    path = runner._stuck_loop_counts_path()
    for token in ("first", "second", "third"):
        add_restart_failure_counts(path, {key: (sid, token)})
    store = runner._get_auto_resume_attempt_store()
    store.record_session_attempt(key)

    def lose_attempt_write(*_args):
        raise OSError("lost process between ledger writes")

    with monkeypatch.context() as failure:
        failure.setattr(store, "_persist", lose_attempt_write)
        await credit_interrupted_progress(runner)
    assert read_restart_failure_counts(path)[key] == 1
    assert store.session_attempt_count(key) == 1
    if newer:
        store.record_session_attempt(key)  # prompt accepted after the partial credit
    db.close()

    booted, _, db = dispatch_runner(tmp_path, monkeypatch)
    booted.session_store._ensure_loaded()
    add_restart_failure_counts(path, {key: (sid, "new-cut")})
    await credit_interrupted_progress(booted)
    store = booted._get_auto_resume_attempt_store()
    assert store.session_attempt_count(key) == newer
    assert read_restart_failure_counts(path)[key] == 2
    store.record_session_attempt(key)
    await credit_interrupted_progress(booted)
    assert store.session_attempt_count(key) == newer + 1
    assert read_restart_failure_counts(path)[key] == 2
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_collision", [False, True])
async def test_stop_cutoff_uses_owner_transcript(tmp_path, monkeypatch, launch_collision):
    from hermes_state import SessionDB
    from tests.gateway.restart_test_helpers import make_restart_source

    runner, _, launch = dispatch_runner(tmp_path, monkeypatch)
    secondary = tmp_path / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    runner.config.multiplex_profiles = runner.session_store.config.multiplex_profiles = True
    monkeypatch.setattr(runner.session_store, "_profile_home_for_key", lambda _: secondary)
    source = make_restart_source(chat_id="123")
    source.profile = "secondary"
    entry = runner.session_store.get_or_create_session(source)
    key, sid = entry.session_key, entry.session_id
    assert key == "agent:secondary:telegram:dm:123"
    owner = SessionDB(db_path=secondary / "state.db")
    before_stop = [{"role": "user", "content": "first"}, {"role": "user", "content": "before stop"}]
    owner_ids = _seed_session(owner, entry, before_stop)
    if launch_collision:
        _seed_session(launch, entry, before_stop[:1])
    assert await runner._mark_user_stopped(key, expected_session_id=sid)
    entry = runner.session_store._entries[key]
    assert entry.user_stopped_message_id == owner_ids[-1]
    # Model a recovery hedge with the stop marker still present after an inbound write.
    entry.resume_pending = True
    assert await runner._prepare_boot_resume_work_check() == 1
    assert runner._boot_resume_has_work[key] is False
    owner.append_message(sid, "user", "work after stop")
    assert await runner._prepare_boot_resume_work_check() == 1
    assert runner._boot_resume_has_work[key] is True
    launch.close()
    owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["progress", "missing", "failed"])
async def test_profile_progress(tmp_path, monkeypatch, owner):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from gateway.stuck_loop_counts import (
        add_restart_failure_counts, credit_interrupted_progress, read_restart_failure_counts,
    )
    from hermes_state import SessionDB

    runner, _, launch = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key = "agent:secondary:telegram:dm:123"
    entry = replace(entry, session_key=key, resume_pending=True)
    monkeypatch.setattr(runner.async_session_store, "snapshot_entries", AsyncMock(return_value=[entry]))
    secondary = tmp_path / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    db = SessionDB(db_path=secondary / "state.db")
    rows = [{"role": "user", "content": "work"}, {"role": "assistant", "finish_reason": "interrupt_close"},
            {"role": "user", "content": ""}, {"role": "assistant", "tool_calls": [_tool_call("read_file", "a")]},
            {"role": "tool", "tool_call_id": "a", "content": "receipt"},
            {"role": "assistant", "finish_reason": "interrupt_close"}]
    _seed_session(launch, entry, rows[:2] if owner == "progress" else rows)
    if owner == "progress":
        ids = _seed_session(db, entry, rows)
    runner.config.multiplex_profiles = True
    entry.origin.profile = "secondary"
    runner.session_store.config.multiplex_profiles = True
    monkeypatch.setattr(runner.session_store, "_profile_home_for_key", lambda k: secondary if k == key else None)
    if owner == "failed":
        handle = runner.session_store._persistence_for_key(key)
        monkeypatch.setattr(handle.aio.messages, "read_transcript", AsyncMock(side_effect=OSError("unavailable")))
    path = runner._stuck_loop_counts_path()
    store = runner._get_auto_resume_attempt_store()
    store.record_session_attempt(key)
    for token in ("first", "second"):
        add_restart_failure_counts(path, {key: (entry.session_id, token)})
    await credit_interrupted_progress(runner)
    assert read_restart_failure_counts(path)[key] == (1 if owner == "progress" else 2)
    assert store.session_attempt_count(key) == (0 if owner == "progress" else 1)
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", "always")
    assert await runner._prepare_auto_resume_decisions() == 1
    assert runner._auto_resume_decisions[key].turn_rowid == (ids[3] if owner == "progress" else None)
    launch.close()
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [[], ["steer"], ["blank"], ["steer"] * 4], ids=["plain", "steer", "blank", "steers"])
async def test_last_turn_read_gives_the_rows_the_checkpoint_uses(tmp_path, monkeypatch, tail):
    from gateway.auto_resume import _turn_segment

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    sid = entry.session_id
    _seed_session(db, entry, [{"role": "user", "content": "old"}, {"role": "assistant", "content": "old answer"}])
    if tail != ["blank"]:  # also: a blank line with a real turn further back
        db.append_message(sid, "user", "work")
    for kind in tail:
        steer = steer_user_row("use the other file", agent=None) if kind == "steer" else {"content": "\n", "display_kind": None}
        db.append_message(sid, "user", steer["content"], display_kind=steer["display_kind"])
        db.append_message(sid, "assistant", "", tool_calls=[_tool_call("read_file", "step")])
    whole = await runner._stored_message_rows(sid)
    last = await runner._stored_message_rows(sid, last_turn=True)
    assert _turn_segment(last) == _turn_segment(whole)
    assert last[0]["content"] == ("old" if tail == ["blank"] else "work")  # never the whole transcript for a steer
    db.close()


@pytest.mark.asyncio
async def test_crediting_a_resumed_chat_does_not_read_its_earlier_turns(tmp_path, monkeypatch):
    """12-31: a stop spent 18.7 s here. sqlite3 gives up the GIL on every row, so each old row is a wait."""
    from persistence.sqlite.conversation._store import transcript_paging
    from gateway.stuck_loop_counts import _load, add_restart_failure_counts, credit_interrupted_progress

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    key = entry.session_key
    old = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "answer"}] * 40
    ids = _seed_session(db, entry, old + [
        {"role": "user", "content": "work"}, {"role": "assistant", "finish_reason": "interrupt_close"},
        {"role": "user", "content": ""}, {"role": "assistant", "tool_calls": [_tool_call("read_file", "read")]},
        {"role": "tool", "tool_call_id": "read", "content": "receipt"},
    ])
    add_restart_failure_counts(runner._stuck_loop_counts_path(), {key: (entry.session_id, "cut")})
    runner._get_auto_resume_attempt_store().record_session_attempt(key)
    read, real = [], transcript_paging._read_plain_page
    monkeypatch.setattr(transcript_paging, "_read_plain_page",
                        lambda *a, **k: (page := real(*a, **k), read.append(len(page[0])))[0])
    await credit_interrupted_progress(runner, draining={key})
    assert _load(runner._stuck_loop_counts_path())[key]["progress_rowid"] == ids[-2]
    assert sum(read) == 5
    db.close()


@pytest.mark.asyncio
async def test_a_stop_credits_every_chat_and_leaves_the_store_readers_for_turns(tmp_path, monkeypatch):
    """Twenty reads at once overran the store's 8 readers; the rest failed after 5 s with no credit (t_d4b54307)."""
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from gateway import stuck_loop_counts as slc

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    entries = [replace(entry, session_key=f"{entry.session_key}{i}") for i in range(20)]
    monkeypatch.setattr(runner.async_session_store, "snapshot_entries", AsyncMock(return_value=entries))
    running, most, read = 0, 0, []

    async def rows(_sid, *, session_key, last_turn):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        read.append(session_key)
        return []

    monkeypatch.setattr(runner, "_stored_message_rows", rows)
    await slc.credit_interrupted_progress(runner, draining={e.session_key for e in entries})
    assert len(read) == 20
    assert most <= 4
    db.close()


@pytest.mark.asyncio
async def test_a_stop_gives_up_a_credit_read_that_hangs_and_names_the_chat(tmp_path, monkeypatch, caplog):
    import asyncio

    from gateway import stuck_loop_counts as slc

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    key = _entry(runner).session_key
    monkeypatch.setattr(slc, "STOP_CREDIT_LIMIT_S", 0.05)
    hang = asyncio.Event()

    async def hung(*_a, **_k):
        await hang.wait()

    monkeypatch.setattr(runner, "_stored_message_rows", hung)
    await asyncio.wait_for(slc.credit_interrupted_progress(runner, draining={key}), 5)
    assert "1 of 1" in caplog.text and key in caplog.text
    db.close()


def _resumed_chats(tmp_path, monkeypatch, n):
    """*n* resumed chats, each with two replay marks in the window and one finished step after the resume."""
    import time

    from gateway.session import SessionSource
    from gateway.stuck_loop_counts import add_restart_failure_counts

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    keys = []
    for i in range(n):
        source = SessionSource(platform=_entry(runner).origin.platform, chat_id=f"c{i}", chat_type="dm", user_id=f"c{i}")
        entry = runner.session_store.get_or_create_session(source)
        keys.append(entry.session_key)
        _seed_session(db, entry, [
            {"role": "user", "content": "work"}, {"role": "assistant", "finish_reason": "interrupt_close"},
            {"role": "user", "content": ""}, {"role": "assistant", "tool_calls": [_tool_call("read_file", "read")]},
            {"role": "tool", "tool_call_id": "read", "content": "receipt"}])
        add_restart_failure_counts(runner._stuck_loop_counts_path(), {entry.session_key: (entry.session_id, "cut")})
        for ago in (60, 30):
            runner._record_restart_replay_mark(entry.session_key, now=time.time() - ago)
        runner._get_auto_resume_attempt_store().record_session_attempt(entry.session_key)
        runner._running_agents[entry.session_key] = object()
    runner._resumed_this_boot = set(keys)
    runner._replay_marked_during_stop = set()
    return runner, db, keys


@pytest.mark.asyncio
async def test_a_stalled_credit_write_does_not_hold_the_stop(tmp_path, monkeypatch, caplog):
    """The writer's thread keeps the counts lock after the limit; every chat is still marked and named."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from gateway import stuck_loop_counts as slc

    runner, db, keys = _resumed_chats(tmp_path, monkeypatch, 5)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(3))
    monkeypatch.setattr(slc, "STOP_CREDIT_LIMIT_S", 1.0)
    monkeypatch.setattr(slc, "STOP_LOCK_WAIT_S", 0.1, raising=False)
    disk, stalled, real = threading.Event(), threading.Event(), slc._write_entries

    def stall(*args, **kwargs):
        stalled.set()
        disk.wait(30)
        real(*args, **kwargs)

    monkeypatch.setattr(slc, "_write_entries", stall)
    quiet = keys[0]  # finished its read with no step to credit: its replay mark does need the lock
    rows = runner._stored_message_rows

    async def read(sid, *, session_key, **page):
        return [] if session_key == quiet else await rows(sid, session_key=session_key, **page)

    monkeypatch.setattr(runner, "_stored_message_rows", read)
    try:
        marked = await asyncio.wait_for(
            runner._mark_running_sessions_resume_pending("mark_resume_pending", interrupted=True), 10)
        assert stalled.is_set() and sorted(marked) == sorted(keys)
        # The last step of a stop, on the event loop in production.
        await asyncio.wait_for(asyncio.to_thread(runner._increment_restart_failure_counts, dict.fromkeys(keys)), 5)
    finally:
        disk.set()
    warning = next(m for m in caplog.messages if "no progress credit" in m)
    assert "4 of 5" in warning and "not read: none" in warning
    assert all(key in warning.split("not written: ")[1] for key in keys[1:])
    assert f"no replay mark for {quiet}" in caplog.text and "not counted for 5 chat(s)" in caplog.text
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["hangs", "fails", "works", "no_progress"])
async def test_an_unread_chat_gets_no_replay_mark_in_a_stop(tmp_path, monkeypatch, read):
    """The third mark suspends the chat in the stop itself, so the next boot cannot credit it any more."""
    from gateway import stuck_loop_counts as slc

    runner, db, [key] = _resumed_chats(tmp_path, monkeypatch, 1)
    monkeypatch.setattr(slc, "STOP_CREDIT_LIMIT_S", 0.2)
    rows = runner._stored_message_rows

    async def stored(*args, **kwargs):
        if read == "hangs":
            await asyncio.Event().wait()
        if read == "fails":  # the store gives up a read by itself after 5 s
            raise OSError("no free reader")
        return [] if read == "no_progress" else await rows(*args, **kwargs)

    monkeypatch.setattr(runner, "_stored_message_rows", stored)
    await runner._mark_running_sessions_resume_pending("mark_resume_pending", interrupted=True)
    assert runner.session_store._entries[key].suspended is (read == "no_progress")
    # The restart count of an unread chat may still rise: boot reads it again and credits it before it suspends.
    for token in ("one", "two"):
        slc.add_restart_failure_counts(runner._stuck_loop_counts_path(), {key: (_entry(runner).session_id, token)})
    if read in ("hangs", "fails"):
        monkeypatch.setattr(runner, "_stored_message_rows", rows)
        await slc.credit_interrupted_progress(runner)
        assert slc.read_restart_failure_counts(runner._stuck_loop_counts_path())[key] == 1
        assert runner._suspend_stuck_loop_sessions() == 0
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["degraded", "credits_lost", "write_fails", "already_reset", "none"])
async def test_a_credit_the_attempt_store_cannot_take_is_not_a_finished_one(tmp_path, monkeypatch, caplog, fault):
    """New progress the store cannot account for gets no replay mark; old progress still counts as a loop."""
    runner, db, [key] = _resumed_chats(tmp_path, monkeypatch, 1)
    store = runner._get_auto_resume_attempt_store()
    if fault == "already_reset":  # the breaker already spent this step in an earlier stop, and the chat is stuck since
        with runner._restart_failure_counts_rmw() as counts:
            counts[key]["progress_rowid"] = max(row["id"] for row in db.get_messages(runner.session_store._entries[key].session_id))
    if fault in ("degraded", "already_reset"):
        store._degraded = True
    elif fault == "credits_lost":
        store._credits_lost = True
    elif fault == "write_fails":
        def full(*_args):
            raise OSError("no space left")
        monkeypatch.setattr(store, "_write", full)
    await runner._mark_running_sessions_resume_pending("mark_resume_pending", interrupted=True)
    entry = runner.session_store._entries[key]
    assert entry.suspended is (fault == "already_reset")
    warnings = [m for m in caplog.messages if "no progress credit" in m]
    if fault in ("none", "already_reset"):
        assert not warnings
    else:
        assert entry.resume_pending and f"not written: {key}" in warnings[0]
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", ["open", "finished", "voice_note", "stopped", "after_stop"])
async def test_boot_checks_read_the_last_turn_and_decide_as_the_whole_transcript(tmp_path, monkeypatch, tail):
    from gateway.auto_resume import UNANSWERED_VOICE_NOTE_KEY, assess_interrupted_turn, has_resumable_work
    from persistence.sqlite.conversation._store import transcript_paging

    runner, _, db = dispatch_runner(tmp_path, monkeypatch)
    entry = _entry(runner)
    sid, key = entry.session_id, entry.session_key
    _seed_session(db, entry, [{"role": "user", "content": "old"}, {"role": "assistant", "content": "answer"}] * 40)
    db.append_message(sid, "user", "work")
    if tail in ("open", "after_stop"):
        db.append_message(sid, "assistant", "", tool_calls=[_tool_call("read_file", "a")])
    else:
        db.append_message(sid, "assistant", "done", finish_reason="stop")
    if tail == "voice_note":  # a later message, but no turn: the finished one before it decides
        db.append_message(sid, "user", "note", display_metadata={UNANSWERED_VOICE_NOTE_KEY: True})
    if tail in ("stopped", "after_stop"):
        assert await runner._mark_user_stopped(key, expected_session_id=sid)
    if tail == "after_stop":
        db.append_message(sid, "user", "go on")
    runner.session_store._entries[key].resume_pending = True
    whole = await runner._stored_message_rows(sid)
    monkeypatch.setenv("HERMES_RESUME_INTERRUPTED_TURNS", "always")
    read, real = [], transcript_paging._read_plain_page
    monkeypatch.setattr(transcript_paging, "_read_plain_page",
                        lambda *a, **k: (page := real(*a, **k), read.append(len(page[0])))[0])
    assert await runner._prepare_auto_resume_decisions() == 1
    assert runner._boot_resume_has_work[key] is (tail in ("open", "after_stop"))
    if tail != "stopped":
        assert runner._boot_resume_has_work[key] is has_resumable_work(whole)
    assert runner._auto_resume_decisions[key] == assess_interrupted_turn(whole)
    assert tail == "voice_note" or sum(read) < 10
    db.close()
