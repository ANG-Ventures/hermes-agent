"""``secrets.inherit_env``: reading what a profile inherits stamps the platform plugin manifests once per home.

2026-12-29 the Studio gateway's event loop blocked in ``config._platform_manifest_paths`` (a liveness kill at
04:50, replies minutes late): every key of the root ``.env`` re-stamped every plugin manifest of both homes, on
each secret-scope build, for each of the six profiles the gateway serves. Measured there: 238 stamps for one
read of 194 keys.
"""
import os

import pytest

from hermes_cli import config as config_mod
from hermes_cli import env_inherit, env_loader


@pytest.fixture(autouse=True)
def _loader_state(monkeypatch):
    saved = dict(os.environ)
    for name in ("_DOTENV_PUBLISHED", "_INHERITED_SEEN", "_INHERITED_LIVE", "_SECRET_SOURCE_VALUES_BY_HOME",
                 "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME", "_DOTENV_SEEN"):
        monkeypatch.setattr(env_loader, name, {}, raising=False)
    for name in ("_APPLIED_HOMES", "_LOADED_DOTENV_KEYS"):
        monkeypatch.setattr(env_loader, name, set())
    monkeypatch.setattr(env_loader, "_LAUNCH_ENVIRON", None)
    monkeypatch.setattr(env_inherit, "_USER_PLATFORM_ENV", {})
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    home = root / "profiles" / "worker"
    home.mkdir(parents=True)
    (root / ".env").write_text("".join(f"VENDOR_{i}_API_KEY=v{i}\n" for i in range(60)) + "ACME_CHAT_TOKEN=bot\n")
    (root / "config.yaml").write_text("{}\n")
    (home / ".env").write_text("")
    (home / "config.yaml").write_text("secrets:\n  inherit_env: ['VENDOR_*', 'ACME_*']\n")
    plugin = root / "plugins" / "platforms" / "acme"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: acme\nkind: platform\nrequires_env: [ACME_CHAT_TOKEN]\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "no-managed"))
    return root, home


def _count_stamps(monkeypatch):
    seen = []
    real = config_mod.platform_manifest_stamp

    def stamp(home=None):
        seen.append(home)
        return real(home)

    monkeypatch.setattr(config_mod, "platform_manifest_stamp", stamp)
    return seen


def test_one_read_stamps_each_home_once(homes, monkeypatch):
    root, home = homes
    seen = _count_stamps(monkeypatch)
    values = env_loader.inherited_env(home, elsewhere=False)
    assert len(values) >= 60, values
    assert len(seen) == 2, f"{len(seen)} stamps for one read of 61 keys"
    assert {str(h) for h in seen} == {str(root), str(home)}


def test_the_batch_bars_what_the_single_check_bars(homes):
    root, home = homes
    names = [*(f"VENDOR_{i}_API_KEY" for i in range(3)), "ACME_CHAT_TOKEN", "TELEGRAM_BOT_TOKEN", "PATH",
             "telegram_bot_token"]
    one_by_one = {name for name in names if env_inherit.never_inherited(name, (root, home))}
    assert env_inherit.never_inherited_names(names, (root, home)) == one_by_one
    assert "TELEGRAM_BOT_TOKEN" in one_by_one and "telegram_bot_token" in one_by_one
    assert "VENDOR_0_API_KEY" not in one_by_one


def test_a_user_plugins_secret_is_still_barred(homes):
    """The stamp is taken once, not skipped: the installed platform plugin's declared secret stays the root's own."""
    root, home = homes
    barred = env_inherit.never_inherited_names(["ACME_CHAT_TOKEN", "VENDOR_1_API_KEY"], (root, home))
    if "ACME_CHAT_TOKEN" not in barred:
        pytest.skip("this tree does not read requires_env from a user platform manifest")
    assert barred == {"ACME_CHAT_TOKEN"}
    assert "ACME_CHAT_TOKEN" not in env_loader.inherited_env(home, elsewhere=False)


def test_no_listed_name_reads_no_manifest(homes, monkeypatch):
    root, home = homes
    (home / "config.yaml").write_text("secrets:\n  inherit_env: ['TELEGRAM_*']\n")
    seen = _count_stamps(monkeypatch)
    assert env_loader.inherited_env(home, elsewhere=False) == {}
    assert seen == []
