"""After the commit point: a gateway restart or dependency sync that fails, and a sticky profile (cells and contract: ``_hostile_post``)."""

from __future__ import annotations

import contextlib
import json
import signal
from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _helpers as H
from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_post import (
    BREAK_DEPS,
    BREAK_GATEWAY,
    DEPS_FAULT_TEXT,
    DEPS_OWED,
    OWED_RESTART,
    PROFILE,
    _clear_toggles,
    _facts,
    _followup_steps,
    _followups,
    _gateway_logs,
    _identify,
    _namespace,
    _ns_cli,
    _ns_update,
    _obligation,
    _pending_markers,
    _publish_deps_fault_release,
    _publish_gateway_fault_release,
    _serving,
    _toggle,
    _update_log,
    _warn_lines,
    installed,
    pytestmark,
)


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.LEAN_DROPS) as world:
        yield world


def test_gateway_that_cannot_reboot_is_an_owed_restart_not_a_failed_update(w):
    """Fault: the RELEASE's gateway cannot boot (``run_gateway`` exits 1 while the toggle exists). The
    old gateway drains/stops normally; the relaunch runs the new code and dies at boot, so no gateway
    serves the new commit. A SIGSTOPped old gateway would not do: the survivor sweep SIGKILLs it and
    the relaunch then succeeds."""
    w.reset_clean()
    _clear_toggles(w)
    with _namespace(w) as host:
        try:
            gw = host.spawn([w.sb.hermes, "gateway", "run"], log=w.sb.root / "gateway-b.log")  # sandbox-writable
            before_sha = w.head()
            try:
                ident = H.wait_for(lambda: _serving(w, before_sha), timeout=240, interval=1.0,
                                   what="the cron-only gateway's control-socket identify")
            except AssertionError as exc:
                raise AssertionError(f"premise: the gateway never came up: {exc}\n{_gateway_logs(w)[-4000:]}\n"
                                     f"{host.ps_text()}") from None
            target = _publish_gateway_fault_release(w, "b")
            _toggle(w, BREAK_GATEWAY, True)
            cp = _ns_update(host, w)
            out = G.output(cp)
            rec = w.receipt()
            obligation_after_update = _obligation(w)
            status = _ns_cli(host, w, "status", timeout=300)
            facts = _facts(w, cp, gateway_before=f"pid {ident.get('pid')} sha {before_sha[:12]} (spawned {gw})",
                           identify_after=_identify(w), obligation_after_update=obligation_after_update)
            diag = (facts + w.diag(cp) + "\n--- gateway logs ---\n" + _gateway_logs(w)[-6000:]
                    + "\n--- sandbox ---\n" + host.ps_text() + "\n--- hermes status ---\n" + G.output(status)[-3000:])

            assert w.head() == target, f"premise: the release never committed:\n{diag}"
            assert not _serving(w, target), f"premise: a gateway serves the new commit; the restart fault never fired:\n{diag}"
            assert cp.returncode == 0, f"the code committed, yet a failed gateway restart failed `hermes update`:\n{diag}"
            assert _warn_lines(out), f"the failed gateway restart was not surfaced with a ⚠ line:\n{diag}"
            assert rec.get("outcome") == "success", f"receipt outcome is not success after the commit:\n{diag}"
            assert "gateway_restart" in _followup_steps(rec), \
                f"receipt followups do not name the failed `gateway_restart` step:\n{diag}"
            assert OWED_RESTART in G.output(status), \
                f"a later command does not warn that a gateway restart is still owed:\n{diag}"

            # The fault clears; the next plain update retries the owed restart. The gateway was a
            # manual `gateway run` with no supervisor, but the pre-swap pause recorded its argv, so the
            # retry relaunches it on HEAD. The obligation may discharge only because a gateway now
            # serves HEAD, never while none does.
            _toggle(w, BREAK_GATEWAY, False)
            cp = _ns_update(host, w)
            served = None
            with contextlib.suppress(AssertionError):
                served = H.wait_for(lambda: _serving(w, target), timeout=240, interval=1.0, what="a gateway on HEAD")
            status = _ns_cli(host, w, "status", timeout=300)
            diag = (_facts(w, cp, identify_after=_identify(w)) + w.diag(cp) + "\n--- gateway logs ---\n"
                    + _gateway_logs(w)[-6000:] + "\n--- sandbox ---\n" + host.ps_text()
                    + "\n--- hermes status ---\n" + G.output(status)[-3000:])
            assert cp.returncode == 0, f"the retrying update failed:\n{diag}"
            assert served, f"the retry did not relaunch the paused gateway on {target[:12]}:\n{diag}"
            assert OWED_RESTART not in G.output(status), \
                f"the owed-restart warning survived a gateway serving HEAD:\n{diag}"
        finally:
            _toggle(w, BREAK_GATEWAY, False)
            for p in host.procs():
                if p["pid"] > 2 and "gateway" in p["cmdline"]:
                    host.kill(p["pid"], signal.SIGKILL)  # windows-footgun: ok - linux-only (bwrap) module
    # The namespace (and its gateways) is gone; its PID file names a PID of a dead namespace.
    (w.sb.hermes_home / "gateway.pid").unlink(missing_ok=True)


