"""A layer the gateway loader expects and cannot read is never left out of the policy it publishes.

The loader merges gateway.json, the user's config.yaml and the administrator's managed config.yaml.
A live refresh (``load_gateway_config(strict=True)``) that cannot read one of them keeps the last good
policy and does not record the file version, so the next event reads again. A first load that cannot
read the managed layer does not apply config.yaml without it. Real files, the real loader and the real
refresh; only the one read is made to fail (EMFILE, as when the process is out of file descriptors).
"""

import builtins
import errno
import itertools
import json
import logging
import os
import time
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

from gateway import config_loader
from gateway.config import Platform, load_gateway_config
from gateway.platforms._shared import mark_live_gate_baseline, refresh_live_gate_extra
from hermes_cli import managed_scope

_WRITES = itertools.count()
GATE_VARS = ("DISCORD_ALLOWED_USERS", "DISCORD_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS")
ALLOW_ALL = "GATEWAY_ALLOW_ALL_USERS"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    home, managed = tmp_path / "home", tmp_path / "managed"
    home.mkdir()
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(config_loader, "_BRIDGED_ALLOW_ALL_USERS", False)
    for var in GATE_VARS:  # setenv first so teardown also removes what the loader bridges in
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)
        monkeypatch.setenv(f"HERMES_BRIDGED_{var}", "")
        monkeypatch.delenv(f"HERMES_BRIDGED_{var}")
    managed_scope.invalidate_managed_cache()
    yield SimpleNamespace(user=home / "config.yaml", managed=managed / "config.yaml", legacy=home / "gateway.json")
    managed_scope.invalidate_managed_cache()


def _write(path, doc):
    path.write_text(json.dumps(doc) if path.suffix == ".json" else yaml.safe_dump(doc), encoding="utf-8")
    # Distinct, settled mtimes: two rewrites in one test never share a stat signature.
    stamp = time.time_ns() - 10_000_000_000 + next(_WRITES) * 1_000_000
    os.utime(path, ns=(stamp, stamp))


def _user(allow_from, **root):
    return {"platforms": {"discord": {"enabled": True}}, "discord": {"allow_from": allow_from}, **root}


@pytest.fixture
def unreadable(monkeypatch):
    """``unreadable(path)``: every read of *path* fails with EMFILE until the returned list is cleared;
    the list counts the failed reads."""
    def arm(path):
        failed = [str(path)]
        real_open, real_parse = builtins.open, managed_scope._parse_managed_config

        def out_of_descriptors(target):
            if failed and str(target) == failed[0]:
                failed.append(target)
                raise OSError(errno.EMFILE, "Too many open files", str(target))

        def guarded_open(file, *args, **kwargs):
            out_of_descriptors(file)
            return real_open(file, *args, **kwargs)

        def guarded_parse(target):  # the managed file is read with Path.read_text
            out_of_descriptors(target)
            return real_parse(target)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(managed_scope, "_parse_managed_config", guarded_parse)
        return failed
    return arm


def _connected():
    """What an adapter keeps of its connect: the platform config the loader built, and its baseline."""
    adapter = SimpleNamespace(platform=Platform.DISCORD, name="discord",
                              config=load_gateway_config().platforms[Platform.DISCORD])
    mark_live_gate_baseline(adapter)
    return adapter


def _refresh(adapter):
    return refresh_live_gate_extra(adapter, ("allow_from",))


