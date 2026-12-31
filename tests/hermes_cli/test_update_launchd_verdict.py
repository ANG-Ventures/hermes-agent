"""``hermes update`` on a launchd host: exit 0 only with every gateway on the new code (contract C3's exception)."""
import json

import pytest

from hermes_cli import gateway as gw
from hermes_cli import update_cmd_fleet, update_cmd_fleet_verify, update_completion, update_launchd_verdict, update_receipt
from hermes_cli.update_inventory import RuntimeRecord, UpdatePlan

LABEL = "ai.hermes.gateway"
NEW_PID, OLD_PID = 900, 7


@pytest.fixture(autouse=True)
def one_default_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(update_launchd_verdict, "_lines", [])
    monkeypatch.setattr(update_launchd_verdict, "_RESPAWN_S", 0.0)
    monkeypatch.setattr(update_receipt, "_profile_homes", lambda: [("default", tmp_path)])


@pytest.fixture
def run(monkeypatch, tmp_path):
    """``run(...)``: the restart phase's result, judged by the real verification and completion exit."""
    from hermes_cli import update_backend_notice, update_cmd, update_cmd_maint, update_launch_files
    monkeypatch.setattr(update_launch_files, "_outcome", {})
    monkeypatch.setattr(update_cmd_maint, "_refresh_dashboard_after_update", lambda **k: set())
    monkeypatch.setattr(update_cmd, "_surviving_pre_update_serve_runtimes", lambda plan: [])
    monkeypatch.setattr(update_cmd, "_resume_windows_gateways_after_update", lambda token: None)
    monkeypatch.setattr(update_backend_notice, "print_old_backend_notice", lambda *a: None)
    monkeypatch.setattr(update_cmd_fleet_verify, "_migrate_gateways_after_update", lambda *a: None)
    monkeypatch.setattr(update_cmd_fleet_verify, "_print_legacy_units_warning", lambda: None)

    def go(*, pid, restarted=(), failed=(), state="current", pending=(), in_tree=False, supervisor="launchd"):
        monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: pid if label == LABEL else None)
        monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
        monkeypatch.setattr(gw, "_is_pid_ancestor_of_current_process", lambda p: in_tree)
        rows = [{"profile": "default", "pid": pid, "state": state, "code_sha": "a" * 40}] if state else []
        monkeypatch.setattr(update_cmd_fleet_verify, "_collect_fleet_snapshot", lambda *a: rows)
        plan = UpdatePlan(runtimes=[RuntimeRecord(kind="gateway", profile="default", pid=OLD_PID, supervisor=supervisor)])
        update_receipt.begin_update_receipt()
        opened = update_receipt._current.get()
        update_receipt._current.reset(opened.current_token)

        def selected(_request):
            out = update_cmd_fleet._GatewayRestartOutcome(
                incomplete=bool(failed), phase_errors=[], pre_restart_gateway_pids=[OLD_PID],
                restarted_services=list(restarted), failed_or_stale_units=list(failed), relaunched_profiles=[],
                externally_supervised_profiles=[], killed_pids=set())
            out.unrestarted_units = list(failed)
            out.self_restart_pending_pids = set(pending)
            update_cmd_fleet_verify._verify_fleet_after_update(
                out, _pre_update_plan=plan, _windows_gateway_resume=None, update_complete=True)
            return True
        monkeypatch.setattr(update_completion, "_complete_selected", selected)
        request = {"receipt": opened.data, "windows_resume": None, "gateway_mode": False, "desktop": False}
        code = update_completion._finish(request, tmp_path / "result.json")
        return code, json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["receipt"]
    return go


def _verdict(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("✗ Update not finished: ")]


@pytest.mark.parametrize("case, says", [
    (dict(pid=None, failed=[LABEL], state=None), f"the gateway {LABEL} is down. Start it with `hermes gateway start`."),
    (dict(pid=None, restarted=[LABEL], state=None), f"the gateway {LABEL} is down. Start it with `hermes gateway start`."),
    (dict(pid=OLD_PID, restarted=[LABEL], state="stale"), "Restart it with `hermes gateway restart`."),
    (dict(pid=None, pending=[OLD_PID], state=None), " is down. Start it with `hermes gateway start`."),
], ids=["did not come back", "started, then died", "still on the old code", "busy, then died"])
def test_a_launchd_gateway_that_is_not_on_the_new_code_fails_the_update(run, capsys, case, says):
    code, receipt = run(**case)
    lines = _verdict(capsys)
    assert code == 1 and receipt["outcome"] == "partial"
    assert len(lines) == 1 and says in lines[0]
    assert receipt["user_action"]["reason"] in lines[0]


