"""``hermes update`` and running gateways: updates that must not stop the gateway (cells and contract: ``_hostile_pause``)."""

from __future__ import annotations

from typing import Iterator

import pytest

from tests.e2e.core.upgrade import _install_helpers as I
from tests.e2e.core.upgrade.git import _git_world as G
from tests.e2e.core.upgrade.git._hostile_pause import (
    PAUSED,
    UPDATE_TIMEOUT,
    _Timeline,
    _diag,
    _identify,
    _namespace,
    _ns_cli,
    _publish_release,
    _start_gateway,
    pytestmark,
)
from tests.e2e.core.upgrade.git._hostile_post import installed


@pytest.fixture(scope="module")
def w() -> Iterator[G.World]:
    with installed(I.LEAN_DROPS) as world:
        yield world


def test_noop_update_stops_nothing(w):
    w.reset_clean()
    with _namespace(w) as host:
        before = _start_gateway(host, w, "b")
        cp = _ns_cli(host, w, "update", "--yes", "--branch", "main", timeout=UPDATE_TIMEOUT)
        ident = _identify(w)
        diag = _diag(w, host, cp, before=before, after=ident)
        assert cp.returncode == 0, f"the no-op update failed:\n{diag}"
        assert PAUSED not in G.output(cp), f"an already-current update paused the gateways:\n{diag}"
        assert ident and ident.get("pid") == before.get("pid"), f"the gateway process changed:\n{diag}"


def test_failed_fetch_stops_nothing(w):
    w.reset_clean()
    url = w.config("remote.origin.url")
    with _namespace(w) as host:
        before = _start_gateway(host, w, "c")
        _publish_release(w, "c")
        w.git("remote", "set-url", "origin", "http://127.0.0.1:9/unreachable.git")
        try:
            cp = _ns_cli(host, w, "update", "--yes", "--branch", "main", timeout=UPDATE_TIMEOUT)
        finally:
            w.git("remote", "set-url", "origin", url)
        ident = _identify(w)
        diag = _diag(w, host, cp, before=before, after=ident)
        assert cp.returncode != 0, f"premise: the update with an unreachable origin succeeded:\n{diag}"
        assert PAUSED not in G.output(cp), f"a fetch failure paused the gateways:\n{diag}"
        assert ident and ident.get("pid") == before.get("pid"), f"the gateway process changed:\n{diag}"


def test_no_gateway_restart_stops_nothing_before_the_move(w):
    w.reset_clean()
    with _namespace(w) as host:
        before = _start_gateway(host, w, "d")
        target = _publish_release(w, "d")
        with _Timeline(host, w, int(before["pid"])) as tl:
            cp = _ns_cli(host, w, "update", "--yes", "--branch", "main", "--no-gateway-restart",
                         timeout=UPDATE_TIMEOUT)
        diag = _diag(w, host, cp, timeline="\n" + tl.text(), before=before, after=_identify(w))
        assert cp.returncode == 0 and w.head() == target, f"premise: the update did not land:\n{diag}"
        assert PAUSED not in G.output(cp), f"--no-gateway-restart paused the gateways:\n{diag}"
        assert tl.first(lambda alive, _h: not alive) is None, f"--no-gateway-restart stopped the gateway:\n{diag}"
