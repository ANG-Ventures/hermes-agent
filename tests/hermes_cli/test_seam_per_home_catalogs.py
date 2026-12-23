"""The fork's ``provider_seam`` facades keep upstream's per-home and lazy catalog rules.

Upstream made ``PROVIDER_REGISTRY`` and ``_PROVIDER_ALIASES`` per profile home, ``_PROVIDER_MODELS`` lazy
for its xAI rows, and gave plugin rows a place in the picker (``picker_after``). The fork stores all of them
in one copy-on-write generation. Each test fails when one side's rule is lost in that composition.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import providers
from hermes_cli import auth, auth_plugin_providers, models, provider_seam
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

ROOT = Path(__file__).resolve().parents[2]
SLUG = "seam-home-only"
_PLUGIN = f"""
from providers import register_provider
from providers.base import ProviderProfile

register_provider(ProviderProfile(
    name="{SLUG}", aliases=("{SLUG}-alias",), display_name="Seam Home Only", auth_type="api_key",
    env_vars=("SEAM_HOME_ONLY_KEY",), base_url="https://seam-home-only.invalid/v1"))
"""


@pytest.fixture
def homes(tmp_path):
    models.CANONICAL_PROVIDERS[0]  # latch the lazy extends before saving
    generation = provider_seam.snapshot()
    mirrored = set(auth_plugin_providers.PLUGIN_MIRRORED_PROVIDERS)
    owner, bare = tmp_path / "owner", tmp_path / "bare"
    plugin = owner / "plugins" / "model-providers" / SLUG
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text(_PLUGIN, encoding="utf-8")
    bare.mkdir()
    yield owner, bare
    provider_seam._restore(generation)
    auth_plugin_providers.PLUGIN_MIRRORED_PROVIDERS.intersection_update(mirrored)
    for name in [m for m in sys.modules if m.startswith("_hermes_user_provider")]:
        del sys.modules[name]


def _bound(home, fn):
    token = set_hermes_home_override(home)
    try:
        return fn()
    finally:
        reset_hermes_home_override(token)


def test_a_snapshot_reader_sees_only_the_bound_homes_registry_rows(homes):
    owner, bare = homes
    _bound(owner, lambda: providers.get_provider_profile(SLUG))

    g = provider_seam.snapshot()
    assert SLUG in g.PROVIDER_REGISTRY  # process-wide storage holds every home's row

    def seen():
        return SLUG in auth.registry_in(g), SLUG in auth.PROVIDER_REGISTRY, SLUG in dict(auth.PROVIDER_REGISTRY.copy())

    assert _bound(owner, seen) == (True, True, True)
    assert _bound(bare, seen) == (False, False, False)


def test_registry_insert_after_is_one_additive_swap(homes):
    rows = list(auth.PROVIDER_REGISTRY)
    row = auth.ProviderConfig(id="seam-placed", name="Seam Placed", auth_type="api_key")
    before = provider_seam.current()

    auth.PROVIDER_REGISTRY.insert_after(rows[1], row)

    assert list(provider_seam.current().PROVIDER_REGISTRY)[:4] == [*list(before.PROVIDER_REGISTRY)[:2], "seam-placed",
                                                                  list(before.PROVIDER_REGISTRY)[2]]
    assert "seam-placed" not in before.PROVIDER_REGISTRY
    assert dict.__contains__(auth.PROVIDER_REGISTRY, "seam-placed")


def test_plugin_rows_take_their_picker_place_and_aliases_parse():
    slugs = [entry.slug for entry in models.CANONICAL_PROVIDERS]
    placed = [p for p in providers.list_providers() if p.picker_after in slugs and p.name in slugs]
    assert placed, "no bundled profile declares picker_after; point this test at another one"
    for profile in placed:
        assert slugs.index(profile.name) == slugs.index(profile.picker_after) + 1
    assert [entry.slug for entry in list.__iter__(models.CANONICAL_PROVIDERS)] == slugs

    aliased = next(p for p in placed if p.catalog_aliases and p.aliases)
    alias = aliased.aliases[0]
    assert models.catalog_aliases_in()[alias] == aliased.name
    assert models.parse_model_input(f"{alias}:some-model", "openrouter") == (aliased.name, "some-model")


def test_importing_models_neither_discovers_plugins_nor_parses_models_dev():
    code = (
        "import hermes_cli.models_catalog_static as s\n"
        "s._xai_curated_models = lambda: ['grok-from-cache']\n"
        "import hermes_cli.models as m, hermes_cli.auth, providers\n"
        "from hermes_cli import provider_seam\n"
        "assert not providers._discovered, 'plugin discovery ran at import'\n"
        "assert 'xai' in m._PROVIDER_MODELS and not m._PROVIDER_MODELS._xai_ready\n"
        "assert m.curated_models_in(provider_seam.current())['xai'] == ['grok-from-cache']\n"
        "assert m._PROVIDER_MODELS['xai-oauth'] == ['grok-from-cache']\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    run = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
                         check=False)
    assert run.returncode == 0, run.stderr