def test_sticky_profile_update_logs_and_receipts_land_in_the_root_home(w):
    w.reset_clean()
    _clear_toggles(w)
    root = w.sb.hermes_home
    prof_receipts = root / "profiles" / PROFILE / "logs" / "update_receipts"
    if not (root / "profiles" / PROFILE).is_dir():
        cp = w.sb.cli("profile", "create", PROFILE, "--no-alias", timeout=300)
        assert cp.returncode == 0, f"premise: profile create failed:\n{H.describe(cp)}"
    cp = w.sb.cli("profile", "use", PROFILE, timeout=300)
    assert cp.returncode == 0, f"premise: profile use failed:\n{H.describe(cp)}"
    try:
        assert (root / "active_profile").read_text(encoding="utf-8-sig").strip() == PROFILE, \
            "premise: the sticky profile was not recorded"
        prof_before = {p.name for p in prof_receipts.iterdir()} if prof_receipts.is_dir() else set()
        log0 = _update_log(w).stat().st_size if _update_log(w).is_file() else 0
        prev = w.receipt()
        target = w.publish("release: e2e hostile post profile d", {"docs/e2e-hostile-post-d.txt": "d\n"})

        cp = w.update("--no-gateway-restart")

        prof_after = {p.name for p in prof_receipts.iterdir()} if prof_receipts.is_dir() else set()
        log1 = _update_log(w).stat().st_size if _update_log(w).is_file() else 0
        rec = w.receipt()
        diag = _facts(w, cp, profile_receipts_new=sorted(prof_after - prof_before), root_update_log_bytes=f"{log0}->{log1}",
                      previous_update_id=prev.get("update_id")) + w.diag(cp)
        assert w.head() == target, f"premise: the release never committed:\n{diag}"
        assert cp.returncode == 0, f"the sticky-profile update failed:\n{diag}"
        # The update's receipts never follow the sticky profile: the root dir is what the Desktop
        # and the hand-off scripts read. pm's own sync receipts stay where pm writes them (the
        # active home; pm is not the updater's). pm's reader shows the newest receipt of any kind,
        # as when both shared one folder: the updater finalizes after pm's sync, so that is this
        # run's update receipt, mirrored into the profile store pm reads.
        assert not [n for n in prof_after - prof_before if n.startswith("update_")], \
            f"the update wrote update receipts into the profile home {prof_receipts}:\n{diag}"
        assert [n for n in prof_after - prof_before if n.startswith("pm_") and "-sync-" in n], \
            f"pm's sync receipt for this update is missing from the profile home {prof_receipts}:\n{diag}"
        pm_cp = w.sb.cli("pm", "status", timeout=300)
        assert pm_cp.returncode == 0 and json.loads(pm_cp.stdout).get("update_id") == rec.get("update_id"), \
            f"`hermes pm status` under the profile does not show this run's newest receipt:\n{H.describe(pm_cp)}\n{diag}"
        assert log1 > log0, f"the root update.log did not grow:\n{diag}"
        assert rec.get("update_id") != prev.get("update_id") and rec.get("outcome") == "success", \
            f"root latest.json is not this run's success:\n{diag}"
        # The readers follow the writers: `hermes logs update` under the profile shows the root log.
        logs_cp = w.sb.cli("logs", "update", "-n", "400", timeout=300)
        assert logs_cp.returncode == 0 and "hermes update started" in G.output(logs_cp), \
            f"`hermes logs update` under the sticky profile does not show the root update.log:\n{H.describe(logs_cp)}\n{diag}"
    finally:
        w.sb.cli("profile", "use", "default", timeout=300)


def test_dependency_sync_failure_after_commit_is_a_followup_not_a_failed_update(w):
    w.reset_clean()
    _clear_toggles(w)
    target = _publish_deps_fault_release(w, "e")
    _toggle(w, BREAK_DEPS, True)
    try:
        cp = w.update("--no-gateway-restart")
    finally:
        _toggle(w, BREAK_DEPS, False)
    out = G.output(cp)
    rec = w.receipt()
    diag = _facts(w, cp) + w.diag(cp)

    assert w.head() == target, f"premise: the release never committed, so this is no post-commit cell:\n{diag}"
    assert DEPS_FAULT_TEXT in out, f"premise: the hostile dependency sync never ran:\n{diag}"
    assert cp.returncode == 0, f"the code committed, yet a failed dependency sync failed `hermes update`:\n{diag}"
    assert any(DEPS_OWED in line for line in _warn_lines(out)), \
        f"no ⚠ line says the dependencies are not installed yet:\n{diag}"
    assert rec.get("outcome") == "success", f"receipt outcome is not success after the commit:\n{diag}"
    assert "dependencies" in _followup_steps(rec), f"receipt followups do not name `dependencies`:\n{diag}"
    assert _pending_markers(w), f"the failed dependency sync disarmed the source-completion obligation:\n{diag}"

    # The fault clears; the next plain update completes the owed dependencies and tail.
    cp = w.update("--no-gateway-restart")
    rec = w.receipt()
    diag = _facts(w, cp) + w.diag(cp)
    assert cp.returncode == 0 and w.head() == target, f"the completing update failed:\n{diag}"
    assert not _followups(rec), f"the completing update still reports followups:\n{diag}"
    assert not _pending_markers(w), f"the completing update left the completion obligation armed:\n{diag}"
