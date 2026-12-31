"""``build_profile_secret_snapshot`` keeps a home's last snapshot and builds it again when anything it came from changed.
Every case also compares the answer with a build that uses no cache."""
import os

import pytest

from hermes_cli import env_inherit, env_loader, secret_snapshot
from hermes_cli.secret_snapshot import build_profile_secret_snapshot
from hermes_constants import hermes_home_key

ROOT_ENV = "OPENROUTER_API_KEY=root-or\nCLAUDE_POOL_KEY=root-pool\nACME_TOKEN=root-acme\n"


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    (root / ".env").write_text(ROOT_ENV)
    (root / "config.yaml").write_text("{}\n")
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(secret_snapshot, "_CACHE", {})
    for name in ("_SECRET_SOURCE_VALUES_BY_HOME", "_SECRET_SOURCE_RESTORE_BY_HOME", "_SECRET_SOURCE_WRITES_BY_HOME"):
        monkeypatch.setattr(env_loader, name, {})
    return root


@pytest.fixture
def builds(monkeypatch):
    homes, real = [], secret_snapshot._build
    monkeypatch.setattr(secret_snapshot, "_build", lambda home, **kw: homes.append(home.name) or real(home, **kw))
    return homes


def _profile(root, name="work", env="OWN_API_KEY=own-1\n",
             config="secrets:\n  inherit_env: ['*_KEY', '*_TOKEN']\n"):
    home = root / "profiles" / name
    home.mkdir()
    (home / ".env").write_text(env)
    (home / "config.yaml").write_text(config)
    return home


def _read(home):
    return dict(build_profile_secret_snapshot(home, process_home=False).values)


def _fresh(home):
    layers = secret_snapshot._layers(home, process_home=False, launch_env=None)
    return dict(secret_snapshot._walk(home, layers, process_home=False, template_env=None).values)


def test_an_unchanged_home_is_built_once(root, builds):
    home = _profile(root)
    first = _read(home)
    assert first["OWN_API_KEY"] == "own-1" and first["CLAUDE_POOL_KEY"] == "root-pool"
    assert [_read(home) for _ in range(5)] == [first] * 5
    assert builds == ["work"]


def _rewrite_same_size_and_time(path, old, new):
    st = path.stat()
    path.write_text(path.read_text().replace(old, new))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def _add_platform_plugin(home):
    plugin = home / "plugins" / "platforms" / "acme"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: acme\nkind: platform\nrequires_env: [ACME_TOKEN]\n")


def _record_source(home):
    key = hermes_home_key(home)
    env_loader._SECRET_SOURCE_VALUES_BY_HOME[key] = {"VAULT_KEY": "v"}


@pytest.mark.parametrize("change, name, value", [
    (lambda r, h: _rewrite_same_size_and_time(h / ".env", "own-1", "own-2"), "OWN_API_KEY", "own-2"),
    (lambda r, h: (h / ".env").write_text(""), "OWN_API_KEY", None),
    (lambda r, h: (h / ".env").unlink(), "OWN_API_KEY", None),
    (lambda r, h: (h / ".op.env").write_text("CLAUDE_POOL_KEY=\n"), "CLAUDE_POOL_KEY", None),
    (lambda r, h: _rewrite_same_size_and_time(r / ".env", "root-pool", "root-lake"), "CLAUDE_POOL_KEY", "root-lake"),
    (lambda r, h: (r / ".env").write_text("OPENROUTER_API_KEY=root-or\n"), "CLAUDE_POOL_KEY", None),
    (lambda r, h: (h / "config.yaml").write_text("secrets:\n  inherit_env: [OPENROUTER_API_KEY]\n"),
     "CLAUDE_POOL_KEY", None),
    (lambda r, h: (r.parent / "managed" / ".env").write_text("OWN_API_KEY=policy\n"), "OWN_API_KEY", "policy"),
    (lambda r, h: _add_platform_plugin(h), "ACME_TOKEN", None),
    (lambda r, h: _record_source(h), "VAULT_KEY", "v"),
    (lambda r, h: ((r / "profiles_run_elsewhere").mkdir(),
                   (r / "profiles_run_elsewhere" / "work.json").write_text("{}")), "OWN_API_KEY", None),
], ids=["own .env edited", "own key removed", "own .env gone", ".op.env", "root key edited", "root key removed",
        "inherit_env", "managed .env", "platform plugin added", "secret source", "runs elsewhere"])
