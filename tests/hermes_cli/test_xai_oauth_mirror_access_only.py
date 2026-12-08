"""Role-mirror access-only xAI grants (hermes-home xai-token-keeper XTK_MIRROR_FROM_ROLE, t_998ff11a N2).

In mirror mode the keeper blanks every xai-oauth refresh token on the host and marks the slot
``mirror_from_role: true``. The runtime must use such a slot's access token until its exp and never refresh it;
an unmarked refresh-less slot keeps the old "missing refresh_token" refusal.
"""

import base64
import json
import time

import pytest

from hermes_cli.auth import AuthError, resolve_xai_oauth_runtime_credentials


def _jwt(exp_in: int) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + exp_in}).encode()).rstrip(b"=").decode()
    return f"h.{body}.s"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    posts = []

    class _NoNet:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            posts.append(k.get("data"))
            raise AssertionError("refresh POST in mirror mode")

        def get(self, *a, **k):
            posts.append("GET")
            raise AssertionError("discovery GET in mirror mode")

    monkeypatch.setattr("hermes_cli.auth.httpx.Client", _NoNet)
    return h, posts


def _write(h, *, singleton=None, pool=None, marked=True):
    store = {"version": 1, "providers": {}}
    if singleton is not None:
        state = {"auth_mode": "oauth_device_code", "tokens": singleton,
                 "discovery": {"token_endpoint": "https://auth.x.ai/oauth2/token"}}
        if marked:
            state["mirror_from_role"] = True
        store["providers"]["xai-oauth"] = state
    if pool is not None:
        store["credential_pool"] = {"xai-oauth": pool}
    (h / "auth.json").write_text(json.dumps(store))


@pytest.mark.parametrize("exp_in", [6 * 3600, 60])   # fresh, and inside the proactive refresh skew
def test_marked_access_only_singleton_is_used_and_never_refreshed(home, exp_in):
    h, posts = home
    at = _jwt(exp_in)
    _write(h, singleton={"access_token": at, "refresh_token": ""})
    got = resolve_xai_oauth_runtime_credentials()
    assert got["api_key"] == at and posts == []
    got = resolve_xai_oauth_runtime_credentials(force_refresh=True)
    assert got["api_key"] == at and posts == []


def test_marked_access_only_singleton_past_exp_fails_without_post_or_quarantine(home):
    h, posts = home
    _write(h, singleton={"access_token": _jwt(-30), "refresh_token": ""})
    before = (h / "auth.json").read_text()
    with pytest.raises(AuthError) as e:
        resolve_xai_oauth_runtime_credentials()
    assert e.value.code == "xai_mirror_access_expired" and posts == []
    assert (h / "auth.json").read_text() == before   # never quarantined: the keeper re-mirrors it


def test_marked_access_only_pool_row_is_used(home):
    h, posts = home
    at = _jwt(6 * 3600)
    _write(h, pool=[{"id": "x0", "priority": 0, "source": "device_code", "auth_type": "oauth",
                     "access_token": at, "refresh_token": "", "mirror_from_role": True}])
    assert resolve_xai_oauth_runtime_credentials()["api_key"] == at and posts == []


def test_unmarked_refresh_less_singleton_is_still_refused(home):
    h, posts = home
    _write(h, singleton={"access_token": _jwt(6 * 3600), "refresh_token": ""}, marked=False)
    with pytest.raises(AuthError) as e:
        resolve_xai_oauth_runtime_credentials()
    assert e.value.code == "xai_auth_missing_refresh_token" and posts == []


def test_marker_with_a_refresh_token_is_the_normal_path(home):
    """A login added after turn-on carries a refresh token until the keeper's next pass: normal behaviour."""
    h, posts = home
    at = _jwt(6 * 3600)
    _write(h, singleton={"access_token": at, "refresh_token": "rt-1"})
    assert resolve_xai_oauth_runtime_credentials()["api_key"] == at and posts == []


@pytest.mark.parametrize("where", ["singleton", "pool_row"])
def test_expired_mirror_does_not_mask_a_usable_pool_grant(home, where):
    """Prism c0ada9be3d43: an expired access-only mirror is skipped while a usable slot remains."""
    h, posts = home
    good = _jwt(6 * 3600)
    usable = {"id": "x1", "priority": 1, "source": "manual:device_code", "auth_type": "oauth",
              "access_token": good, "refresh_token": "rt-1"}
    expired = {"access_token": _jwt(-30), "refresh_token": ""}
    if where == "singleton":
        _write(h, singleton=expired, pool=[usable])
    else:
        _write(h, pool=[dict(expired, id="x0", priority=0, source="device_code", auth_type="oauth",
                             mirror_from_role=True), usable])
    for _ in range(2):
        assert resolve_xai_oauth_runtime_credentials()["api_key"] == good and posts == []


def test_expired_mirror_pool_row_alone_reports_mirror_expired(home):
    h, posts = home
    _write(h, pool=[{"id": "x0", "priority": 0, "source": "device_code", "auth_type": "oauth",
                     "access_token": _jwt(-30), "refresh_token": "", "mirror_from_role": True}])
    with pytest.raises(AuthError) as e:
        resolve_xai_oauth_runtime_credentials()
    assert e.value.code == "xai_mirror_access_expired" and posts == []
