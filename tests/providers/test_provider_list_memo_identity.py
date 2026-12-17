"""``list_providers()`` memo and registry identity across an invalidation (pin-reader-contract §6b, G12).

The process-wide provider list is memoised per seam generation (``Generation.providers_list``), not in a
module global: a registration publishes a new generation, which is the invalidation. The registry facade
itself is never rebound, so a module holding an imported reference sees the refreshed value.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import providers
from providers.base import ProviderProfile
from hermes_cli import provider_seam


@pytest.fixture
def _registry_generation():
    generation = provider_seam.current()
    sources = dict(providers._SOURCES)
    yield
    provider_seam._restore(generation)
    providers._SOURCES.clear()
    providers._SOURCES.update(sources)


def test_registry_identity_unchanged_and_imported_reference_sees_refresh(_registry_generation):
    from providers import _REGISTRY as imported_registry
    from providers import list_providers as imported_list_providers

    registry_before = providers._REGISTRY
    imported_list_providers()  # fill the current generation's memo
    stale_generation = provider_seam.snapshot()
    stale_memo = stale_generation.providers_list
    assert stale_memo is not None
    assert "memo-identity-fixture" not in {p.name for p in stale_memo}

    profile = ProviderProfile(name="memo-identity-fixture", base_url="https://example.invalid/v1")
    providers._register(profile)  # the invalidation point: a new generation, empty memo

    assert providers._REGISTRY is registry_before is imported_registry
    assert imported_registry.get("memo-identity-fixture") is profile
    assert profile in imported_list_providers()
    assert provider_seam.snapshot() is not stale_generation
    # The superseded generation's memo is frozen with it, never mutated under a reader.
    assert stale_generation.providers_list is stale_memo


def test_no_module_level_provider_list_cache_binding():
    """RC-E2: ``_PROVIDER_LIST_CACHE`` is absent, never a plain global rebound on invalidation."""
    tree = ast.parse(Path(providers.__file__).read_text())
    bound = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Global))
        and "_PROVIDER_LIST_CACHE" in (
            n.names if isinstance(n, ast.Global)
            else [t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)]
        )
    ]
    assert bound == []
    assert not hasattr(providers, "_PROVIDER_LIST_CACHE")
