"""Tests for Codex auth — tokens stored in Hermes auth store (~/.hermes/auth.json)."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
import pytest

from hermes_cli.auth import (
    AuthError,
    DEFAULT_CODEX_BASE_URL,
    _read_codex_tokens,
    _save_codex_tokens,
    refresh_codex_oauth_pure,
    resolve_codex_runtime_credentials,
)


def _setup_hermes_auth(hermes_home: Path, *, access_token: str = "access", refresh_token: str = "refresh"):
    """Write Codex tokens into the Hermes auth store."""
    hermes_home.mkdir(parents=True, exist_ok=True)
    auth_store = {
        "version": 1,
        "active_provider": "openai-codex",
        "providers": {
            "openai-codex": {
                "tokens": {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                },
                "last_refresh": "2026-02-26T00:00:00Z",
                "auth_mode": "chatgpt",
            },
        },
    }
    auth_file = hermes_home / "auth.json"
    auth_file.write_text(json.dumps(auth_store, indent=2))
    return auth_file


def test_resolve_codex_runtime_credentials_missing_access_token(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes"
    _setup_hermes_auth(hermes_home, access_token="")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "missing-codex"))

    with pytest.raises(AuthError) as exc:
        resolve_codex_runtime_credentials()
    assert exc.value.code == "codex_auth_missing_access_token"
    assert exc.value.relogin_required is True


def test_resolve_codex_runtime_credentials_falls_back_to_pool_when_singleton_empty(tmp_path, monkeypatch):
    """Regression for #32992 — chat path returns 401 when singleton is empty but pool has creds.

    The chat path historically went through ``resolve_codex_runtime_credentials`` which
    only consulted ``providers.openai-codex.tokens`` and raised ``AuthError`` when that
    was empty.  The auxiliary path went through ``_read_codex_access_token`` which
    checks the pool first.  Users with creds only in the pool (manual seed, partial
    re-auth, restore from backup) hit a bare HTTP 401 on chat but worked fine on
    auxiliary calls.  The fallback closes that divergence.
    """
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    # Singleton: empty tokens (would normally raise AuthError).
    # Pool: valid access_token.
    auth_store = {
        "version": 1,
        "providers": {},  # no openai-codex singleton at all
        "credential_pool": {
            "openai-codex": [
                {
                    "source": "device_code",
                    "access_token": "pool-fallback-token",
                    "refresh_token": "pool-refresh",
                    "last_status": "ok",
                    "auth_type": "oauth",
                },
            ],
        },
    }
    (hermes_home / "auth.json").write_text(json.dumps(auth_store))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    resolved = resolve_codex_runtime_credentials()
    assert resolved["api_key"] == "pool-fallback-token"
    assert resolved["source"] == "credential_pool"
    assert resolved["base_url"]  # default codex backend URL


def test_save_codex_tokens_syncs_credential_pool(tmp_path, monkeypatch):
    """Re-auth must update the credential_pool device_code entry, not just providers.

    Regression for #33000: the runtime selects from credential_pool, so a
    re-auth that only refreshed providers.openai-codex.tokens left the pool
    holding a consumed refresh token and stale error markers, causing an
    immediate 401 token_invalidated on the next request.
    """
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "openai-codex": {
                "tokens": {"access_token": "old-at", "refresh_token": "old-rt"},
                "last_refresh": "2026-01-01T00:00:00Z",
                "auth_mode": "chatgpt",
            },
        },
        "credential_pool": {
            "openai-codex": [
                {
                    "id": "abc123",
                    "source": "device_code",
                    "auth_type": "oauth",
                    "access_token": "old-at",
                    "refresh_token": "old-rt",
                    "last_status": "exhausted",
                    "last_error_code": 401,
                    "last_error_reason": "token_invalidated",
                    "last_error_reset_at": 9999999999,
                },
                {
                    "id": "manual1",
                    "source": "manual:codex",
                    "auth_type": "oauth",
                    "access_token": "manual-at",
                    "refresh_token": "manual-rt",
                },
            ],
        },
    }))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    _save_codex_tokens({"access_token": "new-at", "refresh_token": "new-rt"},
                       last_refresh="2026-05-27T00:00:00Z")

    auth = json.loads((hermes_home / "auth.json").read_text())
    pool = auth["credential_pool"]["openai-codex"]
    seeded = next(e for e in pool if e["source"] == "device_code")
    assert seeded["access_token"] == "new-at"
    assert seeded["refresh_token"] == "new-rt"
    assert seeded["last_refresh"] == "2026-05-27T00:00:00Z"
    assert seeded["last_status"] is None
    assert seeded["last_error_code"] is None
    assert seeded["last_error_reason"] is None
    assert seeded["last_error_reset_at"] is None

    # Manual entries are independent credentials and must not be overwritten.
    manual = next(e for e in pool if e["source"] == "manual:codex")
    assert manual["access_token"] == "manual-at"
    assert manual["refresh_token"] == "manual-rt"

    # Provider singleton is updated too.
    assert auth["providers"]["openai-codex"]["tokens"]["access_token"] == "new-at"


def test_save_codex_tokens_preserves_manual_rows_even_with_identical_tokens(tmp_path, monkeypatch):
    """Only device_code declares singleton ownership; copied manual rows
    require explicit migration, not token-equality-based automatic joining.
    """
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "openai-codex": {
                "tokens": {"access_token": "old-at", "refresh_token": "old-rt"},
                "last_refresh": "2026-01-01T00:00:00Z",
                "auth_mode": "chatgpt",
            },
        },
        "credential_pool": {
            "openai-codex": [
                {
                    "id": "seeded",
                    "source": "device_code",
                    "auth_type": "oauth",
                    "access_token": "old-at",
                    "refresh_token": "old-rt",
                },
                # Suspected legacy alias: identical bytes are not ownership.
                # Explicit migration must retire this independent row.
                {
                    "id": "legacy-alias",
                    "source": "manual:device_code",
                    "auth_type": "oauth",
                    "access_token": "old-at",
                    "refresh_token": "old-rt",
                    "last_status": "exhausted",
                    "last_error_code": 401,
                    "last_error_reason": "token_invalidated",
                },
                # Independent account from `hermes auth add openai-codex` —
                # its tokens are distinct from the singleton.  Must NOT be
                # overwritten by a re-auth that targeted a different account
                # (#39236).
                {
                    "id": "independent",
                    "source": "manual:device_code",
                    "auth_type": "oauth",
                    "access_token": "independent-at",
                    "refresh_token": "independent-rt",
                },
                {
                    "id": "api-key",
                    "source": "manual:api_key",
                    "auth_type": "api_key",
                    "access_token": "user-api-key",
                },
            ],
        },
    }))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    _save_codex_tokens({"access_token": "fresh-at", "refresh_token": "fresh-rt"},
                       last_refresh="2026-05-28T00:00:00Z")

    auth = json.loads((hermes_home / "auth.json").read_text())
    pool = auth["credential_pool"]["openai-codex"]

    # Singleton-seeded device_code entry: refreshed and error markers cleared.
    seeded = next(e for e in pool if e["id"] == "seeded")
    assert seeded["access_token"] == "fresh-at"
    assert seeded["refresh_token"] == "fresh-rt"

    # Suspected alias stays untouched until explicitly migrated.
    legacy = next(e for e in pool if e["id"] == "legacy-alias")
    assert legacy["access_token"] == "old-at"
    assert legacy["refresh_token"] == "old-rt"
    assert "last_refresh" not in legacy
    assert legacy["last_status"] == "exhausted"
    assert legacy["last_error_code"] == 401
    assert legacy["last_error_reason"] == "token_invalidated"

    # Independent manual:device_code entry: NOT overwritten (#39236).
    independent = next(e for e in pool if e["id"] == "independent")
    assert independent["access_token"] == "independent-at"
    assert independent["refresh_token"] == "independent-rt"

    # manual:api_key entry: untouched — independent credential.
    api_key = next(e for e in pool if e["source"] == "manual:api_key")
    assert api_key["access_token"] == "user-api-key"
    assert "refresh_token" not in api_key or api_key.get("refresh_token") is None


def test_save_codex_tokens_clears_error_markers_only_on_refreshed_entries(tmp_path, monkeypatch):
    """Error markers must be cleared only on entries that were actually
    refreshed by this re-auth.  Independent ``manual:device_code`` entries
    with their own stale-error markers must be left alone (their stale state
    is not the current re-auth's business).
    """
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "openai-codex": {
                "tokens": {"access_token": "acctA-at", "refresh_token": "acctA-rt"},
                "auth_mode": "chatgpt",
            },
        },
        "credential_pool": {
            "openai-codex": [
                {
                    "id": "seeded",
                    "source": "device_code",
                    "auth_type": "oauth",
                    "access_token": "acctA-at",
                    "refresh_token": "acctA-rt",
                    "last_status": "exhausted",
                    "last_error_code": 401,
                },
                {
                    "id": "acctB",
                    "source": "manual:device_code",
                    "auth_type": "oauth",
                    "access_token": "acctB-at",
                    "refresh_token": "acctB-rt",
                    "last_status": "exhausted",
                    "last_error_code": 429,
                    "last_error_reason": "quota_exhausted",
                },
            ],
        },
    }))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    _save_codex_tokens(
        {"access_token": "fresh-at", "refresh_token": "fresh-rt"},
        last_refresh="2026-06-05T00:00:00Z",
    )

    auth = json.loads((hermes_home / "auth.json").read_text())
    pool = auth["credential_pool"]["openai-codex"]

    # Singleton: refreshed AND error markers cleared.
    seeded = next(e for e in pool if e["id"] == "seeded")
    assert seeded["access_token"] == "fresh-at"
    assert seeded["last_status"] is None
    assert seeded["last_error_code"] is None

    # Independent acctB: NOT refreshed AND error markers NOT cleared.
    # (Its 429 quota state belongs to acctB's own account, not acctA's re-auth.)
    acctB = next(e for e in pool if e["id"] == "acctB")
    assert acctB["access_token"] == "acctB-at"  # not overwritten
    assert acctB["last_status"] == "exhausted"  # not cleared
    assert acctB["last_error_code"] == 429
    assert acctB["last_error_reason"] == "quota_exhausted"


def test_codex_tokens_not_written_to_shared_file(tmp_path, monkeypatch):
    """Verify _save_codex_tokens writes only to Hermes auth store, not ~/.codex/."""
    hermes_home = tmp_path / "hermes"
    codex_home = tmp_path / "codex-cli"
    hermes_home.mkdir(parents=True, exist_ok=True)
    codex_home.mkdir(parents=True, exist_ok=True)

    (hermes_home / "auth.json").write_text(json.dumps({"version": 1, "providers": {}}))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    _save_codex_tokens({"access_token": "hermes-at", "refresh_token": "hermes-rt"})

    # ~/.codex/auth.json should NOT exist — _save_codex_tokens only touches Hermes store
    assert not (codex_home / "auth.json").exists()

    # Hermes auth store should have the tokens
    data = _read_codex_tokens()
    assert data["tokens"]["access_token"] == "hermes-at"


def test_resolve_returns_hermes_auth_store_source(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes"
    _setup_hermes_auth(hermes_home)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    creds = resolve_codex_runtime_credentials()
    assert creds["source"] == "hermes-auth-store"
    assert creds["provider"] == "openai-codex"
    assert creds["base_url"] == DEFAULT_CODEX_BASE_URL


class _StubHTTPResponse:
    def __init__(self, status_code: int, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if isinstance(payload, (dict, list)) else str(payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _StubHTTPClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        return self._response


def _patch_httpx(monkeypatch, response):
    def _factory(*args, **kwargs):
        return _StubHTTPClient(response)

    monkeypatch.setattr("hermes_cli.auth.httpx.Client", _factory)


def test_refresh_429_classified_as_quota_not_auth_failure(monkeypatch):
    """429 from the token endpoint is a usage-quota cap, not an auth failure.

    Regression test for #32790: must NOT force relogin and must carry the
    dedicated rate-limit code so callers surface a "retry later" notice rather
    than a misleading "run hermes auth".
    """
    from hermes_cli.auth import (
        CODEX_RATE_LIMITED_CODE,
        format_auth_error,
        is_rate_limited_auth_error,
    )

    response = _StubHTTPResponse(
        429,
        {"error": {"message": "You hit your usage limit.", "code": "usage_limit_reached"}},
        headers={"retry-after": "120"},
    )
    _patch_httpx(monkeypatch, response)

    with pytest.raises(AuthError) as exc_info:
        refresh_codex_oauth_pure("a-tok", "r-tok")

    err = exc_info.value
    assert err.code == CODEX_RATE_LIMITED_CODE
    assert err.relogin_required is False
    assert is_rate_limited_auth_error(err) is True
    # User-facing copy must not tell the operator to re-authenticate.
    rendered = format_auth_error(err)
    assert "re-authenticate" not in rendered
    assert "hermes auth" not in rendered


def test_refresh_429_without_retry_after_header(monkeypatch):
    """429 without a Retry-After header still classifies as quota, no relogin."""
    from hermes_cli.auth import CODEX_RATE_LIMITED_CODE

    response = _StubHTTPResponse(429, {"error": "rate_limited"})
    _patch_httpx(monkeypatch, response)

    with pytest.raises(AuthError) as exc_info:
        refresh_codex_oauth_pure("a-tok", "r-tok")

    err = exc_info.value
    assert err.code == CODEX_RATE_LIMITED_CODE
    assert err.relogin_required is False


def test_pool_only_force_refresh_rotates_the_pool_entry(tmp_path, monkeypatch):
    """Pool-only setup (empty singleton): ``force_refresh`` must refresh the pool credential
    instead of handing back the same token the caller just got a 401 for.

    Fork contract (#673): pool rows refresh through the single-use owner transaction in
    ``agent.codex_owner`` (which POSTs via ``refresh_codex_oauth_pure``), not through
    ``load_pool().try_refresh_matching`` — so the double sits on the token refresh itself."""
    from hermes_cli import auth

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1, "providers": {},
        "credential_pool": {"openai-codex": [{
            "source": "device_code", "access_token": "pool-revoked", "refresh_token": "pool-refresh",
            "last_status": "ok", "auth_type": "oauth"}]},
    }))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    hints = []

    def _rotate(access_token, refresh_token, **_kw):
        hints.append(access_token)
        return {"access_token": "pool-fresh", "refresh_token": "pool-refresh-2",
                "last_refresh": "2026-01-01T00:00:00Z"}

    monkeypatch.setattr(auth, "refresh_codex_oauth_pure", _rotate)

    resolved = resolve_codex_runtime_credentials(force_refresh=True)
    assert resolved["api_key"] == "pool-fresh"
    assert resolved["source"] == "credential_pool"
    assert hints == ["pool-revoked"]
    rows = json.loads((hermes_home / "auth.json").read_text())["credential_pool"]["openai-codex"]
    assert [r["access_token"] for r in rows] == ["pool-fresh"]


def _expired_codex_jwt(exp: int = 1000000000) -> str:
    """Codex access-token shape with an ``exp`` far in the past, so resolution wants a refresh."""
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.sig"


def _deny_singleton_refresh(monkeypatch, *, relogin: bool = True) -> list:
    """Make the singleton refresh fail like the wire would: terminally (invalid_grant, relogin)
    or transiently (a 429 throttle whose stored token is still valid). Returns the refresh tokens
    sent; this process starts with no remembered rejections."""
    from hermes_cli.auth import CODEX_RATE_LIMITED_CODE
    monkeypatch.setattr("hermes_cli.auth_codex._TERMINALLY_REJECTED_CODEX_GRANTS", set(), raising=False)
    sent: list = []

    def _fail(access_token, refresh_token, *, timeout_seconds=20.0, **_kwargs):
        sent.append(refresh_token)
        raise AuthError(
            "Codex token refresh failed: Invalid refresh token." if relogin
            else "OpenAI is rate-limiting Codex login requests (HTTP 429).",
            provider="openai-codex",
            code="codex_invalid_grant" if relogin else CODEX_RATE_LIMITED_CODE,
            relogin_required=relogin)
    monkeypatch.setattr("hermes_cli.auth.refresh_codex_oauth_pure", _fail)
    return sent


def _codex_singleton_state(access_token, refresh_token) -> dict:
    """The ``providers.openai-codex`` block of an auth store carrying the given singleton."""
    return {"openai-codex": {
        "tokens": {"access_token": access_token, "refresh_token": refresh_token},
        "last_refresh": "2026-01-01T00:00:00Z", "auth_mode": "chatgpt"}}


def _codex_pool_row(row_id, source, access_token, refresh_token) -> dict:
    """A credential_pool row; dummy non-secret values come from the callers' fixtures."""
    return {"id": row_id, "source": source, "auth_type": "oauth",
            "access_token": access_token, "refresh_token": refresh_token, "last_status": "ok"}


def test_terminal_singleton_refresh_failure_uses_healthy_pool_row(tmp_path, monkeypatch):
    """Regression for #136151 — a rejected singleton refresh must fall back to an eligible
    independent pool row (skipping the dead singleton's mirror) before the error reaches the
    gateway and switches providers."""
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    dead = _expired_codex_jwt()
    survivor = "healthy" + "-pool" + "-token"  # dummy fixture value, not a real credential
    mirror = _codex_pool_row("mirror", "device_code", dead, "rejected" + "-rt")
    healthy = _codex_pool_row("healthy", "manual:device_code", survivor, "healthy" + "-rt")
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": _codex_singleton_state(dead, "rejected" + "-rt"),
        "credential_pool": {"openai-codex": [mirror, healthy]},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))
    sent = _deny_singleton_refresh(monkeypatch, relogin=True)

    resolved = resolve_codex_runtime_credentials()
    assert resolved["api_key"] == survivor
    assert resolved["source"] == "credential_pool"
    assert resolved["base_url"]  # routed per the row/host rule, not left empty
    # Later lookups go straight to the survivor: the rejected refresh token is never re-sent.
    assert [resolve_codex_runtime_credentials()["api_key"] for _ in range(2)] == [survivor, survivor]
    assert sent == ["rejected" + "-rt"]

    # Resolution is read-only for the dead grant: no overwrite, no blanket quarantine.
    on_disk = json.loads((hermes_home / "auth.json").read_text(encoding="utf-8-sig"))
    assert on_disk["providers"]["openai-codex"]["tokens"]["access_token"] == dead
    assert [e["id"] for e in on_disk["credential_pool"]["openai-codex"]] == ["mirror", "healthy"]


