"""A worker start while the assignee's config backend is down (``ConfigBackendUnavailable``, a ``SystemExit``).

The card stays queued or starts on its recorded route. It never starts on a flagship nobody granted, is never
charged a failure, and the tick goes on. ``test_kanban_worker_model_preflight.py`` covers the spawn's own read;
here the gates before it lose the backend.
"""
import io
import json
import time
from pathlib import Path

import pytest

from hermes_cli import config_backend, model_policy
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.config_backend import ConfigBackendUnavailable

FLAGSHIP = "gpt-6-astra-900k"
READS = {"read_user_doc", "read_user_doc_readonly", "read_user_layer", "version", "probe_readable", "locked"}


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    (home / "config.yaml").write_text(json.dumps({"kanban": {"provider_health_probes": {
        "lanepool": "http://localhost/lanepool"}}}), encoding="utf-8")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b'{"eligible_count":0}'))
    with kb.connect_closing() as conn:
        yield conn


@pytest.fixture
def profile(tmp_path, board):
    home = tmp_path / ".hermes" / "profiles" / "a"
    home.mkdir(parents=True)

    def write(**config):
        (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
        return home
    return write


def _plane(monkeypatch, home):
    """Fail every config read of ``home`` until the returned dict's ``down`` is cleared."""
    backend, state = config_backend.get_config_backend(), {"down": True}

    class Plane:
        def __getattr__(self, name):
            def read(where, *args, **kwargs):
                if state["down"] and Path(where) == home:
                    raise ConfigBackendUnavailable("config plane unreachable")
                return getattr(backend, name)(where, *args, **kwargs)
            return read if name in READS else getattr(backend, name)

    monkeypatch.setattr(config_backend, "get_config_backend", Plane)
    return state


def _card(conn, lane, **pin):
    # A card minted before its profile (or the profile's aliases) became a flagship route.
    tid = kb.create_task(conn, title="outage", assignee="a")
    conn.execute("UPDATE tasks SET status = ?, model_override = ?, provider_override = ? WHERE id = ?",
                 (lane, pin.get("model"), pin.get("provider"), tid))
    conn.commit()
    return tid


def _tick(conn):
    started = []

    def spawn(task, workspace, **kwargs):
        started.append((task.id, task.model_override, task.provider_override))
        return 777777
    return kbd.dispatch_once(conn, spawn_fn=spawn), started


def _assert_queued(conn, tid, lane, started):
    task = kb.get_task(conn, tid)
    assert started == []
    assert (task.status, task.consecutive_failures) == (lane, 0)


@pytest.mark.parametrize("lane", ["ready", "review"])
@pytest.mark.parametrize("config, pin", [
    ({"model": {"provider": "openai-codex", "default": FLAGSHIP}}, {}),
    ({"model": {"provider": "openai-codex", "default": "gpt-5.5"}, "model_aliases": {
        "small": {"model": FLAGSHIP, "provider": "openai-codex"}}}, {"model": "small"}),
], ids=["flagship-default", "pin-aliased-to-a-flagship"])
def test_a_backend_back_before_the_spawn_does_not_start_an_unjudged_flagship(
        board, profile, monkeypatch, lane, config, pin):
    """Down at the flagship gate, up at the spawn: nobody judged the route, so the card waits a tick."""
    home = profile(model={"provider": "openai-codex", "default": "gpt-5.5"})
    tid = _card(board, lane, **pin)
    profile(**config)
    state = _plane(monkeypatch, home)
    real = kbd._kbw.resolve_workspace

    def resolve(*args, **kwargs):
        state["down"] = False  # after the gate and the claim, before the spawn
        return real(*args, **kwargs)
    monkeypatch.setattr(kbd._kbw, "resolve_workspace", resolve)

    _, started = _tick(board)
    assert not state["down"], "the card never reached the spawn: this case proves nothing"
    _assert_queued(board, tid, lane, started)
    run = kb.list_runs(board, tid)[-1]
    assert run.outcome == "spawn_failed" and run.metadata.get("infrastructure") is True

    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: 0)
    result, started = _tick(board)  # the gate can read now: refused for what it is
    assert started == [] and result.flagship_refused == [tid]


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_a_deferred_card_starts_on_its_recorded_route_once_the_backend_answers(board, profile, monkeypatch, lane):
    home = profile(model={"provider": "openai-codex", "default": "gpt-5.5"})
    tid = _card(board, lane, model="gpt-5.4", provider="openai-codex")
    profile(model={"provider": "openai-codex", "default": "gpt-5.5"}, model_aliases={})  # drop the cached read
    state = _plane(monkeypatch, home)
    _, started = _tick(board)
    _assert_queued(board, tid, lane, started)
    state["down"] = False
    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: 0)
    _, started = _tick(board)
    assert started == [(tid, "gpt-5.4", "openai-codex")]


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_a_capped_route_holds_the_card_when_the_fallback_ladder_is_unreadable(board, profile, monkeypatch, lane):
    """The capped-pool ladder is read from the assignee's config: an outage there must hold, not end the tick."""
    home = profile(model={"provider": "openai-codex", "default": "gpt-5.5"},
                   fallback_providers=[{"provider": "openai-codex", "model": "gpt-5.5"}])
    tid = _card(board, lane, model="lane-model", provider="lanepool")
    _plane(monkeypatch, home)
    result, started = _tick(board)
    _assert_queued(board, tid, lane, started)
    assert (tid, "provider_capped") in result.respawn_guarded


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_a_fallback_rung_nobody_can_judge_is_refused(board, profile, monkeypatch, lane):
    """The ladder was read, then the backend went away before the rung's alias check."""
    profile(model={"provider": "openai-codex", "default": "gpt-5.5"},
            fallback_providers=[{"provider": "openai-codex", "model": "rung"}])
    tid = _card(board, lane)
    kb.set_lane_model_override(board, provider="lanepool", model="lane-model", assignee="a",
                               expires_at=int(time.time()) + 3600, reason="capacity window")
    real = model_policy.assignee_pinned_model

    def pinned(assignee, model):
        if model == "rung":
            raise ConfigBackendUnavailable("config plane unreachable")
        return real(assignee, model)
    monkeypatch.setattr(model_policy, "assignee_pinned_model", pinned)
    _, started = _tick(board)
    _assert_queued(board, tid, lane, started)
    deferred = [e.payload for e in kb.list_events(board, tid) if e.kind == "deferred"]
    assert deferred[-1]["fallback_refused"]["reason"] == "flagship"
