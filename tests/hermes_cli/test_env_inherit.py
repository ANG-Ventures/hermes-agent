"""``secrets.inherit_env``: a named profile takes the root ``.env`` names it lists, and only those, whether the
profile is this process's own (``load_hermes_dotenv``) or one of several a gateway serves (its secret scope)."""
import asyncio
import gc
import itertools
import logging
import os
import threading
from types import SimpleNamespace

import pytest

from agent.secret_sources.base import FetchResult
from hermes_cli import env_inherit, env_loader
from hermes_cli.config import get_env_value_prefer_dotenv, reload_env
from hermes_cli.secret_snapshot import Layer, build_profile_secret_snapshot
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

ROOT_ENV = "OPENROUTER_API_KEY=root-or\nCLAUDE_POOL_KEY=root-pool\nXAI_API_KEY=root-xai\n"
FAKE_ON = "\n  fake:\n    enabled: true"


@pytest.fixture(autouse=True)
def _loader_state(monkeypatch):
    saved = dict(os.environ)
    for name in ("_DOTENV_PUBLISHED", "_INHERITED_SEEN", "_INHERITED_LIVE", "_SECRET_SOURCE_VALUES_BY_HOME",
                 "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME", "_DOTENV_SEEN",
                 "_DOTENV_LAYERS", "_LAST_LOAD"):
        monkeypatch.setattr(env_loader, name, {}, raising=False)
    for name in ("_APPLIED_HOMES", "_LOADED_DOTENV_KEYS"):
        monkeypatch.setattr(env_loader, name, set())
    monkeypatch.setattr(env_loader, "_LAUNCH_ENVIRON", None)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    root.mkdir()
    (root / ".env").write_text(ROOT_ENV)
    (root / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "no-managed"))
    return root


def _profile(root, name, patterns=None, env=""):
    home = root / "profiles" / name
    home.mkdir(parents=True)
    (home / ".env").write_text(env)
    listed = "" if patterns is None else f"secrets:\n  inherit_env: {patterns}\n"
    (home / "config.yaml").write_text(listed or "{}\n")
    return home


def _scope(home):
    return build_profile_secret_snapshot(home, process_home=False)


def _load(home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(home))
    env_loader.load_hermes_dotenv(hermes_home=home)
    return os.environ


def _fill_only_source(monkeypatch, secrets, override=False):
    """A secret source that never overrides a value the environment already has, unless *override*."""
    from agent.secret_sources import registry

    class Fake:
        name, label, shape = "fake", "Fake", "mapped"

        def override_existing(self, _cfg):
            return override

        def protected_env_vars(self, _cfg):
            return ()

    monkeypatch.setattr(registry, "_ordered_enabled_sources", lambda _cfg, **_kw: [Fake()])
    monkeypatch.setattr(registry, "_fetch_with_timeout", lambda *_a: FetchResult(secrets=dict(secrets)))


def test_a_listed_name_is_inherited_and_an_unlisted_one_is_not(root, monkeypatch):
    home = _profile(root, "a", '[OPENROUTER_API_KEY, "CLAUDE_*"]', "OWN=1\n")

    snap = _scope(home)
    assert snap.as_env() == {"OPENROUTER_API_KEY": "root-or", "CLAUDE_POOL_KEY": "root-pool", "OWN": "1"}
    assert snap.provenance["CLAUDE_POOL_KEY"] is Layer.INHERITED_DOTENV

    env = _load(home, monkeypatch)
    assert (env["OPENROUTER_API_KEY"], env["CLAUDE_POOL_KEY"], env.get("XAI_API_KEY")) == ("root-or", "root-pool", None)
    assert (home / ".env").read_text() == "OWN=1\n"


@pytest.mark.parametrize("patterns", [None, "[]", '["*"]', '["?*", "[A-Z]*"]', "OPENROUTER_API_KEY"])
def test_no_list_an_empty_one_or_a_bare_wildcard_inherits_nothing(root, monkeypatch, patterns):
    home = _profile(root, "a", patterns, "OWN=1\n")

    assert _scope(home).as_env() == {"OWN": "1"}
    assert "OPENROUTER_API_KEY" not in _load(home, monkeypatch)


@pytest.mark.parametrize("own", ["mine", ""])  # a blank line is the profile's own choice too
def test_the_profiles_own_line_wins(root, monkeypatch, own):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", f"OPENROUTER_API_KEY={own}\n")

    assert _scope(home).values["OPENROUTER_API_KEY"] == own
    assert _load(home, monkeypatch)["OPENROUTER_API_KEY"] == own


def test_a_second_profile_does_not_see_the_firsts_names(root, monkeypatch):
    first, second = _profile(root, "a", "[OPENROUTER_API_KEY]"), _profile(root, "b", "[XAI_API_KEY]")
    third = _profile(root, "c")
    _load(first, monkeypatch)

    assert _scope(first).as_env() == {"OPENROUTER_API_KEY": "root-or"}
    assert _scope(second).as_env() == {"XAI_API_KEY": "root-xai"}
    assert _scope(third).as_env() == {}
    assert "OPENROUTER_API_KEY" in env_loader.launch_dotenv_keys()  # stripped from a routed profile's child
    env = _load(second, monkeypatch)
    assert (env.get("OPENROUTER_API_KEY"), env["XAI_API_KEY"]) == (None, "root-xai")


