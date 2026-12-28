"""A unit asks its provider's name for the endpoint; the dispatcher's own answer may be stale (t_7a9d56bf).

2026-12-28: for 50 minutes the gateway resolved ``claude-alr`` to a dead placeholder address, while each fresh unit process
resolved it correctly. Every default-route unit compared the two, died with 0 API calls and was reported completed.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.completion_notices.rendering import format_process_notification
from agent.subagents.config import _name_owns_endpoint, _resolve_delegation_credentials
from tests.integration.test_boomerang_parent_routing_http import endpoints
from tools.delegate_tool_routing import persist_task_route, recover_route_parent
from hermes_cli.auth import PROVIDER_REGISTRY

DRIVER = Path(__file__).parent / "fixtures" / "delegation_unit_stale_endpoint.py"
STALE = "http://127.0.0.1:1/unrouted-lane"


def _run_unit(tmp_path, source, *, lane_dead=False, fallback=False):
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(home.parent))
    with endpoints("ANSWER") as (base, trace):
        live = f"{base}/cross-vendor/v1"
        proc = subprocess.run([sys.executable, str(DRIVER), str(home), STALE if lane_dead else live, source, *([live] if fallback else [])],
                              env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return json.loads((home / "out.json").read_text()), trace, live


def test_a_unit_on_a_named_provider_starts_on_the_endpoint_the_name_has_now(tmp_path):
    payload, trace, _ = _run_unit(tmp_path, "named")
    assert not payload.get("error"), payload
    assert [(r["status"], r["summary"]) for r in payload["results"]] == [("completed", "ANSWER")]
    assert [row["model"] for row in trace] == ["child-m"]


def test_a_refused_unit_is_an_error_that_names_both_endpoints(tmp_path):
    """The parent's endpoint can be hand-picked, so an inherited one that moved is still refused."""
    payload, trace, live = _run_unit(tmp_path, "parent")
    assert trace == []
    assert payload["status"] == "error"
    assert STALE in payload["error"] and live in payload["error"] and "custom:lane" in payload["error"]
    notice = format_process_notification(payload)
    assert "completed" not in notice.lower().split("status:", 1)[-1].splitlines()[0], notice


def test_a_unit_whose_own_lane_is_dead_is_refused_at_once(tmp_path):
    payload, trace, _ = _run_unit(tmp_path, "named", lane_dead=True)
    assert trace == []
    assert payload["status"] == "error" and "results" not in payload, payload
    assert "custom:lane has no address" in payload["error"], payload


def test_a_unit_whose_own_lane_is_dead_still_uses_its_fallback(tmp_path):
    payload, trace, _ = _run_unit(tmp_path, "named", lane_dead=True, fallback=True)
    assert [(r["status"], r["summary"]) for r in payload["results"]] == [("completed", "ANSWER")], payload
    assert [row["model"] for row in trace] == ["child-m"]


@pytest.mark.parametrize("now,shown", [("http://user:hunter2@moved/v1?api_key=hunter2", "http://moved/v1"), ("", "(unset)"),
                                       ("https://moved/v1?code=hunter2#hunter2", "https://moved/v1"),
                                       ("user:hunter2@moved/v1", "(not a URL)"),
                                       ("http://selected/v1?code=hunter2", "http://selected/v1 with another query")])
def test_a_moved_delegation_base_url_is_named_without_its_credentials(now, shown):
    route = {"provider": "custom", "model": "m", "base_url": "http://selected/v1", "fallback_chain": []}
    with pytest.raises(ValueError) as error:
        recover_route_parent(None, route, credential_ref={"source": "delegation_config"}, delegation_cfg={"base_url": now})
    assert "http://selected/v1" in str(error.value) and f"delegation.base_url is now {shown}" in str(error.value)
    assert "hunter2" not in str(error.value)


def _record(cfg):
    creds = _resolve_delegation_credentials(cfg, None)
    child = SimpleNamespace(_boomerang_parent_route={
        "source": "parent", "fallback_chain": [], "request_overrides": {},
        **{key: creds[key] for key in ("model", "provider", "base_url", "api_mode")}})
    return persist_task_route(child, creds, cfg, source="delegation-default")