def test_each_changed_input_is_seen_at_the_next_read(root, builds, change, name, value):
    home = _profile(root)
    before = _read(home)
    change(root, home)
    after = _read(home)
    assert after.get(name) == value != before.get(name)
    assert after == _fresh(home) and _read(home) == after
    assert builds[0] == "work" and len(builds) >= 2


def test_an_edited_manifest_is_seen_when_manifests_are_looked_at_again(root, builds, monkeypatch):
    home = _profile(root)
    _add_platform_plugin(home)
    manifest = home / "plugins" / "platforms" / "acme" / "plugin.yaml"
    manifest.write_text("name: acme\nkind: platform\n")
    monkeypatch.setattr(env_inherit, "_core_platform_env", lambda: (frozenset(), ()))
    monkeypatch.setattr("hermes_cli.profile_channels.platform_env_prefixes", lambda _pid: ())
    monkeypatch.setattr(env_inherit, "_MANIFEST_RECHECK_S", 0.0)
    assert _read(home)["ACME_TOKEN"] == "root-acme"
    manifest.write_text("name: acme\nkind: platform\nrequires_env: [ACME_TOKEN]\n")
    assert "ACME_TOKEN" not in _read(home)
    assert len(builds) == 2


def test_a_template_follows_the_process_wide_name_it_reads(root, builds, monkeypatch):
    home = _profile(root, env="OWN_API_KEY=at-${TERMINAL_CWD}\n")
    monkeypatch.setenv("TERMINAL_CWD", "/one")
    assert _read(home)["OWN_API_KEY"] == "at-/one" and _read(home) == _fresh(home)
    assert builds == ["work"]
    monkeypatch.setenv("TERMINAL_CWD", "/two")
    assert _read(home)["OWN_API_KEY"] == "at-/two"


def test_homes_never_share_a_snapshot(root, builds):
    one, two = _profile(root, "one", "OWN_API_KEY=one\n"), _profile(root, "two", "OWN_API_KEY=two\n", "{}\n")
    for _ in range(3):
        assert _read(one)["OWN_API_KEY"] == "one" and _read(two) == {"OWN_API_KEY": "two"}
    assert builds == ["one", "two"]
    build_profile_secret_snapshot(one, process_home=False).as_env()["OWN_API_KEY"] = "changed by a caller"
    assert _read(one)["OWN_API_KEY"] == "one"


def test_the_switch_is_read_on_every_call(root, builds):
    home = _profile(root)
    _read(home), _read(home)
    (root / "config.yaml").write_text("gateway:\n  profile_secret_cache: false\n")
    _read(home), _read(home)
    assert len(builds) == 3
    (root / "config.yaml").write_text("gateway:\n  profile_secret_cache: true\n")
    _read(home), _read(home)
    assert len(builds) == 3


def test_a_key_that_passes_through_a_file_during_a_build_is_not_served_after_it(root, monkeypatch):
    """The file is back to its old bytes at the next call, but not to its old time."""
    home, real = _profile(root), secret_snapshot._build

    def build(home, **kw):
        original = (home / ".env").read_bytes()
        (home / ".env").write_text("OWN_API_KEY=passing\n")
        try:
            return real(home, **kw)
        finally:
            (home / ".env").write_bytes(original)

    monkeypatch.setattr(secret_snapshot, "_build", build)
    _read(home)
    monkeypatch.setattr(secret_snapshot, "_build", real)
    assert _read(home)["OWN_API_KEY"] == "own-1"