@pytest.mark.parametrize("make", ["missing", "unreadable"])
def test_no_root_file_inherits_nothing_and_logs_once_without_values(root, monkeypatch, caplog, make):
    home = _profile(root, "a", "[OPENROUTER_API_KEY, XAI_API_KEY]", "OWN=1\n")
    (root / ".env").unlink()
    if make == "unreadable":
        (root / ".env").mkdir()

    with caplog.at_level(logging.WARNING):
        assert _scope(home).as_env() == {"OWN": "1"}
        assert "OPENROUTER_API_KEY" not in _load(home, monkeypatch)
        _scope(home)

    lines = [r.getMessage() for r in caplog.records if "inherit_env" in r.getMessage()]
    assert len(lines) == 1 and "2 secrets.inherit_env" in lines[0] and "OPENROUTER" not in lines[0]


def test_platform_process_and_launch_only_names_are_never_inherited(root, monkeypatch):
    denied = ["TELEGRAM_BOT_TOKEN", "DISCORD_BOT_TOKEN", "HASS_TOKEN", "LINE_CHANNEL_SECRET", "API_SERVER_KEY",
              "GATEWAY_ALLOW_ALL_USERS", "ACME_CHAT_TOKEN", "HERMES_MANAGED_DIR", "HERMES_KANBAN_DB", "TERMINAL_ENV",
              "HERMES_CONFIG_BACKEND", "HERMES_DASHBOARD_SESSION_TOKEN", "A2A_TRUSTED_PEERS", "ACME_ALLOWED_USERS"]
    (root / ".env").write_text(ROOT_ENV + "".join(f"{name}=root-secret\n" for name in denied))
    plugin = root / "plugins" / "acme"  # a platform plugin only the root profile has
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: acme\nkind: platform\nrequires_env: [ACME_CHAT_TOKEN]\n")
    home = _profile(root, "a", '["*_*", "*A*", "*E*", "*O*"]')

    assert _scope(home).as_env() == {
        "OPENROUTER_API_KEY": "root-or", "CLAUDE_POOL_KEY": "root-pool", "XAI_API_KEY": "root-xai"}
    assert "root-secret" not in _load(home, monkeypatch).values()


def test_the_root_profile_ignores_the_setting(root, monkeypatch):
    (root / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]\n")
    assert env_loader.inherited_env(root) == {}
    assert _scope(root).provenance["OPENROUTER_API_KEY"] is Layer.PROFILE_DOTENV


def test_a_rotated_or_removed_root_key_is_followed(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY, XAI_API_KEY]")
    monkeypatch.setenv("XAI_API_KEY", "shell")
    env = _load(home, monkeypatch)
    frozen = dict(env)  # what multiplexing keeps as the launch profile's env
    assert env["XAI_API_KEY"] == "root-xai"  # over the shell, as the profile's own .env is

    (root / ".env").write_text("OPENROUTER_API_KEY=rotated\n")
    assert get_env_value_prefer_dotenv("OPENROUTER_API_KEY") == "rotated"
    assert reload_env() == 2
    assert (env["OPENROUTER_API_KEY"], env["XAI_API_KEY"]) == ("rotated", "shell")

    (root / ".env").write_text("")
    assert get_env_value_prefer_dotenv("OPENROUTER_API_KEY") is None
    launch = build_profile_secret_snapshot(home, process_home=True, launch_env=frozen)
    assert "OPENROUTER_API_KEY" not in launch.values and launch.values["XAI_API_KEY"] == "shell"
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert "OPENROUTER_API_KEY" not in env


