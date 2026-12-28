"""A lane without an address resolves to ``http://127.0.0.1:1/unrouted-<lane>``. That address is never saved
and never reused: a chat switched or rebuilt during the outage runs on the live address after it."""

import json
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run_turn_prepare import GatewayTurnPrepareMixin
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_local_migration import legacy_launch_params
from persistence.gateway.routing import resume_route
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tests.gateway.test_model_switch_reply_first import _drained, _ev, _Harness, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for
from tui_gateway.server import _stored_session_runtime_overrides
from utils.urls import is_unrouted_base_url

DEAD = "http://127.0.0.1:1/unrouted-claude-alr"
LIVE = "http://127.0.0.1:18818/anthropic"
OVERRIDE = {"model": "fable", "provider": "claude-alr", "api_key": "lane-key", "base_url": DEAD,
            "api_mode": "chat_completions"}
SOURCE = SessionSource(platform=Platform.DISCORD, user_id="u1", chat_id="c1", user_name="t", chat_type="dm")


@pytest.fixture
def lane(monkeypatch):
    """The lane's current address, as the provider resolver answers it."""
    state = {"base_url": DEAD}

    def resolve(provider, target_model=None, base_url=None):
        assert provider == "claude-alr"
        return {"provider": provider, "api_key": "lane-key", "api_mode": "anthropic_messages",
                "base_url": state["base_url"], "request_overrides": {}, "capabilities": {}}

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", resolve)
    return state


def _runner(store):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._session_model_overrides = {}
    runner.session_store = store
    return runner


@pytest.fixture
def store(tmp_path):
    return SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())


def test_a_switch_made_during_the_outage_runs_on_the_live_address_after_it(store, lane):
    key = store.get_or_create_session(SOURCE).session_key
    runner = _runner(store)
    runner._session_model_overrides[key] = dict(OVERRIDE)

    # Still down: the refusal address stays, an empty one would let the SDK pick the vendor's.
    _model, runtime = runner._resolve_session_agent_runtime(session_key=key, user_config={})
    assert runtime["base_url"] == DEAD

    lane["base_url"] = LIVE
    model, runtime = runner._resolve_session_agent_runtime(session_key=key, user_config={})
    assert (model, runtime["provider"]) == ("fable", "claude-alr")
    assert (runtime["base_url"], runtime["api_mode"]) == (LIVE, "anthropic_messages")


@pytest.mark.asyncio
async def test_the_model_command_saves_no_address_while_the_lane_has_none(tmp_path, monkeypatch, lane):
    """The real handler and its deferred durable writes, over a real session store and state.db."""
    from hermes_cli.model_switch import ModelSwitchResult

    h = _Harness(tmp_path, monkeypatch)
    store = h.runner.session_store
    monkeypatch.setattr(type(h.runner), "persistence", store.persistence)
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **kw: ModelSwitchResult(
        success=True, new_model=kw["raw_input"], target_provider="claude-alr", api_key="lane-key",
        base_url=lane["base_url"], api_mode="anthropic_messages", provider_label="claude-alr"))
    await h.adapter.handle_message(_ev("/model fable"))
    await _wait_for(lambda: h.sent_with(_switched("fable")), "the /model confirmation")
    await _drained(h)

    row = store.persistence.sessions.get(store.get_or_create_session(_ev("x").source).session_id)
    assert row.model_config["gateway_runtime"]["provider"] == "claude-alr"
    assert "unrouted" not in json.dumps(dict(row.model_config))
    assert store.get_model_override(h.key()) == {
        "model": "fable", "provider": "claude-alr", "api_mode": "anthropic_messages"}
    assert "unrouted" not in "".join(p.read_text() for p in tmp_path.rglob("sessions.json"))

    lane["base_url"] = LIVE
    _model, runtime = h.runner._resolve_session_agent_runtime(source=_ev("x").source)
    assert (runtime["provider"], runtime["base_url"]) == ("claude-alr", LIVE)


