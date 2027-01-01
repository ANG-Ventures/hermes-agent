"""Boomerang v2 smoke harness (tools/dev_probes/boomerang_v2_smoke/run.py) on fakes.

Every step runs in --dry-run against the shipped fixtures; each assertion family is also shown
to FAIL on a fixture that breaks the contract (so a green run is not a matcher that always
matches). Step 1 additionally runs --live end to end against a fake kanban CLI that plays the
gateway (appends the notifier log line and the origin-chat line), so the live poll path and the
board guard are exercised without any real board, gateway or relay.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
HARNESS_DIR = REPO / "tools" / "dev_probes" / "boomerang_v2_smoke"
RUN_PY = HARNESS_DIR / "run.py"
FIXTURES = HARNESS_DIR / "fixtures"


def _load():
    spec = importlib.util.spec_from_file_location("bv2_smoke_run", RUN_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bv2_smoke_run"] = mod
    spec.loader.exec_module(mod)
    return mod


run = _load()

_BV2_VARS = ("BV2_WAKE_STATE", "BV2_KANBAN_CMD", "BV2_SCRATCH_BOARD", "BV2_HOME_SESSION", "BV2_ORIGIN_CHAT",
             "BV2_GATEWAY_LOG", "BV2_GATEWAY_ENV", "BV2_CONFIG", "BV2_WIRELOG_DIR", "BV2_ACK_FILE",
             "BV2_EVIDENCE", "BV2_PLAN", "BV2_GATEWAY_PID", "BV2_STOP_FILE", "BV2_HANDLED_KNOB",
             "BV2_AGENT_LOG_DIR")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in _BV2_VARS:
        monkeypatch.delenv(var, raising=False)
    evidence = tmp_path / "smoke.md"
    monkeypatch.setenv("BV2_EVIDENCE", str(evidence))
    # A kanban CLI that must never run in dry-run: it leaves a marker if it does.
    marker = tmp_path / "kanban-was-called"
    tripwire = tmp_path / "tripwire.sh"
    tripwire.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
    tripwire.chmod(tripwire.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("BV2_KANBAN_CMD", str(tripwire))
    # never read the host's real agent log (a live step's default is <root>/state/agent-logs)
    monkeypatch.setenv("BV2_AGENT_LOG_DIR", str(tmp_path / "no-agent-logs"))
    return {"tmp": tmp_path, "evidence": evidence, "marker": marker}


def test_help_exits_zero():
    proc = subprocess.run([sys.executable, str(RUN_PY), "--help"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "--step" in proc.stdout and "--dry-run" in proc.stdout and "--live" in proc.stdout


@pytest.mark.parametrize("step", ["1", "2", "3", "4"])
def test_each_step_dry_run_passes_on_fixtures(env, step):
    assert run.main(["--step", step, "--dry-run"]) == 0
    text = env["evidence"].read_text()
    assert f"<!-- bv2-smoke:step{step}:begin -->" in text
    assert "- verdict: **PASS**" in text
    assert "### Commands" in text and "### Raw output" in text
    assert not env["marker"].exists(), "dry-run executed a kanban command"


def test_all_dry_run_writes_four_sections_and_rerun_replaces_them(env):
    assert run.main(["--step", "all", "--dry-run"]) == 0
    first = env["evidence"].read_text()
    assert run.main(["--step", "all", "--dry-run"]) == 0
    second = env["evidence"].read_text()
    for n in (1, 2, 3, 4):
        assert second.count(f"<!-- bv2-smoke:step{n}:begin -->") == 1
    assert second.count("- verdict: **PASS**") == 4
    assert len(second.splitlines()) == len(first.splitlines())
    # the printed commands target only the scratch board
    assert "--board bv2-smoke " in second and "dry-run: not executed" in second


def _copy_fixtures(tmp_path: Path) -> Path:
    dst = tmp_path / "fx"
    shutil.copytree(FIXTURES, dst)
    return dst


def test_step1_fails_when_the_blocked_card_is_not_assessed(env, monkeypatch):
    """#104/#309: a needs_input block is boomerang-woken as row blocked_assess. No receipt = FAIL."""
    fx = _copy_fixtures(env["tmp"])
    chat = fx / "fake_origin_chat.jsonl"
    chat.write_text("".join(ln + "\n" for ln in chat.read_text().splitlines() if "(blocked_assess)" not in ln))
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    assert ("needs_input card t_5m0ce002: handled receipt `boomerang handled t_5m0ce002 (blocked_assess): ...` | FAIL"
            in env["evidence"].read_text())


@pytest.mark.parametrize("old", ["disposition=auto row=blocked_assess", "row=blocked_assess"])
def test_step1_fails_when_the_blocked_card_surfaces(env, monkeypatch, old):
    """The pre-#309 behaviour (the block surfaced, not auto / another row) is a FAIL now."""
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    new = "disposition=surface" if old.startswith("disposition") else "row=card_tag_surface"
    log.write_text(log.read_text().replace(old, new))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    assert ("gateway log: `kanban notifier: boomerang-wake t_5m0ce002 disposition=auto row=blocked_assess` | FAIL"
            in env["evidence"].read_text())