def test_a_key_moved_into_the_profiles_own_file_survives_reload(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    env = _load(home, monkeypatch)
    (home / ".env").write_text("OPENROUTER_API_KEY=root-or\n")
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "root-or"
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert env["OPENROUTER_API_KEY"] == "root-or"


def test_templates_resolve_in_the_file_that_wrote_them(root, monkeypatch):
    (root / ".env").write_text("SEED=s\nXAI_API_KEY=${SEED}-x\nCLAUDE_POOL_KEY=${ONLY_CHILD:-none}\n")
    home = _profile(root, "a", "[XAI_API_KEY, CLAUDE_POOL_KEY]", "ONLY_CHILD=c\nMINE=${XAI_API_KEY}!\n")
    want = {"XAI_API_KEY": "s-x", "CLAUDE_POOL_KEY": "none", "ONLY_CHILD": "c", "MINE": "s-x!"}

    assert _scope(home).as_env() == want
    env = _load(home, monkeypatch)
    assert {name: env.get(name) for name in (*want, "SEED")} == {**want, "SEED": None}


@pytest.mark.parametrize("shell", [None, "shell"])
def test_a_secret_source_beats_an_inherited_value_on_every_load(root, monkeypatch, shell):
    home = _profile(root, "a", "[OPENROUTER_API_KEY, XAI_API_KEY]" + FAKE_ON)
    if shell:
        monkeypatch.setenv("OPENROUTER_API_KEY", shell)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    for _load_number in range(2):
        env = _load(home, monkeypatch)
        assert (env["OPENROUTER_API_KEY"], env["XAI_API_KEY"]) == (shell or "vault", "root-xai")
    launch = build_profile_secret_snapshot(home, process_home=True, launch_env=dict(env))
    assert launch.values["OPENROUTER_API_KEY"] == (shell or "vault")


def test_a_list_alone_is_no_source_to_wait_for(root):
    assert env_loader.secret_sources_ready(_profile(root, "a", "[XAI_API_KEY]"))


def test_an_override_naming_the_profile_reads_the_same_answer(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    monkeypatch.setenv("HERMES_HOME", str(root))
    token = set_hermes_home_override(str(home))
    try:
        assert get_env_value_prefer_dotenv("OPENROUTER_API_KEY") == "root-or"
        assert get_env_value_prefer_dotenv("XAI_API_KEY") is None
    finally:
        reset_hermes_home_override(token)


def test_a_reload_after_the_root_key_goes_gives_the_shell_value_back(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    monkeypatch.setenv("OPENROUTER_API_KEY", "shell")
    env = _load(home, monkeypatch)
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "root-or"
    (root / ".env").write_text("")
    for _reload_number in range(2):
        reload_env()
        assert env["OPENROUTER_API_KEY"] == "shell"


def test_a_name_off_the_list_is_gone_before_the_profiles_own_file_is_read(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", "MINE=${OPENROUTER_API_KEY:-none}\n")
    env = _load(home, monkeypatch)
    assert env["MINE"] == "root-or"
    (home / "config.yaml").write_text("{}\n")
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert (env["MINE"], env.get("OPENROUTER_API_KEY")) == ("none", None)


def test_a_project_env_fills_a_name_no_longer_inherited(root, monkeypatch, tmp_path):
    home, project = _profile(root, "a", "[OPENROUTER_API_KEY]"), tmp_path / "project.env"
    project.write_text("OPENROUTER_API_KEY=project\n")
    env = _load(home, monkeypatch)
    (home / "config.yaml").write_text("{}\n")
    env_loader.load_hermes_dotenv(hermes_home=home, project_env=project)
    assert env["OPENROUTER_API_KEY"] == "project"


def test_the_same_value_moved_into_the_profiles_own_file_beats_a_fill_only_source(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    env = _load(home, monkeypatch)
    (home / ".env").write_text("OPENROUTER_API_KEY=root-or\n")
    (home / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert env["OPENROUTER_API_KEY"] == "root-or" == _scope(home).values["OPENROUTER_API_KEY"]


def test_a_frozen_launch_env_never_gives_back_an_inherited_value_a_source_replaced(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    frozen = dict(_load(home, monkeypatch))
    (home / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert os.environ["OPENROUTER_API_KEY"] == "vault"
    (home / "config.yaml").write_text("{}\n")
    env_loader.reset_secret_source_cache(home)
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert "OPENROUTER_API_KEY" not in os.environ
    assert "OPENROUTER_API_KEY" not in build_profile_secret_snapshot(home, process_home=True, launch_env=frozen).values


def test_an_inherited_key_is_live_to_the_provider_resolver_until_the_root_drops_it(root, monkeypatch):
    from hermes_cli.runtime_provider import _getenv

    home = _profile(root, "a", "[AZURE_ANTHROPIC_KEY]")
    (root / ".env").write_text("AZURE_ANTHROPIC_KEY=root-key\n")
    _load(home, monkeypatch)
    assert _getenv("AZURE_ANTHROPIC_KEY") == "root-key"
    (root / ".env").write_text("")
    assert _getenv("AZURE_ANTHROPIC_KEY") == ""


def test_a_child_started_with_the_inherited_value_does_not_take_it_for_a_shell_export(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY, XAI_API_KEY]" + FAKE_ON)
    from terminal_backends.local import gateway_child_env

    child_env = gateway_child_env(home)
    assert child_env["OPENROUTER_API_KEY"] == "root-or"
    os.environ.update({name: child_env[name] for name in ("OPENROUTER_API_KEY", "XAI_API_KEY")})
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    env = _load(home, monkeypatch)
    assert (env["OPENROUTER_API_KEY"], env["XAI_API_KEY"]) == ("vault", "root-xai")
    (root / ".env").write_text("")
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert "XAI_API_KEY" not in env


def _reset_source_and_load(home):
    env_loader.reset_secret_source_cache(home)
    env_loader.load_hermes_dotenv(hermes_home=home)


def _managed_env(tmp_path, monkeypatch, text):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text(text)
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    return managed / ".env"


def test_a_shell_value_the_root_key_rotates_to_is_still_given_back(root, monkeypatch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    monkeypatch.setenv("OPENROUTER_API_KEY", "shell")
    env = _load(home, monkeypatch)
    for root_env, expected in (("OPENROUTER_API_KEY=shell\n", "shell"), ("", "shell"),
                               ("OPENROUTER_API_KEY=shell\n", "shell"), ("", "shell")):
        (root / ".env").write_text(root_env)
        env_loader.load_hermes_dotenv(hermes_home=home)
        assert env.get("OPENROUTER_API_KEY") == expected


@pytest.mark.parametrize("name", ["AZURE_ANTHROPIC_KEY", "OPENROUTER_API_KEY"])  # the second is one /reload may drop
def test_a_managed_key_is_never_inherited_on_load_or_reload(root, monkeypatch, tmp_path, name):
    from hermes_cli.runtime_provider import _getenv

    (root / ".env").write_text(f"{name}=root-key\n")
    home = _profile(root, "a", f"[{name}]")
    managed = _managed_env(tmp_path, monkeypatch, f"{name}=managed-key\n")
    env = _load(home, monkeypatch)
    assert name not in env_loader.inherited_env(home)
    for _reload_number in range(2):
        assert env[name] == "managed-key" == _scope(home).values[name]
        reload_env()
    managed.unlink()
    reload_env()
    assert env[name] == "root-key"
    managed.write_text(f"{name}=root-key\n")  # pinned to the very value the profile inherited
    reload_env()
    assert env[name] == "root-key" == _getenv(name)
    (root / ".env").write_text("")
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert env[name] == "root-key" == _getenv(name)


def test_a_failed_refresh_leaves_snapshot_readers_on_the_sources_value(root, monkeypatch):
    from agent.secret_sources import registry

    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    env = _load(home, monkeypatch)
    monkeypatch.setattr(registry, "_fetch_with_timeout", lambda *_a: FetchResult(error="down"))
    _reset_source_and_load(home)
    assert env["OPENROUTER_API_KEY"] == "vault" == get_env_value_prefer_dotenv("OPENROUTER_API_KEY")
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "vault" == get_env_value_prefer_dotenv("OPENROUTER_API_KEY")


def test_the_provider_resolver_takes_a_source_value_equal_to_the_inherited_one(root, monkeypatch):
    from hermes_cli.runtime_provider import _getenv

    (root / ".env").write_text("AZURE_ANTHROPIC_KEY=shared\n")
    home = _profile(root, "a", "[AZURE_ANTHROPIC_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"AZURE_ANTHROPIC_KEY": "shared"})
    env = _load(home, monkeypatch)
    assert env["AZURE_ANTHROPIC_KEY"] == "shared" == _getenv("AZURE_ANTHROPIC_KEY")
    (root / ".env").write_text("")
    assert _getenv("AZURE_ANTHROPIC_KEY") == "shared"


@pytest.mark.parametrize("own, pinned", [
    ("", ["OPENROUTER_API_KEY"]), ("OPENROUTER_API_KEY=local\n", ["OPENROUTER_API_KEY"]),
    ("XAI_API_KEY=local\n", ["OPENROUTER_API_KEY", "XAI_API_KEY"])])  # the last is pinned beside a listed name
def test_reload_applies_the_managed_file_last_whatever_the_root_file_has(root, monkeypatch, tmp_path, own, pinned):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", own)
    _managed_env(tmp_path, monkeypatch, "".join(f"{name}=managed\n" for name in pinned))
    env = _load(home, monkeypatch)
    for root_env in (ROOT_ENV, ROOT_ENV, "", ""):
        (root / ".env").write_text(root_env)
        reload_env()
        assert [env.get(name) for name in pinned] == ["managed"] * len(pinned)


@pytest.mark.parametrize("pin, revoked", [("new", True), ("old", False), ("${PART}d", False)])
def test_a_managed_pin_stands_for_an_inherited_value_only_when_it_has_that_value(
        root, monkeypatch, tmp_path, pin, revoked):
    (root / ".env").write_text("OPENROUTER_API_KEY=old\n")
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    _load(home, monkeypatch)
    (root / ".env").write_text("")
    _managed_env(tmp_path, monkeypatch, f"PART=ol\nOPENROUTER_API_KEY={pin}\n")
    assert env_loader.dotenv_value_revoked(home / ".env", "OPENROUTER_API_KEY", "old") is revoked


@pytest.mark.parametrize("file", [".env", ".op.env"])
def test_reload_resolves_a_managed_pin_over_the_files_the_load_read(root, monkeypatch, tmp_path, file):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", "OPENROUTER_API_KEY=local\n")
    with open(home / file, "a") as handle:
        handle.write("PART=org-key\n")
    _managed_env(tmp_path, monkeypatch, "OPENROUTER_API_KEY=${PART:-none}\nXAI_API_KEY=x${XAI_API_KEY}\n")
    monkeypatch.setenv("XAI_API_KEY", "shell")
    env = _load(home, monkeypatch)
    for _reload_number in range(3):
        assert (env["OPENROUTER_API_KEY"], env["XAI_API_KEY"]) == ("org-key", "xshell")
        reload_env()
    if file == ".env":
        for own, expected in (("PART=edited\n", "edited"), ("PART=org-key\n", "org-key"), ("", "none")):
            (home / ".env").write_text(own)
            reload_env()
            assert env["OPENROUTER_API_KEY"] == expected


def test_reload_resolves_a_managed_pin_over_a_source_that_overrides_the_profiles_line(root, monkeypatch, tmp_path):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON, "PART=local\n")
    _managed_env(tmp_path, monkeypatch, "OPENROUTER_API_KEY=${PART}\n")
    _fill_only_source(monkeypatch, {"PART": "vault"}, override=True)
    env = _load(home, monkeypatch)
    for _reload_number in range(3):
        assert env["OPENROUTER_API_KEY"] == "vault"
        reload_env()


def test_a_routed_profiles_managed_pin_resolved_from_its_source_is_not_revoked(root, monkeypatch, tmp_path):
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_cli.runtime_provider import _getenv

    (root / ".env").write_text("OPENROUTER_API_KEY=old\n")
    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON, "PART=local\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    _fill_only_source(monkeypatch, {"PART": "old"}, override=True)
    env_loader.hydrate_profile_secret_sources(home)
    assert _scope(home).values["OPENROUTER_API_KEY"] == "old"
    (root / ".env").write_text("")
    managed = _managed_env(tmp_path, monkeypatch, "OPENROUTER_API_KEY=${PART}\n")
    token, scope = set_hermes_home_override(str(home)), set_secret_scope(_scope(home).as_env(), profile_home=str(home))
    try:
        assert _getenv("OPENROUTER_API_KEY") == "old"
        managed.write_text("OPENROUTER_API_KEY=new\n")
        assert _getenv("OPENROUTER_API_KEY") == ""  # the scope's copy is stale: the pin has another value now
    finally:
        reset_secret_scope(scope)
        reset_hermes_home_override(token)


@pytest.mark.parametrize("reload_with_the_line", [False, True])
def test_reload_keeps_the_shell_value_given_back_after_a_move_to_inheritance(root, monkeypatch, reload_with_the_line):
    monkeypatch.setenv("OPENROUTER_API_KEY", "shell")
    monkeypatch.setattr(env_loader, "_PROCESS_START_ENV", {"OPENROUTER_API_KEY": "shell"})
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", "OPENROUTER_API_KEY=local\n")
    env = _load(home, monkeypatch)
    if reload_with_the_line:
        reload_env()
    (home / ".env").write_text("")
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "root-or"
    (root / ".env").write_text("")
    for _reload_number in range(2):
        reload_env()
        assert env.get("OPENROUTER_API_KEY") == "shell"
    (home / ".env").write_text("OPENROUTER_API_KEY=shell\n")  # the profile's own line again, so deleting it drops it
    reload_env()
    (home / ".env").write_text("")
    reload_env()
    assert "OPENROUTER_API_KEY" not in env


@pytest.mark.parametrize("token", [False, True])  # with the launcher's token set, the load skips .op.env
def test_reload_never_gives_back_a_line_deleted_from_the_profiles_op_env(root, monkeypatch, token):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", "OPENROUTER_API_KEY=local\n" if token else "")
    (home / ".op.env").write_text("OPENROUTER_API_KEY=old\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "old")  # from a parent's load of that line
    monkeypatch.setattr(env_loader, "_PROCESS_START_ENV", {"OPENROUTER_API_KEY": "old"})
    if token:
        monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "launcher")
    env = _load(home, monkeypatch)
    reload_env()
    (home / ".env").write_text("")
    (home / ".op.env").write_text("")
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "root-or"
    (root / ".env").write_text("")
    reload_env()
    assert "OPENROUTER_API_KEY" not in env


@pytest.mark.parametrize("pin", [None, "${OPENROUTER_API_KEY:-none}"])  # the pin shows what the managed file saw
@pytest.mark.parametrize("source", [None, "fill", "override"])
def test_reload_with_no_file_changed_is_a_no_op_whatever_layers_set_a_name(root, monkeypatch, tmp_path, pin, source):
    """Every set of layers that can hold a key, below each kind of source and a managed pin, after one load and two."""
    name = "OPENROUTER_API_KEY"
    home = _profile(root, "a", f"[{name}]" + (FAKE_ON if source else ""))
    if pin:
        _managed_env(tmp_path, monkeypatch, f"XAI_API_KEY={pin}\n{name}={pin}\n")
    if source:
        _fill_only_source(monkeypatch, {name: "vault"}, override=source == "override")
    clean, files = dict(os.environ), {"root": root / ".env", ".env": home / ".env", ".op.env": home / ".op.env",
                                      "project": tmp_path / "project.env"}
    clean.pop(name, None)
    changed = []
    for shell, own, *others in itertools.product((None, "shell"), (None, "", "own"), *[(None, "set")] * 3):
        for loads, token in itertools.product((1, 2), (None, "launcher") if others[1] else (None,)):
            for state in ("_DOTENV_PUBLISHED", "_INHERITED_SEEN", "_INHERITED_LIVE", "_SECRET_SOURCE_VALUES_BY_HOME",
                          "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME", "_DOTENV_SEEN",
                          "_DOTENV_LAYERS", "_LAST_LOAD", "_APPLIED_HOMES", "_LOADED_DOTENV_KEYS"):
                getattr(env_loader, state, {}).clear()
            env_loader._LAUNCH_ENVIRON = None
            launch = {**clean, "HERMES_HOME": str(home), **({name: shell} if shell else {}),
                      **({"OP_SERVICE_ACCOUNT_TOKEN": token} if token else {})}
            os.environ.clear()
            os.environ.update(launch)
            monkeypatch.setattr(env_loader, "_PROCESS_START_ENV", launch)
            values = dict(zip(files, (others[0], own, *others[1:])))
            for layer, value in values.items():
                files[layer].unlink(missing_ok=True)
                if value is not None:
                    files[layer].write_text(f"{name}={value and layer}\n")
            for _load_number in range(loads):
                env_loader.load_hermes_dotenv(hermes_home=home, project_env=files["project"])
            loaded = [os.environ.get(n) for n in (name, "XAI_API_KEY")]
            for _reload_number in range(2):
                reload_env()
                now = [os.environ.get(n) for n in (name, "XAI_API_KEY")]
                if now != loaded:
                    changed.append((shell, values, f"loads={loads} token={token}", loaded, now))
                    break
    assert not changed, f"{len(changed)} layer sets, first: " + "\n".join(map(str, changed[:12]))


@pytest.mark.parametrize("file", [".op.env", "project.env"])
def test_reload_drops_a_line_deleted_from_a_file_it_does_not_load_again(root, monkeypatch, file):
    home = _profile(root, "a", "[XAI_API_KEY]")
    (home / file).write_text("OPENROUTER_API_KEY=beside\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    env_loader.load_hermes_dotenv(hermes_home=home, project_env=home / "project.env")
    reload_env()
    assert os.environ["OPENROUTER_API_KEY"] == "beside"
    (home / ".env").write_text("OPENROUTER_API_KEY=own\n")
    reload_env()
    assert os.environ["OPENROUTER_API_KEY"] == "own"
    (home / ".env").write_text("")
    reload_env()
    assert "OPENROUTER_API_KEY" not in os.environ  # the next load sets it from *file* again
    env_loader.load_hermes_dotenv(hermes_home=home, project_env=home / "project.env")
    assert os.environ["OPENROUTER_API_KEY"] == "beside"
    (home / file).write_text("")
    reload_env()
    assert "OPENROUTER_API_KEY" not in os.environ


@pytest.mark.parametrize("launch", ["local", None])  # a parent's load of the same line, or none and /reload read it
def test_reload_never_gives_back_a_line_deleted_from_the_profiles_own_file(root, monkeypatch, launch):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]", "OPENROUTER_API_KEY=local\n" if launch else "")
    if launch:
        monkeypatch.setenv("OPENROUTER_API_KEY", launch)
    env = _load(home, monkeypatch)
    (home / ".env").write_text("OPENROUTER_API_KEY=local\n")
    reload_env()
    (home / ".env").write_text("")
    reload_env()
    assert env["OPENROUTER_API_KEY"] == "root-or"
    (root / ".env").write_text("")
    reload_env()
    assert "OPENROUTER_API_KEY" not in env


def test_a_failed_refresh_keeps_a_source_value_equal_to_the_inherited_one_in_the_launch_scope(root, monkeypatch):
    from agent.secret_sources import registry

    (root / ".env").write_text("OPENROUTER_API_KEY=shared\n")
    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "shared"})
    frozen = dict(_load(home, monkeypatch))

    def launch():
        return build_profile_secret_snapshot(home, process_home=True, launch_env=frozen).values.get("OPENROUTER_API_KEY")

    assert launch() == "shared"
    monkeypatch.setattr(registry, "_fetch_with_timeout", lambda *_a: FetchResult(error="down"))
    _reset_source_and_load(home)
    assert os.environ["OPENROUTER_API_KEY"] == "shared" == launch()
    (home / "config.yaml").write_text("{}\n")  # the source is gone: nothing backs the value any more
    _reset_source_and_load(home)
    assert launch() is None


@pytest.mark.parametrize("source_first", [True, False])
def test_the_activated_launch_env_keeps_only_a_value_a_source_wrote_before_it_froze(root, monkeypatch, source_first):
    from agent import secret_scope
    from agent.secret_sources import registry
    from tui_gateway import launch_profile_policy as policy

    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    for name, empty in (("_snapshot", None), ("_snapshot_dotenv_record", {}), ("_source_writes", {})):
        monkeypatch.setattr(policy, name, empty)
    (root / ".env").write_text("OPENROUTER_API_KEY=shared\n")
    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + (FAKE_ON if source_first else ""))
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "shared"})
    _load(home, monkeypatch)
    policy.activate_multi_profile_hosting()
    (home / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]" + FAKE_ON)
    _reset_source_and_load(home)
    (root / ".env").write_text("")
    monkeypatch.setattr(registry, "_fetch_with_timeout", lambda *_a: FetchResult(error="down"))
    _reset_source_and_load(home)
    assert os.environ["OPENROUTER_API_KEY"] == "shared"
    assert policy.launch_secret_scope(home).get("OPENROUTER_API_KEY") == ("shared" if source_first else None)


def test_process_names_are_refused_in_any_letter_case(root, monkeypatch):
    # os.environ upper-cases names on Windows, so each of these would set the real one there.
    denied = ["Path", "Terminal_Env", "hermes_config_backend", "Hermes_Dashboard_Session_Token", "Hermes_Kanban_Db"]
    (root / ".env").write_text("XAI_API_KEY=root-xai\n" + "".join(f"{name}=root-secret\n" for name in denied))
    home = _profile(root, "a", f"[XAI_API_KEY, {', '.join(denied)}]")
    assert env_loader.inherited_env(home) == {"XAI_API_KEY": "root-xai"}


def test_names_differing_only_in_case_are_one_name_where_the_environment_says_so(root, monkeypatch):
    monkeypatch.setattr(env_loader, "process_env_key", str.upper, raising=False)  # Windows
    (root / ".env").write_text("OpenRouter_Api_Key=root-or\nxai_api_key=root-xai\n")
    home = _profile(root, "a", "[OpenRouter_Api_Key, xai_api_key]", "openrouter_api_key=mine\n")
    assert env_loader.inherited_env(home) == {"XAI_API_KEY": "root-xai"}


@pytest.mark.parametrize("off", ["disabled", "mapping removed"])
def test_a_source_that_stops_supplying_a_key_hands_it_to_the_root_in_the_same_load(root, monkeypatch, off):
    home = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON)
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault", "OTHER": "x"})
    env = _load(home, monkeypatch)
    assert env["OPENROUTER_API_KEY"] == "vault"
    if off == "disabled":
        (home / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]\n")
    else:
        _fill_only_source(monkeypatch, {"OTHER": "x"})
    _reset_source_and_load(home)
    assert env["OPENROUTER_API_KEY"] == "root-or" == get_env_value_prefer_dotenv("OPENROUTER_API_KEY")
    (root / ".env").write_text("")
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert "OPENROUTER_API_KEY" not in env


def test_a_project_env_keeps_a_name_a_source_stops_supplying(root, monkeypatch, tmp_path):
    home, project = _profile(root, "a", "[OPENROUTER_API_KEY]" + FAKE_ON), tmp_path / "project.env"
    (home / ".env").unlink()  # with no .env of its own the project file overrides
    _fill_only_source(monkeypatch, {"OPENROUTER_API_KEY": "vault"})
    env = _load(home, monkeypatch)
    project.write_text("OPENROUTER_API_KEY=project\n")
    (home / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]\n")
    env_loader.reset_secret_source_cache(home)
    env_loader.load_hermes_dotenv(hermes_home=home, project_env=project)
    assert env["OPENROUTER_API_KEY"] == "project"


def test_one_scope_build_walks_the_plugin_directories_once_however_many_names_are_listed(root, monkeypatch):
    """Every walk is dozens of file reads, and a gateway builds these scopes all the time (t_2df41ecd)."""
    from hermes_cli import config

    walks, walk = [], config._platform_manifest_paths
    monkeypatch.setattr(config, "_platform_manifest_paths", lambda *a, **k: walks.append(a) or walk(*a, **k))
    (root / ".env").write_text("".join(f"VENDOR{n}_API_KEY=v{n}\n" for n in range(30)))
    one, many = _profile(root, "one", "[VENDOR1_API_KEY]"), _profile(root, "many", '["VENDOR*"]')
    _scope(one), _scope(many)  # the first read of a home also parses its manifests

    walks.clear()
    assert len(_scope(one).as_env()) == 1
    for_one = len(walks)
    walks.clear()
    assert len(_scope(many).as_env()) == 30
    assert len(walks) == for_one


def test_a_platform_plugin_added_between_two_builds_is_seen_by_the_second(root):
    (root / ".env").write_text("ACME_CHAT_TOKEN=bot\n")
    home = _profile(root, "a", "[ACME_CHAT_TOKEN]")
    assert _scope(home).as_env() == {"ACME_CHAT_TOKEN": "bot"}
    plugin = root / "plugins" / "acme"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: acme\nkind: platform\nrequires_env: [ACME_CHAT_TOKEN]\n")
    assert _scope(home).as_env() == {}


def _platform_plugin(root, name, secret):
    plugin = root / "plugins" / name
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(f"name: {name}\nkind: platform\nrequires_env: [{secret}]\n")
    return plugin / "plugin.yaml"


def test_a_second_build_stats_no_plugin_manifest(root, monkeypatch):
    """Each stat gives up the GIL: 87 of them cost a build on a busy gateway seconds (t_487f7e0d)."""
    for name in ("acme", "zeta"):
        _platform_plugin(root, name, f"{name.upper()}_TOKEN")
    home = _profile(root, "a", "[OPENROUTER_API_KEY]")
    assert set(_scope(home).values) == {"OPENROUTER_API_KEY"}
    looks, real = [], os.stat
    monkeypatch.setattr(os, "stat", lambda path, *a, **kw: looks.append(str(path)) or real(path, *a, **kw))

    assert set(_scope(home).values) == {"OPENROUTER_API_KEY"}
    assert looks and not [path for path in looks if path.endswith("plugin.yaml")]


def test_a_plugin_change_protects_its_names(root, monkeypatch):
    names = ("ODD_ONE_KEY", "ODD_TWO_KEY")
    (root / ".env").write_text("".join(f"{name}=root-secret\n" for name in names))
    home = _profile(root, "a", '["ODD_*"]')
    assert set(_scope(home).values) == set(names)

    manifest = _platform_plugin(root, "acme", "ODD_ONE_KEY")  # installed: at the next build
    assert set(_scope(home).values) == {"ODD_TWO_KEY"}

    manifest.write_text(manifest.read_text().replace("ODD_ONE_KEY", "ODD_ONE_KEY, ODD_TWO_KEY"))  # edited in place

    async def on_loop():
        return set(_scope(home).values)

    monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 0.0)
    # The loop never pays for the look at every manifest: it has a worker look (asyncio.run joins it at exit).
    assert asyncio.run(on_loop()) == {"ODD_TWO_KEY"}
    assert asyncio.run(on_loop()) == set()  # a home only the loop binds sees it too

    manifest.write_text("name: acme\nkind: platform\n")
    assert set(_scope(home).values) == set(names)  # off the loop: at once


@pytest.mark.parametrize("first_to_start", ["the stale look", "the fresh look"])
def test_a_look_that_ends_late_never_undoes_a_protection(root, monkeypatch, first_to_start):
    """Two looks at one home overlap, and the one that read the manifest before the edit ends last."""
    from hermes_cli import config

    (root / ".env").write_text("ODD_TWO_KEY=root-secret\n")
    manifest = _platform_plugin(root, "acme", "ODD_ONE_KEY")
    home = _profile(root, "a", '["ODD_*"]')
    assert set(_scope(home).values) == {"ODD_TWO_KEY"}
    manifest.write_text(manifest.read_text() + "label: Acme\n")  # both looks have a changed manifest to read
    real, stale_thread, reads = config.platform_manifest_secret_envs, threading.current_thread(), []
    fresh_started, edited, fresh = threading.Event(), threading.Event(), []
    other = threading.Thread(target=lambda: fresh.append(set(_scope(home).values)), daemon=True)

    def secret_envs(of, *args):
        if of != root:
            return real(of, *args)
        if threading.current_thread() is not stale_thread:
            fresh_started.set()
            assert edited.wait(10)
            return real(of, *args)
        read = real(of, *args)
        reads.append(read)
        if len(reads) == 1:
            manifest.write_text(manifest.read_text().replace("ODD_ONE_KEY", "ODD_ONE_KEY, ODD_TWO_KEY"))
            edited.set()
            if not other.ident:
                other.start()
            other.join(10)
            monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 3600.0)  # no later look repairs the record
        return read

    monkeypatch.setattr(config, "platform_manifest_secret_envs", secret_envs)
    monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 0.0)
    if first_to_start == "the fresh look":
        other.start()
        assert fresh_started.wait(10)
    late = set(_scope(home).values)

    assert fresh == [set()]
    assert late == set()
    assert set(_scope(home).values) == set()