def test_a_saved_session_override_drops_the_refusal_address_on_write_and_on_load(store, tmp_path):
    entry = store.get_or_create_session(SOURCE)
    store.set_model_override(entry.session_key, OVERRIDE)
    assert store.get_model_override(entry.session_key) == {
        "model": "fable", "provider": "claude-alr", "api_mode": "chat_completions"}

    row = entry.to_dict()
    row["model_override"] = {"model": "fable", "provider": "claude-alr", "base_url": DEAD}  # an outage-era row
    loaded = SessionEntry.from_dict(row)
    assert loaded.model_override_identity == {"model": "fable", "provider": "claude-alr"}
    assert "unrouted" not in json.dumps(loaded.to_dict())


@pytest.fixture
def db(tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "s1", "discord", model="fable")
    yield db
    db.close()


def _switch(db):
    db.sessions.update_model("s1", "fable", provider="claude-alr", base_url=DEAD, api_mode="anthropic_messages")


def _turn_sync(db):
    agent = SimpleNamespace(model="fable", provider="claude-alr", requested_provider="claude-alr", base_url=DEAD,
                            api_mode="anthropic_messages", _fallback_activated=False)
    GatewayTurnPrepareMixin._sync_session_model_from_agent(SimpleNamespace(persistence=db), "s1", agent)


def _cli_patch(db):
    route = {"provider": "claude-alr", "base_url": DEAD}
    db.sessions.patch_model_config("s1", {"gateway_runtime": {**route, "model": "fable"}, **route})


@pytest.mark.parametrize("write", [_switch, _turn_sync, _cli_patch])
def test_no_route_writer_saves_the_refusal_address(db, write):
    write(db)
    config = db.sessions.get("s1").model_config
    assert config["gateway_runtime"]["provider"] == "claude-alr"
    assert "unrouted" not in json.dumps(dict(config))


def test_a_saved_gateway_runtime_resumes_on_the_provider_not_the_refusal_address():
    route = {"provider": "claude-alr", "base_url": DEAD, "api_mode": "anthropic_messages"}
    saved = {"gateway_runtime": {**route, "model": "fable"}, **route}
    model, runtime = resume_route(saved, model="fable")
    assert (model, runtime.provider, runtime.base_url) == ("fable", "claude-alr", None)

    resumed = _stored_session_runtime_overrides({"model": "fable", "model_config": json.dumps(saved)})
    assert not is_unrouted_base_url(resumed["model_override"]["base_url"])

    row = SimpleNamespace(model="fable", cwd=None, source="tui", model_config=saved,
                          billing_provider="claude-alr", billing_base_url=DEAD)
    assert "base_url" not in legacy_launch_params(row)[0]


def test_a_global_switch_saves_no_refusal_address_in_the_config():
    from hermes_cli.model_switch import ModelSwitchResult, apply_model_selection

    result = ModelSwitchResult(success=True, new_model="fable", target_provider="claude-alr", base_url=DEAD)
    assert apply_model_selection({"default": "x", "provider": "y", "base_url": LIVE}, result) == {
        "default": "fable", "provider": "claude-alr"}


def test_an_auxiliary_client_built_during_the_outage_is_not_reused(monkeypatch):
    import agent.auxiliary_client as ac

    address = {"now": DEAD}
    monkeypatch.setattr(ac, "resolve_provider_client",
                        lambda *a, **k: (SimpleNamespace(base_url=address["now"]), "haiku"))
    monkeypatch.setattr(ac, "_client_cache", {})
    assert ac._get_cached_client("claude-alr", "haiku")[0].base_url == DEAD
    address["now"] = LIVE
    live = ac._get_cached_client("claude-alr", "haiku")[0]
    assert live.base_url == LIVE
    assert ac._get_cached_client("claude-alr", "haiku")[0] is live  # a live one is still cached