def test_terminal_singleton_refresh_failure_refreshes_an_expired_survivor(tmp_path, monkeypatch):
    """The surviving pool row is refreshed when its own access token has expired, so the fallback
    never hands the caller a bearer that 401s on the wire."""
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    dead = _expired_codex_jwt()
    survivor = _codex_pool_row("survivor", "manual:device_code", _expired_codex_jwt(1000000001), "survivor" + "-rt")
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": _codex_singleton_state(dead, "rejected" + "-rt"),
        "credential_pool": {"openai-codex": [survivor]},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))
    sent = []

    def _token_endpoint(access_token, refresh_token, **_kwargs):  # the owner transaction's POST (fork #673)
        sent.append(refresh_token)
        if refresh_token == "rejected" + "-rt":
            raise AuthError("Codex token refresh failed: Invalid refresh token.", provider="openai-codex",
                            code="invalid_grant", relogin_required=True)
        return {"access_token": "survivor" + "-fresh", "refresh_token": "survivor" + "-rt-next",
                "last_refresh": "2026-12-01T00:00:00Z"}

    monkeypatch.setattr("hermes_cli.auth.refresh_codex_oauth_pure", _token_endpoint)

    resolved = resolve_codex_runtime_credentials()
    assert resolved["api_key"] == "survivor" + "-fresh"
    assert sent == ["rejected" + "-rt", "survivor" + "-rt"]