@pytest.mark.parametrize("provider,env,default", [
    ("openrouter", "OPENROUTER", "https://openrouter.ai/api/v1"), ("deepseek", "DEEPSEEK", "https://api.deepseek.com/v1")])
@pytest.mark.parametrize("picked_in", ["model.base_url", "env"])
def test_a_hand_picked_mirror_of_a_built_in_provider_stays_pinned(provider, env, default, picked_in, monkeypatch):
    """The mirror is gone when the unit starts: the name then answers the public endpoint, which must not get the task."""
    mirror = "https://mirror.example/v1"
    monkeypatch.setenv(f"{env}_API_KEY", "sk-or-test-key-0123456789")
    config = Path(os.environ["HERMES_HOME"], "config.yaml")
    plain = f"model:\n  provider: {provider}\n  default: m\n"
    config.write_text(plain + (f"  base_url: {mirror}\n" if picked_in == "model.base_url" else ""))
    if picked_in == "env":
        monkeypatch.setenv(f"{env}_BASE_URL", mirror)
    route, ref = _record({"provider": provider, "model": "m"})
    assert route["base_url"] == mirror
    config.write_text(plain)
    monkeypatch.delenv(f"{env}_BASE_URL", raising=False)
    with pytest.raises(ValueError, match=f"dispatched on {mirror}, .* is now {default}"):
        recover_route_parent(None, route, credential_ref=ref)
    # Without a mirror the unit starts: a recorded default still matches what the name answers.
    route, ref = _record({"provider": provider, "model": "m"})
    assert recover_route_parent(SimpleNamespace(base_url="", api_key=None), route, credential_ref=ref).base_url == default


# Every bundled provider whose plugin reads its URL variable into its declared default at import.
IMPORT_READERS = [("gemini-elr", "GEMINI_ELR_BASE_URL", "http://127.0.0.1:18834/v1"),
                  ("meta-ai", "META_BASE_URL", "https://api.meta.ai/v1"),
                  ("router", "RAMP_ROUTER_BASE_URL", "https://api.router.com/v1")]