def test_the_counts_are_logged_without_a_secret(root, monkeypatch, caplog):
    home = _profile(root)
    monkeypatch.setattr(secret_snapshot, "_COUNTS", {})
    caplog.set_level("DEBUG", logger=secret_snapshot.__name__)
    _read(home)
    (home / ".env").write_text("OWN_API_KEY=own-2\n")
    _read(home)
    monkeypatch.setattr(secret_snapshot, "_REPORT_EVERY_S", 0.0)
    _read(home)
    assert "(built/kept): work 2/1" in caplog.text and "own_env changed" in caplog.text
    assert "own-" not in caplog.text and "root-" not in caplog.text


def _launch(root, env):
    return dict(build_profile_secret_snapshot(root, process_home=True, launch_env=env).values)


def _launch_fresh(root, env):
    layers = secret_snapshot._layers(root, process_home=True, launch_env=env)
    return dict(secret_snapshot._walk(root, layers, process_home=True, template_env=None).values)


def test_the_launch_profile_is_built_once_over_an_unchanged_launch_env(root, builds):
    first = _launch(root, {"UNIT_KEY": "unit"})
    assert first["UNIT_KEY"] == "unit" and first["CLAUDE_POOL_KEY"] == "root-pool"
    assert [_launch(root, {"UNIT_KEY": "unit"}) for _ in range(5)] == [first] * 5
    assert builds == ["hermes"]
    for _ in range(2):  # the same home without its launch env is another answer, kept beside it
        assert "UNIT_KEY" not in build_profile_secret_snapshot(root, process_home=True).values
        assert _launch(root, {"UNIT_KEY": "unit"}) == first
    assert builds == ["hermes", "hermes"]


@pytest.mark.parametrize("change, name, value", [
    (lambda r, e, _m: e.update(UNIT_KEY="rotated"), "UNIT_KEY", "rotated"),
    (lambda r, e, _m: e.pop("UNIT_KEY"), "UNIT_KEY", None),
    (lambda r, e, _m: _rewrite_same_size_and_time(r / ".env", "root-pool", "root-lake"), "CLAUDE_POOL_KEY", "root-lake"),
    (lambda r, e, _m: (r / ".env").write_text("UNIT_KEY=file\n"), "UNIT_KEY", "file"),
    (lambda r, e, _m: (r.parent / "managed" / ".env").write_text("UNIT_KEY=policy\n"), "UNIT_KEY", "policy"),
    (lambda r, e, _m: _record_source(r), "VAULT_KEY", "v"),
    (lambda r, e, m: m.setattr("gateway.config_loader.bridged_allow_all_users", lambda: "true"),
     "GATEWAY_ALLOW_ALL_USERS", "true"),
    (lambda r, e, m: m.setitem(env_loader._INHERITED_SEEN, "UNIT_KEY", ({"unit"}, None)), "UNIT_KEY", None),
], ids=["launch env edited", "launch env name gone", ".env edited", ".env takes the name", "managed .env",
        "secret source", "allow-all bridged", "taken back as inherited"])
def test_each_changed_input_of_the_launch_profile_is_seen_at_the_next_bind(root, builds, monkeypatch, change, name, value):
    env = {"UNIT_KEY": "unit"}
    before = _launch(root, env)
    change(root, env, monkeypatch)
    after = _launch(root, env)
    assert after.get(name) == value != before.get(name)
    assert after == _launch_fresh(root, env) and _launch(root, env) == after
    assert len(builds) == 2


def test_the_switch_covers_the_launch_profile(root, builds):
    (root / "config.yaml").write_text("gateway:\n  profile_secret_cache: false\n")
    _launch(root, {"UNIT_KEY": "unit"}), _launch(root, {"UNIT_KEY": "unit"})
    assert len(builds) == 2
