"""An idle agent leaves the gateway's memory when its own idle compaction is due.

``compression.idle_compact_after_seconds`` is the one parameter: the agent-cache sweep releases a chat's
agent at that age unless its profile sets ``agent.agent_cache.idle_ttl_secs``. Each arm drives the real turn
setup (``TurnRunner._resolve_turn_agent``) in its profile's scope, then the real sweep.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner, _load_gateway_config
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

ROUTE = {"model": "some/model", "runtime": {"api_mode": "chat_completions", "provider": "custom"}}


@pytest.fixture
def gateway(tmp_path):
    """``(runner, take_turn)``: one gateway; ``take_turn(profile, yaml)`` is a turn of that profile's chat."""
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner._agent_cache, runner._agent_cache_lock, runner._running_agents = {}, threading.Lock(), {}
    runner._refresh_fallback_model = lambda: None
    runner._commit_then_release_soft = lambda *_args, **_kwargs: None

    def take_turn(profile, text, *, compression_enabled=True):
        home = tmp_path / profile
        home.mkdir()
        (home / "config.yaml").write_text(text, encoding="utf-8")
        token = set_hermes_home_override(home)
        try:
            config = _load_gateway_config()
            source = SessionSource(platform=Platform.TELEGRAM, chat_id=profile, user_id="u1", chat_type="dm")
            ctx = SimpleNamespace(session_key=profile, session_id=profile, source=source, _interrupt_depth=0,
                                  user_config=config, enabled_toolsets=[])
            agent = SimpleNamespace(model=ROUTE["model"], compression_enabled=compression_enabled,
                                    _last_activity_ts=time.time(), _session_messages=[], _last_flushed_db_idx=0,
                                    **ROUTE["runtime"])
            sig = runner._agent_config_signature(ROUTE["model"], ROUTE["runtime"], [], "", user_id="u1",
                                                 cache_keys=runner._extract_cache_busting_config(config))
            runner._agent_cache[profile] = (agent, sig, None, profile)
            resolved, reused = TurnRunner(runner, ctx)._resolve_turn_agent(ROUTE, "telegram", "", 10, None, {})
            assert reused and resolved is agent
            return agent
        finally:
            reset_hermes_home_override(token)

    return runner, take_turn


def _released_after(runner, key, seconds):
    """Whether the sweep releases *key*'s agent once it has been idle *seconds*."""
    runner._agent_cache[key][0]._last_activity_ts = time.time() - seconds
    runner._sweep_idle_cached_agents()
    return key not in runner._agent_cache


@pytest.mark.parametrize("text, limit, background", [
    ("compression: {idle_compact_after_seconds: 1800}\n", 1800, True),
    ("compression: {idle_compact_after_seconds: 7200}\n", 7200, True),
    ("compression: {idle_compact_after_seconds: 1800}\nagent: {agent_cache: {idle_ttl_secs: 5400}}\n", 5400, True),
    # An explicit limit below the policy: the agent is gone before the chat is due, so turn start compacts.
    ("compression: {idle_compact_after_seconds: 1800}\nagent: {agent_cache: {idle_ttl_secs: 600}}\n", 600, False),
    ("{}\n", 3600, True),
])
def test_the_release_age_is_the_explicit_ttl_else_the_idle_policy_else_an_hour(gateway, text, limit, background):
    runner, take_turn = gateway
    agent = take_turn("p", text)

    assert not _released_after(runner, "p", limit - 60)
    assert _released_after(runner, "p", limit + 1)
    assert agent.idle_compaction_in_background is background


def test_a_policy_that_cannot_run_does_not_shorten_the_release(gateway):
    """Compression off: nothing is compacted at 1800 s, so the built-in hour stands."""
    runner, take_turn = gateway
    take_turn("p", "compression: {enabled: false, idle_compact_after_seconds: 1800}\n", compression_enabled=False)

    assert not _released_after(runner, "p", 1860)
    assert _released_after(runner, "p", 3601)


def test_each_profile_of_one_gateway_keeps_its_own_release_age(gateway):
    """The first profile to take a turn must not set the limit of the others."""
    runner, take_turn = gateway
    take_turn("explicit", "agent: {agent_cache: {idle_ttl_secs: 600}}\n")
    take_turn("short", "compression: {idle_compact_after_seconds: 1800}\n")
    take_turn("unset", "{}\n")

    assert _released_after(runner, "explicit", 660)
    assert not _released_after(runner, "short", 1740)
    assert _released_after(runner, "short", 1801)
    assert not _released_after(runner, "unset", 3540)


def test_rows_not_yet_on_disk_keep_the_agent_until_they_are_saved(gateway):
    """The next turn recovers unsaved rows from the cached agent; releasing it would lose the only copy."""
    runner, take_turn = gateway
    agent = take_turn("p", "compression: {idle_compact_after_seconds: 1800}\n")
    agent._session_messages = [{"role": "user", "content": "saved"}, {"role": "assistant", "content": "not saved"}]
    agent._last_flushed_db_idx = 1

    assert not _released_after(runner, "p", 1801)
    agent._last_flushed_db_idx = 2
    assert _released_after(runner, "p", 1801)
