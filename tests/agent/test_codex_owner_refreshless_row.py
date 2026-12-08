"""A refresh-less Codex row (role-mirror access-only, hermes-home t_998ff11a) has nothing to spend: the owner must
refuse it WITHOUT a generation receipt. A receipt keyed on the empty token would fence every refresh-less row of the
owner for good, so a later fresh access token written beside it is refused as quarantined."""
import pytest

import agent.codex_owner as owner
import agent.credential_pool as cp
import hermes_cli.auth as auth
from tests.agent.test_codex_owner_transaction import stores, posts, put, P  # noqa: F401
from tests.agent.test_codex_owner_selection_review import row as jwt_row


def test_refresh_less_row_is_refused_without_a_receipt(stores, posts):  # noqa: F811
    _, local = stores
    stale = dict(jwt_row("stale", expired=True), refresh_token="")
    put(local, [stale])
    pool = owner.load()
    entry = pool._entries[0]
    with pytest.raises(auth.AuthError) as e:
        owner.refresh(pool, entry, True)
    assert e.value.code == "codex_access_only_no_refresh"   # a pool row: no #68004 singleton recovery fallthrough
    assert posts == [] and not owner._receipt(local, entry).exists()


def test_refresh_less_rows_stay_usable_after_an_expiring_one(stores, posts, monkeypatch):  # noqa: F811
    _, local = stores
    monkeypatch.setattr(auth, "_probe_codex_quota_restored", lambda *a, **kw: False)
    stale = dict(jwt_row("stale", expired=True), refresh_token="")
    put(local, [stale])
    with pytest.raises(auth.AuthError):   # an expired row with nothing to refresh with: an error, never its bearer
        auth.resolve_codex_runtime_credentials()
    assert not owner._receipt(local, cp.load_pool(P)._entries[0]).exists()
    fresh = dict(jwt_row("fresh"), refresh_token="")   # the keeper writes the role's newer access token
    put(local, [fresh])
    assert auth.resolve_codex_runtime_credentials()["api_key"] == fresh["access_token"]
    assert posts == []


def test_expired_refresh_less_row_is_never_handed_out(stores, posts, monkeypatch):  # noqa: F811
    """Prism 21dede35098e: the legacy pool fallback must not return an expired bearer it cannot refresh."""
    _, local = stores
    monkeypatch.setattr(auth, "_probe_codex_quota_restored", lambda *a, **kw: False)
    stale = dict(jwt_row("stale", expired=True), refresh_token="")
    put(local, [stale])
    for _ in range(2):
        with pytest.raises(auth.AuthError):
            auth.resolve_codex_runtime_credentials()
    assert posts == []


def test_fenced_row_is_not_handed_out_after_a_refresh_less_row(stores, posts, monkeypatch):  # noqa: F811
    """Prism 98e3bda2decf: a refresh-less pool row's verdict must not send the resolver to the raw pool fallback,
    which would return the fenced, expired bearer the owner just refused."""
    _, local = stores
    monkeypatch.setattr(auth, "_probe_codex_quota_restored", lambda *a, **kw: False)
    fenced = jwt_row("fenced", expired=True)
    stale = dict(jwt_row("stale", expired=True), refresh_token="")
    put(local, [fenced, stale])
    owner._reserve(local, owner.load()._entries[0])   # a killed writer's receipt fences the first row
    for _ in range(2):
        with pytest.raises(auth.AuthError) as e:
            auth.resolve_codex_runtime_credentials()
        assert e.value.code != "codex_auth_missing_refresh_token"
    assert posts == []


def test_near_expiry_refresh_less_row_is_served_to_its_exp(stores, posts, monkeypatch):  # noqa: F811
    """Inside the refresh skew but not yet expired, an access-only row is still a valid bearer: serve it, no POST."""
    import base64, json, time
    _, local = stores
    monkeypatch.setattr(auth, "_probe_codex_quota_restored", lambda *a, **kw: False)
    body = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 60, "sub": "near"}).encode()).decode().rstrip("=")
    near = dict(jwt_row("near"), access_token=f"e30.{body}.sig", refresh_token="")
    put(local, [near])
    assert auth.resolve_codex_runtime_credentials()["api_key"] == near["access_token"]
    assert posts == []


def test_pool_only_device_code_row_does_not_reopen_the_raw_fallback(stores, posts, monkeypatch):  # noqa: F811
    """Prism 671817f5fbd4: a pool row labelled device_code with no singleton behind it is not the singleton. Its
    refusal must not be codex_auth_missing_refresh_token, or the resolver's raw pool fallback returns the fenced row."""
    _, local = stores
    monkeypatch.setattr(auth, "_probe_codex_quota_restored", lambda *a, **kw: False)
    fenced = jwt_row("fenced", expired=True)
    stale = dict(jwt_row("stale", expired=True, source="device_code"), refresh_token="")
    put(local, [fenced, stale])   # no providers.openai-codex.tokens: the device_code row is pool-only
    owner._reserve(local, owner.load()._entries[0])
    for _ in range(2):
        with pytest.raises(auth.AuthError) as e:
            auth.resolve_codex_runtime_credentials()
        assert e.value.code != "codex_auth_missing_refresh_token"
    assert posts == []


def test_the_real_singleton_row_keeps_the_recovery_code(stores, posts):  # noqa: F811
    """The #68004 recovery verdict stays on the row bound to providers.openai-codex.tokens."""
    _, local = stores
    single = dict(jwt_row("single", expired=True, source="device_code"), refresh_token="")
    put(local, [single], providers={P: {"tokens": {"access_token": single["access_token"], "refresh_token": ""}}})
    pool = owner.load()
    entry = next(e for e in pool._entries if e.source == "device_code")
    with pytest.raises(auth.AuthError) as e:
        owner.refresh(pool, entry, True)
    assert e.value.code == "codex_auth_missing_refresh_token"
    assert posts == []
