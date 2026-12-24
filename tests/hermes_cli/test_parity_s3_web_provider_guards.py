"""Fork behaviour of the web server, the git reads behind it, and provider state that parity slice 3 re-applied
by hand and that no test named (the lanes' NO-GUARD lists, ledger-20261222-s3 lanes 11, 20 and 29)."""

import os
import subprocess
import sys
import types

import pytest


@pytest.mark.parametrize("gate", ["disabled", "unresolvable", "open", "held"])
def test_the_desktop_cron_ticker_asks_the_serve_admission_gate(monkeypatch, gate):
    """A held shared checkout must stop the desktop ticker's dispatch; a gate that is off or broken must not."""
    from gateway import checkout_admission
    from hermes_cli.web_server import _DesktopCronDispatchGate

    released = []

    class _Gate:
        def admit(self, method, *, internal):
            assert (method, internal) == ("cron:tick", False)
            if gate == "held":
                raise checkout_admission.AdmissionRefused("held")
            return types.SimpleNamespace(release=lambda: released.append(method))

    def process_gate(kind):
        assert kind == "serve"
        if gate == "unresolvable":
            raise RuntimeError("no settings")
        return None if gate == "disabled" else _Gate()

    monkeypatch.setattr(checkout_admission, "process_gate", process_gate)
    release = _DesktopCronDispatchGate().admit()

    if gate == "held":
        assert release is None
    else:
        release()
        assert released == (["cron:tick"] if gate == "open" else [])


def test_a_dashboard_git_status_does_not_rewrite_the_index(tmp_path):
    """A status that refreshes the index and is killed at its timeout strands ``index.lock``."""
    from hermes_cli.web_git import _git

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True,
                       capture_output=True)

    git("init", "-q")
    (tmp_path / "a").write_text("one\n", encoding="utf-8")
    git("add", "a")
    git("commit", "-qm", "a")
    os.utime(tmp_path / "a", (1, 1))  # same content, stale stat: a plain status would refresh the index
    before = (tmp_path / ".git" / "index").read_bytes()

    assert _git(str(tmp_path), ["status", "--porcelain"])[:2] == (0, "")
    assert (tmp_path / ".git" / "index").read_bytes() == before


def test_a_good_xai_save_clears_the_old_login_error(tmp_path, monkeypatch):
    """Fork #326: a revoked-token error left behind after a good re-login reads as a live outage."""
    from hermes_cli.auth import _auth_store_lock, _load_auth_store, _save_auth_store
    from hermes_cli.auth_xai import _save_xai_oauth_tokens

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with _auth_store_lock():
        store = _load_auth_store()
        store.setdefault("providers", {})["xai-oauth"] = {
            "tokens": {"access_token": "old", "refresh_token": "old"},
            "last_auth_error": {"code": "invalid_grant", "relogin_required": True}}
        _save_auth_store(store)

    _save_xai_oauth_tokens({"access_token": "new", "refresh_token": "new"})

    state = _load_auth_store()["providers"]["xai-oauth"]
    assert state["tokens"]["access_token"] == "new"
    assert "last_auth_error" not in state


def test_a_bundled_provider_module_imported_before_discovery_is_registered_again(tmp_path, monkeypatch):
    """Its import registered it before the entry-point scan, so a pip plugin of the same name may have
    replaced it; discovery replays it to keep the bundled one in front."""
    import providers

    name = "plugins.model_providers.parity_s3_probe"
    profile = object()
    replayed = []
    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(providers._PROFILES_BY_MODULE, name, [profile])
    monkeypatch.setattr(providers, "_register", lambda p, *a, **k: replayed.append(p))

    providers._exec_plugin_module(tmp_path, "bundled", name)

    assert replayed == [profile]


def test_the_serve_lifespan_publishes_the_admission_acknowledgment(monkeypatch):
    """Without the publisher the operator's hold reads UNKNOWN for the serve process and never completes."""
    import asyncio

    from fastapi.testclient import TestClient

    from gateway import checkout_admission
    from hermes_cli import web_server

    seen = []

    class _Gate:
        def set_active_work(self, fn):
            seen.append("active_work")

        def set_serving(self, fn):
            seen.append("serving")

        async def publish_forever(self):
            seen.append("publishing")
            try:
                await asyncio.Event().wait()
            finally:
                seen.append("stopped")

    gate = _Gate()
    monkeypatch.setattr(checkout_admission, "process_gate", lambda kind: gate if kind == "serve" else None)
    monkeypatch.setattr("tui_gateway.server._checkout_gate_ref", None)

    with TestClient(web_server.app) as client:
        client.get("/api/status")
    assert seen == ["active_work", "serving", "publishing", "stopped"]