@pytest.mark.parametrize("case", [
    dict(pid=NEW_PID, restarted=[LABEL]),
    dict(pid=NEW_PID, failed=[LABEL]),  # it came up after the restart phase stopped waiting
    dict(pid=OLD_PID, pending=[OLD_PID], restarted=[LABEL], state="restart_pending", in_tree=True),
    dict(pid=NEW_PID, pending=[OLD_PID], restarted=[LABEL]),  # the updater was orphaned: no longer in its tree
    dict(pid=None, failed=["hermes-gateway"], state=None, supervisor="systemd"),  # contract C3 stands there
], ids=["healthy", "came up late", "the update runs inside it", "it has restarted since", "systemd"])
def test_every_other_update_still_exits_0(run, capsys, case):
    code, receipt = run(**case)
    assert (code, receipt["outcome"], _verdict(capsys)) == (0, "success", [])


@pytest.mark.parametrize("owed_before", [False, True], ids=["first update", "owed since an earlier update"])
def test_a_busy_gateway_that_restarts_itself_later_is_a_success(run, monkeypatch, capsys, owed_before):
    monkeypatch.setattr(update_cmd_fleet_verify, "_named_gateways_still_owed", lambda: owed_before)
    code, receipt = run(pid=OLD_PID, pending=[OLD_PID], state="restart_pending")
    out = capsys.readouterr().out
    assert (code, receipt["outcome"], receipt.get("user_action")) == (0, "success", None)
    busy = [line for line in out.splitlines() if f"the gateway {LABEL} is busy and still runs the old code" in line]
    assert len(busy) == 1 and "restarts itself once idle" in busy[0] and "hermes update --force" in busy[0]
    assert "✗" not in out and "Update not finished" not in out
    assert any("is busy" in owed["reason"] for owed in receipt["followups"] if owed["step"] == "gateway_restart")


def test_a_busy_gateway_does_not_hide_another_one_that_is_not_on_the_new_code(capsys, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: OLD_PID if label == LABEL else None)
    monkeypatch.setattr(gw, "_is_pid_ancestor_of_current_process", lambda p: False)
    plan = UpdatePlan(runtimes=[RuntimeRecord(kind="gateway", profile=name, pid=pid, supervisor="launchd")
                                for name, pid in (("default", OLD_PID), ("work", 8))])
    restart = SimpleNamespace(failed_or_stale_units=[], restarted_services=[], self_restart_pending_pids={OLD_PID})
    update_launchd_verdict.settle_restart(restart, [], plan, gateway_owed=True)
    assert update_launchd_verdict.report() is True
    assert "a gateway that ran before the update is not confirmed" in _verdict(capsys)[0]


@pytest.mark.parametrize("owed, says", [
    (["default", "work"], ["the gateway ai.hermes.gateway-work is down. Start it with `hermes -p work gateway start`."]),
    (["default", "served"], []),
    (["default", None], ["a gateway that ran before the update is not confirmed on the new code."]),
], ids=["another one is down", "only itself and a profile it serves", "one stopped with no known profile"])
def test_a_busy_gateway_covers_only_itself_in_an_older_obligation(monkeypatch, tmp_path, capsys, owed, says):
    """A retry's plan has no row for a gateway that was already down; the obligation still names it."""
    from types import SimpleNamespace
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    update_cmd_fleet._write_fleet_restart_pending_marker(expected_sha="a" * 40, runtimes=[
        {"kind": "gateway", "profile": name, "pid": 8, "stopped_unmapped": name is None} for name in owed])
    monkeypatch.setattr(update_launchd_verdict, "_profile_homes_by_label", lambda: {
        LABEL: ("default", tmp_path), f"{LABEL}-work": ("work", tmp_path / "work"), f"{LABEL}-served": ("served", tmp_path / "served")})
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: OLD_PID if label == LABEL else None)
    monkeypatch.setattr(gw, "_is_pid_ancestor_of_current_process", lambda p: False)
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: (None, None))
    plan = UpdatePlan(runtimes=[RuntimeRecord(kind="gateway", profile="default", pid=OLD_PID, supervisor="launchd")])
    rows = [{"profile": "default", "pid": OLD_PID, "state": "restart_pending", "served_profiles": ["served"]}]
    restart = SimpleNamespace(failed_or_stale_units=[], restarted_services=[], self_restart_pending_pids={OLD_PID})
    update_launchd_verdict.settle_restart(restart, rows, plan, gateway_owed=True)
    update_launchd_verdict.report()
    lines = _verdict(capsys)
    assert len(lines) == len(says) and all(want in line for want, line in zip(says, lines))