def test_every_provider_that_reads_its_url_variable_at_import_is_listed():
    """Loads the plugins with every declared URL variable set: a default that follows one is an import-time read."""
    variables = {row.base_url_env_var for row in PROVIDER_REGISTRY.values() if row.base_url_env_var}
    code = ("import json; from hermes_cli.auth import PROVIDER_REGISTRY; "
            "print(json.dumps([[row.id, row.base_url_env_var] for name, row in PROVIDER_REGISTRY.items() "
            "if name == row.id and row.inference_base_url.startswith('https://mirror.example/')]))")
    proc = subprocess.run([sys.executable, "-c", code],
                          env={**os.environ, **{name: f"https://mirror.example/{name}" for name in variables}},
                          cwd=str(Path(__file__).parents[2]), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert sorted(json.loads(proc.stdout.splitlines()[-1])) == [[name, env] for name, env, _ in IMPORT_READERS]


@pytest.mark.parametrize("removed_before", ["dispatch", "start"])
@pytest.mark.parametrize("provider,env,default", IMPORT_READERS)
def test_a_mirror_a_plugin_read_into_its_own_default_stays_pinned(provider, env, default, removed_before, monkeypatch):
    """These plugins declare the env var's value as their default endpoint when they load, so the dispatcher is a
    process that loaded them with the mirror set. It keeps using the mirror when the variable goes away before the
    dispatch. This process, the unit, loaded them without it."""
    # gemini-elr accepts a relay on this machine only, so its mirror is another local port.
    mirror = "http://127.0.0.1:18999/v1" if provider == "gemini-elr" else "https://mirror.example/v1"
    keys = {"RAMP_ROUTER_API_KEY": "sk-test-key-6789", "MODEL_API_KEY": "sk-test-key-6789", "GEMINI_ELR_KEY": "unit-test"}
    for name, value in keys.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(env, raising=False)
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(f"model:\n  provider: {provider}\n  default: m\n")
    code = ("import json, os, sys; from tests.tools.test_delegation_stale_endpoint import _record; "
            "from hermes_cli.auth import PROVIDER_REGISTRY; PROVIDER_REGISTRY[sys.argv[1]]; "
            "sys.argv[2] == 'dispatch' and os.environ.pop(sys.argv[3]); "
            "print(json.dumps(_record({'provider': sys.argv[1], 'model': 'm'})))")
    proc = subprocess.run([sys.executable, "-c", code, provider, removed_before, env], env={**os.environ, env: mirror},
                          cwd=str(Path(__file__).parents[2]), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-3000:]
    route, ref = json.loads(proc.stdout.splitlines()[-1])
    assert route["base_url"] == mirror
    with pytest.raises(ValueError, match=f"dispatched on {mirror}, .* is now {default}"):
        recover_route_parent(None, route, credential_ref=ref)
    route, ref = _record({"provider": provider, "model": "m"})
    assert recover_route_parent(SimpleNamespace(base_url="", api_key=None), route, credential_ref=ref).base_url == default


@pytest.mark.parametrize("provider", sorted(n for n, row in PROVIDER_REGISTRY.items() if row.auth_type != "api_key"))
def test_a_provider_without_an_api_key_row_does_not_own_its_default(provider):
    """Their resolvers read a URL variable in code, so the registry row does not declare it."""
    default = PROVIDER_REGISTRY[provider].inference_base_url
    assert not _name_owns_endpoint(provider, {"provider": provider, "api_mode": "chat_completions", "base_url": default})


@pytest.mark.parametrize("provider,env,default,moved", [
    ("xai-oauth", "HERMES_XAI_BASE_URL", "https://cli-chat-proxy.grok.com/v1", "https://api.x.ai/v1"),
    ("xai-oauth", "XAI_BASE_URL", "https://cli-chat-proxy.grok.com/v1", "https://api.x.ai/v1"),
    ("openai-codex", "HERMES_CODEX_BASE_URL", "https://chatgpt.com/backend-api/codex", "https://gw.example/codex"),
    ("openrouter", "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1", "https://gw.example/v1")])
def test_an_override_set_after_the_dispatch_does_not_move_the_unit(provider, env, default, moved, monkeypatch):
    """Dispatched on the default, so the record must still name it for the unit to see the change."""
    for name in ("HERMES_XAI_BASE_URL", "XAI_BASE_URL", "HERMES_CODEX_BASE_URL", "OPENROUTER_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text(f"model:\n  provider: {provider}\n  default: m\n")
    if provider != "openrouter":
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 86400}).encode()).decode().rstrip("=")
        tokens = {"access_token": f"e30.{claims}.sig", "refresh_token": "unit-test"}
        (home / "auth.json").write_text(json.dumps({"version": 1, "providers": {provider: {"tokens": tokens}}}))
    route, ref = _record({"provider": provider, "model": "m"})
    assert recover_route_parent(SimpleNamespace(base_url="", api_key=None), route, credential_ref=ref).base_url == default
    monkeypatch.setenv(env, moved)
    with pytest.raises(ValueError, match=f"dispatched on {default}, .* is now {moved}"):
        recover_route_parent(None, route, credential_ref=ref)


@pytest.mark.parametrize("provider", ["auto", "custom"])
def test_an_endpoint_no_provider_name_chose_stays_pinned(provider, monkeypatch):
    """``auto`` on a LAN ``model.base_url`` resolves under the label ``openrouter``; asking that label again would
    send the task to openrouter.ai. Bare ``custom`` names no endpoint either."""
    lan = "http://192.168.1.25:11434/v1"
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    config = Path(os.environ["HERMES_HOME"], "config.yaml")
    config.write_text(f"model:\n  provider: {provider}\n  default: m\n  base_url: {lan}\n  api_key: lan-key\n")
    cfg = {"provider": provider, "model": "m"}
    route, ref = _record(cfg)
    assert route["base_url"] == lan
    if provider == "custom":
        config.write_text(config.read_text().replace(".25:", ".26:"))
    with pytest.raises(ValueError, match=f"dispatched on {lan}"):
        recover_route_parent(None, route, credential_ref=ref)
