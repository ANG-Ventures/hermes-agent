"""Fork canary: the plugin catalog's defaults are never installed unasked (t_ea52c190).

Upstream marks catalog plugins ``default`` and installs them into every profile in the background. The list is read
from its live catalog, so it can grow without a release. The fork keeps optional upstream features off.

RED: set ``INSTALL_CATALOG_DEFAULTS = True`` in hermes_cli/default_plugins.py: both readers name the plugin.
"""
from hermes_cli import default_plugins, plugin_catalog
from hermes_cli.plugin_catalog import entry_from_mapping


def test_a_catalog_default_is_no_default_on_the_fork(monkeypatch):
    entry = entry_from_mapping({
        "name": "brand-new", "repo": "https://github.com/NousResearch/brand-new", "sha": "a" * 40,
        "description": "d", "maintainer": "m", "tier": "official", "default": True}, "brand-new")
    assert entry.default and default_plugins._runs_here(entry)
    monkeypatch.setattr(plugin_catalog, "load_catalog_live", lambda: [entry])
    monkeypatch.setattr(plugin_catalog, "load_catalog_cached", lambda *_a: [entry])

    assert default_plugins.default_entries() == []
    assert default_plugins._cached_default_entries() == []


def test_the_live_catalog_is_not_loaded_for_an_empty_answer(monkeypatch):
    """t_b3762cd4: with a stale cache that load is a network read."""
    loads = []
    monkeypatch.setattr(plugin_catalog, "load_catalog_live", lambda: loads.append(1) or [])
    assert default_plugins.default_entries() == []
    assert loads == []


def test_no_pass_or_ensure_reads_the_live_catalog(tmp_path, monkeypatch):
    """t_b54c69c5: the reachability probe is a network read too, and an install pass and both ensures ran it. With
    an expired cache an ensure settles in process: no pass refreshes that cache, so a child would run every start."""
    import pm.plugins_state

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", lambda: [home])
    monkeypatch.setattr(default_plugins, "_identity", lambda: "rev-1")
    fetches, children = [], []
    monkeypatch.setattr(plugin_catalog, "fetch_live_catalog", lambda **_k: fetches.append(1) or None)
    monkeypatch.setattr(plugin_catalog, "load_catalog_cached", lambda *_a: None)  # missing or expired
    monkeypatch.setattr(default_plugins, "_launch_ensure_child", lambda *a: children.append(a))
    monkeypatch.setattr(default_plugins, "_popen_detached", lambda argv: children.append(argv))

    assert default_plugins.install_and_record(say=lambda _m: None) == {"installed": [], "owed": []}
    assert default_plugins._ensure_child_work("run-1", None, say=lambda _m: None) == 0
    default_plugins._state(home, "settled").unlink()
    for homes in (None, None, [home]):
        code, payload = default_plugins.ensure_defaults(homes=homes, timeout=5, say=lambda _m: None)
        assert (code, payload["state"]) == (default_plugins.ENSURE_EXIT_OK, "nothing-pending")
    assert fetches == [] and children == []