def _judge_busy_default(monkeypatch, tmp_path, planned, rows):
    """The verdict for a busy default gateway (its restart pending) beside the job of the profile ``work``."""
    from types import SimpleNamespace
    monkeypatch.setattr(update_launchd_verdict, "_profile_homes_by_label", lambda: {
        LABEL: ("default", tmp_path), f"{LABEL}-work": ("work", tmp_path / "work")})
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", {LABEL: OLD_PID, f"{LABEL}-work": planned.get("work")}.get)
    monkeypatch.setattr(gw, "_is_pid_ancestor_of_current_process", lambda p: False)
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: (None, None))
    plan = UpdatePlan(runtimes=[RuntimeRecord(kind="gateway", profile=name, pid=pid, supervisor="launchd")
                                for name, pid in planned.items()])
    restart = SimpleNamespace(failed_or_stale_units=[], restarted_services=[], self_restart_pending_pids={OLD_PID})
    update_launchd_verdict.settle_restart(restart, rows, plan, gateway_owed=True)
    return update_launchd_verdict.report()


def test_a_gateway_left_down_by_the_update_before_still_fails_one_to_a_newer_commit(monkeypatch, tmp_path, capsys):
    from hermes_constants import get_default_hermes_root
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    work = get_default_hermes_root() / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n", encoding="utf-8")
    update_cmd_fleet._write_fleet_restart_pending_marker(expected_sha="a" * 40, runtimes=[
        {"kind": "gateway", "profile": name, "pid": 8, "supervisor": "launchd"} for name in ("default", "work")])
    update_cmd_fleet._write_fleet_restart_pending_marker(expected_sha="b" * 40, owner="the next update")
    rows = [{"profile": "default", "pid": OLD_PID, "state": "restart_pending"}]
    assert _judge_busy_default(monkeypatch, tmp_path, {"default": OLD_PID}, rows) is True
    assert _verdict(capsys) == [f"✗ Update not finished: the gateway {LABEL}-work is down. "
                                "Start it with `hermes -p work gateway start`."]


def test_a_healthy_gateway_does_not_settle_what_the_update_before_owes_another_one(run, monkeypatch, tmp_path, capsys):
    from hermes_constants import get_default_hermes_root
    work = get_default_hermes_root() / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setattr(update_receipt, "_profile_homes", lambda: [("default", tmp_path), ("work", work)])
    row = {"kind": "gateway", "profile": "work", "pid": 8, "supervisor": "launchd"}
    update_cmd_fleet._write_fleet_restart_pending_marker(expected_sha="a" * 40, runtimes=[row])
    update_cmd_fleet._write_fleet_restart_pending_marker(expected_sha="b" * 40, owner="the next update")
    code, receipt = run(pid=NEW_PID, restarted=[LABEL])
    assert (code, receipt["outcome"]) == (1, "partial")
    assert "-work is down. Start it with `hermes -p work gateway start`." in _verdict(capsys)[0]
    assert update_cmd_fleet._fleet_restart_obligation_armed()


@pytest.mark.parametrize("server", ["restart_pending", "current"])
def test_a_profile_that_another_gateway_serves_does_not_excuse_its_own_gateway_on_the_old_code(
        monkeypatch, tmp_path, capsys, server):
    rows = [{"profile": "default", "pid": OLD_PID, "state": server, "served_profiles": ["default", "work"]},
            {"profile": "work", "pid": 8, "state": "stale"}]
    assert _judge_busy_default(monkeypatch, tmp_path, {"default": OLD_PID, "work": 8}, rows) is True
    assert len(lines := _verdict(capsys)) == 1 and "Restart it with `hermes -p work gateway restart`." in lines[0]


# As `launchctl print` shows them on macOS 26, cut to the lines that differ.
_PRINTED = {
    "SuccessfulExit false": "\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n\tproperties = runatload | inferred program\n",
    "true": "\tproperties = keepalive | runatload | inferred program\n",
    "off": "\t\t\tkeepalive = 0\n\tproperties = runatload | inferred program\n",
    "not readable": None,
}


@pytest.mark.parametrize("keep_alive, code", [("SuccessfulExit false", 0), ("true", 0), ("off", 1), ("not readable", 0)])
def test_a_busy_gateway_is_a_success_only_if_launchd_starts_it_again(run, monkeypatch, capsys, keep_alive, code):
    monkeypatch.setattr(gw, "_locate_launchd_gateway_service", lambda label: ("gui/501", OLD_PID))
    monkeypatch.setattr(gw, "_launchd_print_service_output", lambda domain, label: _PRINTED[keep_alive])
    got, receipt = run(pid=OLD_PID, pending=[OLD_PID], state="restart_pending")
    out = capsys.readouterr().out
    assert (got, receipt["outcome"]) == ((1, "partial") if code else (0, "success"))
    assert ("restarts itself once idle" in out) is not bool(code)
    assert ("KeepAlive is off" in out and "`hermes gateway restart`" in out) is bool(code)


