"""google-ai-ultra (Google AI Ultra plan) from the vendored official ``google`` plugin (t_22ae106a).

The plugin is vendored unchanged under ``plugins/model-providers/_google_official`` and only its
``google-ai-ultra`` profile is registered (``plugins/model-providers/google-ai-ultra``); the fork's own
``gemini`` profile stays in charge of ``gemini``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
VENDORED = REPO_ROOT / "plugins" / "model-providers" / "_google_official"
SHIM = REPO_ROOT / "plugins" / "model-providers" / "google-ai-ultra"


@pytest.fixture
def ultra():
    import providers

    profile = providers.get_provider_profile("google-ai-ultra")
    assert profile is not None, "google-ai-ultra must be registered"
    return profile


def test_vendored_pin_and_versions_agree():
    pin = (VENDORED / "VENDORED_FROM").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"NousResearch/hermes-official-plugins@[0-9a-f]{40} google/", pin), pin
    version = re.search(r"^version: *(\S+)$", (VENDORED / "plugin.yaml").read_text(), re.M).group(1)
    assert re.search(rf"^version: *{re.escape(version)}$", (SHIM / "plugin.yaml").read_text(), re.M)
    assert (VENDORED / "LICENSE").read_text().startswith("MIT License")


def test_registers_ultra_and_ships_no_bundled_gemini(ultra):
    import providers

    assert "GoogleAccountProfile" in {cls.__name__ for cls in type(ultra).__mro__}
    assert ultra.auth_type == "oauth_external"
    assert ultra.single_use_refresh_token is True
    for alias in ("google-account", "solstice", "solstice-oauth"):
        assert providers.get_provider_profile(alias) is ultra
    # ``gemini`` moved to the catalog ``google`` plugin (upstream 5829608b491, ruling R3-3).
    assert providers.get_provider_profile("gemini") is None


def test_resolves_gemini_4_neon(ultra):
    from hermes_cli.auth import PROVIDER_REGISTRY

    assert "gemini-4-neon" in ultra.fallback_models
    assert ultra.normalize_model_id("gemini-4-neon") is None  # served as typed
    assert ultra.normalize_model_id("gemini-3.1-pro") == ultra.fallback_models[0]  # retired id upgraded
    assert ultra.build_extra_body(model="gemini-4-neon", reasoning_config=None) == {
        "thinking_config": {"includeThoughts": True, "thinkingLevel": "high"}}
    assert ultra.build_extra_body(model="gemini-4-neon", reasoning_config={"effort": "xhigh"}) == {
        "thinking_config": {"includeThoughts": True, "thinkingLevel": "xhigh"}}
    row = PROVIDER_REGISTRY["google-ai-ultra"]
    assert row.auth_type == "oauth_external"
    assert row.inference_base_url == "https://generativelanguage.googleapis.com/v1beta"


def test_request_for_gemini_4_neon_against_stubbed_endpoint(ultra):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "i-1", "status": "completed", "usage": {
            "total_input_tokens": 5, "total_output_tokens": 1, "total_tokens": 6},
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "OK"}]}]})

    client = ultra.create_client(api_key="ya29.test", base_url=ultra.base_url,
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = client.chat.completions.create(
        model="gemini-4-neon", messages=[{"role": "user", "content": "Reply with exactly: OK"}],
        temperature=0.7, extra_body=ultra.build_extra_body(model="gemini-4-neon", reasoning_config=None))

    assert out.choices[0].message.content == "OK"
    (req,) = seen
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1beta/interactions:createPerUserQuota"
    assert req.headers["authorization"] == "Bearer ya29.test"
    assert "x-goog-api-key" not in req.headers and "dpop" not in req.headers
    assert req.headers["user-agent"].startswith("hermes-agent/")
    body = json.loads(req.content)
    assert body["model"] == "gemini-4-neon"
    assert body["store"] is False and body["stream"] is False
    assert body["generation_config"]["thinking_level"] == "high"
    assert "temperature" not in body["generation_config"]  # Gemini 4 rejects sampling params
    assert body["input"] == [{"type": "user_input", "content": [{"type": "text", "text": "Reply with exactly: OK"}]}]


def test_pool_refreshes_ultra_rows_ahead_of_expiry_and_keeps_grants_unforked(ultra):
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential
    from agent.credential_pool_plugin import plugin_row_is_expiring
    from hermes_cli.auth import uses_single_use_refresh_grants

    def row(seconds_left: int) -> PooledCredential:
        return PooledCredential(provider="google-ai-ultra", id="r1", label="x", auth_type=AUTH_TYPE_OAUTH,
                                priority=0, source="manual:loopback_pkce", access_token="ya29.x",
                                expires_at_ms=int(time.time() * 1000) + seconds_left * 1000)

    margin = ultra.proactive_refresh_margin_seconds
    assert margin and margin > 120
    assert plugin_row_is_expiring(row(margin - 30))  # inside the profile's margin (wider than the 120 s default)
    assert not plugin_row_is_expiring(row(margin + 60))
    assert uses_single_use_refresh_grants("google-ai-ultra")
    assert not uses_single_use_refresh_grants("gemini")


def test_vendored_plugin_own_test_suite_passes(tmp_path):
    env = {**os.environ, "HERMES_AGENT_REPO": str(REPO_ROOT), "HERMES_HOME": str(tmp_path / "home"),
           "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(VENDORED),
         str(VENDORED / "tests")],
        cwd=VENDORED, env=env, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
    assert re.search(r"\b9 passed\b", proc.stdout), proc.stdout[-2000:]


# ── Family-slot ids (t_d29fb2fd, R9 option B) ─────────────────────────────────────────────────────────
# ``google-ai-ultra/neon`` resolves through the registry slots to ``gemini-4-neon-high`` (the bridge-style
# id). The ultra lane serves only the bare id, so the shim sends ``<base>`` with the suffix as thinkingLevel.

_SLOT_CASES = [
    (family, suffix, expected)
    for family, ladder in (("hydrogen", ("low", "medium", "high", "xhigh")),
                           ("neon", ("low", "medium", "high", "xhigh")),
                           ("carbon", ("low", "medium", "high")))
    for suffix, expected in (("low", "low"), ("medium", "medium"), ("high", "high"),
                             ("xhigh", "xhigh" if "xhigh" in ladder else "high"))
]


def _wire(ultra, model: str, reasoning_config=None, *, extra_body=None) -> dict:
    """Send one turn through the real profile + client against a fake transport; return the request body."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "i-1", "status": "completed", "usage": {
            "total_input_tokens": 5, "total_output_tokens": 1, "total_tokens": 6},
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": "OK"}]}]})

    client = ultra.create_client(api_key="ya29.test", base_url=ultra.base_url,
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    if extra_body is None:
        extra_body = ultra.build_extra_body(model=model, reasoning_config=reasoning_config)
    client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}], extra_body=extra_body)
    (req,) = seen
    return json.loads(req.content)