def test_step1_fails_without_the_boomerang_wake_line(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    chat = fx / "fake_origin_chat.jsonl"
    lines = chat.read_text().splitlines()
    kept = [ln for ln in lines if not json.loads(ln)["content"].startswith("boomerang handled t_5m0ce001")]
    assert len(kept) == len(lines) - 1
    chat.write_text("".join(ln + "\n" for ln in kept))
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    assert run.main(["--step", "1", "--dry-run"]) == 1


def test_step2_fails_when_the_stop_file_is_not_visible(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    # Apollo acked `boomerang_wake=disabled` but the stop file never appeared
    (fx / "fake_stop" / "stage1.disabled").unlink()
    monkeypatch.setenv("BV2_STOP_FILE", str(fx / "fake_stop"))
    assert run.main(["--step", "2", "--dry-run"]) == 1
    assert "stop file boomerang-wake.disabled present after ack | FAIL" in env["evidence"].read_text()


def test_step2_fails_without_ack(env, monkeypatch):
    ack = env["tmp"] / "empty.ack"
    ack.write_text("")
    monkeypatch.setenv("BV2_ACK_FILE", str(ack))
    assert run.main(["--step", "2", "--dry-run", "--ack-timeout", "0"]) == 1


def test_step3_fails_on_x_hermes_header_upstream(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    path = fx / "fake_wirelog" / "apx" / "2026-10-18.jsonl"
    rec = json.loads(path.read_text().splitlines()[0])
    rec["id"] = "leaky"
    rec["req"]["headers"].append(["x-hermes-pin-sub", "local"])
    with open(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(fx / "fake_wirelog"))
    assert run.main(["--step", "3", "--dry-run"]) == 1
    assert "leaky: x-hermes-pin-sub" in env["evidence"].read_text()


def test_step3_no_capture_is_incomplete_not_pass(env, monkeypatch):
    empty = env["tmp"] / "nowire"
    empty.mkdir()
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(empty))
    assert run.main(["--step", "3", "--dry-run"]) == 3


def _step4_with(env, monkeypatch, drop_log=(), add_chat=()):
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    log.write_text("".join(ln + "\n" for ln in log.read_text().splitlines()
                           if not any(d in ln for d in drop_log)))
    chat = fx / "fake_origin_chat.jsonl"
    with open(chat, "a") as fh:
        for ts, content in add_chat:
            fh.write(json.dumps({"ts": ts, "content": content}) + "\n")
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    rc = run.main(["--step", "4", "--dry-run"])
    return rc, env["evidence"].read_text()


def test_step4_redispatch_arm_fails_without_the_redispatch_line(env, monkeypatch):
    rc, text = _step4_with(env, monkeypatch, drop_log=["t_5m0ce007 redispatched after gateway restart"])
    assert rc == 1
    assert "redispatched after gateway restart` | FAIL" in text


def test_step4_redispatch_arm_fails_on_a_failed_line(env, monkeypatch):
    """t_abf5cae7: a drain-timeout interrupt recorded as `failed` posts a warning; the arm fails on it."""
    rc, text = _step4_with(env, monkeypatch, add_chat=[
        (1792379745.0, "\u26a0\ufe0f boomerang-wake failed t_5m0ce007: child interrupted: Gateway restarting")])
    assert rc == 1
    assert "ZERO `warning boomerang-wake failed t_5m0ce007` lines in the origin chat | FAIL" in text


def test_step4_redispatch_arm_without_the_shutdown_interrupt_is_incomplete(env, monkeypatch):
    """No `child interrupted by gateway shutdown` line = the drain never cut the child mid-call."""
    rc, text = _step4_with(env, monkeypatch, drop_log=["t_5m0ce007 child interrupted by gateway shutdown"])
    assert rc != 0
    assert "child interrupted by gateway shutdown` (drain timeout cut it) | INCOMPLETE" in text


@pytest.mark.parametrize("line", [
    "\u26a0\ufe0f boomerang-wake lost t_5m0ce007 (reason: gateway restart)",
    "boomerang-wake t_5m0ce007: helper cut by a gateway restart (card moved); the wake was handed over to this session"])
def test_step4_redispatch_arm_fails_on_any_lost_line(env, monkeypatch, line):
    """t_870c1fba: a redispatched card posts NOTHING to chat; one `lost` or `helper cut` line fails the arm."""
    rc, text = _step4_with(env, monkeypatch, add_chat=[(1792379775.0, line)])
    assert rc == 1
    assert "ZERO `warning boomerang-wake lost t_5m0ce007` lines in the origin chat | FAIL" in text


def _step4_with_restart_claim(env, monkeypatch, outcome, *, delegation="deleg_s4a0002", chat_line=None):
    """Step 4 with the #restart1 claim of t_5m0ce007 rewritten: ``outcome=None`` drops the claim."""
    fx = _copy_fixtures(env["tmp"])
    state = fx / "fake_boomerang_wake.json"
    doc = json.loads(state.read_text())
    key = "bv2-smoke|t_5m0ce007|71#restart1"
    if outcome is None:
        doc["claims"].pop(key)
    else:
        doc["claims"][key].update(outcome=outcome, delegation_id=delegation)
    state.write_text(json.dumps(doc))
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    chat = fx / "fake_origin_chat.jsonl"
    if chat_line is not None:
        chat.write_text("".join(ln + "\n" for ln in chat.read_text().splitlines()
                                if "boomerang handled t_5m0ce007" not in ln)
                        + json.dumps({"ts": 1792379910.0, "content": chat_line}) + "\n")
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    return run.main(["--step", "4", "--dry-run"]), env["evidence"].read_text()


def test_step4_second_child_complete_passes(env, monkeypatch):
    rc, text = _step4_with_restart_claim(env, monkeypatch, "complete")
    assert "the second child handled the card (delegation deleg_s4a0002) | PASS" in text
    assert "terminal outcome=complete" in text
    assert rc == 0


def test_step4_second_child_surfaced_passes(env, monkeypatch):
    """11-12 18:06 live run: the retry child surfaced the card; the gateway closed the claim `surfaced`
    (a HANDLED_OUTCOMES member) and posted the `child surfaced` wake, not a `boomerang handled` row."""
    rc, text = _step4_with_restart_claim(
        env, monkeypatch, "surfaced",
        chat_line="[boomerang-wake] child surfaced t_5m0ce007 (completed, fork, 57s): forced completion, not accepted")
    assert "the second child handled the card (delegation deleg_s4a0002) | PASS" in text
    assert "terminal outcome=surfaced" in text
    assert "`[boomerang-wake] child surfaced t_5m0ce007` after the restart | PASS" in text
    assert rc == 0


@pytest.mark.parametrize("outcome", ["failed", "lost"])
def test_step4_second_child_failed_or_lost_fails(env, monkeypatch, outcome):
    rc, text = _step4_with_restart_claim(env, monkeypatch, outcome)
    assert rc == 1
    assert "the second child handled the card (delegation deleg_s4a0002) | FAIL" in text
    assert f"terminal outcome={outcome} (not in the gateway's HANDLED_OUTCOMES" in text


def test_step4_second_child_without_a_terminal_restart_claim_fails(env, monkeypatch):
    rc, text = _step4_with_restart_claim(env, monkeypatch, None)
    assert rc == 1
    assert "no terminal `#restartN` claim for t_5m0ce007 (delegation deleg_s4a0002)" in text


def test_step4_second_child_claim_must_be_the_redispatched_delegation(env, monkeypatch):
    """A terminal #restart claim of another delegation is not the second child's verdict."""
    rc, text = _step4_with_restart_claim(env, monkeypatch, "complete", delegation="deleg_other")
    assert rc == 1
    assert "the second child handled the card (delegation deleg_s4a0002) | FAIL" in text


def test_step4_handled_set_is_the_gateways_own():
    from gateway.kanban_boomerang_wake import HANDLED_OUTCOMES
    assert run._gateway_handled_outcomes() is HANDLED_OUTCOMES


def test_step4_fallback_arm_fails_without_resurface(env, monkeypatch):
    rc, text = _step4_with(env, monkeypatch, drop_log=["t_5m0ce008 lost reason="])
    assert rc == 1
    assert "re-surfaced the wake for t_5m0ce008 (retry spent) | FAIL" in text


def test_step4_fallback_arm_needs_the_retry_spent_reason(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    chat = fx / "fake_origin_chat.jsonl"
    chat.write_text(chat.read_text().replace("gateway restart (retry spent)", "gateway restart (card moved)"))
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    assert run.main(["--step", "4", "--dry-run"]) == 1
    assert "(retry spent); the wake was handed over to this session; whether a turn ran on it is not known` | FAIL" in env["evidence"].read_text()


def test_step4_fallback_prespend_writes_only_the_cards_retry(env, tmp_path, monkeypatch):
    """Live fallback arm: restart_spent[card]=1 lands in BV2_WAKE_STATE, every other key is kept
    (``retries``, the crash/blocked budget, included)."""
    state = tmp_path / "kanban_boomerang_wake.json"
    state.write_text(json.dumps({"claims": {"b|t_s4|9": {"task_id": "t_s4", "state": "running",
                                                         "delegation_id": "d1", "child_session": "c1"}},
                                 "retries": {"t_other": 1}, "restart_spent": {"t_x": 1},
                                 "future_key": [1]}))
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live, ctx.timeout, ctx.tick = True, 1.0, 0.05
    rep = run.StepReport(4, "t", "live")
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    assert run._prespend_retry(ctx, rep, "t_s4")
    doc = json.loads(state.read_text())
    assert doc["restart_spent"] == {"t_x": 1, "t_s4": 1}
    assert doc["retries"] == {"t_other": 1}
    assert doc["future_key"] == [1] and doc["claims"]["b|t_s4|9"]["state"] == "running"


def test_step4_prespent_state_is_retry_spent_for_the_gateways_own_reconciler(env, tmp_path, monkeypatch):
    """The fallback arm's pre-spent file, read by the gateway's own BoomerangWakeState and
    _restart_refusal, refuses the redispatch as `retry spent` (#286 moved that budget to
    ``restart_spent``; a ``retries`` write would let the redispatch through)."""
    import time as _time
    from gateway import kanban_boomerang_wake as bw

    state = tmp_path / "kanban_boomerang_wake.json"
    entry = {"task_id": "t_s4", "state": "running", "delegation_id": "d1", "child_session": "c1",
             "board": "bv2-smoke-x", "status": "ready", "claimed_at": _time.time(), "max_minutes": 45}
    state.write_text(json.dumps({"claims": {"bv2-smoke-x|t_s4|9": entry}}))
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live, ctx.timeout, ctx.tick = True, 1.0, 0.05
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    assert run._prespend_retry(ctx, run.StepReport(4, "t", "live"), "t_s4")
    # Card unchanged since the claim: without the pre-spend the gateway would redispatch (None).
    monkeypatch.setattr(bw, "card_snapshot", lambda board, tid: {"status": "ready"})
    gw_state = bw.BoomerangWakeState(state)
    assert bw._restart_refusal(dict(entry), bw.BoomerangWakeState(tmp_path / "fresh.json"), _time.time()) is None
    assert bw._restart_refusal(dict(entry), gw_state, _time.time()) == "retry spent"


def _hold_fixture(tmp_path, monkeypatch, *, model_call: bool, goes_active: bool):
    """A scratch home on disk: wake state with the child's session, agent.log, gateway_state.json,
    and a fake hold command that records the order it ran in and (optionally) flips active_agents."""
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    (home / "gateway").mkdir()
    state = home / "gateway" / "kanban_boomerang_wake.json"
    state.write_text(json.dumps({"claims": {"b|t_s4|9": {"task_id": "t_s4", "state": "running",
                                                         "delegation_id": "d1", "child_session": "20261112_child"}}}))
    (home / "logs" / "gateway.log").write_text("")
    call = ("2026-11-12 11:00:00,000 INFO [20261112_child] agent.conversation_loop: API call #1: "
            "model=m provider=p in=1 out=1 total=2 latency=1.0s\n") if model_call else ""
    (home / "logs" / "agent.log").write_text("2026-11-12 10:59:59,000 INFO [20261112_home] agent.conversation_loop: "
                                             "API call #1: model=m\n" + call)
    gw_state = home / "gateway_state.json"
    gw_state.write_text(json.dumps({"active_agents": 0}))
    order = tmp_path / "order.txt"
    hold = tmp_path / "hold.py"
    hold.write_text("import json, sys\n"
                    f"open({str(order)!r}, 'a').write('hold ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                    + (f"json.dump({{'active_agents': 1}}, open({str(gw_state)!r}, 'w'))\n" if goes_active else "")
                    + "print('SENT id=1570000000000000001 channel=c text=x')\nprint('replies: 0 (waited 5s)')\n"
                    "sys.exit(1)\n")
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(home / "logs" / "gateway.log"))
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live, ctx.timeout, ctx.tick, ctx.chat_id = True, 0.5, 0.05, "c"
    ctx.plan = {"commands": {"s4_hold_turn": [sys.executable, str(hold), "{chat}"]},
                "expect": {}}
    return ctx, home / "gateway.pid", order


def test_step4_hold_turn_sent_only_after_the_childs_model_call(env, tmp_path, monkeypatch):
    """t_409de482: the drain only times out on a home turn, so the hold is sent once the child is mid-call,
    and the arm only proceeds once the scratch gateway counts that turn as active."""
    ctx, pid_path, order = _hold_fixture(tmp_path, monkeypatch, model_call=True, goes_active=True)
    rep = run.StepReport(4, "t", "live")
    assert run._s4_hold_home_turn(ctx, rep, "redispatch arm", "t_s4", pid_path) is True
    assert order.read_text() == "hold c\n"
    assert [c.result for c in rep.checks] == [run.PASS, run.PASS, run.PASS], [(c.name, c.detail) for c in rep.checks]
    assert "SENT id=1570000000000000001" in rep.checks[-1].detail


def test_step4_hold_turn_not_sent_before_the_child_calls_the_model(env, tmp_path, monkeypatch):
    ctx, pid_path, order = _hold_fixture(tmp_path, monkeypatch, model_call=False, goes_active=True)
    rep = run.StepReport(4, "t", "live")
    assert run._s4_hold_home_turn(ctx, rep, "redispatch arm", "t_s4", pid_path) is False
    assert not order.exists(), "the hold turn was sent before the child made a model call"
    assert rep.checks[-1].result == run.FAIL and "made a model call" in rep.checks[-1].name


def test_step4_hold_turn_refuses_a_hold_that_names_the_card(env, tmp_path, monkeypatch):
    """t_409de482 round 2: the retry child forks the home transcript, which ends with the hold turn; a hold
    naming the card was taken for the card's deliverable (11-12 12:18), so a {card} hold is refused unsent."""
    ctx, pid_path, order = _hold_fixture(tmp_path, monkeypatch, model_call=True, goes_active=True)
    ctx.plan["commands"]["s4_hold_turn"].append("hold for {card}")
    rep = run.StepReport(4, "t", "live")
    assert run._s4_hold_home_turn(ctx, rep, "redispatch arm", "t_s4", pid_path) is False
    assert not order.exists(), "a hold naming the card was sent"
    assert rep.checks[-1].result == run.FAIL and "does not name the card" in rep.checks[-1].name


def test_step4_hold_turn_fails_when_the_gateway_never_counts_it(env, tmp_path, monkeypatch):
    ctx, pid_path, order = _hold_fixture(tmp_path, monkeypatch, model_call=True, goes_active=False)
    real_poll = run.Ctx.poll
    monkeypatch.setattr(run.Ctx, "poll", lambda self, fn, window: real_poll(self, fn, min(window, 0.3)))
    rep = run.StepReport(4, "t", "live")
    assert run._s4_hold_home_turn(ctx, rep, "redispatch arm", "t_s4", pid_path) is False
    assert order.read_text() == "hold c\n"
    assert rep.checks[-1].result == run.FAIL and "active_agents stayed 0" in rep.checks[-1].detail


def test_step4_live_prespend_refuses_without_an_explicit_state_file(env, monkeypatch):
    """Never default the write to the fleet gateway's own state file."""
    monkeypatch.delenv("BV2_WAKE_STATE", raising=False)
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live = True
    rep = run.StepReport(4, "t", "live")
    assert run._prespend_retry(ctx, rep, "t_s4") is False
    assert [c.result for c in rep.checks] == [run.SKIP]


def test_second_restart_ack_needs_a_new_line(env, monkeypatch, tmp_path):
    """Step 4 asks for `restart` once per arm: arm 1's ack line must not answer arm 2."""
    ctx = _ack_ctx(tmp_path, ack_timeout=0.2)
    ctx.ack.write_text("restart\n")
    monkeypatch.delenv("BV2_ACK_CMD", raising=False)
    rep = run.StepReport(4, "t", "live")
    assert run.Ctx.wait_ack(ctx, rep, "restart", "restart it") is None
    assert [c.result for c in rep.checks] == [run.FAIL]


def test_step4_ignores_a_boot_line_from_before_the_dispatch(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    keep = [ln for ln in log.read_text().splitlines()
            if not ("Gateway running" in ln and not ln.startswith("2026-10-18 20:00:00"))]
    log.write_text("\n".join(keep) + "\n")  # only the 20:00 boot line, which predates both dispatches
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    assert run.main(["--step", "4", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "redispatch arm: gateway restart observed in the log | FAIL" in text
    assert "fallback arm: gateway restart observed in the log | FAIL" in text


def test_refuses_non_scratch_board(env, monkeypatch, capsys):
    monkeypatch.setenv("BV2_SCRATCH_BOARD", "default")
    assert run.main(["--step", "1", "--dry-run"]) == 2
    assert "refusing board" in capsys.readouterr().err


def test_live_requires_home_session_and_origin_chat(env, monkeypatch):
    assert run.main(["--step", "1", "--live"]) == 2
    monkeypatch.setenv("BV2_HOME_SESSION", "s")
    assert run.main(["--step", "1", "--live"]) == 2


def test_contract_line_matchers_accept_both_spellings():
    card = "t_abc12345"
    m = run.re_boomerang_wake_line(card).search(f"boomerang handled {card} (completed): Landed #12")
    assert m and m.group("kind") == "completed" and m.group("outcome") == "Landed #12"
    assert not run.re_boomerang_wake_line(card).search(f"boomerang handled {card}9 (completed): x")
    assert run.re_failed_line(card).search(f"\u26a0\ufe0f boomerang-wake failed for {card}: boom")
    assert run.re_failed_line(card).search(f"warning boomerang-wake failed {card}: boom")
    assert run.re_failed_line(card).search(f"boomerang-wake {card}: no helper handled it (boom); the wake was handed over")
    m = run.re_notifier_line(card).search(f"x kanban notifier: boomerang-wake {card} disposition=surface")
    assert m and m.group("disp") == "surface"


def test_handled_line_matches_the_gateways_own_handback_row():
    """t_409de482: the check reads the line the gateway builds, not a copy of the spec's spelling."""
    sys.path.insert(0, str(REPO))
    from gateway.kanban_boomerang_wake import handback_row

    card = "t_abc12345"
    _deleg, row = handback_row({"task_id": card, "delegation_id": "d1", "row": "completed"},
                               {"summary": "verified: PR merged"})
    m = run.re_boomerang_wake_line(card).search(row["line"])
    assert m and m.group("kind") == "completed" and m.group("outcome") == "verified: PR merged", row["line"]
    # The spec's spelling, which two live step-4 runs (2026-11-12) waited for in vain, is not the line.
    assert not run.re_boomerang_wake_line(card).search(f"[boomerang-wake] {card} - verified")


FAKE_GATEWAY_KANBAN = r"""#!/usr/bin/env python3
# Fake kanban CLI that also plays the gateway: `complete` emits the contract log + chat lines.
import json, os, sys, time
argv = sys.argv[1:]
state = os.environ["FAKE_STATE"]
with open(os.path.join(state, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
board = argv[argv.index("--board") + 1] if "--board" in argv else None
if board is not None and not board.startswith("bv2-smoke"):
    sys.exit(9)
verb = next((a for a in argv if a in {"boards", "create", "notify-subscribe", "edit", "complete", "block"}), None)
stamp = time.strftime("%Y-%m-%d %H:%M:%S") + ",000"
if verb == "create":
    n = len(os.listdir(os.path.join(state, "cards")))
    card = "t_fa4e%04d" % n
    open(os.path.join(state, "cards", card), "w").close()
    print(json.dumps({"id": card, "status": "todo"}))
elif verb == "complete":
    card = argv[argv.index("complete") + 1]
    with open(os.environ["BV2_GATEWAY_LOG"], "a") as fh:
        fh.write(f"{stamp} INFO gateway.kanban_watchers: kanban notifier: boomerang-wake {card} disposition=auto\n")
    line = f"boomerang handled {card} (completed): verified"
    if os.environ.get("FAKE_AGENT_LOG"):  # post-#439 gateway, knob absent: the receipt is an agent-log row
        with open(os.environ["FAKE_AGENT_LOG"], "a") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "producer": "boomerang-wake",
                                 "sev": "info", "first_line": line, "text": line, "task_id": card}) + "\n")
    else:
        with open(os.environ["BV2_ORIGIN_CHAT"], "a") as fh:
            fh.write(json.dumps({"ts": time.time(), "content": line}) + "\n")
elif verb == "block":  # #104/#309: every blocked event is auto-handled as row blocked_assess
    card = argv[argv.index("block") + 1]
    with open(os.environ["BV2_GATEWAY_LOG"], "a") as fh:
        fh.write(f"{stamp} INFO gateway.kanban_boomerang_wake: kanban notifier: boomerang-wake {card} "
                 f"disposition=auto row=blocked_assess path=notifier delegation=d_{card}\n")
    line = f"boomerang handled {card} (blocked_assess): block is real; left blocked"
    if os.environ.get("FAKE_AGENT_LOG"):
        with open(os.environ["FAKE_AGENT_LOG"], "a") as fh:
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "producer": "boomerang-wake",
                                 "sev": "info", "first_line": line, "text": line, "task_id": card}) + "\n")
    else:
        with open(os.environ["BV2_ORIGIN_CHAT"], "a") as fh:
            fh.write(json.dumps({"ts": time.time(), "content": line}) + "\n")
"""


def test_step1_live_against_fake_gateway_kanban(env, monkeypatch):
    tmp = env["tmp"]
    state = tmp / "state"
    (state / "cards").mkdir(parents=True)
    fake = tmp / "fake_kanban.py"
    fake.write_text(FAKE_GATEWAY_KANBAN)
    log = tmp / "gateway.log"
    log.write_text("2026-10-18 19:00:00,000 INFO kanban notifier: boomerang-wake t_fa4e0001 disposition=auto\n")
    chat = tmp / "chat.jsonl"
    chat.write_text("")
    plan = json.loads((FIXTURES / "plan.json").read_text())
    plan["commands"]["inject_failure"] = None
    plan_path = tmp / "plan.json"
    plan_path.write_text(json.dumps(plan))
    for k, v in {"BV2_KANBAN_CMD": f"{sys.executable} {fake}", "FAKE_STATE": str(state),
                 "BV2_GATEWAY_LOG": str(log), "BV2_ORIGIN_CHAT": str(chat), "BV2_PLAN": str(plan_path),
                 "BV2_HOME_SESSION": "sess-fake", "BV2_SCRATCH_BOARD": "bv2-smoke-test",
                 "BV2_HANDLED_KNOB": str(tmp / "knob-present"), "BV2_AGENT_LOG_DIR": str(tmp / "agent-logs")}.items():
        monkeypatch.setenv(k, v)
    (tmp / "knob-present").write_text("")

    rc = run.main(["--step", "1", "--live", "--tick-seconds", "0.05", "--slack-seconds", "0.1",
                   "--timeout", "5"])
    text = env["evidence"].read_text()
    # no fault hook configured -> the failure-line check is SKIP, so the step is INCOMPLETE (3), not PASS
    assert rc == 3, text
    assert "| SKIP |" in text and "| FAIL |" not in text
    calls = [json.loads(ln) for ln in (state / "calls.jsonl").read_text().splitlines()]
    verbs = [c[2] if c[0] == "--board" else c[0] for c in calls]
    assert verbs.count("create") == 2 and "complete" in verbs and "block" in verbs
    assert all("bv2-smoke-test" in c for c in calls)
    block = next(c for c in calls if "block" in c)
    assert block[block.index("--kind") + 1] == "needs_input"
    # the stale pre-run log line for t_fa4e0001 was not counted: live reads only new log bytes
    assert "kanban notifier: boomerang-wake t_fa4e0000 disposition=auto" in text


# --- Prism round 1 regressions (#2102 @7e312ccc) -------------------------------------------------

def test_step3_unrelated_seat_traffic_is_not_coverage(env, monkeypatch):
    """Prism 7555e6381e68: a clean record from ANOTHER seat must not stand in for the fork request."""
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    log.write_text(log.read_text().replace("served_by=local", "served_by=sub-vps-7"))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(fx / "fake_wirelog"))   # only a local (sub 0) record
    assert run.main(["--step", "3", "--dry-run"]) == 3                 # INCOMPLETE, never PASS
    assert "attributable to seat `sub-vps-7`" in env["evidence"].read_text()


def test_seat_aliases_normalize():
    assert run._norm_seat(0) == run._norm_seat("local") == run._norm_seat("sub-0") == "local"
    assert run._norm_seat("sub-vps-7") == run._norm_seat("sub-7") == run._norm_seat(7) == "sub-7"
    assert run._norm_seat(5) == "sub-5" and run._norm_seat("sub-vps-5") != run._norm_seat("sub-vps-7")
    assert run._rec_seat({"sub": 0}) == "local" and run._rec_seat({}) is None
    # live shape: relay record `sub: "16"` belongs to the seat the log names `sub-vps-16`
    assert run._rec_seat({"sub": "16", "host": "sub-vps-16"}) == run._norm_seat("sub-vps-16")


def test_failed_forcing_transition_aborts_not_passes(env, monkeypatch):
    """Prism 7d1bf9b6fa33: a `complete` that exits 1 generates no wake; the step must abort."""
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live = True
    ctx.kanban_cmd = lambda rep, key, **v: (1, "")
    with pytest.raises(run.StepAbort, match="forcing transition `complete` failed"):
        run.Ctx.force(ctx, None, "complete", card="t_x")


def test_step4_late_completion_is_watched_for_a_full_window(env, monkeypatch):
    """Prism b2a4a7e824f7: the negative check polls for the tick window, it does not read once."""
    seen = []
    class _C:
        live = True
        tick_window = 7.0
        def poll(self, fn, window):
            seen.append(window)
            return fn()
    src = (HARNESS_DIR / "run.py").read_text()
    i = src.index("no late `boomerang handled")
    assert "ctx.poll(lambda: find_chat(chat, re_boomerang_wake_line(card)), ctx.tick_window)" in src[i - 400:i]


# --- t_480d08ce: AC-9 positive control (canary) + AC-7 live re-surface fault -----------------------

def _wire(fx: Path) -> Path:
    return fx / "fake_wirelog" / "apx" / "2026-10-18.jsonl"


def _drop_canary(path: Path) -> None:
    kept = [ln for ln in path.read_text().splitlines() if "lane_src" not in json.loads(ln)]
    path.write_text("".join(ln + "\n" for ln in kept))


def test_step3_canary_seen_and_no_leak_is_pass(env):
    assert run.main(["--step", "3", "--dry-run"]) == 0
    text = env["evidence"].read_text()
    assert "positive control: canary `bv2canary0123456789ab` recorded" in text
    assert "fake-canary-1" in text and "| PASS |" in text


def test_step3_canary_absent_is_incomplete_not_pass(env, monkeypatch):
    """No canary = the capture's view of fleet headers is unproven: a clean scan is blind."""
    fx = _copy_fixtures(env["tmp"])
    _drop_canary(_wire(fx))
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(fx / "fake_wirelog"))
    assert run.main(["--step", "3", "--dry-run"]) == 3
    text = env["evidence"].read_text()
    assert "- verdict: **INCOMPLETE**" in text
    assert "recorded (fleet header reached the capture) | INCOMPLETE |" in text
    # the fork record itself is still clean: the INCOMPLETE comes from the missing control alone
    assert "no `x-hermes-*` header in any upstream request | PASS |" in text


def test_step3_canary_present_with_leak_is_fail(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    path = _wire(fx)
    rec = json.loads(path.read_text().splitlines()[0])
    rec["id"] = "leaky"
    rec["req"]["headers"].append(["x-hermes-session", "s"])
    with open(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(fx / "fake_wirelog"))
    assert run.main(["--step", "3", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "recorded (fleet header reached the capture) | PASS |" in text
    assert "leaky: x-hermes-session" in text


def test_step3_canary_record_carrying_a_fleet_header_is_fail(env, monkeypatch):
    """The canary's own upstream header set is scanned: a lane that let it through is a leak."""
    fx = _copy_fixtures(env["tmp"])
    path = _wire(fx)
    lines = path.read_text().splitlines()
    out = []
    for ln in lines:
        rec = json.loads(ln)
        if "lane_src" in rec:
            rec["req"]["headers"].append(["x-hermes-qa-canary", "bv2canary0123456789ab"])
        out.append(json.dumps(rec))
    path.write_text("\n".join(out) + "\n")
    monkeypatch.setenv("BV2_WIRELOG_DIR", str(fx / "fake_wirelog"))
    assert run.main(["--step", "3", "--dry-run"]) == 1
    assert "fake-canary-1: x-hermes-qa-canary" in env["evidence"].read_text()


def test_step1_fault_asserts_superseded_line_and_resurfaced_wake(env):
    assert run.main(["--step", "1", "--dry-run"]) == 0
    text = env["evidence"].read_text()
    assert "gateway log: `boomerang-wake superseded t_5m0ce003: card moved to <status> ...` | PASS |" in text
    assert "origin chat: no `warning boomerang-wake failed t_5m0ce003` line (supersede) | PASS |" in text
    assert "home session: re-delivered wake turn for t_5m0ce003 | PASS |" in text
    assert "msg='[kanban] Task t_5m0ce003 completed." in text
    assert "no `no live home for t_5m0ce003` line | PASS |" in text


def test_step1_fault_without_resurfaced_wake_fails(env, monkeypatch):
    """The old live result: warning posted, home not live, wake not re-surfaced -> FAIL now."""
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    keep = [ln for ln in log.read_text().splitlines() if "[kanban] Task t_5m0ce003" not in ln]
    keep.append("2026-10-18 20:01:31,000 WARNING gateway.kanban_boomerang_wake: kanban boomerang-wake: "
                "no live home for t_5m0ce003; wake not re-surfaced")
    log.write_text("\n".join(keep) + "\n")
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "home session: re-delivered wake turn for t_5m0ce003 | FAIL |" in text
    assert "no `no live home for t_5m0ce003` line | FAIL |" in text


def test_step1_supersede_posted_as_a_chat_warning_fails(env, monkeypatch):
    """t_ce8bd439: the old shape (a warning line in the origin chat, no superseded log line) FAILS."""
    fx = _copy_fixtures(env["tmp"])
    chat, log = fx / "fake_origin_chat.jsonl", fx / "fake_gateway.log"
    with chat.open("a") as fh:
        fh.write(json.dumps({"ts": 1792378930.0,
                             "content": "\u26a0\ufe0f boomerang-wake failed t_5m0ce003: write refused: state moved"}) + "\n")
    log.write_text("".join(ln for ln in log.read_text().splitlines(True) if "superseded t_5m0ce003" not in ln))
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "origin chat: no `warning boomerang-wake failed t_5m0ce003` line (supersede) | FAIL |" in text
    assert "gateway log: `boomerang-wake superseded t_5m0ce003: card moved to <status> ...` | FAIL |" in text


FAKE_FAULT_KANBAN = r"""#!/usr/bin/env python3
# Fake kanban CLI + gateway for the AC-7 fault: the failure card's `complete` dispatches only;
# the `comment` (inject_failure) refuses its verdict: superseded log line + re-delivered home wake.
import json, os, sys, time
argv = sys.argv[1:]
state = os.environ["FAKE_STATE"]
with open(os.path.join(state, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
verbs = {"boards", "create", "notify-subscribe", "edit", "complete", "block", "comment"}
verb = next((a for a in argv if a in verbs), None)
stamp = time.strftime("%Y-%m-%d %H:%M:%S") + ",000"
log, chat = os.environ["BV2_GATEWAY_LOG"], os.environ["BV2_ORIGIN_CHAT"]
def logline(s):
    with open(log, "a") as fh:
        fh.write(f"{stamp} INFO {s}\n")
def say(s):
    with open(chat, "a") as fh:
        fh.write(json.dumps({"ts": time.time(), "content": s}) + "\n")
if verb == "create":
    title = argv[argv.index("create") + 1]
    n = len(os.listdir(os.path.join(state, "cards")))
    card = "t_fa4e%04d" % n
    with open(os.path.join(state, "cards", card), "w") as fh:
        fh.write(title)
    print(json.dumps({"id": card}))
elif verb == "complete":
    card = argv[argv.index("complete") + 1]
    title = open(os.path.join(state, "cards", card)).read()
    logline(f"gateway.kanban_boomerang_wake: kanban notifier: boomerang-wake {card} disposition=auto")
    if "forced child failure" not in title:
        say(f"boomerang handled {card} (completed): verified")
elif verb == "block":
    card = argv[argv.index("block") + 1]
    logline(f"gateway.kanban_boomerang_wake: kanban notifier: boomerang-wake {card} disposition=auto row=blocked_assess")
    say(f"boomerang handled {card} (blocked_assess): block is real; left blocked")
    if os.environ.get("BV2_WAKE_STATE"):  # the gateway archives a terminal claim
        with open(os.environ["BV2_WAKE_STATE"].replace(".json", ".terminal.jsonl"), "a") as fh:
            fh.write(json.dumps({"key": f"bv2-smoke-test|{card}|7", "task_id": card, "state": "terminal",
                                 "outcome": os.environ.get("FAKE_BLOCKED_OUTCOME", "surfaced")}) + "\n")
elif verb == "comment":
    card = argv[argv.index("comment") + 1]
    logline(f"gateway.kanban_boomerang_wake: kanban boomerang-wake: boomerang-wake superseded {card}: "
            f"card moved to done before the wake ran; original wake re-delivered")
    logline(f"gateway.run: inbound message: platform=discord user=u chat=c msg='[kanban] Task {card} completed. "
            f"Title: x' reply_to_id=None reply_to_text=''")
"""


def test_step1_live_fault_against_fake_gateway(env, monkeypatch):
    """Live path: the fault runs only after the dispatch line, and both INV-6 halves are read."""
    tmp = env["tmp"]
    state = tmp / "state"
    (state / "cards").mkdir(parents=True)
    fake = tmp / "fake_kanban.py"
    fake.write_text(FAKE_FAULT_KANBAN)
    log, chat = tmp / "gateway.log", tmp / "chat.jsonl"
    log.write_text("")
    chat.write_text("")
    for k, v in {"BV2_KANBAN_CMD": f"{sys.executable} {fake}", "FAKE_STATE": str(state),
                 "BV2_GATEWAY_LOG": str(log), "BV2_ORIGIN_CHAT": str(chat),
                 "BV2_HOME_SESSION": "sess-fake", "BV2_SCRATCH_BOARD": "bv2-smoke-test",
                 "BV2_WAKE_STATE": str(tmp / "kanban_boomerang_wake.json")}.items():
        monkeypatch.setenv(k, v)
    rc = run.main(["--step", "1", "--live", "--tick-seconds", "0.05", "--slack-seconds", "0.1",
                   "--timeout", "5"])
    text = env["evidence"].read_text()
    assert rc == 0, text
    assert "the blocked_assess claim closed with a handled outcome | PASS" in text
    calls = [json.loads(ln) for ln in (state / "calls.jsonl").read_text().splitlines()]
    verbs = [next(a for a in c if a in {"boards", "create", "notify-subscribe", "edit", "complete",
                                        "block", "comment"}) for c in calls]
    fail_card = "t_fa4e0002"
    i_complete = next(i for i, c in enumerate(calls) if "complete" in c and fail_card in c)
    i_comment = verbs.index("comment")
    assert calls[i_comment][calls[i_comment].index("comment") + 1] == fail_card
    assert i_complete < i_comment  # the fault lands after the dispatch, never before
    assert f"home session: re-delivered wake turn for {fail_card} | PASS |" in text




# --- BV2_ACK_CMD: scripted operator for an isolated scratch gateway (t_b901c171) -----------------

def _ack_ctx(tmp, ack_timeout=5.0):
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live = True
    ctx.ack = tmp / "scripted.ack"
    ctx.tick = 0.05
    ctx.args = type("A", (), {"ack_timeout": ack_timeout})()
    return ctx


def test_ack_cmd_runs_the_action_and_appends_the_token(env, monkeypatch):
    tmp = env["tmp"]
    acker = tmp / "acker.sh"
    acker.write_text(f"#!/bin/sh\necho \"$1\" >> {tmp / 'acted'}\nexit 0\n")
    acker.chmod(acker.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("BV2_ACK_CMD", str(acker))
    ctx = _ack_ctx(tmp)
    rep = run.StepReport(2, "t", "live")
    assert run.Ctx.wait_ack(ctx, rep, "boomerang_wake=disabled", "flip it")
    assert (tmp / "acted").read_text().strip() == "boomerang_wake=disabled"      # the action ran
    assert ctx.ack.read_text().splitlines() == ["boomerang_wake=disabled"]       # the token was appended
    assert [c.result for c in rep.checks] == [run.PASS]
    assert any("scripted ack, exit 0" in c for c in rep.commands)


def test_ack_cmd_nonzero_exit_is_a_fail_not_a_pass(env, monkeypatch):
    tmp = env["tmp"]
    acker = tmp / "acker.sh"
    acker.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    acker.chmod(acker.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("BV2_ACK_CMD", str(acker))
    ctx = _ack_ctx(tmp)
    rep = run.StepReport(4, "t", "live")
    assert run.Ctx.wait_ack(ctx, rep, "restart", "restart it") is None
    assert not ctx.ack.exists()                                             # no token on failure
    assert [c.result for c in rep.checks] == [run.FAIL]
    assert "exit 3" in rep.checks[0].detail and "boom" in rep.checks[0].detail


# --- Prism ae1cccf47944 (#2168 @1b5ae360): a failed fork-seat sync must not certify step 3 ---------

def _step3_live_remote_seat(env, monkeypatch, sync_body):
    """Live step 3 on remote seat sub-vps-9 (the finding's repro): the canary and one clean post-start
    `sub: 9` record are already in the capture root; only `wirelog_sync` varies. Nothing real is
    contacted: send_canary is faked and the sync command is a local script."""
    tmp = env["tmp"]
    wire = tmp / "wire" / "apx" / "today.jsonl"
    wire.parent.mkdir(parents=True)
    log = tmp / "gateway.log"
    log.write_text("")
    calls = tmp / "sync-calls"
    plan = json.loads((FIXTURES / "plan.json").read_text())
    if sync_body is None:
        plan["commands"].pop("wirelog_sync", None)
    else:
        sync = tmp / "sync.sh"
        # 1st call = the canary's seat (succeeds); 2nd call = the fork's seat (the variant under test)
        sync.write_text(f"#!/bin/sh\necho x >> {calls}\n[ \"$(wc -l < {calls})\" -le 1 ] && exit 0\n{sync_body}\n")
        sync.chmod(sync.stat().st_mode | stat.S_IEXEC)
        plan["commands"]["wirelog_sync"] = [str(sync), "{sub}"]
    plan_path = tmp / "plan.json"
    plan_path.write_text(json.dumps(plan))
    token = "bv2canaryfeedfacecafe"
    hdrs = [["content-type", "application/json"], ["anthropic-version", "2023-06-01"]]

    def fake_send(url, tok, model, timeout=120.0):
        ts = run._dt.datetime.now(run._dt.timezone.utc).isoformat()
        with open(wire, "a") as fh:
            fh.write(json.dumps({"id": "canary", "sub": "9", "ts": ts, "req": {"headers": hdrs},
                                 "lane_src": {"platform": tok}}) + "\n")
            fh.write(json.dumps({"id": "unrelated-clean", "sub": "9", "ts": ts, "req": {"headers": hdrs}}) + "\n")
        with open(log, "a") as fh:   # the fork turn is logged after the harness started reading
            fh.write(run.time.strftime("%Y-%m-%d %H:%M:%S") + ",000 INFO tools.delegate_tool: "
                     "boomerang.fork served_by=sub-vps-9 read_share=1\n")
        return 200, "sub-vps-9", "ok"

    monkeypatch.setattr(run, "send_canary", fake_send)
    monkeypatch.setattr(run, "canary_token", lambda live, plan: token)
    for k, v in {"BV2_PLAN": str(plan_path), "BV2_GATEWAY_LOG": str(log),
                 "BV2_WIRELOG_DIR": str(tmp / "wire"), "BV2_HOME_SESSION": "sess-fake",
                 "BV2_ORIGIN_CHAT": str(tmp / "chat.jsonl"), "BV2_SYNC_TIMEOUT": "1"}.items():
        monkeypatch.setenv(k, v)
    rc = run.main(["--step", "3", "--live", "--no-trigger", "--tick-seconds", "0.05",
                   "--slack-seconds", "0", "--timeout", "3"])
    return rc, env["evidence"].read_text()


def test_step3_fork_seat_sync_ok_still_passes(env, monkeypatch):
    rc, text = _step3_live_remote_seat(env, monkeypatch, "exit 0")
    assert rc == 0, text
    assert "fork seat `sub-vps-9` capture pulled after the fork turn | PASS |" in text


@pytest.mark.parametrize("body,why", [("sleep 5", "exit 124"), ("exit 2", "exit 2")])
def test_step3_failed_fork_seat_sync_is_not_pass(env, monkeypatch, body, why):
    """A timed-out or failing pull may have dropped the fork request; unrelated clean `sub: 9`
    traffic plus the canary must not add up to a PASS."""
    rc, text = _step3_live_remote_seat(env, monkeypatch, body)
    assert rc == 3, text                                   # INCOMPLETE, never PASS
    assert "- verdict: **INCOMPLETE**" in text
    assert "fork seat `sub-vps-9` capture pulled after the fork turn | INCOMPLETE |" in text
    assert why in text


def test_failed_notify_subscribe_aborts_not_passes():
    """Same class, make_card: a subscription that exits non-zero means no wake is ever delivered,
    so step 1's negative checks would pass vacuously; abort like set_boomerang_wake does."""
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live = True
    ctx.board_ready = True
    ctx.kanban_cmd = lambda rep, key, **v: (0, '{"id": "t_abc12345"}') if key == "create" else (
        (1, "") if key == "notify_subscribe" else (0, ""))
    rep = run.StepReport(1, "t", "live")
    with pytest.raises(run.StepAbort, match="notify_subscribe failed for t_abc12345"):
        run.Ctx.make_card(ctx, rep, "s1", "title")


def test_step3_remote_fork_seat_without_sync_command_is_not_pass(env, monkeypatch):
    rc, text = _step3_live_remote_seat(env, monkeypatch, None)
    assert rc == 3, text
    assert "no plan.commands.wirelog_sync for remote seat `sub-9`" in text


def test_step4_prespend_retries_when_the_gateway_writes_in_between(env, tmp_path, monkeypatch):
    """Prism 1c04b69ce0b6: a gateway write between the snapshot and the replace is never discarded."""
    state = tmp_path / "kanban_boomerang_wake.json"
    claim = {"task_id": "t_s4", "state": "running", "delegation_id": "d1", "child_session": "c1"}
    state.write_text(json.dumps({"claims": {"a": claim}, "restart_spent": {}}))
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    real_mkstemp, fired = run.tempfile.mkstemp, []

    def racing_mkstemp(*a, **k):   # the gateway saves claim B right after the harness took its snapshot
        if not fired:
            fired.append(1)
            state.write_text(json.dumps({"claims": {"a": claim, "b": {"task_id": "t_b"}}, "restart_spent": {}}))
        return real_mkstemp(*a, **k)

    monkeypatch.setattr(run.tempfile, "mkstemp", racing_mkstemp)
    ctx = run.Ctx.__new__(run.Ctx)
    ctx.live, ctx.timeout, ctx.tick = True, 1.0, 0.05
    assert run._prespend_retry(ctx, run.StepReport(4, "t", "live"), "t_s4")
    doc = json.loads(state.read_text())
    assert set(doc["claims"]) == {"a", "b"} and doc["restart_spent"] == {"t_s4": 1}



# --- t_9f0d174a: the handled receipt moved to the agent log (hermes-agent#439) --------------------

def _drop_handled_chat_lines(fx: Path) -> Path:
    chat = fx / "fake_origin_chat.jsonl"
    kept = [ln for ln in chat.read_text().splitlines() if "boomerang handled " not in json.loads(ln)["content"]]
    chat.write_text("".join(ln + "\n" for ln in kept))
    return chat


def _knob_absent(env, monkeypatch, fx: Path) -> None:
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(fx / "fake_origin_chat.jsonl"))
    monkeypatch.setenv("BV2_HANDLED_KNOB", str(env["tmp"] / "no-such-knob"))
    monkeypatch.setenv("BV2_AGENT_LOG_DIR", str(fx / "fake_agent_logs"))


def test_handled_knob_name_is_the_gateways_own():
    sys.path.insert(0, str(REPO))
    from gateway import kanban_boomerang_wake as bw

    assert run.HANDLED_KNOB_FILE == bw.HANDLED_LINE_CHAT_FILE
    assert run.HANDLED_PREFIX == bw.HANDLED_PREFIX
    assert run.AGENT_LOG_PRODUCER == bw.AGENT_LOG_PRODUCER


@pytest.mark.parametrize("step", ["1", "4"])   # step 2 has no handled receipt since the fork switch went (t_cbd87e59)
def test_knob_absent_agent_log_row_passes_with_no_chat_line(env, monkeypatch, step):
    fx = _copy_fixtures(env["tmp"])
    _drop_handled_chat_lines(fx)
    _knob_absent(env, monkeypatch, fx)
    assert run.main(["--step", step, "--dry-run"]) == 0, env["evidence"].read_text()
    text = env["evidence"].read_text()
    assert "[agent-log] boomerang handled t_5m0ce00" in text
    assert "handled line: agent log, knob" in text


def test_knob_absent_fails_without_the_agent_log_row(env, monkeypatch):
    fx = _copy_fixtures(env["tmp"])
    _drop_handled_chat_lines(fx)
    _knob_absent(env, monkeypatch, fx)
    log = next((fx / "fake_agent_logs").glob("*.jsonl"))
    log.write_text("".join(ln + "\n" for ln in log.read_text().splitlines() if "t_5m0ce001" not in ln))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    assert "handled receipt: `boomerang handled t_5m0ce001 (<kind>): <summary>` | FAIL" in env["evidence"].read_text()


def test_knob_absent_blocked_card_needs_a_blocked_assess_row(env, monkeypatch):
    """Knob absent: the blocked card's receipt is read from the agent log too, and its kind must be
    blocked_assess (the placement-collector row with the same text is another producer's)."""
    fx = _copy_fixtures(env["tmp"])
    _drop_handled_chat_lines(fx)
    _knob_absent(env, monkeypatch, fx)
    log = next((fx / "fake_agent_logs").glob("*.jsonl"))
    log.write_text(log.read_text().replace("t_5m0ce002 (blocked_assess)", "t_5m0ce002 (needs_input)"))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "handled receipt `boomerang handled t_5m0ce002 (blocked_assess): ...` | FAIL" in text
    assert "[agent-log] boomerang handled t_5m0ce002 (needs_input)" in text


def test_knob_present_requires_the_chat_line(env, monkeypatch):
    """Knob present: the agent-log row does not count; the line must be in the origin chat."""
    fx = _copy_fixtures(env["tmp"])
    chat = _drop_handled_chat_lines(fx)
    monkeypatch.setenv("BV2_ORIGIN_CHAT", str(chat))
    monkeypatch.setenv("BV2_HANDLED_KNOB", str(fx / "fake_boomerang-handled-line-chat.enabled"))
    monkeypatch.setenv("BV2_AGENT_LOG_DIR", str(fx / "fake_agent_logs"))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "handled receipt: `boomerang handled t_5m0ce001 (<kind>): <summary>` | FAIL" in text
    assert "[agent-log]" not in text


def test_agent_log_live_reads_only_rows_since_the_step(tmp_path):
    d = tmp_path / "agent-logs"
    d.mkdir()
    since = 1795000000.0
    day = lambda t: run.time.strftime("%Y-%m-%d", run.time.gmtime(t))  # noqa: E731
    stamp = lambda t: run.time.strftime("%Y-%m-%dT%H:%M:%SZ", run.time.gmtime(t))  # noqa: E731
    (d / f"{day(since - 86400)}.jsonl").write_text(json.dumps(
        {"ts": stamp(since - 86400), "producer": "boomerang-wake", "text": "boomerang handled t_old (completed): x"}) + "\n")
    (d / f"{day(since)}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"ts": stamp(since - 5), "producer": "boomerang-wake", "text": "boomerang handled t_before (completed): x"},
        {"ts": stamp(since + 5), "producer": "boomerang-wake", "text": "boomerang handled t_after (completed): x"},
        {"ts": stamp(since + 6), "producer": "other", "text": "boomerang handled t_other (completed): x"},
        {"ts": stamp(since + 7), "producer": "boomerang-wake", "text": "warning boomerang-wake lost t_after"})))
    got = [m.content for m in run.AgentLog(d, True, since).messages()]
    assert got == ["boomerang handled t_after (completed): x"]


@pytest.mark.parametrize("knob,expect_rc", [(False, 3), (True, 1)])
def test_step1_live_post_439_gateway_writes_the_agent_log(env, monkeypatch, knob, expect_rc):
    """The live gateway since #439: the handled receipt is an agent-log row, no chat line. Knob absent
    the step passes (INCOMPLETE only for the unconfigured fault hook); knob present it FAILs."""
    tmp = env["tmp"]
    state = tmp / "state"
    (state / "cards").mkdir(parents=True)
    fake = tmp / "fake_kanban.py"
    fake.write_text(FAKE_GATEWAY_KANBAN)
    log = tmp / "gateway.log"
    log.write_text("")
    chat = tmp / "chat.jsonl"
    chat.write_text("")
    logs = tmp / "agent-logs"
    logs.mkdir()
    plan = json.loads((FIXTURES / "plan.json").read_text())
    plan["commands"]["inject_failure"] = None
    plan_path = tmp / "plan.json"
    plan_path.write_text(json.dumps(plan))
    knob_path = tmp / "boomerang-handled-line-chat.enabled"
    if knob:
        knob_path.write_text("")
    agent_log = logs / (run.time.strftime("%Y-%m-%d", run.time.gmtime()) + ".jsonl")
    for k, v in {"BV2_KANBAN_CMD": f"{sys.executable} {fake}", "FAKE_STATE": str(state),
                 "BV2_GATEWAY_LOG": str(log), "BV2_ORIGIN_CHAT": str(chat), "BV2_PLAN": str(plan_path),
                 "BV2_HOME_SESSION": "sess-fake", "BV2_SCRATCH_BOARD": "bv2-smoke-test",
                 "BV2_HANDLED_KNOB": str(knob_path), "BV2_AGENT_LOG_DIR": str(logs),
                 "FAKE_AGENT_LOG": str(agent_log)}.items():
        monkeypatch.setenv(k, v)
    rc = run.main(["--step", "1", "--live", "--tick-seconds", "0.05", "--slack-seconds", "0.1",
                   "--timeout", "2"])
    text = env["evidence"].read_text()
    assert rc == expect_rc, text
    assert chat.read_text() == ""
    if knob:
        assert "handled receipt: `boomerang handled t_fa4e0000 (<kind>): <summary>` | FAIL" in text
    else:
        assert "[agent-log] boomerang handled t_fa4e0000 (completed): verified" in text
        assert "| FAIL |" not in text


def test_agent_log_dir_live_default_is_the_writers_fleet_root(tmp_path, monkeypatch):
    """Prism 4eb4fab37d71: the gateway writes under the nearest ancestor of its home holding
    scripts/lib/agent_inbox.py; the knob stays home-local (handled_line_chat_enabled)."""
    for var in ("BV2_AGENT_LOG_DIR", "BV2_HANDLED_KNOB", "NOTIFY_AGENT_LOG_DIR"):
        monkeypatch.delenv(var, raising=False)
    fleet = tmp_path / "fleet"
    (fleet / "scripts" / "lib").mkdir(parents=True)
    (fleet / "scripts" / "lib" / "agent_inbox.py").write_text("")
    home = fleet / "lanes" / "scratch"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert run.agent_log_dir(True) == fleet / "state" / "agent-logs"
    assert run.handled_knob_path(True) == home / "state" / run.HANDLED_KNOB_FILE
    prof = fleet / "profiles" / "p1"
    prof.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(prof))
    assert run.agent_log_dir(True) == fleet / "state" / "agent-logs"
    assert run.handled_knob_path(True) == prof / "state" / run.HANDLED_KNOB_FILE


def test_step1_failed_blocked_assessment_fails(env, monkeypatch):
    """Prism 655d5a3cf9a1: a failed blocked child still logs row=blocked_assess and posts the
    `(blocked_assess)` receipt (_fail); its claim outcome=failed must FAIL the step."""
    fx = _copy_fixtures(env["tmp"])
    state = fx / "fake_boomerang_wake.json"
    state.write_text(state.read_text().replace('"outcome": "surfaced"', '"outcome": "failed"'))
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    text = env["evidence"].read_text()
    assert "the blocked_assess claim closed with a handled outcome | FAIL" in text
    assert "outcome=failed" in text


def test_card_claim_terminal_reads_the_archive(tmp_path):
    """Terminal claims move to <state>.terminal.jsonl; the newest first-dispatch claim wins."""
    state = tmp_path / "kanban_boomerang_wake.json"
    state.write_text(json.dumps({"claims": {"b|t_x|9#restart1": {"task_id": "t_x", "state": "terminal",
                                                                  "outcome": "failed"}}}))
    (tmp_path / "kanban_boomerang_wake.terminal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"key": "b|t_x|3", "task_id": "t_x", "state": "terminal", "outcome": "failed"},
        {"key": "b|t_x|9", "task_id": "t_x", "state": "terminal", "outcome": "surfaced"},
        {"key": "b|t_y|10", "task_id": "t_y", "state": "terminal", "outcome": "complete"})))
    key, entry = run._card_claim_terminal(state, "t_x")
    assert key == "b|t_x|9" and entry["outcome"] == "surfaced"
    assert run._card_claim_terminal(state, "t_z") is None


def test_step1_fault_verdict_accepted_is_incomplete_not_fail(env, monkeypatch):
    """Apollo ruling t_9f0d174a: since #425 the plan's comment fault is board noise and a surface verdict
    skips the freshness check, so a handled fault-card claim reads INCOMPLETE with the reason, not FAIL."""
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    log.write_text("".join(ln + "\n" for ln in log.read_text().splitlines() if "superseded t_5m0ce003" not in ln))
    state = fx / "fake_boomerang_wake.json"
    doc = json.loads(state.read_text())
    doc["claims"]["bv2-smoke|t_5m0ce003|13"] = {"task_id": "t_5m0ce003", "state": "terminal", "outcome": "surfaced"}
    state.write_text(json.dumps(doc))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    assert run.main(["--step", "1", "--dry-run"]) == 3
    text = env["evidence"].read_text()
    assert "superseded t_5m0ce003: card moved to <status> ...` | INCOMPLETE" in text
    assert "outcome=surfaced" in text and "#425" in text
    assert "| FAIL |" not in text


def test_step1_accepted_fault_verdict_skips_the_resurface_check(env, monkeypatch):
    """Prism 9c73a6c38f39: with an accepted fault-card claim and no readable receipt, the re-surface row
    is INCOMPLETE too (never a FAIL on a missing re-delivery); a non-handled outcome is not accepted."""
    fx = _copy_fixtures(env["tmp"])
    log = fx / "fake_gateway.log"
    log.write_text("".join(ln + "\n" for ln in log.read_text().splitlines()
                           if "superseded t_5m0ce003" not in ln and "Task t_5m0ce003" not in ln))
    state = fx / "fake_boomerang_wake.json"
    doc = json.loads(state.read_text())
    doc["claims"]["bv2-smoke|t_5m0ce003|13"] = {"task_id": "t_5m0ce003", "state": "terminal", "outcome": "surfaced"}
    state.write_text(json.dumps(doc))
    monkeypatch.setenv("BV2_GATEWAY_LOG", str(log))
    monkeypatch.setenv("BV2_WAKE_STATE", str(state))
    assert run.main(["--step", "1", "--dry-run"]) == 3
    text = env["evidence"].read_text()
    assert "failure card t_5m0ce003: wake re-surfaced after the fault | INCOMPLETE" in text
    assert "| FAIL |" not in text
    doc["claims"]["bv2-smoke|t_5m0ce003|13"]["outcome"] = "lost"
    state.write_text(json.dumps(doc))
    assert run.main(["--step", "1", "--dry-run"]) == 1
    assert "superseded t_5m0ce003: card moved to <status> ...` | FAIL" in env["evidence"].read_text()


def test_restart_claim_terminal_reads_the_archive(tmp_path):
    """Prism a27475f1327b: a delivered #restartN claim lives only in the archive; delegation filter kept."""
    state = tmp_path / "kanban_boomerang_wake.json"
    state.write_text(json.dumps({"claims": {}}))
    (tmp_path / "kanban_boomerang_wake.terminal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"key": "b|t_x|71#restart1", "task_id": "t_x", "state": "terminal", "outcome": "surfaced",
         "delegation_id": "d2"},
        {"key": "b|t_x|71", "task_id": "t_x", "state": "terminal", "outcome": "redispatched_after_restart"})))
    key, entry = run._restart_claim_terminal(state, "t_x", "d2")
    assert key == "b|t_x|71#restart1" and entry["outcome"] == "surfaced"
    assert run._restart_claim_terminal(state, "t_x", "d9") is None
