"""``hermes update`` and running gateways: an update that fails while it holds the gateways paused (cells and contract: ``_hostile_pause``)."""

from __future__ import annotations

import contextlib
import signal
import time
from pathlib import Path
from typing import Iterator

import pytest

from hermes_cli.venv_sync import _sync_inputs_digest
from tests.e2e.core.upgrade import _helpers as H
from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_pause import (
    BREAK_DEPS,
    DEPS_OWED,
    PAUSED,
    PREVIOUS_DEPS,
    RESTARTED,
    UPDATE_TIMEOUT,
    _diag,
    _gateways,
    _namespace,
    _ns_cli,
    _publish_broken_deps_release,
    _read,
    _record,
    _serving,
    _start_gateway,
    pytestmark,
)
from tests.e2e.core.upgrade.git._hostile_post import installed


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.LEAN_DROPS) as world:
        yield world


def _failed_syncs(w: G.World) -> list[tuple[str, list[str]]]:
    """Every install's ``venv_sync`` failed-sync record (``attempts``, ``inputs digest``)."""
    return [(p.parent.name, _read(p).split())
            for p in sorted((w.sb.hermes_home / "installs").glob("*/source-completion-attempts"))]


def test_deps_failure_after_commit_resumes_the_paused_set_on_the_previous_dependencies(w):
    w.reset_clean()
    toggle = w.sb.home / BREAK_DEPS
    # As users run: the suite-wide HERMES_DISABLE_LAZY_INSTALLS also turns off each launch's
    # dependency sync (venv_sync.prepare_launch), and with it the tree gate's dependency hold.
    # The suite's child fence re-adds a popped switch, so this launch opts in explicitly.
    lazy = w.sb.env.get("HERMES_DISABLE_LAZY_INSTALLS")
    w.sb.env["HERMES_DISABLE_LAZY_INSTALLS"] = "0"
    try:
        _deps_failure_cell(w, toggle)
    finally:
        if lazy is None:
            w.sb.env.pop("HERMES_DISABLE_LAZY_INSTALLS", None)
        else:
            w.sb.env["HERMES_DISABLE_LAZY_INSTALLS"] = lazy


def _deps_failure_cell(w: G.World, toggle: Path) -> None:
    with _namespace(w) as host:
        before = _start_gateway(host, w, "g")
        gw_pid = int(before["pid"])
        target = _publish_broken_deps_release(w, "g")
        toggle.write_text("on\n", encoding="utf-8")
        try:
            cp = _ns_cli(host, w, "update", "--yes", "--branch", "main", timeout=UPDATE_TIMEOUT)
        finally:
            toggle.unlink(missing_ok=True)
        out = G.output(cp)
        resumed = None
        with contextlib.suppress(AssertionError):
            resumed = H.wait_for(lambda: _serving(w, target), timeout=60, interval=1.0, what="a gateway on the release")
        gws = _gateways(host)
        failed = _failed_syncs(w)
        inputs = _sync_inputs_digest(w.checkout)
        diag = _diag(w, host, cp, before=before, resumed=resumed, gateways_after_update=gws,
                     failed_syncs=failed, inputs=inputs,
                     resume_log=_read(w.sb.hermes_home / "logs" / "gateway-update-resume.log")[-4000:])
        assert w.head() == target, f"premise: the release never committed:\n{diag}"
        assert DEPS_OWED in out, f"premise: the dependency sync did not fail after the commit:\n{diag}"
        assert cp.returncode == 0, f"A6: a dependency failure after the commit failed the update:\n{diag}"
        assert PAUSED in out, f"premise: the gateway was not paused:\n{diag}"
        assert any(int(n[0]) >= 1 and n[1:2] == [inputs] for _, n in failed), \
            f"the failed dependency step is not on record against the release's inputs:\n{diag}"
        assert resumed and int(resumed["pid"]) != gw_pid and len(gws) == 1, \
            f"a failed dependency sync left the paused gateway stopped (#145470):\n{diag}"
        assert PREVIOUS_DEPS in out and RESTARTED in out and out.index(PREVIOUS_DEPS) < out.index(RESTARTED), \
            f"the resume did not say, before restarting, that the gateway runs on the previous dependencies:\n{diag}"
        assert not [r for r in _record(w) if (r.get("token") or {}).get("resume_needed")], \
            f"the record still owes a gateway that is serving:\n{diag}"

        # The next launch syncs the owed dependencies; it keeps the resumed gateway, starts no twin.
        status = _ns_cli(host, w, "status", timeout=600)
        time.sleep(3.0)
        after = _serving(w, target)
        gws = _gateways(host)
        diag = _diag(w, host, None, resumed=resumed, after=after, gateways=gws, status=G.output(status)[-3000:],
                     failed_syncs=_failed_syncs(w),
                     gateway_log=_read(w.sb.hermes_home / "logs" / "gateway.log")[-6000:])
        assert after and int(after["pid"]) == int(resumed["pid"]) and len(gws) == 1, \
            f"the next launch did not keep exactly the resumed gateway:\n{diag}"
        assert not [r for r in _record(w) if (r.get("token") or {}).get("resume_needed")], \
            f"the next launch re-owes a gateway that is serving:\n{diag}"