def test_terminal_singleton_refresh_failure_skips_a_rejected_survivor(tmp_path, monkeypatch):
    """Three logins: singleton and pool row 1 both rejected, row 2 healthy. The fallback must move
    past row 1 to row 2 rather than give up, and POST each single-use refresh token at most once."""
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    rows = [_codex_pool_row(f"row{i}", "manual:device_code", _expired_codex_jwt(1000000000 + i), f"row{i}-rt")
            for i in (1, 2)]
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": _codex_singleton_state(_expired_codex_jwt(), "rejected" + "-rt"),
        "credential_pool": {"openai-codex": rows},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))
    monkeypatch.setattr("hermes_cli.auth_codex._TERMINALLY_REJECTED_CODEX_GRANTS", set(), raising=False)
    sent = []
    fresh = _expired_codex_jwt(4102444800)  # year 2100: not expiring

    def _token_endpoint(access_token, refresh_token, *, timeout_seconds=20.0, **_kwargs):
        sent.append(refresh_token)
        if refresh_token != "row2-rt":
            raise AuthError("Codex token refresh failed: Invalid refresh token.", provider="openai-codex",
                            code="invalid_grant", relogin_required=True)
        return {"access_token": fresh, "refresh_token": "row2-rt-next", "last_refresh": "2026-12-01T00:00:00Z"}

    monkeypatch.setattr("hermes_cli.auth.refresh_codex_oauth_pure", _token_endpoint)

    resolved = resolve_codex_runtime_credentials()
    assert (resolved["api_key"], resolved["source"]) == (fresh, "credential_pool")
    assert sorted(sent) == ["rejected" + "-rt", "row1-rt", "row2-rt"]