def test_one_failed_read_of_the_managed_overlay_does_not_admit_everyone(_home, unreadable, caplog):
    """The user's ``allow_all_users: true`` is denied by the administrator. One EMFILE on the managed
    file during a refresh must not publish the user's grant, and the next event must read again."""
    _write(_home.user, _user(["111"]))
    _write(_home.managed, {"allow_all_users": False})
    adapter = _connected()
    baseline = adapter._live_gate_version
    assert os.environ.get(ALLOW_ALL) is None

    _write(_home.user, _user(["111", "222"], allow_all_users=True))
    _write(_home.managed, {"allow_all_users": False, "timezone": "UTC"})  # a new version: read from disk
    failed = unreadable(_home.managed)
    caplog.set_level(logging.WARNING, logger="gateway.platforms._shared")
    assert [_refresh(adapter) for _ in range(3)] == [False, False, False]
    assert len(failed) - 1 >= 3  # every event asked again
    assert os.environ.get(ALLOW_ALL) is None
    assert adapter.config.extra["allow_from"] == "111"  # the last good list
    assert adapter._live_gate_version == baseline
    assert len([r for r in caplog.records if "keeping the current allowlists" in r.getMessage()]) == 1

    failed.clear()  # descriptors are back: the same edit is applied with no second write
    assert _refresh(adapter) is True
    assert os.environ.get(ALLOW_ALL) is None  # the administrator's deny holds
    assert adapter.config.extra["allow_from"] == "111,222"


@pytest.mark.parametrize("layer", ["user", "managed", "legacy"])
def test_a_strict_load_raises_when_a_layer_cannot_be_read(_home, unreadable, layer):
    """Each layer the loader merges: unreadable means no config, never a config without that layer."""
    _write(_home.legacy, {"platforms": {"discord": {"enabled": True, "extra": {"require_mention": True}}}})
    _write(_home.user, _user(["111"], allow_all_users=True))
    _write(_home.managed, {"allow_all_users": False})
    assert load_gateway_config(strict=True).platforms[Platform.DISCORD].extra["require_mention"] is True
    assert os.environ.get(ALLOW_ALL) is None

    managed_scope.invalidate_managed_cache()
    failed = unreadable(getattr(_home, layer))
    with pytest.raises(OSError if layer != "managed" else config_loader.ManagedConfigUnreadable) as raised:
        load_gateway_config(strict=True)
    assert errno.EMFILE in (getattr(raised.value, "errno", None), getattr(raised.value.__cause__, "errno", None))
    assert len(failed) > 1
    assert os.environ.get(ALLOW_ALL) is None


@pytest.mark.parametrize("layer", ["user", "managed", "legacy"])
def test_a_refresh_keeps_the_last_good_policy_and_asks_again(_home, unreadable, layer):
    _write(_home.legacy, {"platforms": {"discord": {"enabled": True, "extra": {"require_mention": True}}}})
    _write(_home.user, _user(["111"]))
    _write(_home.managed, {"allow_all_users": False})
    adapter = _connected()
    baseline, extra = adapter._live_gate_version, dict(adapter.config.extra)

    _write(_home.user, _user(["111", "222"], allow_all_users=True))
    managed_scope.invalidate_managed_cache()
    failed = unreadable(getattr(_home, layer))
    assert [_refresh(adapter), _refresh(adapter)] == [False, False]
    assert (adapter.config.extra, adapter._live_gate_version, os.environ.get(ALLOW_ALL)) == (extra, baseline, None)

    failed.clear()
    assert _refresh(adapter) is True
    assert (adapter.config.extra["allow_from"], os.environ.get(ALLOW_ALL)) == ("111,222", None)
    assert adapter._live_gate_version != baseline


@pytest.mark.parametrize("broken", ["emfile", "not a mapping", "bad yaml"])
def test_a_first_load_does_not_apply_config_yaml_without_its_managed_layer(_home, unreadable, caplog, broken):
    """Fail closed at start: the grant, the list and the platform config.yaml alone enables are not live;
    the config says it was not read, which is what the platform watcher retries on."""
    _write(_home.user, _user(["111"], allow_all_users=True))
    if broken == "emfile":
        _write(_home.managed, {"allow_all_users": False})
        unreadable(_home.managed)
    else:
        _home.managed.write_text("- 1\n" if broken == "not a mapping" else "allow_all_users: [unclosed\n", encoding="utf-8")
    caplog.set_level(logging.ERROR, logger="gateway.config")
    config = load_gateway_config()
    assert config.yaml_unreadable is True
    assert os.environ.get(ALLOW_ALL) is None
    assert os.environ.get("DISCORD_ALLOWED_USERS") is None
    assert Platform.DISCORD not in config.platforms
    assert len([r for r in caplog.records if "is not applied without it" in r.getMessage()]) == 1


