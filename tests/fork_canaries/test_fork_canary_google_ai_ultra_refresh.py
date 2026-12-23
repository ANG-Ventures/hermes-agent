"""Fork canary: a Google AI Ultra sign-in is renewed before it expires (audit item P04).

``google-ai-ultra`` comes from the vendored official google plugin; the credential pool decides when to call
the plugin's refresh. Google's bearer is opaque, so the pool's only clock is the stored ``expires_at_ms``, read
by one line of ``agent/credential_pool.py::CredentialPool._entry_needs_refresh``. Without that line every other
test stays green (they call ``plugin_row_is_expiring`` directly), and a session sends the old bearer until
Google answers 401.

The test signs in on disk (pool row plus the plugin's own account file) and resolves the provider the way a
turn does. The only stub is the HTTP POST to Google's token endpoint.
"""

import importlib
import time

import httpx
import pytest

PROVIDER = "google-ai-ultra"
SUB = "100000000000000000001"


@pytest.fixture
def token_posts(monkeypatch):
    posts = []

    def post(url, **kwargs):
        posts.append((url, kwargs["data"]))
        return httpx.Response(200, json={"access_token": "ya29.renewed", "expires_in": 3600,
                                         "refresh_token": "canary-refresh-2", "token_type": "Bearer"})

    monkeypatch.setattr(httpx, "post", post)
    return posts


@pytest.fixture
def sign_in(monkeypatch):
    """``sign_in(seconds_left)``: what ``hermes auth add google-ai-ultra`` leaves on disk."""
    import providers
    assert providers.get_provider_profile(PROVIDER) is not None, "google-ai-ultra is not registered"
    account_store = importlib.import_module("_hermes_google_official.account_store")
    dpop = importlib.import_module("_hermes_google_official.dpop")

    def no_keychain():
        raise account_store.KeychainUnavailable("canary: file storage only")

    monkeypatch.setattr(account_store, "detect_os_keychain", no_keychain)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "canary-client-secret")  # no desktop-config fetch

    def _sign_in(seconds_left):
        from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
        expires_at = int(time.time()) + seconds_left
        account_store.GoogleAccountStore().save_account(account_store.GoogleAccountRecord(
            sub=SUB, email="canary@example.com", client_id="canary-client", refresh_token="canary-refresh-1",
            access_token="ya29.first", expires_at=expires_at, dpop_jwk_private=dpop.generate_dpop_keypair()))
        load_pool(PROVIDER).add_entry(PooledCredential(
            provider=PROVIDER, id="canary", label="canary@example.com", auth_type=AUTH_TYPE_OAUTH, priority=0,
            source="manual:loopback_pkce", access_token="ya29.first", refresh_token="canary-refresh-1",
            expires_at_ms=expires_at * 1000, extra={"google_sub": SUB}))

    return _sign_in


def _bearer_for_a_turn():
    from hermes_cli.runtime_provider import resolve_runtime_provider
    runtime = resolve_runtime_provider(requested=PROVIDER)
    assert runtime["provider"] == PROVIDER
    return runtime["api_key"]


def test_a_sign_in_about_to_expire_is_renewed_before_the_turn_uses_it(sign_in, token_posts):
    # 200 s left: inside the plugin's 300 s margin, outside the pool's 120 s default.
    # RED if _entry_needs_refresh stops asking plugin_row_is_expiring, or the profile's margin is ignored.
    sign_in(200)
    assert _bearer_for_a_turn() == "ya29.renewed", "the turn was given the bearer that is about to expire"
    ((url, form),) = token_posts
    assert url.startswith("https://oauth2.googleapis.com/")
    assert (form["grant_type"], form["refresh_token"]) == ("refresh_token", "canary-refresh-1")
    # The rotated pair is stored: the next turn reuses it.
    assert _bearer_for_a_turn() == "ya29.renewed"
    assert len(token_posts) == 1
    from agent.credential_pool import load_pool
    (row,) = load_pool(PROVIDER).entries()
    assert (row.access_token, row.refresh_token) == ("ya29.renewed", "canary-refresh-2"), \
        "the pool row kept the refresh token Google has already replaced"


def test_a_sign_in_with_time_left_is_used_as_is(sign_in, token_posts):
    sign_in(1800)
    assert _bearer_for_a_turn() == "ya29.first"
    assert token_posts == []