@pytest.mark.parametrize(("family", "suffix", "expected"), _SLOT_CASES)
def test_slot_id_sends_bare_id_with_suffix_level(ultra, family, suffix, expected):
    body = _wire(ultra, f"gemini-4-{family}-{suffix}")
    assert body["model"] == f"gemini-4-{family}"
    assert body["generation_config"]["thinking_level"] == expected


@pytest.mark.parametrize(("family", "suffix", "expected"), _SLOT_CASES)
def test_slot_id_level_applied_by_client_when_extra_body_has_none(ultra, family, suffix, expected):
    body = _wire(ultra, f"gemini-4-{family}-{suffix}", extra_body={})
    assert body["model"] == f"gemini-4-{family}"
    assert body["generation_config"]["thinking_level"] == expected


def test_slot_registry_resolution_feeds_the_normaliser(ultra, monkeypatch):
    """``google-ai-ultra/<family>`` through the real slot resolver (targets as rendered on the Studio
    2026-12-12) goes out as the bare id at the slot's level."""
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "slot_view", lambda: {
        "carbon": "gemini-4-carbon-high", "hydrogen": "gemini-4-hydrogen-medium", "neon": "gemini-4-neon-high"})
    for family, level in (("carbon", "high"), ("hydrogen", "medium"), ("neon", "high")):
        resolved, slot = model_registry.slot_resolve(f"google-ai-ultra/{family}")
        assert slot == f"google-ai-ultra/{family}"
        provider, model = resolved.split("/", 1)
        assert provider == "google-ai-ultra"
        body = _wire(ultra, model)
        assert body["model"] == f"gemini-4-{family}"
        assert body["generation_config"]["thinking_level"] == level


def test_explicit_effort_wins_over_suffix(ultra):
    body = _wire(ultra, "gemini-4-neon-high", {"enabled": True, "effort": "low"})
    assert body["model"] == "gemini-4-neon"
    assert body["generation_config"]["thinking_level"] == "low"
    body = _wire(ultra, "gemini-4-carbon-low", {"enabled": True, "effort": "xhigh"})
    assert body["model"] == "gemini-4-carbon"
    assert body["generation_config"]["thinking_level"] == "high"  # clamped to carbon's own ladder
    assert ultra.build_extra_body(model="gemini-4-neon-high", reasoning_config={"enabled": False}) == {
        "thinking_config": {"includeThoughts": False, "thinkingLevel": "low"}}


@pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"])
def test_bare_id_unchanged(ultra, model):
    body = _wire(ultra, model)
    assert body["model"] == model
    default = {"gemini-4-carbon": "medium"}.get(model, "high")
    assert body["generation_config"]["thinking_level"] == default


@pytest.mark.parametrize("model", ["gemini-9-zinc-high", "gemini-4-neon-max", "gemini-4-neon-high-x"])
def test_unknown_id_unchanged(ultra, model):
    assert _wire(ultra, model)["model"] == model
