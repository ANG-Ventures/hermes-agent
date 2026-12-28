"""G1-20: a chat's ``/model`` choice is one row in the chat pin store, and each turn reads it there.

Routes written by an older version still carry a copy. It is read once, to pin a chat that has no pin, and
decides nothing after that.
"""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import gateway.run as gateway_run
from gateway.chat_model_pins import ChatModelPins
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.api_server_request_options import resolve_agent_runtime
from gateway.session import SessionEntry, SessionSource, SessionStore, build_session_key

KEY = "agent:main:discord:c1:c1"
CHAT = ("main", "discord", "c1")
CHOSEN = {"model": "chosen", "provider": "openrouter"}
OLDER = {"model": "older", "provider": "openai-codex"}
CONFIG = {"model": {"default": "global-model"}}


def _pin(tmp_path):
    return ChatModelPins(tmp_path).get(*CHAT)


def _entry(session_key=KEY):
    now = datetime.now(timezone.utc)
    return SessionEntry(session_key=session_key, session_id="s1", created_at=now, updated_at=now)


def _boot(tmp_path, **old_fields):
    """A gateway start on a home whose one route is as an older version wrote it."""
    (tmp_path / "sessions.json").write_text(json.dumps({KEY: {**_entry().to_dict(), **old_fields}}))
    store = SessionStore(tmp_path, GatewayConfig())
    store._db = None
    runner = object.__new__(gateway_run.GatewayRunner)
    runner._session_model_overrides, runner._session_reasoning_overrides = {}, {}
    runner.session_store = store
    runner._rehydrate_session_overrides()
    return runner


def _turn_model(runner):
    def resolve(identity):
        return {**identity, "api_key": "live", "base_url": "https://lane/v1"}
    default = {"provider": "default", "api_key": "k", "base_url": "https://default/v1"}
    with patch.object(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", side_effect=resolve), \
            patch("gateway.run._resolve_runtime_agent_kwargs", return_value=default):
        return runner._resolve_session_agent_runtime(session_key=KEY, user_config=CONFIG)[0]


@pytest.mark.parametrize("field", ["model_override_identity", "model_override"])
def test_a_stale_copy_on_the_route_changes_nothing(tmp_path, field):
    ChatModelPins(tmp_path).set(*CHAT, CHOSEN)
    runner = _boot(tmp_path, **{field: OLDER})
    assert _turn_model(runner) == "chosen"
    assert _pin(tmp_path) == (True, CHOSEN)
    assert runner._held_model_override(KEY) is None


def test_a_clear_from_another_process_reaches_the_next_turn(tmp_path):
    ChatModelPins(tmp_path).set(*CHAT, CHOSEN)
    runner = _boot(tmp_path, model_override_identity=CHOSEN)
    assert _turn_model(runner) == "chosen"
    code = f"from gateway.chat_model_pins import ChatModelPins; ChatModelPins({str(tmp_path)!r}).set(*{CHAT!r}, None)"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60, cwd=Path(gateway_run.__file__).parents[1])
    assert _turn_model(runner) == "global-model"


