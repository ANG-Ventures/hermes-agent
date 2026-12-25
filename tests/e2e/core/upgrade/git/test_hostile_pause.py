"""``hermes update`` and running gateways: a real release, with the web UI build after the restart (cells and contract: ``_hostile_pause``)."""

from __future__ import annotations

import re
from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _helpers as H
from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_pause import (
    PAUSED,
    RESTARTED,
    UPDATE_TIMEOUT,
    _Timeline,
    _diag,
    _gateways,
    _namespace,
    _ns_cli,
    _publish_release,
    _record,
    _serving,
    _start_gateway,
    pytestmark,
)
from tests.e2e.core.upgrade.git._hostile_post import installed


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.UNREAD_DIRS) as world:
        yield world


def test_real_release_pauses_before_the_move_and_restarts_after_deps(w):
    w.reset_clean()
    with _namespace(w) as host:
        # A second profile: the one multiplexing gateway serves both and is paused/restarted once.
        prof = _ns_cli(host, w, "profile", "create", "p2probe-a", "--no-alias")
        assert prof.returncode == 0 or "already exists" in G.output(prof), f"premise: {G.output(prof)[-2000:]}"
        before = _start_gateway(host, w, "a")
        old_sha, old_pid = w.head(), int(before["pid"])
        target = _publish_release(w, "a")
        with _Timeline(host, w, old_pid) as tl:
            cp = _ns_cli(host, w, "update", "--yes", "--branch", "main", timeout=UPDATE_TIMEOUT)
        out = G.output(cp)
        after = H.wait_for(lambda: _serving(w, target), timeout=60, interval=1.0, what="a gateway on the release") \
            if cp.returncode == 0 else None
        gws = _gateways(host)
        diag = _diag(w, host, cp, timeline="\n" + tl.text(), before=before, after=after, gateways=gws)

        assert cp.returncode == 0 and w.head() == target, f"premise: the update did not land:\n{diag}"
        gone, moved = tl.first(lambda alive, _h: not alive), tl.first(lambda _a, head: head == target)
        assert gone is not None and moved is not None, f"timeline missed the stop or the move:\n{diag}"
        assert tl.first(lambda alive, head: alive and head == target) is None, \
            f"the OLD gateway process was alive while HEAD named the release:\n{diag}"
        assert gone < moved, f"the gateway stopped only after the checkout moved:\n{diag}"
        assert PAUSED in out and RESTARTED in out, f"the pause/restart lines are missing:\n{diag}"
        assert out.index(PAUSED) < out.index(RESTARTED), f"restart printed before the pause:\n{diag}"
        built = [m.start() for m in re.finditer(r"web UI|Building", out)]
        assert built, f"premise: the update built no web UI:\n{diag}"
        assert out.index(RESTARTED) < built[0], \
            f"the paused gateway was restarted only after the product builds:\n{diag}"
        assert after and int(after["pid"]) != old_pid, f"no NEW gateway process serves {target[:12]}:\n{diag}"
        assert len(gws) == 1, f"expected exactly one gateway process, found {len(gws)}:\n{diag}"
        paused_line = next(line for line in out.splitlines() if PAUSED in line)
        assert paused_line.count("gateway PID") == 1, f"the multiplexer was paused more than once:\n{diag}"
        assert not [r for r in _record(w) if (r.get("token") or {}).get("resume_needed")], \
            f"a discharged pause left an owed record:\n{diag}"
        assert old_sha != target
