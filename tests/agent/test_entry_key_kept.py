"""A credential refresh may replace a key only if the key came from the place that refresh reads (t_d48779d2).

An entry's own key is kept on every path that can put an agent on it; a stored key, also one an entry names, still
follows Settings edits and login rotation. Same recorder as the endpoint tests: keys are read off the wire.
"""

import json
import time

import pytest

from agent import anthropic_credentials, entry_key_note
from agent import auxiliary_client as aux
from agent.auxiliary_chain_entry import pair_entry_key
from agent.entry_key_note import is_entry_key
from tests.agent import test_keyed_fallback_entry_endpoint as base
from tests.agent.test_keyed_fallback_entry_endpoint import BACKUP, PRIMARY_URL, STORED, _agent, _configure
from hermes_constants import get_hermes_home

wire = base.wire  # the fixture
EDITED = "made-up-edited-key-0001"
LOGIN, ROTATED = "sk-ant-oat01-made-up-login", "sk-ant-oat01-made-up-rotated"
ZAI_DEFAULT = "https://api.z.ai/api/paas/v4"
ENTRIES = {
    "deepseek": ({"provider": "deepseek", "model": "deepseek-chat"}, "DEEPSEEK_API_KEY"),
    "zai": ({"provider": "zai", "model": "glm-5", "base_url": ZAI_DEFAULT}, "GLM_API_KEY"),
    "kimi": ({"provider": "kimi-coding", "model": "k3"}, "KIMI_API_KEY"),
    "anthropic": ({"provider": "anthropic", "model": "claude-sonnet-4-6"}, "ANTHROPIC_API_KEY"),
    "openrouter": ({"provider": "openrouter", "model": "some/model"}, "OPENROUTER_API_KEY"),
    "named": ({"provider": "longcat", "model": "lc"}, "LONGCAT_API_KEY"),
    "named-prefixed": ({"provider": "custom:LongCat", "model": "lc"}, "LONGCAT_API_KEY"),
    "named-by-url": ({"provider": "custom", "model": "lc", "base_url": "https://longcat.example/v1"}, "LONGCAT_API_KEY"),
}
SHARED = "sk-ant-oat01-made-up-shared"  # one value held by two credential sources
NAMED = {"longcat": {"base_url": "https://longcat.example/v1", "key_env": "LONGCAT_API_KEY", "models": {"lc": {}}}}


@pytest.fixture(autouse=True)
def _fresh_process(wire, monkeypatch, tmp_path):
    monkeypatch.setattr(entry_key_note, "_ENTRY_KEYS", set())
    monkeypatch.setattr(base, "ZAI_BACKUP_URL", ZAI_DEFAULT)  # the one endpoint the recorder accepts BACKUP on
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    (get_hermes_home() / "auth.json").write_text(json.dumps({"version": 1}), encoding="utf-8")


def _login(tmp_path, token, *, expired=False):
    path = tmp_path / "claude" / ".credentials.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": token, "refreshToken": "made-up-refresh",
        "expiresAt": int(time.time() * 1000) + (-1 if expired else 1) * 3_600_000}}), encoding="utf-8")


def _turns(agent, wire, n=2):
    """The keys each of ``n`` turns sent."""
    sent = []
    for _ in range(n):
        start = len(wire)
        agent.run_conversation("hello", conversation_history=[], task_id="t")
        sent.append({key for url, key, probe in wire[start:] if not probe and not url.startswith(PRIMARY_URL)})
    return sent


def _from_kwargs(kwargs, **extra):
    names = ("provider", "requested_provider", "model", "base_url", "api_key", "api_mode", "credential_pool")
    return _agent(**{k: kwargs[k] for k in names if k in kwargs}, **extra)


def _pre_agent(entry):
    import gateway.run
    _configure(model={"provider": "minimax", "default": "primary-model"}, fallback_providers=[entry], providers=NAMED)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway.run, "_hermes_home", get_hermes_home())
        return _from_kwargs(gateway.run._resolve_runtime_agent_kwargs(), fallback_model=[entry])


def _agent_start(entry):
    _configure(fallback_providers=[entry], providers=NAMED)
    return _agent(provider="minimax", model="primary-model", fallback_model=[entry])


def _failed_over(entry):
    _configure(fallback_providers=[entry], providers=NAMED)
    agent = _agent(provider="custom", model="chat-model", base_url=PRIMARY_URL, api_key="KEY-MAIN", fallback_model=[entry])
    assert agent._try_activate_fallback()
    return agent


def _review_fork(entry):
    from agent.background_review import build_cache_parity_fork
    return build_cache_parity_fork(_failed_over(entry), max_iterations=2)[0]


