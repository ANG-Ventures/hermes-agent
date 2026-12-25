"""``hermes update`` and running gateways: an updater killed around the pause, and the launch that heals it (cells and contract: ``_hostile_pause``)."""

from __future__ import annotations

import contextlib
import signal
import time
from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _helpers as H
from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_pause import (
    DEPS_STARTED,
    SLOW_DEPS,
    _diag,
    _gateways,
    _identify,
    _kill_born_after,
    _namespace,
    _ns_cli,
    _publish_release,
    _publish_slow_deps_release,
    _read,
    _record,
    _ref_head,
    _serving,
    _start_gateway,
    pytestmark,
)
from tests.e2e.core.upgrade.git._hostile_post import installed


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.LEAN_DROPS) as world:
        yield world


def test_sigkill_mid_stop_next_launch_restores_exactly_the_set(w):
    w.reset_clean()
    with _namespace(w) as host:
        before = _start_gateway(host, w, "e")
        gw_pid, sha = int(before["pid"]), w.head()
        _publish_release(w, "e")
        procs0 = {p["pid"] for p in host.procs()}
        host.kill(gw_pid, signal.SIGSTOP)  # the socket pause request queues; the updater waits on it
        killed: list[int] = []
        try:
            upd = host.spawn([w.sb.hermes, "update", "--yes", "--branch", "main"], log=w.sb.root / "update-e.log")

            def _request_on_disk():
                # The pause records its request before sending it (no planned-stop marker on the drain path).
                if not host.alive(upd):
                    raise AssertionError("premise: the update exited before its stop request:\n"
                                         + _read(w.sb.root / "update-e.log")[-6000:])
                return any(str(gw_pid) in ((r.get("token") or {}).get("stop_sent") or []) for r in _record(w))

            try:
                H.wait_for(_request_on_disk, timeout=900, interval=0.2, what="the updater's recorded stop request")
            except AssertionError as exc:
                raise AssertionError(f"{exc}\nrecord: {_record(w)}\nupdate log:\n"
                                     + _read(w.sb.root / "update-e.log")[-6000:]) from None
            time.sleep(1.0)  # inside the socket call now (its timeout is seconds, the drain minutes)
            rec_at_kill = _record(w)
            killed = _kill_born_after(host, procs0, keep={gw_pid})
        finally:
            with contextlib.suppress(AssertionError):  # a gateway already gone must not mask the real failure
                host.kill(gw_pid, signal.SIGCONT)
        head_at_kill = w.head()
        # The queued request may still drain it: let that settle before the next launch judges.
        with contextlib.suppress(AssertionError):
            H.wait_for(lambda: not host.alive(gw_pid), timeout=120, interval=1.0, what="the old gateway to drain")
        status = _ns_cli(host, w, "status", timeout=600)
        served = None
        with contextlib.suppress(AssertionError):
            served = H.wait_for(lambda: _identify(w), timeout=120, interval=1.0, what="a serving gateway")
        time.sleep(3.0)
        gws = _gateways(host)
        diag = _diag(w, host, None, killed=killed, record_at_kill=rec_at_kill, head_at_kill=head_at_kill,
                     served=served, gateways=gws, status=G.output(status)[-3000:],
                     update_log=_read(w.sb.root / "update-e.log")[-5000:])
        assert killed, f"premise: nothing was killed:\n{diag}"
        assert rec_at_kill and any((r.get("token") or {}).get("unmapped") for r in rec_at_kill), \
            f"premise: no durable record named the gateway before its stop request:\n{diag}"
        assert head_at_kill == sha, f"premise: the checkout moved before the kill:\n{diag}"
        assert served, f"the next launch left NO gateway serving (lost):\n{diag}"
        assert len(gws) == 1, f"expected exactly one gateway after recovery, found {len(gws)}:\n{diag}"


def test_sigkill_after_commit_before_restart_next_launch_restarts_on_new_code(w):
    w.reset_clean()
    started, toggle = w.sb.home / DEPS_STARTED, w.sb.home / SLOW_DEPS
    with _namespace(w) as host:
        before = _start_gateway(host, w, "f")
        gw_pid = int(before["pid"])
        target = _publish_slow_deps_release(w, "f")
        procs0 = {p["pid"] for p in host.procs()}
        toggle.write_text("on\n", encoding="utf-8")
        killed: list[int] = []
        try:
            upd = host.spawn([w.sb.hermes, "update", "--yes", "--branch", "main"], log=w.sb.root / "update-f.log")

            def _held_after_commit():
                if not host.alive(upd):
                    raise AssertionError("premise: the update exited before the slow dependency sync:\n"
                                         + _read(w.sb.root / "update-f.log")[-6000:])
                return started.is_file() and _ref_head(w) == target

            H.wait_for(_held_after_commit, timeout=1200, interval=0.5, what="the committed update in its deps sync")
            gw_alive_at_kill = host.alive(gw_pid)
            rec_at_kill = _record(w)
            killed = _kill_born_after(host, procs0, keep={gw_pid})
        finally:
            toggle.unlink(missing_ok=True)
            started.unlink(missing_ok=True)
        status = _ns_cli(host, w, "status", timeout=900)
        served = None
        with contextlib.suppress(AssertionError):
            served = H.wait_for(lambda: _serving(w, target), timeout=180, interval=1.0, what="a gateway on the release")
        time.sleep(3.0)
        gws = _gateways(host)
        diag = _diag(w, host, None, killed=killed, gw_alive_at_kill=gw_alive_at_kill, record_at_kill=rec_at_kill,
                     served=served, gateways=gws, status=G.output(status)[-3000:],
                     update_log=_read(w.sb.root / "update-f.log")[-5000:])
        assert killed and w.head() == target, f"premise: the kill did not land after the commit:\n{diag}"
        assert not gw_alive_at_kill, f"the gateway still ran old code while HEAD named the release:\n{diag}"
        assert served, f"the next launch did not restart the paused gateway on the release:\n{diag}"
        assert int(served["pid"]) != gw_pid and len(gws) == 1, f"lost or duplicated gateway:\n{diag}"
