"""What lets a pool host's loop past the agent start line here (free memory, no count of stubs), and the door a held card
is told is missing (t_e25aa78b)."""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_graph
from hermes_cli import kanban_loop_host as loop_host

from tests.hermes_cli.test_kanban_loop_host import _held_dispatch, _profile, _switch

pytestmark = pytest.mark.platforms("linux", "macos")

GIB = 2 ** 20                        # in KiB


@pytest.mark.parametrize("free, fits", [
    ((100 * GIB, 512 * GIB), True),
    ((int(25.9 * GIB), 512 * GIB), True),       # 25.65 GiB with one more stub: just over 5 % of 512
    ((int(25.7 * GIB), 512 * GIB), False),      # over it now, under it with one more stub
    ((0, 512 * GIB), False),
    (None, True),                               # unread memory holds nothing back
])
def test_a_stub_starts_while_this_host_has_memory_for_it(root, load1, monkeypatch, free, fits):
    """Owner order 2026-12-27 (t_e25aa78b): free memory decides here, never a count of stubs."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    monkeypatch.setattr(loop_host, "_free_memory", lambda: free)
    monkeypatch.setattr(kanban_db_graph, "running_host_loops", lambda conn: 5000)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
    assert spawned == ([(tid, True)] if fits else [])
    assert fits or res.placement_waits[tid].startswith("studio_load ")


def test_this_hosts_free_memory_is_read():
    available, total = loop_host._free_memory()
    assert 0 < available <= total


def test_the_missing_door_named_is_the_fallbacks_when_the_cards_provider_is_capped(root, load1, monkeypatch):
    """Prism c74222df1826: the wait asked about the capped primary, whose door is there, and still said studio_load."""
    from hermes_cli import kanban_provider_health as health
    _switch(root, monkeypatch, "ci-box", also="Also answers: 7002 (cpa) on none\n")
    _profile(root, config={"model": {"default": "y", "provider": "rig"},
                           "providers": {"rig": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7001/v1"},
                                         "spare": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7002/v1"}},
                           "fallback_providers": [{"provider": "spare", "model": "z"}]})
    monkeypatch.setattr(health, "configured_probes", lambda: {"rig": "http://probe.test/health"})
    monkeypatch.setattr(health, "_fetch", lambda url, cache, provider: {"eligible_count": 0} if "probe.test" in url else None)
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
    assert spawned == []
    assert res.placement_waits[tid] == ("no_loop_host (its provider spare has no door on any pool host: "
                                        "port 7002 answers on none of ci-box)")