def test_failed_move_restarts_exactly_the_paused_set_on_the_old_code(w):
    w.reset_clean()
    blocked = w.checkout / "website"
    assert blocked.is_dir(), "premise: website/ is tracked"
    target = w.publish("release: e2e hostile pause i", {"website/e2e-hostile-pause-i.txt": "release i\n"})

    def failing_update(host):
        blocked.chmod(0o555)
        try:
            return _ns_cli(host, w, "update", "--yes", "--branch", "main", timeout=UPDATE_TIMEOUT)
        finally:
            blocked.chmod(0o755)

    with _namespace(w) as host:
        before = _start_gateway(host, w, "i")
        old_sha, old_pid = w.head(), int(before["pid"])
        cp = failing_update(host)
        out = G.output(cp)
        receipt = w.receipt()
        after = None
        with contextlib.suppress(AssertionError):
            after = H.wait_for(lambda: _serving(w, old_sha), timeout=60, interval=1.0, what="a gateway on the old code")
        gws = _gateways(host)
        diag = _diag(w, host, cp, before=before, after=after, gateways=gws, receipt=receipt)
        assert w.head() == old_sha != target, f"premise: the move did not fail before the commit:\n{diag}"
        assert cp.returncode != 0, f"premise: the failed move reported success:\n{diag}"
        assert PAUSED in out, f"premise: nothing was paused before the move:\n{diag}"
        assert after and int(after["pid"]) != old_pid and len(gws) == 1, \
            f"not exactly one gateway restarted on the OLD code:\n{diag}"
        assert not [r for r in _record(w) if (r.get("token") or {}).get("resume_needed")], \
            f"the restarted set is still owed:\n{diag}"
        rc_with = cp.returncode
        host.kill(int(after["pid"]), signal.SIGTERM)
        H.wait_for(lambda: not _gateways(host), timeout=120, interval=0.5, what="the gateway to exit")
        (w.sb.hermes_home / "gateway.pid").unlink(missing_ok=True)
        ctrl = failing_update(host)
        ctrl_receipt = w.receipt()
        diag = _diag(w, host, ctrl, with_gateway_rc=rc_with, with_gateway_receipt=receipt)
        assert w.head() == old_sha, f"premise: the control run moved the checkout:\n{diag}"
        assert ctrl.returncode == rc_with, f"the paused set's restart changed the exit code:\n{diag}"
        assert ctrl_receipt.get("outcome") == receipt.get("outcome"), \
            f"the paused set's restart changed the receipt outcome:\n{diag}"
        assert PAUSED not in G.output(ctrl), f"the control run paused something:\n{diag}"
