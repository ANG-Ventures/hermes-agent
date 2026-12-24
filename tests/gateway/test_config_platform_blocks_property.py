"""Property: a saved platform block reads the same outside the gateway as the gateway loads it.

Readers of a saved platform block outside the gateway (the left-core migrator's ``_merged_platform_block``,
cron's ``_unloaded_home_platforms``) read ``gateway.config_loader.platform_blocks``, the one normalized view.
The corpus draws config.yaml platform sections with the platform's name in mixed case and under its bundled
manifest aliases, duplicate lower/upper keys across ``platforms``, ``gateway.platforms``, ``gateway.<name>``
and a top-level ``<name>:`` block, ``enabled`` on or off, malformed ``extra`` values (the gateway then drops
the whole config.yaml layer) and a global ``unauthorized_dm_behavior`` a platform's own value falls back to,
and asserts that the view's home channel and shared-key ``extra`` equal ``load_gateway_config()``'s.
A counterexample a reviewer finds joins ``known`` / ``_block``.
"""

from __future__ import annotations

import random

import pytest

_CASES = 80
_PLATFORMS = ("telegram", "irc")
_DM = ("pair", "ignore", "bogus")


def _scan_aliases(monkeypatch, name: str) -> list[str]:
    """``name``'s manifest aliases from one fresh scan, which the readers under test then share: an earlier test
    may have filled their process-wide cache under another ``HERMES_BUNDLED_PLUGINS`` tree."""
    from gateway import config
    names, aliases = config.Platform._scan_bundled_plugin_platforms()
    monkeypatch.setattr(config, "_Platform__bundled_plugin_names", names)
    monkeypatch.setattr(config, "_Platform__bundled_plugin_aliases", aliases)
    found = [alias for alias, target in aliases.items() if target == name]
    assert found, f"no bundled manifest alias for {name}: the corpus would lose its alias spellings"
    return found


def _variants(name: str, aliases: list[str]) -> list[str]:
    return [name, name.title(), name.upper(), *aliases, *(a.upper() for a in aliases)]


def _block(rng: random.Random, name: str, i: int) -> dict:
    block: dict = {}
    if rng.random() < 0.6:
        block["home_channel"] = {"platform": name, "chat_id": f"chat-{i}-{rng.randint(0, 99)}", "name": "Home",
                                 **({"thread_id": str(rng.randint(1, 9))} if rng.random() < 0.4 else {})}
    if rng.random() < 0.5:
        block["enabled"] = rng.random() < 0.5
    if rng.random() < 0.3:
        block["extra"] = rng.choice([{}, {"reply_prefix": "x"}, None, "oops"])
    if rng.random() < 0.3:
        block["unauthorized_dm_behavior"] = rng.choice(_DM)
    return block


def _config(rng: random.Random, name: str, i: int, variants: list[str]) -> dict:
    config: dict = {}
    if rng.random() < 0.4:
        config["unauthorized_dm_behavior"] = rng.choice(_DM)
    if rng.random() < 0.2:
        config.setdefault("gateway", {})["unauthorized_dm_behavior"] = rng.choice(_DM)
    for _ in range(rng.randint(1, 4)):
        where = rng.choice(["platforms", "gateway.platforms", "gateway.<name>", "root"])
        key = rng.choice(variants)
        if where == "platforms":
            config.setdefault("platforms", {})[key] = _block(rng, name, i)
        elif where == "gateway.platforms":
            config.setdefault("gateway", {}).setdefault("platforms", {})[key] = _block(rng, name, i)
        elif where == "gateway.<name>":
            config.setdefault("gateway", {})[key] = _block(rng, name, i)
        else:
            config[rng.choice([name, name, name.title()])] = _block(rng, name, i)
    return config


def _seen(home, extra: dict) -> tuple:
    return ((str(home.chat_id), home.thread_id or None) if home is not None and home.chat_id else None,
            extra.get("unauthorized_dm_behavior"))


def _gateway_view(name: str):
    from gateway.config import Platform, load_gateway_config
    platform = load_gateway_config().platforms.get(Platform(name))
    return None if platform is None else _seen(platform.home_channel, platform.extra)


def _saved_view(home_dir, name: str):
    from gateway.config import PlatformConfig
    from hermes_cli.left_core_migration.homes import _merged_platform_block
    block = _merged_platform_block(home_dir, name)
    if block is None:
        return None
    config = PlatformConfig.from_dict(block)
    return _seen(config.home_channel, config.extra)


@pytest.mark.parametrize("name", _PLATFORMS)
def test_the_saved_block_view_reads_what_the_gateway_loads(tmp_path, monkeypatch, name):
    import os
    import hermes_yaml as yaml
    for env in [k for k in os.environ if k.startswith(name.upper())]:
        monkeypatch.delenv(env)
    variants = _variants(name, _scan_aliases(monkeypatch, name))
    rng = random.Random(f"platform-blocks-{name}")
    failures = []
    home_block = {"home_channel": {"platform": name, "chat_id": "old", "name": "Home"}}
    known = [  # review counterexamples
        # a mixed-case key's old home beside a lower-case disable
        {"platforms": {name.title(): dict(home_block)}, name: {"enabled": False}},
        {"platforms": {name.upper(): dict(home_block), name: {"enabled": True}}},
        # a malformed block later in config.yaml: the gateway keeps none of the file, not the half merged before it
        {"platforms": {name: dict(home_block), "discord": {"extra": None}}},
        # an invalid per-platform DM choice falls back to the global one the gateway bridged first
        {"unauthorized_dm_behavior": "ignore", "platforms": {name: {**home_block, "unauthorized_dm_behavior": "bogus"}}},
        {"gateway": {"unauthorized_dm_behavior": "ignore"}, name: {"unauthorized_dm_behavior": "bogus"}},
    ]
    # One home, rewritten per case: a new home per case re-runs plugin discovery 80 times (past the 60 s wall on CI).
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for i in range(_CASES):
        config = known[i] if i < len(known) else _config(rng, name, i, variants)
        (home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        gateway, saved = _gateway_view(name), _saved_view(home, name)
        # No block and an empty block read alike; anything saved must agree.
        if gateway != saved and {gateway, saved} - {None, (None, None)}:
            failures.append((i, config, gateway, saved))
    assert not failures, failures[:2]


@pytest.mark.parametrize("name", _PLATFORMS)
def test_the_corpus_keeps_its_aliases_after_a_scan_of_an_empty_plugin_tree(tmp_path, monkeypatch, name):
    from gateway import config
    monkeypatch.setattr(config, "_Platform__bundled_plugin_names", None)
    monkeypatch.setattr(config, "_Platform__bundled_plugin_aliases", None)
    with monkeypatch.context() as earlier_test:
        earlier_test.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path))
        assert config.Platform._bundled_plugin_platforms() == (set(), {})
    corpus = []
    monkeypatch.setitem(globals(), "_gateway_view", lambda _name: None)

    def record(home_dir, _name):
        corpus.append((home_dir / "config.yaml").read_text(encoding="utf-8").lower())

    monkeypatch.setitem(globals(), "_saved_view", record)
    test_the_saved_block_view_reads_what_the_gateway_loads(tmp_path, monkeypatch, name)
    alias = f"{name}-platform"
    assert len(corpus) == _CASES
    assert any(alias in text for text in corpus)
    assert config.platform_value(alias) == name  # the readers resolve it too