def test_an_overlapping_look_never_discards_a_protection_it_read(root, monkeypatch):
    """The look that started first reads the edited manifest; one that read it before the edit is recorded first."""
    from hermes_cli import config

    (root / ".env").write_text("ODD_TWO_KEY=root-secret\n")
    manifest = _platform_plugin(root, "acme", "ODD_ONE_KEY")
    home = _profile(root, "a", '["ODD_*"]')
    assert set(_scope(home).values) == {"ODD_TWO_KEY"}
    real, first, nested, after_edit = config.platform_manifest_stamp, threading.current_thread(), [], []

    def stamp(of):
        if of != root or nested or threading.current_thread() is not first:
            return real(of)
        nested.append(True)  # this look has begun; another begins, reads the old manifest and is recorded
        other = threading.Thread(target=lambda: after_edit.append(set(_scope(home).values)), daemon=True)
        other.start()
        other.join(10)
        manifest.write_text(manifest.read_text().replace("ODD_ONE_KEY", "ODD_ONE_KEY, ODD_TWO_KEY"))
        monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 3600.0)
        return real(of)

    monkeypatch.setattr(config, "platform_manifest_stamp", stamp)
    monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 0.0)
    built = set(_scope(home).values)

    assert after_edit == [{"ODD_TWO_KEY"}]  # it read before the edit
    assert built == set()
    assert set(_scope(home).values) == set()


