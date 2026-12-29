"""A gateway builds no served profile's secret scope on the event loop: not at the start, on the first message or in a
re-scan. A slow build there (``secrets.inherit_env``, 2026-12-29) held the loop for 10 s at 04:34 (t_487f7e0d).
"""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.prepared_scopes import prepared_for
from agent.secret_sources import registry
from agent.secret_sources.base import FetchResult
from hermes_cli import env_inherit, env_loader, secret_snapshot
from tests.gateway.test_multiplex_hot_serve import _mkprofile, _runner


@pytest.mark.asyncio
async def test_a_rescan_builds_the_secret_scope_off_the_loop(tmp_path, monkeypatch):
    builds, real = [], secret_snapshot.build_profile_secret_snapshot
    monkeypatch.setattr(secret_snapshot, "build_profile_secret_snapshot",
                        lambda *a, **kw: builds.append(threading.get_ident()) or real(*a, **kw))
    runner, home = _runner(tmp_path, monkeypatch)
    del runner._start_one_profile_adapters, runner._prepare_one_profile_adapters  # the real apply
    alpha = _mkprofile(home, "alpha")
    with patch("hermes_cli.profiles.get_active_profile_name", return_value="default"):
        await runner._start_secondary_profile_adapters()
        (alpha / ".env").write_text("SOME_KEY=1\n", encoding="utf-8")
        builds.clear()
        result = await runner.reconcile_served_profiles(reason="watcher")

    assert result["rescanned"] == ["alpha"], result
    assert builds and threading.get_ident() not in builds


@pytest.mark.asyncio
async def test_a_rescan_applies_the_secrets_of_its_last_source_pull(tmp_path, monkeypatch):
    """A failed pull is tried again by the next one. A re-scan that pulls again after it read its scope connects
    without the value that pull recorded, and no later scan retries."""
    runner, home = _runner(tmp_path, monkeypatch)
    del runner._start_one_profile_adapters, runner._prepare_one_profile_adapters  # the real apply
    alpha = _mkprofile(home, "alpha")
    seen, pulls, load = [], [], runner._load_secondary_profile_config

    async def config_and_token(name, profile_home):
        config = await load(name, profile_home)
        seen.append((env_loader.get_secret_source_values(alpha).get("ACME_KEY"),
                     prepared_for(alpha)[0].get("ACME_KEY")))
        return config

    class Vault:
        name, label, shape = "vault", "Vault", "mapped"

        def override_existing(self, _cfg):
            return False

        def protected_env_vars(self, _cfg):
            return ()

    def fetch(*_a):
        pulls.append(1)
        return FetchResult(error="down") if len(pulls) == 1 else FetchResult(secrets={"ACME_KEY": "vault"})

    with patch("hermes_cli.profiles.get_active_profile_name", return_value="default"):
        await runner._start_secondary_profile_adapters()
        monkeypatch.setattr(registry, "_ordered_enabled_sources", lambda _cfg, **_kw: [Vault()])
        monkeypatch.setattr(registry, "_fetch_with_timeout", fetch)
        monkeypatch.setattr(runner, "_load_secondary_profile_config", config_and_token)
        (alpha / "config.yaml").write_text("model: {default: m}\nsecrets: {vault: {enabled: true}}\n", encoding="utf-8")
        result = await runner.reconcile_served_profiles(reason="watcher")

    assert result["rescanned"] == ["alpha"], result
    [(recorded, bound)] = seen
    assert pulls and recorded == bound


def _served_with_a_plugin(runner_home, monkeypatch):
    """Two served profiles that inherit from the root, and the thread of each look at a home's plugin manifests."""
    looks, look = {}, env_inherit._look_at_manifests

    def recorded(home, key):
        looks.setdefault(home.name, []).append(threading.get_ident())
        return look(home, key)

    monkeypatch.setattr(env_inherit, "_look_at_manifests", recorded)
    (runner_home / ".env").write_text("ODD_KEY=v\n", encoding="utf-8")
    profiles = [_mkprofile(runner_home, name) for name in ("alpha", "beta")]
    for profile in profiles:
        (profile / "config.yaml").write_text("model: {default: m}\nsecrets: {inherit_env: [ODD_KEY]}\n", encoding="utf-8")
    return profiles, looks


@pytest.mark.asyncio
async def test_the_start_first_looks_at_every_served_profiles_plugins_off_the_loop(tmp_path, monkeypatch):
    from gateway import run_bootstrap

    runner, home = _runner(tmp_path, monkeypatch)
    _profiles, looks = _served_with_a_plugin(home, monkeypatch)
    decided = []

    async def attach(*_args):  # the step after the settings check that reads every served profile first
        decided.append(dict(looks))
        return True

    monkeypatch.setattr("gateway.run._host_attach_or_none", attach)
    monkeypatch.setattr(run_bootstrap, "_start_gateway_own_process_env", lambda: None)
    monkeypatch.setattr(run_bootstrap, "_start_gateway_early_environment_probe", lambda: None)
    monkeypatch.setattr("tools.spawn_nofork.install_process_hook", lambda: None)
    assert await run_bootstrap._start_gateway_runtime(runner.config) is True

    [looked] = decided
    assert {"alpha", "beta", home.name} <= looked.keys()
    assert threading.get_ident() not in {thread for threads in looked.values() for thread in threads}


@pytest.mark.asyncio
async def test_a_first_message_looks_at_the_profiles_plugins_off_the_loop(tmp_path, monkeypatch):
    runner, home = _runner(tmp_path, monkeypatch)
    [alpha, _beta], looks = _served_with_a_plugin(home, monkeypatch)
    handled = []

    async def handle(_event):
        handled.append(env_inherit.hermes_home_key(alpha) in env_inherit._USER_PLATFORM_ENV)

    monkeypatch.setattr(runner, "_handle_message", handle)
    monkeypatch.setattr(runner, "_admit_primary_source", lambda _source, _home: alpha)
    handler = runner._make_default_profile_message_handler()
    await handler(SimpleNamespace(source=SimpleNamespace(), text="hi"))

    assert handled == [True]
    assert looks["alpha"] and threading.get_ident() not in {thread for threads in looks.values() for thread in threads}
