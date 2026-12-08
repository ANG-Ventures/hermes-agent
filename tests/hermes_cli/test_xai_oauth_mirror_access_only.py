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


def test_root_grant_reached_past_an_expired_profile_mirror_rotates_in_root(tmp_path, monkeypatch):
    """Prism a92c9cbcdcfa: a profile whose own mirror expired falls back to root's grant; refreshing that grant must
    write the rotated pair back to ROOT, not over the profile's mirror (root would keep a spent refresh token)."""
    from hermes_cli import auth

    profile_path = tmp_path / "profiles" / "work" / "auth.json"
    root_path = tmp_path / "root" / "auth.json"
    monkeypatch.setattr(auth, "_auth_file_path", lambda: profile_path)
    monkeypatch.setattr(auth, "_global_auth_file_path", lambda: root_path)
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-root"))
    profile_path.parent.mkdir(parents=True)
    root_path.parent.mkdir(parents=True)
    endpoint = {"token_endpoint": "https://auth.x.ai/oauth2/token"}
    profile_path.write_text(json.dumps({"version": 1, "providers": {"xai-oauth": {
        "auth_mode": "oauth_device_code", "mirror_from_role": True, "discovery": endpoint,
        "tokens": {"access_token": _jwt(-30), "refresh_token": ""}}}}))
    root_path.write_text(json.dumps({"version": 1, "providers": {"xai-oauth": {
        "auth_mode": "oauth_device_code", "discovery": endpoint,
        "tokens": {"access_token": _jwt(3600), "refresh_token": "root-rt-1"}}}}))
    new_access = _jwt(7200)
    spent = []

    def _pure(access_token, refresh_token, **kw):
        spent.append(refresh_token)
        return {"access_token": new_access, "refresh_token": "root-rt-2", "last_refresh": "2026-12-08T00:00:00Z"}

    monkeypatch.setattr(auth, "refresh_xai_oauth_pure", _pure)
    assert resolve_xai_oauth_runtime_credentials(force_refresh=True)["api_key"] == new_access
    assert spent == ["root-rt-1"]
    root = json.loads(root_path.read_text())["providers"]["xai-oauth"]["tokens"]
    assert (root["access_token"], root["refresh_token"]) == (new_access, "root-rt-2")
    prof = json.loads(profile_path.read_text())["providers"]["xai-oauth"]
    assert prof["tokens"]["refresh_token"] == "" and prof["mirror_from_role"] is True


def test_profile_pool_row_wins_over_a_root_mirror_singleton(tmp_path, monkeypatch):
    """Prism d7b724f8ad19: the first pass reads the PROFILE store only. Root's marked access-only singleton (account A)
    must not answer for a profile that has its own usable pool row (account B)."""
    from hermes_cli import auth

    profile_path = tmp_path / "profiles" / "work" / "auth.json"
    root_path = tmp_path / "root" / "auth.json"
    monkeypatch.setattr(auth, "_auth_file_path", lambda: profile_path)
    monkeypatch.setattr(auth, "_global_auth_file_path", lambda: root_path)
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-root"))
    profile_path.parent.mkdir(parents=True)
    root_path.parent.mkdir(parents=True)
    endpoint = {"token_endpoint": "https://auth.x.ai/oauth2/token"}
    at_a, at_b = _jwt(6 * 3600), _jwt(5 * 3600)
    root_path.write_text(json.dumps({"version": 1, "providers": {"xai-oauth": {
        "auth_mode": "oauth_device_code", "mirror_from_role": True, "discovery": endpoint,
        "tokens": {"access_token": at_a, "refresh_token": ""}}}}))
    profile_path.write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {"xai-oauth": [
        {"id": "b", "source": "manual:device_code", "access_token": at_b, "refresh_token": "rt-b"}]}}))
    monkeypatch.setattr(auth, "refresh_xai_oauth_pure", lambda *a, **k: pytest.fail("no refresh expected"))
    assert resolve_xai_oauth_runtime_credentials()["api_key"] == at_b


# --- No mirror marker anywhere: selection must equal the merge base (e6b0e113) ------------------------------------