def test_a_broken_manifest_is_looked_at_once_per_recheck_and_keeps_the_last_names(root, monkeypatch, caplog):
    """``requires_env: 1`` makes the look raise. On the loop each overdue build started another full look, and each
    ended in "Future exception was never retrieved" (t_e70018f0)."""
    (root / ".env").write_text("ODD_ONE_KEY=root-secret\nODD_FREE_KEY=root-free\n")
    manifest = _platform_plugin(root, "acme", "ODD_ONE_KEY")
    home = _profile(root, "a", '["ODD_*"]')
    now, looks, unretrieved = [1000.0], [], []
    monkeypatch.setattr(env_inherit, "time", SimpleNamespace(monotonic=lambda: now[0]))
    look = env_inherit._look_at_manifests
    monkeypatch.setattr(env_inherit, "_look_at_manifests",
                        lambda of, key: (looks.append(of) if of == root else None) or look(of, key))
    assert set(_scope(home).values) == {"ODD_FREE_KEY"}

    async def builds():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unretrieved.append(context))
        names = set()
        for _build in range(10):
            names |= set(_scope(home).values)
            while env_inherit._LOOKING:
                await asyncio.sleep(0)
        gc.collect()
        return names

    def ten_builds_later(seconds):
        now[0] += seconds
        looks.clear()
        assert asyncio.run(builds()) == {"ODD_FREE_KEY"}  # what it declared when last read stays protected
        return len(looks)

    def warnings():
        return [r.getMessage() for r in caplog.records if str(manifest) in r.getMessage()]

    manifest.write_text("name: acme\nkind: platform\nrequires_env: 1\n")
    with caplog.at_level(logging.WARNING):
        assert ten_builds_later(env_inherit._MANIFEST_RECHECK_S) == 1
        assert ten_builds_later(env_inherit._MANIFEST_RECHECK_S - 1) == 0
        assert ten_builds_later(1) == 1
        assert len(warnings()) == 1 and "root-secret" not in caplog.text
        manifest.write_text("name: acme\nkind: platform\nrequires_env: 12\n")  # broken in another way: said again
        assert ten_builds_later(env_inherit._MANIFEST_RECHECK_S) == 1
        assert len(warnings()) == 2
    assert unretrieved == []

    manifest.write_text("name: acme\nkind: platform\nrequires_env: [ODD_ONE_KEY]\n")
    assert ten_builds_later(env_inherit._MANIFEST_RECHECK_S) == 1
    assert ten_builds_later(1) == 0