def _curator(entry):
    from agent.curator import _resolve_review_provider
    _configure(auxiliary={"curator": entry}, providers=NAMED)
    runtime, model, provider, _ = _resolve_review_provider()
    return _from_kwargs({**runtime, "model": model, "provider": provider})


@pytest.mark.parametrize("name", ENTRIES)
@pytest.mark.parametrize("path", [_pre_agent, _agent_start, _failed_over, _review_fork, _curator])
def test_an_entrys_own_key_is_kept(wire, monkeypatch, path, name):
    entry, var = ENTRIES[name]
    monkeypatch.setenv(var, STORED)
    assert _turns(path({**entry, "api_key": BACKUP}), wire, 1 if path is _review_fork else 2) == [
        {BACKUP}] * (1 if path is _review_fork else 2)


@pytest.mark.parametrize("path", [_pre_agent, _agent_start, _failed_over])
def test_an_anthropic_entry_key_never_asks_the_resolver_that_renews_the_login(wire, monkeypatch, tmp_path, path):
    """The stored login has expired, so one call of the resolver would spend its refresh token."""
    _login(tmp_path, LOGIN, expired=True)
    asked = []
    agent = path({**ENTRIES["anthropic"][0], "api_key": BACKUP})
    monkeypatch.setattr(anthropic_credentials, "resolve_anthropic_token", lambda **_kw: asked.append("resolver"))
    monkeypatch.setattr(anthropic_credentials, "_refresh_oauth_token", lambda *_a, **_kw: asked.append("renewal"))
    assert _turns(agent, wire, 3) == [{BACKUP}] * 3
    assert asked == []