_SINGLETON_KINDS = ("full", "unusable", "absent")
_POOL_KINDS = ("full", "absent")


def _no_marker_outcome(tmp_path, monkeypatch, ps, pp, rs, rp):
    """Account label of the bearer (PS/PP/RS/RP = profile/root singleton/pool row) or the AuthError code.

    A profile store and a root store, neither carrying ``mirror_from_role``. "unusable" = access token, no refresh."""
    from hermes_cli import auth

    profile_path = tmp_path / "profiles" / "work" / "auth.json"
    root_path = tmp_path / "root" / "auth.json"
    monkeypatch.setattr(auth, "_auth_file_path", lambda: profile_path)
    monkeypatch.setattr(auth, "_global_auth_file_path", lambda: root_path)
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-root"))
    profile_path.parent.mkdir(parents=True)
    root_path.parent.mkdir(parents=True)
    endpoint = {"token_endpoint": "https://auth.x.ai/oauth2/token"}
    labels = {}

    def _store(prefix, singleton, pool):
        store = {"version": 1, "providers": {}}
        if singleton != "absent":
            at = _jwt(6 * 3600) + prefix + "S"
            labels[at] = prefix + "S"
            store["providers"]["xai-oauth"] = {"auth_mode": "oauth_device_code", "discovery": endpoint, "tokens": {
                "access_token": at, "refresh_token": f"rt-{prefix}S" if singleton == "full" else ""}}
        if pool == "full":
            at = _jwt(5 * 3600) + prefix + "P"
            labels[at] = prefix + "P"
            store["credential_pool"] = {"xai-oauth": [
                {"id": prefix.lower(), "source": "manual:device_code", "access_token": at, "refresh_token": f"rt-{prefix}P"}]}
        return store

    profile_path.write_text(json.dumps(_store("P", ps, pp)))
    root_path.write_text(json.dumps(_store("R", rs, rp)))
    monkeypatch.setattr(auth, "refresh_xai_oauth_pure", lambda *a, **k: pytest.fail("no refresh expected"))
    try:
        return labels[resolve_xai_oauth_runtime_credentials()["api_key"]]
    except AuthError as exc:
        return exc.code


# Captured from the merge base e6b0e113 by running _no_marker_outcome over every cell (handback has the command).
_NO_MARKER_BASE = {
    ('full', 'full', 'full', 'full'): 'PS',
    ('full', 'full', 'full', 'absent'): 'PS',
    ('full', 'full', 'unusable', 'full'): 'PS',
    ('full', 'full', 'unusable', 'absent'): 'PS',
    ('full', 'full', 'absent', 'full'): 'PS',
    ('full', 'full', 'absent', 'absent'): 'PS',
    ('full', 'absent', 'full', 'full'): 'PS',
    ('full', 'absent', 'full', 'absent'): 'PS',
    ('full', 'absent', 'unusable', 'full'): 'PS',
    ('full', 'absent', 'unusable', 'absent'): 'PS',
    ('full', 'absent', 'absent', 'full'): 'PS',
    ('full', 'absent', 'absent', 'absent'): 'PS',
    ('unusable', 'full', 'full', 'full'): 'PP',
    ('unusable', 'full', 'full', 'absent'): 'PP',
    ('unusable', 'full', 'unusable', 'full'): 'PP',
    ('unusable', 'full', 'unusable', 'absent'): 'PP',
    ('unusable', 'full', 'absent', 'full'): 'PP',
    ('unusable', 'full', 'absent', 'absent'): 'PP',
    ('unusable', 'absent', 'full', 'full'): 'RS',
    ('unusable', 'absent', 'full', 'absent'): 'RS',
    ('unusable', 'absent', 'unusable', 'full'): 'RP',
    ('unusable', 'absent', 'unusable', 'absent'): 'xai_auth_missing_refresh_token',
    ('unusable', 'absent', 'absent', 'full'): 'RP',
    ('unusable', 'absent', 'absent', 'absent'): 'xai_auth_missing_refresh_token',
    ('absent', 'full', 'full', 'full'): 'RS',
    ('absent', 'full', 'full', 'absent'): 'RS',
    ('absent', 'full', 'unusable', 'full'): 'PP',
    ('absent', 'full', 'unusable', 'absent'): 'PP',
    ('absent', 'full', 'absent', 'full'): 'PP',
    ('absent', 'full', 'absent', 'absent'): 'PP',
    ('absent', 'absent', 'full', 'full'): 'RS',
    ('absent', 'absent', 'full', 'absent'): 'RS',
    ('absent', 'absent', 'unusable', 'full'): 'RP',
    ('absent', 'absent', 'unusable', 'absent'): 'xai_auth_missing_refresh_token',
    ('absent', 'absent', 'absent', 'full'): 'RP',
    ('absent', 'absent', 'absent', 'absent'): 'xai_auth_missing',
}


