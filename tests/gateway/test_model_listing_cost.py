"""A bare ``/model`` text listing costs a fixed number of catalog-cache reads, however many providers exist.

With ~270 signed-in providers the reply took 36 s on an idle gateway and 290 s on a busy one: every
expired row was fetched before the reply, each row re-read the whole cache file, and each refresh rewrote
it. These tests count those calls through the real handler; none of them reads a clock.
"""

import json
import threading
import time

import pytest

import hermes_cli.models as models_mod
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from hermes_cli.models_cache_lock import _REFRESH_WORKERS


@pytest.fixture
def listing(tmp_path, monkeypatch):
    """Every API-key provider signed in, each with an expired placeholder row on disk (the live shape).

    Returns ``(run, expire)``; ``run()`` sends ``/model`` (or its argument) and returns ``(reply, calls)``, where ``calls``
    holds the thread id of every cache read, cache save and provider fetch, background ones included."""
    import gateway.run as gateway_run
    from hermes_cli.auth import PROVIDER_REGISTRY

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: m\n  provider: deepseek\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr("hermes_cli.model_catalog.get_catalog", lambda **k: {})
    for slug, config in list(PROVIDER_REGISTRY.items()):
        # LM Studio's catalog is a live loopback probe, not a cache row.
        if slug != "lmstudio" and config.auth_type == "api_key" and config.api_key_env_vars:
            monkeypatch.setenv(config.api_key_env_vars[0], "test-key-0123456789")

    calls = {"read": [], "save": [], "fetch": []}
    read, save = models_mod._load_provider_models_cache, models_mod._save_provider_models_cache

    def counted(kind, fn):
        def wrapper(*args, **kwargs):
            calls[kind].append(threading.get_ident())
            return fn(*args, **kwargs)
        return wrapper

    fetched: list[str] = []

    def fake_fetch(provider, *, force_refresh=False):
        fetched.append(provider)
        return models_mod.CuratedFallbackModels([f"{provider}-model"])

    monkeypatch.setattr(models_mod, "_load_provider_models_cache", counted("read", read))
    monkeypatch.setattr(models_mod, "_save_provider_models_cache", counted("save", save))
    monkeypatch.setattr(models_mod, "provider_model_ids", counted("fetch", fake_fetch))

    runner = object.__new__(GatewayRunner)
    runner.adapters, runner._voice_mode = {}, {}
    runner._session_model_overrides, runner._running_agents = {}, {}

    async def run(text="/model"):
        for seen in (*calls.values(), fetched):
            seen.clear()
        reply = await runner._handle_model_command(MessageEvent(
            text=text, message_type=MessageType.TEXT,
            source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm")))
        for thread in threading.enumerate():
            if thread.name.startswith("model-cache-swr"):
                thread.join(30)
        assert not models_mod._swr_refresh_inflight
        return reply, {kind: list(seen) for kind, seen in calls.items()}, list(fetched)

    def expire():
        path = home / "provider_models_cache.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        for row in rows.values():
            row["at"] = time.time() - 7200
        path.write_text(json.dumps(rows), encoding="utf-8")
        return rows

    return run, expire


@pytest.mark.asyncio
async def test_expired_rows_cost_one_read_and_no_fetch_before_the_reply(listing):
    run, expire = listing
    await run()  # cold: the background refresh fills the disk cache
    rows = expire()
    assert len(rows) > 2 * _REFRESH_WORKERS, "too few providers to tell a fixed cost from a per-provider one"

    reply, calls, fetched = await run()

    assert set(rows) <= set(fetched), "every expired row is still refreshed"
    replying = set(calls["read"]) - set(calls["fetch"])  # the listing thread reads but never fetches
    assert len(replying) == 1, "a provider was fetched on the thread that builds the reply"
    assert calls["read"].count(replying.pop()) == 1, "the listing re-read the cache file per provider"
    assert len(calls["save"]) <= _REFRESH_WORKERS, "the refresh rewrote the cache file per provider"
    assert all(f"`{slug}-model`" in reply for slug in ("deepseek", "zai")), "the saved rows are served"


@pytest.mark.asyncio
async def test_explicit_refresh_still_lists_live_models(listing, monkeypatch):
    """``/model --refresh`` drops the cache first, so its reply must wait for the live catalogs."""
    run, _ = listing
    await run()
    monkeypatch.setattr(models_mod, "provider_model_ids", lambda provider, **k: [f"{provider}-live"])
    reply, _, _ = await run("/model --refresh")
    assert all(f"`{slug}-live`" in reply for slug in ("deepseek", "zai"))