def test_transient_singleton_refresh_failure_serves_a_healthy_pool_row(tmp_path, monkeypatch):
    """Fork contract (#673, agent/codex_owner.resolve_runtime): a throttled (429) singleton refresh moves on to a
    healthy independent row of the same owner. Upstream surfaces the throttle instead; the fork's rule is also held
    by test_codex_owner_review_receipts.py::test_runtime_failed_singleton_falls_back_to_healthy_manual."""
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    healthy = _codex_pool_row(
        "healthy", "manual:device_code", "healthy" + "-pool" + "-token", "healthy" + "-rt")
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": _codex_singleton_state(_expired_codex_jwt(), "still" + "-valid" + "-rt"),
        "credential_pool": {"openai-codex": [healthy]},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))
    _deny_singleton_refresh(monkeypatch, relogin=False)

    resolved = resolve_codex_runtime_credentials()
    assert (resolved["api_key"], resolved["source"]) == ("healthy" + "-pool" + "-token", "credential_pool")


def test_read_only_pool_resolution_skips_a_revoked_row(tmp_path, monkeypatch):
    """#140838: model pickers resolve read-only; a revoked (DEAD) row ahead of a healthy one
    must not be the credential they fetch the model list with."""
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    revoked = {**_codex_pool_row("revoked", "manual:device_code", "revoked" + "-token", "revoked" + "-rt"),
               "last_status": "dead", "last_error_reason": "invalid_grant"}
    healthy = _codex_pool_row("healthy", "manual:device_code", "healthy" + "-token", "healthy" + "-rt")
    (hermes_home / "auth.json").write_text(json.dumps({
        "version": 1, "credential_pool": {"openai-codex": [revoked, healthy]}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))

    assert resolve_codex_runtime_credentials(read_only=True)["api_key"] == "healthy" + "-token"
