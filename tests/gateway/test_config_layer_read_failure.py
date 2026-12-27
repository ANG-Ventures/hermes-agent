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
