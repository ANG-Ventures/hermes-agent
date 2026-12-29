"""A served profile's re-scan builds no secret scope on the event loop.

A slow build there (``secrets.inherit_env``, 2026-12-29) held the loop for 10 s at 04:34 (t_487f7e0d).
"""
import threading
from unittest.mock import patch

import pytest

from agent.prepared_scopes import prepared_for
from agent.secret_sources import registry
from agent.secret_sources.base import FetchResult
from hermes_cli import env_loader, secret_snapshot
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
