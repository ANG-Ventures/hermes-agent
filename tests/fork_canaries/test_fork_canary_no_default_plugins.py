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
