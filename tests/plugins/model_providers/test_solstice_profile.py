"""The ``solstice`` names belong to the fork's bundled google-ai-ultra, also beside the catalog ``google`` plugin
(upstream's merge of gemini and solstice, ruling R3-3). A brokered OAuth row with an opaque bearer rotates on its
stored expiry."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import providers
from hermes_cli import auth_oauth_pkce_plugin as pkce
from hermes_cli import provider_seam
from providers import register_provider
from providers.base import ProviderProfile


def _pool_row(provider: str, *, access: str, expires_at_ms: int) -> dict:
    return {"id": "abc123", "label": provider, "auth_type": "oauth", "priority": 0, "source": pkce.POOL_SOURCE,
            "access_token": access, "refresh_token": "1//rt-0", "expires_at_ms": expires_at_ms}


def _write_pool(home, provider: str, row: dict) -> None:
    (home / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {provider: [row]}}))


def test_brokered_opaque_bearer_rotates_on_stored_expiry_and_keeps_the_refresh_token(monkeypatch, tmp_path, request):
    """Google access tokens are opaque (no JWT ``exp``): the pool must rotate on ``expires_at_ms``, through the
    plugin's broker instead of a token URL, and keep the refresh token when the response omits it."""
    from agent.credential_pool import load_pool

    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    grants: list[dict] = []

    def broker(grant: dict) -> dict:
        grants.append(grant)
        return {"access_token": f"ya29.fresh-{len(grants)}", "expires_in": 3600}

    name = "example-brokered"
    cfg = pkce.OAuthPKCEConfig(client_id="", authorize_url="", token_url="", token_request=broker)
    before = provider_seam.snapshot()  # fork: the registries are additive, so put the whole generation back
    register_provider(ProviderProfile(name=name, auth_type="oauth_external", base_url="https://example.invalid/v1",
                                      auth_handler=pkce.pkce_auth_handler(cfg), refresh_credential=pkce.pkce_refresh_credential(cfg)))
    request.addfinalizer(lambda: provider_seam._restore(before))

    now_ms = int(time.time() * 1000)
    _write_pool(home, name, _pool_row(name, access="ya29.live", expires_at_ms=now_ms + 3_600_000))
    assert load_pool(name).select().access_token == "ya29.live" and grants == []  # fresh: no broker call

    _write_pool(home, name, _pool_row(name, access="ya29.stale", expires_at_ms=now_ms - 1000))
    leased = load_pool(name).select()
    assert leased.access_token == "ya29.fresh-1"
    assert grants == [{"grant_type": "refresh_token", "refresh_token": "1//rt-0"}]
    disk = json.loads((home / "auth.json").read_text())["credential_pool"][name][0]
    assert (disk["access_token"], disk["refresh_token"]) == ("ya29.fresh-1", "1//rt-0")
    assert disk["expires_at_ms"] > now_ms + 3_000_000

    # A grant the broker rejects is DEAD and stays DEAD through the inference 401 that follows (never re-benched
    # as EXHAUSTED, which would replay the dead token every cooldown).
    from agent.credential_pool import STATUS_DEAD
    from hermes_cli.auth_constants import AuthError

    def dead_broker(grant: dict) -> dict:
        raise AuthError("rejected", provider=name, code="invalid_grant", relogin_required=True)

    cfg_dead = pkce.OAuthPKCEConfig(client_id="", authorize_url="", token_url="", token_request=dead_broker)
    providers._REGISTRY[name] = ProviderProfile(name=name, auth_type="oauth_external", base_url="https://example.invalid/v1",
                                                refresh_credential=pkce.pkce_refresh_credential(cfg_dead))
    _write_pool(home, name, _pool_row(name, access="ya29.revoked", expires_at_ms=now_ms + 3_600_000))
    pool = load_pool(name)
    pool.select()
    assert pool.try_refresh_current() is None
    pool.mark_exhausted_and_rotate(status_code=401, api_key_hint="ya29.revoked")
    assert json.loads((home / "auth.json").read_text())["credential_pool"][name][0]["last_status"] == STATUS_DEAD


def test_installed_google_plugin_supplies_gemini_but_not_google_ai_ultra(monkeypatch, tmp_path):
    """The catalog plugin registers ``gemini`` AND its own ``google-ai-ultra``. A home plugin normally shadows a
    bundled one; here the bundled provider (family slots) keeps its name and aliases, the plugin adds ``gemini``."""
    bundled = providers.get_provider_profile("google-ai-ultra")
    official = Path(providers.__file__).resolve().parent.parent / "plugins" / "model-providers" / "_google_official"
    home = tmp_path / "hermes"
    shutil.copytree(official, home / "plugins" / "google", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))

    gemini = providers.get_provider_profile("gemini")
    assert gemini is not None and providers.provider_source("gemini") == "user"  # the plugin did load
    for name in ("google-ai-ultra", "google-account", "solstice", "solstice-oauth"):
        assert providers.get_provider_profile(name) is bundled, name
    assert type(bundled).__name__ == "GoogleAccountSlotProfile"
    assert [p for p in providers.list_providers() if p.name == "google-ai-ultra"] == [bundled]