def test_root_full_singleton_beats_profile_pool_row_with_no_marker(tmp_path, monkeypatch):
    """Apollo 21:50 12-07: root full singleton (A) + profile pool row (B), no marker anywhere -> A, as on the base."""
    assert _no_marker_outcome(tmp_path, monkeypatch, "absent", "full", "full", "absent") == "RS"


@pytest.mark.parametrize("ps", _SINGLETON_KINDS)
@pytest.mark.parametrize("pp", _POOL_KINDS)
@pytest.mark.parametrize("rs", _SINGLETON_KINDS)
@pytest.mark.parametrize("rp", _POOL_KINDS)
def test_no_marker_selection_matches_merge_base(tmp_path, monkeypatch, ps, pp, rs, rp):
    assert _no_marker_outcome(tmp_path, monkeypatch, ps, pp, rs, rp) == _NO_MARKER_BASE[(ps, pp, rs, rp)]


@pytest.mark.parametrize("force", [False, True])
def test_expired_profile_pool_pair_never_overwrites_root_singleton_with_no_marker(tmp_path, monkeypatch, force):
    """Apollo 22:15 12-07 (reviewer matrix, 6 cells at ec998ee3): profile has no singleton and one pool row with an
    EXPIRED full pair (account B); root has a full singleton (account A); no marker anywhere. The bearer is A's, no
    refresh spends B's refresh token, and root's stored refresh token is its own (unchanged or its own rotation)."""
    from hermes_cli import auth

    profile_path = tmp_path / "profiles" / "work" / "auth.json"
    root_path = tmp_path / "root" / "auth.json"
    monkeypatch.setattr(auth, "_auth_file_path", lambda: profile_path)
    monkeypatch.setattr(auth, "_global_auth_file_path", lambda: root_path)
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-root"))
    profile_path.parent.mkdir(parents=True)
    root_path.parent.mkdir(parents=True)
    endpoint = {"token_endpoint": "https://auth.x.ai/oauth2/token"}
    at_a = _jwt(6 * 3600) + "A"
    root_path.write_text(json.dumps({"version": 1, "providers": {"xai-oauth": {
        "auth_mode": "oauth_device_code", "discovery": endpoint,
        "tokens": {"access_token": at_a, "refresh_token": "rt-A"}}}}))
    profile_path.write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {"xai-oauth": [
        {"id": "b", "source": "manual:device_code", "access_token": _jwt(-60) + "B", "refresh_token": "rt-B"}]}}))
    spent = []

    def _pure(access_token, refresh_token, **kw):
        spent.append(refresh_token)
        acct = refresh_token.split("-", 1)[1][:1]
        return {"access_token": _jwt(7200) + acct + "~r", "refresh_token": f"rt-{acct}~r",
                "last_refresh": "2026-12-08T00:00:00Z"}

    monkeypatch.setattr(auth, "refresh_xai_oauth_pure", _pure)
    bearer = resolve_xai_oauth_runtime_credentials(force_refresh=force)["api_key"]
    assert bearer.endswith(("A", "A~r"))                        # root's account, never the profile row's
    assert "rt-B" not in spent
    root_rt = json.loads(root_path.read_text())["providers"]["xai-oauth"]["tokens"]["refresh_token"]
    assert root_rt in ("rt-A", "rt-A~r")
