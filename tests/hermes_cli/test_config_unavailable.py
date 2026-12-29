"""``group_sessions.recall_scope: sender`` is refused where a config is loaded to run: it is not available yet."""
from __future__ import annotations

import os

import pytest
from unittest.mock import AsyncMock

from tests.gateway.test_multiplex_hot_serve import _mkprofile, _runner

NOT_AVAILABLE = "recall_scope: sender is not available in this version"
SENDER = "group_sessions:\n  recall_scope: sender\n"
# Every way a config can say it: (config.yaml, the administrator's managed config.yaml).
SPELLINGS = {
    "plain": (SENDER, None),
    "case-and-spaces": ("group_sessions:\n  recall_scope: ' Sender '\n", None),
    "flow-mapping": ("{group_sessions: {recall_scope: SENDER, recall_operators: ['telegram:1']}}\n", None),
    "env-reference": ("group_sessions:\n  recall_scope: ${RECALL_SCOPE_FOR_TEST}\n", None),
    "managed-over-shared": ("group_sessions:\n  recall_scope: shared\n", SENDER),
    "managed-without-a-user-config": (None, SENDER),
}
ALLOWED = {
    "missing-file": None,
    "empty": "",
    "no-section": "model:\n  default: m\n",
    "shared": "group_sessions:\n  recall_scope: shared\n",
    "blank": "group_sessions:\n  recall_scope:\n",
    "other-keys": "group_sessions:\n  recall_operators: ['telegram:1']\n  memory_capture: false\n",
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("RECALL_SCOPE_FOR_TEST", "sender")
    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    return home


def _write(home, monkeypatch, user, managed=None):
    if user is not None:
        (home / "config.yaml").write_text(user, encoding="utf-8")
    if managed is not None:
        folder = home.parent / "managed"
        folder.mkdir()
        (folder / "config.yaml").write_text(managed, encoding="utf-8")
        monkeypatch.setenv("HERMES_MANAGED_DIR", os.fspath(folder))


async def _start_gateway(monkeypatch, tmp_path):
    """``start_gateway`` up to the first step that could stop a running gateway, which must not be reached."""
    from gateway.config import GatewayConfig
    from gateway.run import start_gateway

    reached = AssertionError("startup went on past the config verdict")
    monkeypatch.setattr("gateway.run._host_attach_or_none", AsyncMock(side_effect=reached))
    monkeypatch.setattr("tools.skills_sync.sync_skills", lambda quiet=True: None)
    monkeypatch.setattr("hermes_logging.setup_logging", lambda hermes_home, mode: tmp_path)
    monkeypatch.setattr("hermes_logging._add_rotating_handler", lambda *args, **kwargs: None)
    await start_gateway(config=GatewayConfig(multiplex_profiles=False), replace=True, verbosity=None)


@pytest.mark.parametrize("user, managed", SPELLINGS.values(), ids=SPELLINGS)
def test_every_spelling_is_refused_by_the_config_guard(home, monkeypatch, capsys, user, managed):
    """The guard shared by the gateway process, ``hermes serve``, one-shot runs and cron."""
    from gateway.run import _guard_corrupt_user_config

    _write(home, monkeypatch, user, managed)
    with pytest.raises(SystemExit) as exc:
        _guard_corrupt_user_config()
    assert exc.value.code == 2
    assert NOT_AVAILABLE in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("user, managed", SPELLINGS.values(), ids=SPELLINGS)
async def test_every_spelling_stops_the_gateway_start(home, monkeypatch, capsys, tmp_path, user, managed):
    """``hermes gateway run`` does not pass the guard above: it exits EX_CONFIG, so its unit parks."""
    from gateway.restart import GATEWAY_FATAL_CONFIG_EXIT_CODE

    _write(home, monkeypatch, user, managed)
    with pytest.raises(SystemExit) as exc:
        await _start_gateway(monkeypatch, tmp_path)
    assert exc.value.code == GATEWAY_FATAL_CONFIG_EXIT_CODE
    assert NOT_AVAILABLE in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("user", ALLOWED.values(), ids=ALLOWED)
async def test_a_config_without_the_setting_loads_as_before(home, monkeypatch, tmp_path, user):
    from gateway.run import _guard_corrupt_user_config
    from hermes_cli.config import validate_config_structure

    _write(home, monkeypatch, user)
    _guard_corrupt_user_config()
    assert not [issue for issue in validate_config_structure() if "recall_scope" in issue.message]
    with pytest.raises(AssertionError, match="past the config verdict"):
        await _start_gateway(monkeypatch, tmp_path)


def test_ignoring_the_user_config_drops_its_setting_but_not_the_managed_one(home, monkeypatch):
    from hermes_cli.config import InvalidUserConfigError, require_parseable_user_config

    _write(home, monkeypatch, SENDER)
    require_parseable_user_config(ignore_user_config=True)
    _write(home, monkeypatch, None, SENDER)
    with pytest.raises(InvalidUserConfigError, match=NOT_AVAILABLE):
        require_parseable_user_config(ignore_user_config=True)


def test_doctor_and_the_startup_warnings_name_the_setting(home, monkeypatch):
    from hermes_cli.config import validate_config_structure

    _write(home, monkeypatch, SENDER)
    assert [i.severity for i in validate_config_structure() if NOT_AVAILABLE in i.message] == ["error"]


def _patch(sets):
    from hermes_cli.config_store import ConfigStore
    ConfigStore.active().patch_keys(set_keys=sets)


def _cli_set(key, value):
    from argparse import Namespace

    from hermes_cli.config import config_command
    config_command(Namespace(config_command="set", key=key, value=value, force=True))


def _dashboard(doc):
    import asyncio

    from hermes_cli.web_routers.config_env import ConfigUpdate, update_config
    asyncio.run(update_config(ConfigUpdate(config=doc)))


def _document(doc):
    from hermes_cli.config import atomic_config_replace, get_config_path
    atomic_config_replace(get_config_path(), doc)


def _create(doc):
    from hermes_cli.config import atomic_config_write, get_config_path
    get_config_path().unlink()
    atomic_config_write(get_config_path(), doc, create_only=True)


KEY = "group_sessions.recall_scope"
WRITERS = {
    "config-set": lambda scope: _cli_set(KEY, scope),
    "config-set-section": lambda scope: _cli_set("group_sessions", f"{{recall_scope: {scope}}}"),
    "patch-keys": lambda scope: _patch({KEY: scope}),
    "patch-section": lambda scope: _patch({"group_sessions": {"recall_scope": scope}, "timezone": "UTC"}),
    "dashboard": lambda scope: _dashboard({"group_sessions": {"recall_scope": scope}}),
    "document": lambda scope: _document({"group_sessions": {"recall_scope": scope}}),
    "create": lambda scope: _create({"group_sessions": {"recall_scope": scope}}),
}


@pytest.mark.parametrize("write", WRITERS.values(), ids=WRITERS)
def test_no_writer_saves_the_setting(home, monkeypatch, capsys, write):
    from fastapi import HTTPException

    from hermes_cli.config import read_user_config_raw
    from hermes_cli.config_backend import ConfigValueError

    _write(home, monkeypatch, "timezone: Asia/Tokyo\n")
    with pytest.raises((ConfigValueError, HTTPException, SystemExit)) as exc:
        write(" Sender ")
    said = getattr(exc.value, "detail", None) or f"{exc.value}{capsys.readouterr().err}"
    assert NOT_AVAILABLE in said
    assert "group_sessions" not in read_user_config_raw()

    _write(home, monkeypatch, "timezone: Asia/Tokyo\n")
    write("shared")
    assert read_user_config_raw()["group_sessions"] == {"recall_scope": "shared"}


def test_a_config_that_already_has_it_can_still_be_edited_and_repaired(home, monkeypatch, capsys):
    from hermes_cli.config import read_user_config_raw, unset_config_value

    _write(home, monkeypatch, SENDER)
    _cli_set("timezone", "UTC")
    _dashboard({"timezone": "Asia/Tokyo"})
    assert read_user_config_raw()["timezone"] == "Asia/Tokyo"
    with pytest.raises(SystemExit):
        _cli_set(KEY, "sender")
    assert NOT_AVAILABLE in capsys.readouterr().err
    unset_config_value(KEY)
    assert "recall_scope" not in (read_user_config_raw().get("group_sessions") or {})
    _write(home, monkeypatch, SENDER)
    _cli_set(KEY, "shared")
    assert read_user_config_raw()["group_sessions"]["recall_scope"] == "shared"


def test_a_served_profile_that_asks_for_it_stops_the_start(tmp_path, monkeypatch, capsys):
    from hermes_cli.config_unavailable import exit_on_unavailable_settings

    _runner_, root = _runner(tmp_path, monkeypatch)
    beta = _mkprofile(root, "beta")
    exit_on_unavailable_settings([root, beta])
    (beta / "config.yaml").write_text(SENDER, encoding="utf-8")
    with pytest.raises(SystemExit):
        exit_on_unavailable_settings([root, beta])
    assert str(beta / "config.yaml") in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_profile_served_later_is_refused_and_a_live_edit_keeps_the_last_good_config(tmp_path, monkeypatch):
    from gateway.run import MultiplexConfigError
    from gateway.run_platform_reconcile import PlatformConfigUnreadable

    runner, root = _runner(tmp_path, monkeypatch)
    runner._register_config_hooks = lambda *a, **kw: None
    runner._busy_text_modes_by_profile, runner._busy_input_modes_by_profile = {}, {}
    beta = _mkprofile(root, "beta")
    runner._profile_configs = {"beta": await runner._load_secondary_profile_config("beta", beta)}
    (beta / "config.yaml").write_text(SENDER, encoding="utf-8")
    with pytest.raises(PlatformConfigUnreadable, match=NOT_AVAILABLE):
        await runner._load_secondary_profile_config("beta", beta)
    runner._profile_configs = {}
    with pytest.raises(MultiplexConfigError, match=NOT_AVAILABLE):
        await runner._load_secondary_profile_config("beta", beta)