def test_a_first_load_with_no_managed_file_reads_config_yaml_as_before(_home):
    _write(_home.user, _user(["111"], allow_all_users=True))
    config = load_gateway_config()
    assert (config.yaml_unreadable, os.environ.get(ALLOW_ALL)) == (False, "true")
    assert config.platforms[Platform.DISCORD].extra["allow_from"] == "111"


# ── a served (secondary) profile under the multiplexer ──────────────────────────────────────────


async def _secondary(tmp_path, monkeypatch, config):
    """A multiplexer serving profile ``alpha`` whose only platform is in its config.yaml."""
    from tests.gateway.test_multiplex_secondary_connect_parallel import _FakeAsyncAdapter, _make_runner, _mkprofile

    async def connects(adapter, *, is_reconnect=False):
        return True

    runner, root = _make_runner(tmp_path, monkeypatch)
    _mkprofile(root, "alpha", config_yaml=yaml.safe_dump(config))
    runner._create_adapter = lambda platform, cfg: _FakeAsyncAdapter(platform, cfg, connects)
    return runner


TELEGRAM_IN_YAML = {"platforms": {"telegram": {"enabled": True, "token": "tok-alpha"}}}


@pytest.mark.asyncio
async def test_a_secondary_started_without_its_managed_layer_gets_its_yaml_platforms_once_it_reads(
        _home, unreadable, tmp_path, monkeypatch):
    """Prism 5450d2d6c0f2: the start's fallback is not a finished load. The watcher reads again with no edit
    to any file, keeps the fallback while the read still fails, and starts the YAML-only adapter when it works."""
    from tests.gateway.test_multiplex_secondary_connect_parallel import _drain_background_tasks
    runner = await _secondary(tmp_path, monkeypatch, TELEGRAM_IN_YAML)
    _write(_home.managed, {"timezone": "UTC"})
    failed = unreadable(_home.managed)
    try:
        assert await runner._start_secondary_profile_adapters() == 0
        assert runner._profile_configs["alpha"].yaml_unreadable is True
        runner._running = True
        await runner.reconcile_served_profiles(reason="watcher")  # still out of descriptors
        assert "alpha" in runner._served_profile_homes and not runner._profile_adapters.get("alpha")
        assert runner._profile_configs["alpha"].yaml_unreadable is True

        failed.clear()
        await runner.reconcile_served_profiles(reason="watcher")
        assert Platform.TELEGRAM in runner._profile_adapters["alpha"]
        assert runner._profile_configs["alpha"].yaml_unreadable is False
    finally:
        await _drain_background_tasks(runner)


@pytest.mark.asyncio
async def test_an_edit_to_the_managed_file_reaches_a_served_profile(_home, tmp_path, monkeypatch):
    """The watcher's change detector covers the managed config.yaml: the administrator turning a platform
    off stops it on a profile whose own files did not change."""
    from tests.gateway.test_multiplex_secondary_connect_parallel import _drain_background_tasks
    runner = await _secondary(tmp_path, monkeypatch, TELEGRAM_IN_YAML)
    _write(_home.managed, {"timezone": "UTC"})
    try:
        assert await runner._start_secondary_profile_adapters() == 1
        runner._running = True
        await runner.reconcile_served_profiles(reason="watcher")
        adapter = runner._profile_adapters["alpha"][Platform.TELEGRAM]

        _write(_home.managed, {"platforms": {"telegram": {"enabled": False}}})
        await runner.reconcile_served_profiles(reason="watcher")
        assert Platform.TELEGRAM not in runner._profile_adapters.get("alpha", {})
        assert adapter.disconnect_calls == 1
    finally:
        await _drain_background_tasks(runner)


