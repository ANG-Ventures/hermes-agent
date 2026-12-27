"""A review the agent start line would hold reserves no start (t_15b94012; Prism 9c026db20eb8 and 7112b15fc770).

While this host's start line holds, a review whose loop would run here waits ``studio_load``. It used to keep the
tick's start all the same, so with the allowance used a ready card whose loop runs on a pool host waited behind it.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_continuation as kcont
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

from tests.hermes_cli.test_agent_start_line import load  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_loop_host import _profile, _provider, _switch
from tests.hermes_cli.test_kanban_pause_hold import _manifest, _no_real_spawn, _plan, _set, home  # noqa: F401  (fixtures)

pytestmark = pytest.mark.platforms("linux", "macos")

HOSTED = "do it\nloop: host\n"


@pytest.fixture
def board(request, monkeypatch):
    """``home`` and ``load``, under names this module does not import; no ssh to a pool host; origins are enforced."""
    root, load1 = request.getfixturevalue("home"), request.getfixturevalue("load")
    monkeypatch.setattr(kb._kwh, "prepare_remote_workspace", lambda host, workspace, **kw: None)
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"continuation": "enforce"}})
    return root, load1


def _one_start(conn, review, card):
    """One tick that may start one card: ([(which, the pool host it was placed on, its loop runs there)], waits)."""
    spawned = []

    def spawn(task, workspace, *, board=None, placement=None):
        spawned.append(("review" if task.id == review else "card", placement.name if placement else "here",
                        placement is not None and kbd._book_host_loop(task, board, placement)))
        return 4242

    plan = _plan()
    plan.default_remote = True
    res = kbd.dispatch_once(conn, spawn_fn=spawn, spillover=plan, reconcile_orphans=False, max_spawn=1)
    return spawned, {("review" if tid == review else "card" if tid == card else tid): why
                     for tid, why in res.placement_waits.items()}


def _review_and_card(conn, monkeypatch, root, bound, body=HOSTED, origin="ci-box"):
    review = kb.create_task(conn, title="r", assignee="alpha", body=body, priority=9)       # it outranks the card
    _set(conn, review, status="review", **({"origin_host": origin} if bound else {}))
    monkeypatch.setattr(kcont, "origin_route", lambda conn, row, pool, **kw: (
        ("origin", "ci-box") if bound and row["id"] == review else None))
    if bound == "resume pin":
        _manifest(root, "resumed", [{"lane": "kanban", "id": review, "resume": {"new_run_id": None}}])
    return review, kb.create_task(conn, title="h", assignee="alpha", body=HOSTED)


@pytest.mark.parametrize("bound", ["origin", "resume pin", ""])
@pytest.mark.parametrize("why_here", ["its line says loop: studio", "its host lacks the provider's door"])
def test_a_review_the_start_line_holds_keeps_no_start_from_a_card_that_can_begin(board, monkeypatch, bound, why_here):
    root, load1 = board
    if why_here == "its line says loop: studio":
        _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio")
    else:
        _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio", also="Also answers: 7002 (cpa) on ace-ai\n")
        _profile(root, config=_provider(key_env="RIG_KEY", base_url="http://127.0.0.1:7002/v1"))
    with kb.connect_closing() as conn:
        review, card = _review_and_card(conn, monkeypatch, root, bound,
                                        "review it\nloop: studio\n" if why_here == "its line says loop: studio" else HOSTED)
        load1[0] = 90.0
        spawned, waits = _one_start(conn, review, card)
        assert [(which, stub) for which, _host, stub in spawned] == [("card", True)], waits
        assert waits["review"].startswith("studio_load ")


@pytest.mark.parametrize("bound", ["origin", ""])
def test_with_the_line_open_the_review_starts_first_as_before(board, monkeypatch, bound):
    root, _load1 = board
    _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio")
    with kb.connect_closing() as conn:
        review, card = _review_and_card(conn, monkeypatch, root, bound, "review it\nloop: studio\n")
        spawned, waits = _one_start(conn, review, card)
        assert [(which, stub) for which, _host, stub in spawned] == [("review", False)] and waits["card"] == "total:max_spawn"


def test_a_review_whose_loop_runs_on_its_host_keeps_its_start_while_the_line_holds(board, monkeypatch):
    root, load1 = board
    _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio")
    with kb.connect_closing() as conn:
        review, card = _review_and_card(conn, monkeypatch, root, "origin")
        load1[0] = 90.0
        spawned, waits = _one_start(conn, review, card)
        assert spawned == [("review", "ci-box", True)] and waits["card"] == "total:max_spawn", waits


def test_a_resume_pin_written_in_another_case_is_asked_of_the_registered_host(board, monkeypatch):
    """Prism 12d2c552e23b: the launch admits the pin without case; asked of ``CI-BOX``, no host ran the loop."""
    root, load1 = board
    _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio")
    with kb.connect_closing() as conn:
        review, card = _review_and_card(conn, monkeypatch, root, "resume pin", origin="CI-BOX")
        load1[0] = 90.0
        spawned, waits = _one_start(conn, review, card)
        assert spawned == [("review", "ci-box", True)] and waits["card"] == "total:max_spawn", waits


def test_a_review_whose_fallback_route_loops_on_its_host_is_left_to_the_launch(board, monkeypatch):
    """Prism 7a205ef5dd6e: its own provider is capped and has no door on the host; the rung the launch gives it has."""
    from hermes_cli import kanban_provider_health as health
    root, load1 = board
    _switch(root, monkeypatch, "ci-box", "ace-ai", default="studio")
    _profile(root, config={
        "model": {"default": "y", "provider": "rig"}, "fallback_providers": [{"provider": "spare", "model": "z"}],
        "providers": {"rig": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7002/v1"},
                      "spare": {"key_env": "RIG_KEY", "base_url": "http://127.0.0.1:7001/v1"}}})
    monkeypatch.setattr(health, "configured_probes", lambda: {"rig": "http://probe.test/health"})
    monkeypatch.setattr(health, "_fetch", lambda url, cache, provider: {"eligible_count": 0} if "probe.test" in url else None)
    with kb.connect_closing() as conn:
        review, card = _review_and_card(conn, monkeypatch, root, "origin")
        load1[0] = 90.0
        spawned, waits = _one_start(conn, review, card)
        assert spawned == [("review", "ci-box", True)] and waits["card"] == "total:max_spawn", waits