@pytest.mark.parametrize("raised", [RuntimeError("disk full"), SystemExit(3)], ids=["error", "exit"])
def test_parked_local_changes_stay_exit_1_when_a_later_step_raises(run, tmp_path, monkeypatch, raised):
    """On every host: here one without a launchd gateway."""
    from hermes_cli import update_launch_files

    def broken():
        raise raised

    def parked(_request):
        update_receipt.record_user_action("stash", "local changes left in the stash")
        return False
    run(pid=NEW_PID, restarted=[LABEL])
    monkeypatch.setattr(update_completion, "_complete_selected", parked)
    monkeypatch.setattr(update_launch_files, "report_not_updated", broken)
    update_receipt.begin_update_receipt()
    opened = update_receipt._current.get()
    update_receipt._current.reset(opened.current_token)
    request = {"receipt": opened.data, "windows_resume": None, "gateway_mode": False, "desktop": False, "plan": {"runtimes": []}}
    assert update_completion._finish(request, tmp_path / "result.json") == 1
    assert json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["receipt"]["outcome"] == "partial"


@pytest.mark.parametrize("supervisor, code", [("launchd", 1), ("systemd", 0)])
@pytest.mark.parametrize("raised", [RuntimeError("launchctl hung"), SystemExit(3)], ids=["error", "exit"])
def test_a_completion_that_raised_proves_no_launchd_gateway(run, tmp_path, monkeypatch, capsys, supervisor, code, raised):
    def broken(_request):
        raise raised
    run(pid=NEW_PID, restarted=[LABEL])
    capsys.readouterr()
    monkeypatch.setattr(update_completion, "_complete_selected", broken)
    update_receipt.begin_update_receipt()
    opened = update_receipt._current.get()
    update_receipt._current.reset(opened.current_token)
    request = {"receipt": opened.data, "windows_resume": None, "gateway_mode": False, "desktop": False,
               "plan": {"runtimes": [{"kind": "gateway", "profile": "default", "supervisor": supervisor}]}}
    assert update_completion._finish(request, tmp_path / "result.json") == code
    receipt = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["receipt"]
    assert receipt["outcome"] == ("partial" if code else "success") and len(_verdict(capsys)) == code


@pytest.mark.parametrize("supervisor, unfinished", [("launchd", True), ("systemd", False)])
def test_a_restart_that_raised_in_the_historical_completion_is_reported(capsys, supervisor, unfinished):
    plan = UpdatePlan(runtimes=[RuntimeRecord(kind="gateway", profile="default", supervisor=supervisor)])
    update_launchd_verdict.settle_raised(plan, "launchctl hung")
    assert update_launchd_verdict.report() is unfinished
    assert len(_verdict(capsys)) == int(unfinished)


@pytest.mark.parametrize("supervisor, code", [("launchd", 1), ("systemd", 0)])
@pytest.mark.parametrize("lost", ["dependencies", "completion"])
def test_new_code_without_its_dependencies_is_not_an_update_on_a_launchd_host(tmp_path, monkeypatch, capsys, supervisor, code, lost):
    monkeypatch.setattr("hermes_cli.venv_sync.arm_completion", lambda root: None)
    update_receipt.begin_update_receipt()
    opened = update_receipt._current.get()
    request = {"source": str(tmp_path), "home": str(tmp_path), "receipt": opened.data, "windows_resume": None,
               "gateway_mode": False, "desktop": False,
               "plan": {"runtimes": [{"kind": "gateway", "profile": "default", "supervisor": supervisor}]}}
    if lost == "dependencies":
        update_receipt._current.reset(opened.current_token)
        got = update_completion._settle_after_commit(request, tmp_path / "result.json", lost, "uv sync failed")
        receipt = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["receipt"]
    else:
        result = update_completion.settle_lost_completion(request, "killed")
        got, receipt = result["exit_code"], result["receipt"]
    assert got == code and receipt["outcome"] == ("partial" if code else "success")
    assert [f["step"] for f in receipt["followups"]] == [lost]
    lines = _verdict(capsys)
    assert len(lines) == code and all("Run `hermes update` again." in line for line in lines)


def test_a_paused_job_that_no_resume_started_is_down(monkeypatch, capsys):
    monkeypatch.setattr(gw, "_launchctl_supervised_pid", lambda label: None)
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    update_launchd_verdict.settle_paused({"posix_units": [{"kind": "launchd", "label": LABEL}, {"kind": "systemd", "unit": "x"}]})
    assert update_launchd_verdict.report() is True
    assert "hermes gateway start" in _verdict(capsys)[0]
