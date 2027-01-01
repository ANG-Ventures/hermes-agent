"""New worker cards start on the Duet twin of their model while promo credit is about to lapse (t_e57b78b9).

Real board, real dispatch tick and config loader; only the two doors' ``/health`` bodies are given.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from tests.hermes_cli.test_kanban_pool_ratelimit_gates import _events, _urls, home  # noqa: F401  (fixture)
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_duet_credit as duet
from hermes_cli import kanban_provider_health as health


@pytest.fixture
def doors(monkeypatch):
    """The duet lane's and the chat face's ``/health``, as read on 2026-12-31 plus the ``lapsing`` line."""
    bodies = {
        duet.LANE_HEALTH: {"ok": True, "refusing": None, "seatsUsable": 23, "switchOff": "2099-01-08T22:59:59-08:00",
                           "lapsing": {"h24": 1450.0, "h72": 3000.0, "unread": 0}},
        duet.CHAT_HEALTH: {"ok": True, "killed": False, "models": ["duet", "opus-t", "fable-t", "sonnet-t"]}}
    monkeypatch.setattr(health, "_fetch", lambda url, cache, provider: bodies.get(url))
    return SimpleNamespace(lane=bodies[duet.LANE_HEALTH], chat=bodies[duet.CHAT_HEALTH], bodies=bodies)


@pytest.fixture(autouse=True)
def slots(home):  # noqa: F811
    (home / "config").mkdir()
    (home / "config" / "model-slots.json").write_text(json.dumps({"slots": {
        "opus": "claude-opus-5-6", "fable": "claude-fable-5-2", "sonnet": "claude-sonnet-5-6", "sol": "gpt-6.2-sol"}}))


def _config(home, *, kanban=None, **duet_credit):
    (home / "config.yaml").write_text(json.dumps(
        {"kanban": {"pool_health_urls": _urls(), "flagship_profile_allowances": {"w": "a Fable profile, for a test"},
                    "duet_credit": {"enabled": True, **duet_credit}, **(kanban or {})}}))


def _worker(home, name="w", model="claude-alr/opus", provider="claude-alr", first="opus", **extra):
    path = home / "profiles" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.yaml").write_text(json.dumps({
        "model": {"provider": provider, "default": model},
        "fallback_providers": [{"provider": "claude-dtlr", "model": first}, {"provider": "cpa", "model": "sol"}], **extra}))


def _tick(conn):
    """One dispatcher tick -> {card: (model, provider) its worker was started with}."""
    seen = {}

    def spawn(task, workspace, **kwargs):
        seen[task.id] = (task.model_override, task.provider_override)
        return 424242
    kb.dispatch_once(conn, spawn_fn=spawn, max_spawn=50, max_in_progress=50)
    return seen


def _ask(conn, tid, assignee, host=None, lane=None):
    return duet.selection(conn, tid, assignee, host, lane=lane, cache={}, now=time.time(), banned=lambda *a: False)


def _provider(monkeypatch, name, url, keyless_door=True):
    """Answer for provider ``name`` in this test only. ``register_provider`` would put it in the process-wide registry
    and picker catalog, which cannot drop a row: test_provider_parity.py, next in the same worker, then fails."""
    import providers
    from providers.base import ProviderProfile
    real, fake = providers.get_provider_profile, ProviderProfile(name=name, base_url=url, keyless_door=keyless_door)
    monkeypatch.setattr(providers, "get_provider_profile", lambda asked: fake if asked == name else real(asked))


ON_ITS_OWN_ROUTE = (None, None)


@pytest.mark.parametrize("slot", ["opus", "fable", "sonnet"])
def test_an_unpinned_card_starts_on_the_twin_and_says_why(home, doors, slot):
    _config(home)
    _worker(home, model=f"claude-alr/{slot}", first=slot)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn) == {tid: (f"{slot}-t", "claude-duet")}
        assert _events(conn, tid, "dispatch_provider_fallback") == [{
            "from_provider": "claude-alr", "to_provider": "claude-duet", "to_model": f"{slot}-t", "reason": "duet_credit",
            "lapsing_24h_usd": 1450.0, "min_lapse_usd": 100.0, "on_duet": 1, "cap": 11}]
        card = kb.get_task(conn, tid)
        assert (card.model_override, card.provider_override) == ON_ITS_OWN_ROUTE     # never a pin on the card


@pytest.mark.parametrize("why, change", [
    ("less lapses than asked for", lambda d: d.lane["lapsing"].update(h24=99.99)),
    ("a lane too old to say what lapses", lambda d: d.lane.pop("lapsing")),
    ("the promo is over", lambda d: d.lane.update(switchOff="2026-01-08T22:59:59-08:00")),
    ("no end date", lambda d: d.lane.pop("switchOff")),
    ("the lane refuses", lambda d: d.lane.update(refusing="KILL_SWITCH")),
    ("no usable seat", lambda d: d.lane.update(seatsUsable=0)),
    ("the lane is down", lambda d: d.bodies.pop(duet.LANE_HEALTH)),
    ("the provider is killed", lambda d: d.chat.update(killed=True)),
    ("the provider is down", lambda d: d.bodies.pop(duet.CHAT_HEALTH)),
    ("the lane's figure is malformed", lambda d: d.lane.update(lapsing="unknown")),
    ("the provider's models are malformed", lambda d: d.chat.update(models=1)),
    ("the model is not served", lambda d: d.chat.update(models=["duet", "fable-t"])),
])
def test_the_card_starts_at_once_on_its_own_route_when(home, doors, why, change):
    _config(home)
    _worker(home)
    change(doors)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn) == {tid: ON_ITS_OWN_ROUTE}, why
        assert not _events(conn, tid, "dispatch_provider_fallback")


def test_the_switch_and_the_threshold_are_read_on_every_start(home, doors):
    _worker(home)
    with kb.connect_closing() as conn:
        for settings, moved in (({"enabled": False}, False), ({"min_lapse_usd": 2000}, False),
                                ({"min_lapse_usd": 0}, False), ({}, True)):
            _config(home, **settings)
            tid = kb.create_task(conn, title=str(settings), assignee="w")
            assert (_tick(conn)[tid] != ON_ITS_OWN_ROUTE) is moved, settings


def test_off_without_config(home, doors):
    (home / "config.yaml").write_text(json.dumps({"kanban": {"pool_health_urls": _urls()}}))
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn) == {tid: ON_ITS_OWN_ROUTE}


def test_a_pinned_card_is_untouched(home, doors):
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w", model_override="opus", provider_override="claude-alr")
        assert _tick(conn) == {tid: ("opus", "claude-alr")}


def test_a_lane_override_is_untouched(home, doors):
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        lane = SimpleNamespace(model="opus", provider="claude-dtlr")
        assert _ask(conn, tid, "w", lane=lane) is None
        assert _ask(conn, tid, "w") is not None


def test_excluded_cards(home, doors):
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        opted_out = kb.create_task(conn, title="a", assignee="w", body="Build it.\nno-duet: needs Bash")
        image = kb.create_task(conn, title="b", assignee="w")
        untyped = kb.create_task(conn, title="d", assignee="w")
        kb.add_attachment(conn, image, filename="shot", stored_path="/x/shot", content_type="image/png")
        kb.add_attachment(conn, untyped, filename="s.PNG", stored_path="/x/s.PNG")
        brain = kb.create_task(conn, title="c", assignee="w")
        conn.execute("UPDATE tasks SET brain = 'clrf' WHERE id = ?", (brain,))
        conn.commit()
        assert _tick(conn) == dict.fromkeys((opted_out, image, untyped, brain), ON_ITS_OWN_ROUTE)


@pytest.mark.parametrize("profile", [
    {"foreign_lane": {"harness": "claude"}},                    # Claude Code is its brain
    {"provider": "claude-alx-3"},                               # one seat by name
    {"provider": "cpa", "model": "cpa/sol"},                    # no twin
    {"model": "claude-alr/claude-opus-4-1"},                    # not the version Duet serves
    {"model": "claude-alr/fable"},                              # its first fallback is another model
    {"model": "opus", "model_aliases": {"opus": {"model": "claude-sonnet-5-6", "provider": "claude-alr"}}},     # runs Sonnet
    {"model": "opus", "model_aliases": {"opus": {"model": "claude-opus-5-6", "provider": "cpa"}}},      # runs elsewhere
])
def test_excluded_profiles(home, doors, profile):
    _config(home)
    _worker(home, "plain", model="claude-alr/claude-opus-5-6")      # the slot's current id is the slot
    _worker(home, "other", **profile)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="plain")
        assert _ask(conn, tid, "plain") is not None
        assert _ask(conn, tid, "other") is None


def test_an_alias_is_read_as_the_model_it_runs(home, doors):
    _config(home)
    _worker(home, model="mine", model_aliases={"mine": {"model": "claude-opus-5-6", "provider": "claude-alr"}})
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn) == {tid: ("opus-t", "claude-duet")}


@pytest.mark.parametrize("grants, route", [({}, ON_ITS_OWN_ROUTE), ({"w": "granted"}, ("opus-t", "claude-duet"))])
def test_a_banned_twin_starts_only_under_the_profiles_grant(home, doors, grants, route):
    """The gate judged ``opus``; the ban names ``opus-t``."""
    _config(home, kanban={"banned_worker_model_substrings": ["opus-t"], "flagship_profile_allowances": grants})
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn) == {tid: route}


def test_an_unreadable_config_is_off(home, doors, monkeypatch):
    from hermes_cli import config
    from hermes_cli.config_backend import ConfigBackendUnavailable

    def down():
        raise ConfigBackendUnavailable("down")
    monkeypatch.setattr(config, "load_config_readonly", down)
    assert duet._settings() is None


def test_no_more_cards_than_the_lapse_needs(home, doors):
    """$250 at $100 a card is two at once, over two ticks; a finished one makes room."""
    _config(home)
    _worker(home)
    doors.lane["lapsing"]["h24"] = 250.0
    with kb.connect_closing() as conn:
        for n in range(3):
            kb.create_task(conn, title=f"card {n}", assignee="w")
        first = _tick(conn)
        assert sorted(route[1] or "" for route in first.values()) == ["", "claude-duet", "claude-duet"]
        late = kb.create_task(conn, title="late", assignee="w")
        assert _tick(conn) == {late: ON_ITS_OWN_ROUTE}
        done = next(t for t, route in first.items() if route[1])
        assert kb.complete_task(conn, done, summary="done")
        after = kb.create_task(conn, title="after", assignee="w")
        assert _tick(conn)[after] == ("opus-t", "claude-duet")


def test_half_the_seats_stay_with_the_reviewer():
    lane = {"ok": True, "refusing": None, "seatsUsable": 10, "switchOff": "2099-01-08T22:59:59-08:00",
            "lapsing": {"h24": 1450.0}}
    chat = {"ok": True, "killed": False, "models": []}
    assert duet.credit(lane, chat, 100, 0).cap == 5
    assert duet.credit(dict(lane, seatsUsable=26), chat, 100, 0).cap == 13
    assert duet.credit(dict(lane, seatsUsable=40), chat, 100, 0).cap == 14
    assert duet.credit(dict(lane, lapsing={"h24": 60.0}), chat, 50, 0).cap == 1


def test_a_card_whose_duet_run_failed_is_retried_on_its_own_route(home, doors):
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert _tick(conn)[tid][1] == "claude-duet"
        assert kb.reclaim_task(conn, tid, reason="test: the run died")
        assert _tick(conn) == {tid: ON_ITS_OWN_ROUTE}


def test_a_start_held_at_the_door_does_not_use_up_the_move(home, doors):
    """t_934ff55f: no worker started, so the next start may still move, and the held one takes no place under the cap.
    The run that then starts and dies does use it up."""
    from hermes_cli.kanban_priority_door import DoorHeld

    def held(task, workspace, **kwargs):
        raise DoorHeld("capacity")
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        for _ in range(2):
            kb.dispatch_once(conn, spawn_fn=held, max_spawn=50, max_in_progress=50)
        assert [(r.outcome, r.worker_pid) for r in kb.list_runs(conn, tid)] == [("door_held", None)] * 2
        assert _tick(conn) == {tid: ("opus-t", "claude-duet")}
        assert [e["on_duet"] for e in _events(conn, tid, "dispatch_provider_fallback")] == [1, 1, 1]
        assert kb.reclaim_task(conn, tid, reason="test: the run died")
        assert _tick(conn) == {tid: ON_ITS_OWN_ROUTE}


def test_a_held_row_that_has_a_worker_counts_as_a_run(home, doors):
    _config(home)
    _worker(home)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        _tick(conn)
        assert kb.reclaim_task(conn, tid, reason="test: the run died")
        conn.execute("UPDATE task_runs SET outcome = 'door_held', worker_pid = 424242 WHERE task_id = ?", (tid,))
        conn.commit()
        assert _ask(conn, tid, "w") is None


@pytest.mark.parametrize("served, moves", [(True, True), (False, False)])
def test_a_host_that_cannot_run_the_duet_loop_keeps_the_card_on_its_route(home, doors, monkeypatch, served, moves):
    """Else the loop would leave the pool host the card was placed on."""
    from hermes_cli import kanban_loop_host
    _config(home)
    _worker(home)
    monkeypatch.setattr(kanban_loop_host, "loops_on_host",
                        lambda conn, task, host: served or task.provider_override != "claude-duet")
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        got = _ask(conn, tid, "w", host=SimpleNamespace(name="gpu-box"))
        assert (got is not None) is moves


@pytest.mark.parametrize("host, moves", [("ace-ai", True), ("gpu-box", False), ("msa2-1", False)])
def test_the_readiness_table_says_which_hosts_take_a_duet_start(request, doors, monkeypatch, caplog, host, moves):
    """t_081f71eb: every green host has the profile's own door, only some have Duet's. Nothing is stubbed between the
    table and the choice; a host without the door leaves the card on its route and the log says so."""
    from hermes_cli import kanban_loop_host, kanban_loop_stub
    root, commit = request.getfixturevalue("home"), "a" * 40
    monkeypatch.setattr(kanban_loop_stub, "runtime_commit", lambda: commit)
    _config(root, kanban={"worker_loop_default": "host"})
    _worker(root, providers={"claude-alr": {"base_url": "http://127.0.0.1:18818/v1", "key_env": "RIG_KEY"}})
    (root / "profiles" / "w" / ".env").write_text("RIG_KEY=sk-rig...cdef\n")
    _provider(monkeypatch, duet.PROVIDER, "http://127.0.0.1:18824/v1")
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / kanban_loop_host.READINESS_FILE).write_text(
        f"Dispatcher commit: {commit}\nRelay door asked: 18818 (daedalus)\nAlso answers: 18824 (duet) on ace-ai\n\n"
        "Green in every column: ace-ai, gpu-box, msa2-1 (3 of 3)\n")
    placed = SimpleNamespace(name=host)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="w")
        assert kanban_loop_host.stays(conn, kb.get_task(conn, tid), placed) is None     # its own route loops there
        with caplog.at_level("INFO", logger=duet.__name__):
            got = _ask(conn, tid, "w", host=placed)
    assert (got and got[0]) == (("opus-t", duet.PROVIDER) if moves else None)
    assert (f"{tid} stays on claude-alr, {host} cannot run a Duet loop" in caplog.text) is not moves


@pytest.mark.parametrize("keyless", [True, False])
def test_a_keyless_door_needs_no_login_sent_to_a_pool_host(home, monkeypatch, keyless):
    """claude-duet's key is a placeholder its plugin sets where it loads: without this no pool host could run its loop."""
    from hermes_cli.kanban_loop_stub import login_url
    door = "http://127.0.0.1:18824/v1"
    _worker(home, providers={"keyless-door-test": {"base_url": door}})      # not keyless: resolved, and no key found
    _provider(monkeypatch, "keyless-door-test", door, keyless)
    task = SimpleNamespace(id="t_1", assignee="w", model_override="opus-t", provider_override="keyless-door-test")
    assert login_url(task) == (door if keyless else None)