@pytest.mark.asyncio
async def test_a_managed_edit_whose_read_failed_reaches_a_served_profile_with_no_second_edit(
        _home, tmp_path, monkeypatch):
    """Prism db2dfc974c27: the administrator turns a platform off and the reload of that edit cannot parse the
    managed file (EMFILE). The profile keeps its adapter, and the same edit is read again with no other write:
    on the 1st, 2nd, 4th, 8th cycle after it while the read still fails, and applied when it works."""
    from tests.gateway.test_multiplex_secondary_connect_parallel import _drain_background_tasks
    runner = await _secondary(tmp_path, monkeypatch, TELEGRAM_IN_YAML)
    _write(_home.managed, {"timezone": "UTC"})
    parse = managed_scope._parse_managed_config

    def out_of_descriptors(target):  # the signature's own read of the file works
        raise OSError(errno.EMFILE, "Too many open files", str(target))
    try:
        assert await runner._start_secondary_profile_adapters() == 1
        runner._running = True
        await runner.reconcile_served_profiles(reason="watcher")
        adapter = runner._profile_adapters["alpha"][Platform.TELEGRAM]

        _write(_home.managed, {"platforms": {"telegram": {"enabled": False}}})
        monkeypatch.setattr(managed_scope, "_parse_managed_config", out_of_descriptors)
        cycles = [await runner.reconcile_served_profiles(reason="watcher") for _cycle in range(11)]
        assert [number for number, cycle in enumerate(cycles) if cycle.get("unreadable")] == [0, 1, 2, 4, 8]
        assert runner._profile_adapters["alpha"][Platform.TELEGRAM] is adapter and adapter.disconnect_calls == 0

        monkeypatch.setattr(managed_scope, "_parse_managed_config", parse)
        for _cycle in range(8):
            await runner.reconcile_served_profiles(reason="watcher")
        assert Platform.TELEGRAM not in runner._profile_adapters.get("alpha", {})
        assert adapter.disconnect_calls == 1
    finally:
        await _drain_background_tasks(runner)


def test_a_multiplexed_host_rebuilt_on_a_managed_edit_drops_the_grant_that_edit_revoked(_home):
    """Prism c5ca96b756b3: the administrator revokes ``allow_all_users`` and changes a platform setting in one
    edit. The watcher's read of it (the host's, under its bound scope) builds the replacement adapter, whose
    baseline is then the edit: no event reads it again. That same read must take the grant out of the gate env."""
    import tui_gateway.launch_profile_policy as launch_policy
    from agent.secret_scope import reset_multiplex_context, set_multiplex_context
    from gateway.platforms._shared import platform_gate_env
    from gateway.run import _profile_runtime_scope
    from gateway.run_platform_reconcile import GatewayPlatformReconcileMixin

    home = _home.user.parent
    _write(_home.user, {"platforms": {"discord": {"enabled": True}}})
    _write(_home.managed, {"allow_all_users": True})
    _connected()
    assert os.environ.get(ALLOW_ALL) == "true"
    launch_policy.capture_launch_env()  # activation freezes the env with the grant in it
    multiplexed = set_multiplex_context(True)
    try:
        _write(_home.managed, {"allow_all_users": False, "discord": {"reply_prefix": "[ops]"}})
        runner = SimpleNamespace(_multiplex_on=lambda: True, _primary_platform_wanted=lambda platform, config: True)
        fresh = GatewayPlatformReconcileMixin._read_primary_platforms(runner, home, [])[0]
        replacement = SimpleNamespace(platform=Platform.DISCORD, name="discord", config=fresh.platforms[Platform.DISCORD])
        mark_live_gate_baseline(replacement)
        assert _refresh(replacement) is False  # nothing left for an event to read
        with _profile_runtime_scope(home):
            assert platform_gate_env(ALLOW_ALL) == ""
    finally:
        reset_multiplex_context(multiplexed)
    assert os.environ.get(ALLOW_ALL) is None