@pytest.mark.parametrize("pinned, asked", [(CHOSEN, "chosen"), (None, "global-model"), ("no row", "global-model")])
def test_an_api_server_request_runs_the_chats_choice(tmp_path, monkeypatch, pinned, asked):
    """After a restart, a request that names the chat's key runs its pin; a chat without one runs the default."""
    if pinned != "no row":
        ChatModelPins(tmp_path).set(*CHAT, pinned)
    runner = _boot(tmp_path)
    default = {"provider": "default", "api_key": "k", "base_url": "https://default/v1"}
    lane = {**CHOSEN, "api_key": "live", "base_url": "https://lane/v1"}
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: dict(default))
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda *_: "global-model")
    monkeypatch.setattr(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", lambda *_: dict(lane))
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    model, runtime, *_ = resolve_agent_runtime(
        adapter, session_id="api-1", gateway_session_key=KEY, requested_model=None, requested_provider=None, route=None)
    expected = lane if pinned == CHOSEN else default
    assert (model, runtime["api_key"], runtime["base_url"]) == (asked, expected["api_key"], expected["base_url"])


def test_a_malformed_pin_stops_the_turn(tmp_path):
    ChatModelPins(tmp_path).set(*CHAT, CHOSEN)
    with closing(sqlite3.connect(tmp_path / "chat-model-pins.sqlite3")) as conn, conn:
        conn.execute("UPDATE chat_model_pins SET identity = '{}'")
    runner = _boot(tmp_path, model_override_identity=CHOSEN)
    with pytest.raises(gateway_run.SessionRouteUnavailableError):
        _turn_model(runner)


def test_the_reasoning_choice_survives_a_restart(tmp_path):
    effort = {"enabled": True, "effort": "high"}
    runner = _boot(tmp_path, reasoning_override=effort, model_override_identity=CHOSEN)
    assert runner._session_reasoning_overrides[KEY] == effort
    assert not runner._session_model_overrides.get(KEY)


class TestPickThePinCannotRebuild:
    """The pin holds no endpoint and no key, so a pick that needs its own keeps running in this process."""

    PICK = {"model": "adhoc-model", "provider": "ad-hoc", "api_key": "inline-key",
            "base_url": "https://adhoc/v1", "api_mode": "openai"}

    @pytest.mark.parametrize("rebuilt, held", [
        (None, True),                                                                   # no longer resolves
        ({**PICK, "base_url": "https://elsewhere/v1"}, True),                           # another endpoint
        ({**PICK, "api_key": "rotated", "base_url": "https://adhoc/v1/"}, False),       # the same route
    ])
    def test_held_only_when_needed(self, tmp_path, rebuilt, held):
        runner = _boot(tmp_path)
        with patch.object(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", return_value=rebuilt):
            runner._set_session_model_override(KEY, self.PICK)
        assert _pin(tmp_path)[1]["model"] == "adhoc-model"
        assert runner._held_model_override(KEY) == (self.PICK if held else None)

    @pytest.mark.parametrize("field, picked, rebuilt", [
        ("api_mode", "anthropic_messages", "chat_completions"),
        ("request_overrides", {"temperature": 0}, {}),
        ("capabilities", {"native_compaction": True}, {}),
    ])
    def test_a_wire_or_request_setting_the_rebuild_misses_is_held(self, tmp_path, field, picked, rebuilt):
        """The pick asks the live catalog, a rebuild never does (``probe_catalog=False``)."""
        runner, pick = _boot(tmp_path), {**self.PICK, field: picked}
        with patch.object(gateway_run.GatewayRunner, "_reresolve_model_override_credentials",
                          return_value={**self.PICK, field: rebuilt}):
            runner._set_session_model_override(KEY, pick)
        assert runner._held_model_override(KEY) == pick

    def test_an_alias_with_its_own_key_at_the_providers_url_is_held(self, tmp_path):
        runner, pick = _boot(tmp_path), {**self.PICK, "owns_credentials": True}
        rebuilt = {**self.PICK, "api_key": "provider-key"}
        with patch.object(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", return_value=rebuilt):
            runner._set_session_model_override(KEY, pick)
        assert runner._held_model_override(KEY) == pick


def test_a_one_turn_model_runs_in_a_chat_with_another_pin(tmp_path):
    ChatModelPins(tmp_path).set(*CHAT, CHOSEN)
    runner = _boot(tmp_path)
    conversation = runner._session_state(KEY).conversation
    runner._claim_one_turn_restore(KEY)  # what `/model --once` does
    conversation.model_override = {"model": "once", "provider": "openai", "api_key": "k", "base_url": "https://once/v1"}
    assert _turn_model(runner) == "once"
    runner._restore_session_model_override(KEY, conversation.one_turn_restore)
    conversation.one_turn_restore = None
    assert _turn_model(runner) == "chosen"
    assert _pin(tmp_path) == (True, CHOSEN)


class TestSeed:
    """A route written before the pin store was the only one is pinned once, from the newest copy."""

    @pytest.mark.parametrize("field", ["model_override_identity", "model_override"])
    def test_an_unpinned_copy_keeps_its_model_and_leaves_the_route(self, tmp_path, field):
        runner = _boot(tmp_path, **{field: {**OLDER, "base_url": "https://user:tok@endpoint"}})
        assert _turn_model(runner) == "older"
        assert _pin(tmp_path) == (True, OLDER)
        runner.session_store.persist()
        row = json.loads((tmp_path / "sessions.json").read_text())[KEY]
        assert not row.get("model_override_identity") and not row.get("model_override")

    def test_a_row_that_joins_late_keeps_its_copy_until_it_is_pinned(self, tmp_path):
        store = _boot(tmp_path).session_store
        late = _entry("agent:main:discord:c2:c2")
        late.model_override_identity = OLDER
        store._entries[late.session_key] = late
        assert SessionEntry.from_dict(late.to_dict()).model_override_identity == OLDER  # saved before any lookup
        assert store.get_chat_model_pin(late.session_key) == (True, OLDER)
        assert not late.to_dict().get("model_override_identity")

    def test_a_cleared_pin_is_not_undone_by_a_copy(self, tmp_path):
        ChatModelPins(tmp_path).set(*CHAT, None)
        assert _turn_model(_boot(tmp_path, model_override_identity=OLDER)) == "global-model"
        assert _pin(tmp_path) == (True, None)


def test_a_renamed_profile_keeps_its_chats_choices(tmp_path):
    store = SessionStore(tmp_path, GatewayConfig())
    store._db = None
    store._loaded = True
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="7", chat_type="dm", user_id="u", profile="old")
    key = build_session_key(source, profile="old")
    entry = _entry(key)
    entry.origin = source
    store._entries[key] = entry
    assert store.set_model_override(key, {"model": "chosen", "provider": "openrouter"})
    assert store.rekey_profile_routing("old", "new") == 1
    new_key, = store._entries
    assert new_key != key
    assert store.lookup_persisted_route_identity(new_key).identity["model"] == "chosen"


@pytest.mark.parametrize("old, new, old_ns, new_ns", [
    ("old", "new", "old", "new"), ("main", "new", "main~", "new"), ("old", "main", "old", "main~"),
])
def test_a_profile_renamed_with_no_gateway_running_keeps_its_choices(old, new, old_ns, new_ns):
    """``main`` is the default profile's namespace; a profile named main has ``main~``."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    from hermes_cli.profile_identity import _migrate_profile_identity
    from hermes_constants import get_hermes_home
    db = open_persistence(profile_scope(home=get_hermes_home()))
    seed_session(db, "s1", "telegram")
    db.close()
    pins = ChatModelPins(get_hermes_home() / "sessions")
    pins.set("main", "telegram", "7", OLDER)
    pins.set(old_ns, "telegram", "7", CHOSEN)
    assert _migrate_profile_identity(old, new, False)
    assert pins.get(new_ns, "telegram", "7") == (True, CHOSEN)
    assert pins.get("main", "telegram", "7") == (True, OLDER)


def test_a_rename_leaves_no_pin_under_the_old_name(tmp_path):
    pins = ChatModelPins(tmp_path)
    pins.set("old", "discord", "c1", OLDER)
    pins.set("new", "discord", "c1", CHOSEN)
    pins.rename_namespace("old", "new")
    assert pins.get("new", "discord", "c1") == (True, CHOSEN)
    pins.rename_namespace("new", "new")
    pins.rename_namespace("new", "old")
    assert pins.get("old", "discord", "c1") == (True, CHOSEN)
