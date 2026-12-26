"""``secrets.inherit_env``: a named profile takes the root ``.env`` names it lists, and only those, whether the
profile is this process's own (``load_hermes_dotenv``) or one of several a gateway serves (its secret scope)."""
import logging
import os

import pytest

from agent.secret_sources.base import FetchResult
from hermes_cli import env_loader
from hermes_cli.config import get_env_value_prefer_dotenv, reload_env
from hermes_cli.secret_snapshot import Layer, build_profile_secret_snapshot
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

ROOT_ENV = "OPENROUTER_API_KEY=root-or\nCLAUDE_POOL_KEY=root-pool\nXAI_API_KEY=root-xai\n"
FAKE_ON = "\n  fake:\n    enabled: true"


@pytest.fixture(autouse=True)
def _loader_state(monkeypatch):
    saved = dict(os.environ)
    for name in ("_DOTENV_PUBLISHED", "_INHERITED_SEEN", "_INHERITED_LIVE", "_SECRET_SOURCE_VALUES_BY_HOME",
                 "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME", "_DOTENV_SEEN"):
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


def _fill_only_source(monkeypatch, secrets):
    """A secret source that never overrides a value the environment already has."""
    from agent.secret_sources import registry

    class Fake:
        name, label, shape = "fake", "Fake", "mapped"

        def override_existing(self, _cfg):
            return False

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