def test_an_entry_that_names_the_api_key_is_not_moved_to_the_login(wire, monkeypatch, tmp_path):
    """Both are stored, but the refresh reads the login first: the entry chose the other account."""
    monkeypatch.setenv("ANTHROPIC_TOKEN", LOGIN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", BACKUP)
    agent = _failed_over({**ENTRIES["anthropic"][0], "key_env": "ANTHROPIC_API_KEY"})
    copy = _agent(provider="anthropic", model="claude-sonnet-4-6", base_url="https://api.anthropic.com",
                  api_key=agent.api_key, api_mode="anthropic_messages")
    assert _turns(copy, wire) == [{BACKUP}] * 2


@pytest.mark.parametrize("first_turn_before_edit", [False, True])
@pytest.mark.parametrize("name", ["deepseek", "anthropic"])
def test_a_stored_key_an_entry_names_follows_an_edit(wire, monkeypatch, name, first_turn_before_edit):
    entry, var = ENTRIES[name]
    entry = {**entry, "key_env": var}
    monkeypatch.setenv(var, STORED)
    _configure(fallback_providers=[entry])
    route = pair_entry_key(entry, "fallback entry")
    url = route.get("base_url") or "https://api.deepseek.com/v1"
    agent = _agent(provider=entry["provider"], model=entry["model"], base_url=url, api_key=route["api_key"])
    if first_turn_before_edit:
        assert _turns(agent, wire, 1) == [{STORED}]
    monkeypatch.setenv(var, EDITED)
    pair_entry_key(entry, "fallback entry")
    assert _turns(agent, wire) == [{EDITED}] * 2


@pytest.mark.parametrize("first_turn_before_rotation", [False, True])
def test_a_login_an_entry_names_follows_its_rotation(wire, monkeypatch, tmp_path, first_turn_before_rotation):
    _login(tmp_path, LOGIN)
    entry = {**ENTRIES["anthropic"][0], "api_key": LOGIN}
    _configure(fallback_providers=[entry])
    pair_entry_key(entry, "fallback entry")
    agent = _agent(provider="anthropic", model="claude-sonnet-4-6", base_url="https://api.anthropic.com", api_key=LOGIN)
    if first_turn_before_rotation:
        assert _turns(agent, wire, 1) == [{LOGIN}]
    _login(tmp_path, ROTATED)
    if first_turn_before_rotation:
        pair_entry_key(entry, "fallback entry")  # the entry still holds the old token, which is now only its own
        assert is_entry_key(LOGIN, "anthropic")
    assert _turns(agent, wire) == [{ROTATED}] * 2


@pytest.mark.parametrize("main_key", [STORED, "made-up-pool-or-launch-key"])
@pytest.mark.parametrize("name", ["deepseek", "anthropic"])
def test_the_main_models_key_is_never_noted(wire, monkeypatch, name, main_key):
    """Auxiliary tasks on ``auto``, and an ``auto`` chain entry, carry the main model's key through the same functions."""
    entry, var = ENTRIES[name]
    monkeypatch.setenv(var, STORED)
    _configure(model={"provider": entry["provider"], "default": entry["model"]}, auxiliary={
        "title_generation": {"provider": "auto"},
        "web_extract": {"provider": "custom", "model": "aux", "base_url": PRIMARY_URL, "api_key": "KEY-AUX",
                        "fallback_chain": [{"provider": "auto"}]}})
    runtime = {"provider": entry["provider"], "model": entry["model"], "api_key": main_key}
    for _ in range(3):
        for task in ("title_generation", "web_extract"):
            aux.call_llm(task=task, messages=base.MESSAGES, main_runtime=runtime)
    assert [key for url, key, _probe in wire if not url.startswith(PRIMARY_URL)] == [main_key] * 6
    assert not entry_key_note._ENTRY_KEYS & {entry_key_note._key_id(key, entry["provider"]) for key in (main_key, STORED)}


@pytest.mark.parametrize("name, var, stored, key", [
    ("anthropic", "ANTHROPIC_TOKEN", LOGIN, SHARED), ("deepseek", "DEEPSEEK_API_KEY", STORED, BACKUP)])
@pytest.mark.parametrize("other, other_var", [("named", "LONGCAT_API_KEY"), ("kimi", "KIMI_API_KEY")])
def test_another_source_storing_the_same_value_does_not_end_the_ownership(
        wire, monkeypatch, name, var, stored, key, other, other_var):
    """For the other source the value is its stored key, so it is not noted there; the first entry still owns it."""
    monkeypatch.setenv(var, stored)
    monkeypatch.setenv(other_var, key)
    agent = _pre_agent({**ENTRIES[name][0], "api_key": key})
    pair_entry_key({**ENTRIES[other][0], "key_env": other_var}, "fallback entry")
    assert _turns(agent, wire) == [{key}] * 2


@pytest.mark.parametrize("source_provider, requested", [("deepseek", "deepseek"), ("custom", "longcat")])
def test_an_agent_on_a_stored_key_an_entry_once_owned_follows_settings(wire, monkeypatch, source_provider, requested):
    """The note outlives the entry's route; a new agent runs on the value because it was saved as the stored key."""
    entry, var = ENTRIES["named" if source_provider == "custom" else "deepseek"]
    url = NAMED["longcat"]["base_url"] if source_provider == "custom" else "https://api.deepseek.com/v1"
    _configure(providers=NAMED)
    monkeypatch.setenv(var, STORED)
    pair_entry_key({**entry, "api_key": BACKUP}, "fallback entry")
    assert is_entry_key(BACKUP, source_provider, requested)
    monkeypatch.setenv(var, BACKUP)
    agent = _agent(provider=source_provider, requested_provider=requested, model=entry["model"], base_url=url, api_key=BACKUP)
    assert _turns(agent, wire, 1) == [{BACKUP}]
    monkeypatch.setenv(var, EDITED)
    assert _turns(agent, wire) == [{EDITED}] * 2


def test_an_agent_on_a_stored_key_an_entry_once_owned_follows_a_base_url_saved_before_its_first_turn(wire, monkeypatch):
    entry, var = ENTRIES["deepseek"]
    _configure()
    pair_entry_key({**entry, "api_key": BACKUP}, "fallback entry")
    monkeypatch.setenv(var, BACKUP)
    agent = _agent(provider="deepseek", model=entry["model"], base_url="https://api.deepseek.com/v1", api_key=BACKUP)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://edited.example/v1")
    assert _turns(agent, wire, 1) == [{BACKUP}]
    assert [url for url, *_ in wire] == ["https://edited.example/v1/chat/completions"]


RELAY = "https://relay.example/v1"


@pytest.mark.parametrize("requested", ["custom:openrouter", "openrouter"])
def test_a_named_entry_called_openrouter_follows_an_edit_before_the_first_turn(wire, monkeypatch, requested):
    """The entry's key is the named provider's stored one, so naming it in a fallback must not freeze the agent."""
    from hermes_cli.fallback_config import fallback_entry_runtime_kwargs
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _configure(providers={"openrouter": {"base_url": RELAY, "key_env": "RELAY_KEY", "models": {"m": {}}}})
    monkeypatch.setenv("RELAY_KEY", STORED)
    runtime = resolve_runtime_provider(**fallback_entry_runtime_kwargs(
        {"provider": requested, "model": "m", "base_url": RELAY, "key_env": "RELAY_KEY"}))
    assert (runtime["provider"], runtime["requested_provider"]) == ("custom", requested)
    agent = _from_kwargs({**runtime, "model": "m"})
    monkeypatch.setenv("RELAY_KEY", EDITED)
    assert _turns(agent, wire) == [{EDITED}] * 2


SHADOW_URL = "https://api.deepseek.com/v1"  # the built-in's own address


@pytest.mark.parametrize("edit", [False, True])
def test_a_named_provider_that_shadows_a_built_in_keeps_its_own_account(wire, monkeypatch, edit):
    """The agent is called ``deepseek`` but runs on ``providers.deepseek``: that entry's variable is its store."""
    monkeypatch.setitem(NAMED, "deepseek", {"base_url": SHADOW_URL, "key_env": "DEEPSEEK_BACKUP_KEY"})
    monkeypatch.setenv("DEEPSEEK_BACKUP_KEY", BACKUP)
    monkeypatch.setenv("DEEPSEEK_API_KEY", STORED)
    agent = _pre_agent({**ENTRIES["deepseek"][0], "key_env": "DEEPSEEK_BACKUP_KEY"})
    assert agent.provider == "deepseek"
    if edit:
        monkeypatch.setenv("DEEPSEEK_BACKUP_KEY", EDITED)
    assert _turns(agent, wire) == [{EDITED if edit else BACKUP}] * 2


@pytest.mark.parametrize("requested, shadow", [
    ("deepseek", {"base_url": SHADOW_URL}),  # names no credential, so it runs on the built-in's
    ("deepseek", {"key_env": "DEEPSEEK_BACKUP_KEY"}),  # no endpoint: only tunes the built-in
    ("moonshot", {"base_url": "https://api.moonshot.ai/v1", "key_env": "RELAY_KEY"}),  # the alias is the built-in
])
def test_an_agent_on_the_built_in_store_still_follows_it(wire, monkeypatch, requested, shadow):
    """A ``providers:`` entry under the built-in's name does not take the ``.env`` watch from a route that is not on it."""
    from hermes_cli.runtime_provider import resolve_runtime_provider
    provider, var = {"deepseek": ("deepseek", "DEEPSEEK_API_KEY"), "moonshot": ("kimi-coding", "KIMI_API_KEY")}[requested]
    monkeypatch.setenv(var, STORED)
    monkeypatch.setenv("RELAY_KEY", BACKUP)
    monkeypatch.setenv("DEEPSEEK_BACKUP_KEY", BACKUP)
    _configure(providers={provider: shadow})
    runtime = resolve_runtime_provider(requested=requested, target_model="m")
    assert runtime["api_key"] == STORED
    agent = _from_kwargs({**runtime, "model": "m", "provider": provider})
    assert _turns(agent, wire, 1) == [{STORED}]
    monkeypatch.setenv(var, EDITED)
    assert _turns(agent, wire) == [{EDITED}] * 2


def test_a_rotated_key_env_of_an_anthropic_entry_is_kept_by_a_review_fork(wire, monkeypatch, tmp_path):
    from agent.background_review import build_cache_parity_fork
    _login(tmp_path, LOGIN)
    monkeypatch.setenv("BACKUP_KEY", BACKUP)
    parent = _failed_over({**ENTRIES["anthropic"][0], "key_env": "BACKUP_KEY"})
    monkeypatch.setenv("BACKUP_KEY", EDITED)
    assert parent._try_refresh_anthropic_client_credentials()
    assert _turns(build_cache_parity_fork(parent, max_iterations=2)[0], wire, 1) == [{EDITED}]


def test_a_detached_delegation_worker_keeps_an_entrys_key(wire, monkeypatch):
    """The worker is a new process with an empty note. It resolves the recorded chain through ``pair_entry_key``
    itself, so a child that copies the failed-over parent's key keeps it on turn 2."""
    from agent.subagents.config import _resolve_child_runtime
    from tools.delegation_unit_worker import build_parent
    monkeypatch.setenv("DEEPSEEK_API_KEY", STORED)
    monkeypatch.setenv("BACKUP_KEY", BACKUP)
    entry = {**ENTRIES["deepseek"][0], "key_env": "BACKUP_KEY"}
    _configure(fallback_providers=[entry])
    parent = build_parent({"execution": {"model": "chat-model", "fallback_chain": [entry], "route": {
        "requested_provider": "custom", "model": "chat-model"}}})
    assert not entry_key_note._ENTRY_KEYS
    assert parent._try_activate_fallback()
    child = _from_kwargs(_resolve_child_runtime(
        parent, {}, parent.api_key, model=None, override_provider=None, override_base_url=None, override_api_key=None,
        override_api_mode=None, override_acp_command=None, override_acp_args=None))
    assert _turns(child, wire) == [{BACKUP}] * 2
