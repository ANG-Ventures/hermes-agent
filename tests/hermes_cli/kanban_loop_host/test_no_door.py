"""A card whose provider no pool host serves says so when it is made and in its wake (t_35983b11)."""
from __future__ import annotations

import json
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_host as loop_host

from tests.hermes_cli.test_agent_start_line import load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import _held_dispatch, _profile, _provider, _switch, _table
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401  (fixtures)

pytestmark = pytest.mark.platforms("linux", "macos")


@pytest.fixture
def root(request):
    """``home`` under a name this module does not import, as in ``test_kanban_loop_host``."""
    return request.getfixturevalue("home")


@pytest.fixture
def load1(request):
    return request.getfixturevalue("load")


def test_a_card_no_pool_host_can_serve_says_so_when_made_and_when_woken(root, load1, monkeypatch):
    """t_35983b11: ten Astra cards waited 30 to 60 minutes each on a hold that read as a load problem."""
    from hermes_cli import kanban as kanban_cli
    from hermes_cli import kanban_studio_load_wake as slw
    door = "its provider rig has no door on any pool host: port 7002 answers on none of ci-box"
    _switch(root, monkeypatch, "ci-box", also="Also answers: 7002 (cpa) on none\n")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))

    def made(body="do it"):
        with kb.connect_closing() as conn:
            tid = kb.create_task(conn, title=body, assignee="alpha", body=body)
            return loop_host.no_door(kb.get_task(conn, tid), kb.get_lane_model_override(conn, assignee="alpha"))

    assert door in kanban_cli.run_slash("--board default create first --assignee alpha --body 'do it'")
    from tools import kanban_tools
    told = json.loads(kanban_tools._handle_create({"title": "t", "assignee": "alpha", "body": "do", "board": "default", "unhomed": True}))
    assert door in told["placement"]
    with kb.connect_closing() as conn:
        held = kb.create_task(conn, title="h", assignee="alpha", body="do")
        kb._append_event(conn, held, "allocation_wait", {"code": "studio_load", "reason": "studio_load (x)"})
        assert slw.notify(conn, {held: "studio_load (x)"}, now=int(time.time()) + 1900) == [held]
        text = [e.payload["text"] for e in kb.list_events(conn, held) if e.kind == slw.WAKE_EVENT][0]
        assert slw.notify(conn, {held: "studio_load (x)"}, now=int(time.time()) + 9999,
                          routed=lambda task: (False, "studio")) == [held]
        bound = [e.payload["text"] for e in kb.list_events(conn, held) if e.kind == slw.WAKE_EVENT][1]
    assert f"would run on the Studio ({door})" in text and "another model for the card" in text
    assert "(the card is bound to the Studio)" in bound and "What moves it: first, " in bound
    admit = f"hermes kanban --board default admit {held} --host any"
    steps = ["`requires: none`", "`reach: studio`", f"edit {held} --body-file", admit, "the line clearing"]
    assert sorted(steps, key=bound.index) == steps      # t_e448fb9e: the rewrite is the first move, not the wait
    assert "another model" not in bound and "pool host" not in bound       # Prism 2cdb7360bbb1: neither moves this card
    assert made("x\nloop: studio") is None
    _table(root, "ci-box", also="Also answers: 7002 (cpa) on ci-box\n")
    assert made("do a third") is None
    (root / "state" / loop_host.DOORS_OFF_FILE).touch()
    assert made("do a fourth") == door
    _table(root, also="Also answers: 7002 (cpa) on none\n")
    assert made("do a fifth") is None                    # no green host: the table says nothing about doors
    _table(root, "ci-box")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"), env="")
    assert "no login that can be sent to any pool host" in made("do a sixth")


def test_a_provider_this_process_has_no_address_for_is_unreadable_never_port_1(root, load1, monkeypatch):
    """t_c448fc53: 45 cards were held for "port 1 answers on none of" nine hosts whose relays all answered."""
    _switch(root, monkeypatch, "ci-box")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:1/unrouted-rig"))
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, spawned = _held_dispatch(conn)
        code, stayed = loop_host.stays(conn, kb.get_task(conn, tid), "ci-box")
    assert spawned == [] and code == "no_door"
    assert res.placement_waits[tid] == ("no_loop_host (the door of its provider rig is unreadable: "
                                        "this process has no address for it)")
    assert "unreadable" in stayed and "port 1" not in stayed


@pytest.mark.parametrize("path", ["v1", "unrouted-rig"])
def test_a_reason_never_quotes_a_password_in_the_provider_url(root, load1, monkeypatch, path):
    """The reason goes to the model (``kanban_create``'s ``placement``) and into board events."""
    _switch(root, monkeypatch, "ci-box")
    _profile(root, config=_provider(key_env="RIG_KEY", base_url=f"http://relay:fixture-password@127.0.0.1:1/{path}"))
    load1[0] = 90.0
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="c", assignee="alpha", body="do it")
        res, _ = _held_dispatch(conn)
        code, stayed = loop_host.stays(conn, kb.get_task(conn, tid), "ci-box")
    assert code == "no_door" and "no_loop_host" in res.placement_waits[tid]
    assert "fixture-password" not in res.placement_waits[tid] + stayed
    # Only the plugin's own address means "no address": a configured port 1 is a port.
    assert ("unreadable" in stayed) == (path == "unrouted-rig")


def test_the_wake_judges_the_card_on_the_fallback_the_tick_chose(root, load1, monkeypatch):
    """Prism 2e4c7551f083: the card's own provider is capped and its fallback has a door on no pool host. The wake
    judged the card on its own route and named ``kanban admit --host any``, which admit then refused."""
    from hermes_cli import kanban_provider_health as health
    _switch(root, monkeypatch, "ci-box", "ace-ai")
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
        assert spawned == [] and res.placement_waits[tid].startswith("no_loop_host (its provider spare has no door ")
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at = created_at - 2400 WHERE task_id = ?", (tid,))
        _held_dispatch(conn)
        wake, = [e.payload["text"] for e in kb.list_events(conn, tid) if e.kind == "mechanical_wake"]
    assert "--host" not in wake and "so `kanban admit` does not help" in wake
    assert "its provider spare has no door on any pool host" in wake