def test_a_first_build_on_the_loop_inherits_no_secret_of_an_unread_plugin(root):
    (root / ".env").write_text("ODD_ONE_KEY=root-secret\nODD_FREE_KEY=root-free\n")
    _platform_plugin(root, "acme", "ODD_ONE_KEY")
    home = _profile(root, "a", '["ODD_*"]')

    async def on_loop():
        return set(_scope(home).values)

    assert asyncio.run(on_loop()) == {"ODD_FREE_KEY"}


def test_doctor_counts_the_names_inherited_and_kept_back(root, monkeypatch, capsys):
    from hermes_cli import doctor, doctor_config

    (root / ".env").write_text("ODD_ONE_KEY=v\nODD_FREE_KEY=v\nODD_OWN_KEY=v\nTERMINAL_ODD=v\nXAI_API_KEY=v\n")
    _platform_plugin(root, "acme", "ODD_ONE_KEY")
    home = _profile(root, "a", '["ODD_*", "TERMINAL_*"]', "ODD_OWN_KEY=mine\n")

    def line(of):
        monkeypatch.setattr(doctor, "HERMES_HOME", of)
        doctor_config._check_env_file(False)
        return [row for row in capsys.readouterr().out.splitlines() if "inherit_env" in row]

    [row] = line(home)  # ODD_FREE_KEY; ODD_ONE_KEY and TERMINAL_ODD
    assert "1 name(s) read from the root .env; 2 more matched but kept back" in row
    assert line(_profile(root, "b")) == line(root) == []
