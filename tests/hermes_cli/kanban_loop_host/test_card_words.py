"""A word in a card's text takes no pool host away from it, and a card with no host says which line did (t_f1b1a9c8).

2026-12-28, t_20725b6c: the body named ``launchctl``. ``studio_launchd`` is on one pool host, a MacBook that runs no
worker loops. It was away at the first start, so the card ran on ci-box; it answered when the card came back from
review, became the card's only host, and the card waited 36 minutes with every other host "not a host this card can use".
"""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_worker_pool as kwp

from tests.hermes_cli.test_kanban_loop_host import _held_dispatch, _hosts, _switch
from tests.hermes_cli.test_kanban_pause_hold import _host

pytestmark = pytest.mark.platforms("linux", "macos")

BODY = "Done when: tests for the helper with a fake launchctl.\n"


def _plan(*, mac_answers=True, **config):
    """ci-box and ace-ai run loops; mac-1 has launchd and does not."""
    hosts = [_host("ci-box"), _host("ace-ai"), _host("mac-1")]
    cfg = kwp.PoolConfig(hosts=tuple(h.name for h in hosts), profiles=("alpha",), pool_hosts=tuple(hosts),
                         caps={"mac-1": frozenset({"studio_launchd"})}, **config)
    plan = kwp.plan(hosts, {}, probe=lambda h: (1.0, 16) if mac_answers or h.name != "mac-1" else None, config=cfg)
    plan.band, plan.spill_reason = "admitting", None
    return plan


@pytest.fixture
def held(root, load1, monkeypatch):
    """The switch on, two green hosts, and this host's start line held."""
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    load1[0] = 90.0
    return root


def test_a_sent_back_card_starts_on_a_pool_host_again_when_the_host_its_text_names_is_back(held):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body=BODY)
        assert _held_dispatch(conn, _plan(mac_answers=False))[1] == [(tid, True)]
        assert kb.request_review(conn, tid, summary="PR open", reviewer="human")
        assert kb.request_sendback(conn, tid, payload={"source": "prism", "reason": "r", "summary": "s"}) == (True, "requeued")
        res, spawned = _held_dispatch(conn, _plan())
    assert res.placement_waits.get(tid) is None and spawned == [(tid, True)]
    assert len(_hosts(tid)) == 2 and "mac-1" not in _hosts(tid)


def test_a_card_its_reach_line_leaves_no_loop_host_says_so_for_each_host(held):
    """t_20b71f34, 2026-12-27: ``reach: studio``, 46 minutes with the same words."""
    reach = {"ci-box": {"studio": 255}, "ace-ai": {}, "mac-1": {"studio": 0}}
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it\nreach: studio\n")
        res, spawned = _held_dispatch(conn, _plan(reach=reach, reach_aliases=("studio",)))
    no_route = "no proven ssh route to studio (the card's `reach:` line)"
    assert spawned == [] and res.placement_waits[tid] == (
        f"no_loop_host (ace-ai: {no_route}; ci-box: {no_route}; "
        "mac-1: the card can use it, but it is not ready for worker loops)")


def test_with_the_old_narrowing_back_the_wait_names_the_word_and_what_it_asks_for(held):
    (held / "config.yaml").write_text(
        "kanban:\n  worker_loop_default: host\n  placement:\n    prose_pins_advisory: false\n", encoding="utf-8")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body=BODY)
        res, spawned = _held_dispatch(conn, _plan())
    assert spawned == []
    assert "ci-box: lacks studio_launchd (the card's text says \"launchctl\")" in res.placement_waits[tid]
