"""A served profile's re-scan builds no secret scope on the event loop.

A slow build there (``secrets.inherit_env``, 2026-12-29) held the loop for 10 s at 04:34 (t_487f7e0d).
"""
import threading
from unittest.mock import patch

import pytest

from hermes_cli import secret_snapshot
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
