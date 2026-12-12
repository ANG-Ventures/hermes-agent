"""One-row rollout, family only: a registry row's ``family: astra`` makes a NEW id an Astra.

The registry view (``<root>/config/model-meta.json``) row's ``family`` is read only for an id the built-in
tables do not know: a row adds a model, it never changes one. Every other row key this wave once read
(``lane_context``, ``speed_tiers``, ``pricing.tiers``, ``efforts``, ``default_effort``) is ignored by the runtime.
"""
import json
import os

import pytest

from agent.reasoning_effort import (
    CODEX_ASTRA_EFFORTS, codex_supported_efforts, is_astra_model, is_no_disable_model,
)

ID = "gpt-9.1-astra"  # made up: in no built-in table
NEW_IDS = (ID, "gpt-6.4-astra")  # both made up
CODEX_URL = "https://chatgpt.com/backend-api/codex"
API_URL = "https://api.openai.com/v1"
RELAY_URL = "http://127.0.0.1:18812/v1"
EFFORT_CONFIGS = ({"effort": "none"}, {"effort": "minimal"}, {"effort": "low"}, {"effort": "max"})


def _write(root, body):
    path = root / "config" / "model-meta.json"
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    st = path.stat()  # same-size rewrites inside one mtime tick must still be seen
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def _rows(**rows):
    return {"_generated": "test", "models": rows}


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


@pytest.fixture
def view(home):
    _write(home, {"_generated": "test", "models": {m: {"family": "astra"} for m in NEW_IDS}})
    return home


def _wire(model, route, reasoning_config):
    from agent.transports.codex import ResponsesApiTransport

    params = {
        "codex": dict(base_url=CODEX_URL, provider="openai-codex", is_codex_backend=True),
        "openai": dict(base_url=API_URL, provider="openai"),
        "relay": dict(base_url=RELAY_URL, provider="custom:relay"),
    }[route]
    kw = ResponsesApiTransport().build_kwargs(
        model=model, messages=[{"role": "user", "content": "Hi"}], tools=[], reasoning_config=reasoning_config,
        **params)
    return kw.get("reasoning"), kw.get("include")


def _decisions(model):
    return (
        is_astra_model(model), is_no_disable_model(model), codex_supported_efforts(model),
        tuple(_wire(model, route, cfg) for route in ("codex", "openai", "relay") for cfg in EFFORT_CONFIGS),
    )


# ── a new id with ``family: astra`` is an Astra ───────────────────────────


@pytest.mark.parametrize("model", [*NEW_IDS, f"cpa/{ID}", f"{ID}-900k", f"openai-codex/{ID.upper()}-900K"])
def test_family_row_makes_an_astra(view, model):
    assert is_astra_model(model) and is_no_disable_model(model)
    assert codex_supported_efforts(model) == CODEX_ASTRA_EFFORTS


@pytest.mark.parametrize("model", NEW_IDS)
@pytest.mark.parametrize("route", ["codex", "openai", "relay"])
@pytest.mark.parametrize("cfg", EFFORT_CONFIGS, ids=lambda c: c["effort"])
def test_new_astra_sends_the_same_reasoning_kwargs_as_gpt62_astra(view, model, route, cfg):
    assert _wire(model, route, cfg) == _wire("gpt-6.2-astra", route, cfg)


def test_sanitizer_applies_and_none_becomes_low(view):
    from agent.transports.codex import _sanitize_astra_request_kwargs

    kwargs = {"reasoning": {"effort": "none"}, "temperature": 0.2, "top_p": 1}
    _sanitize_astra_request_kwargs(kwargs, ID, API_URL)
    assert kwargs == {"reasoning": {"effort": "low"}}


@pytest.mark.parametrize("model", NEW_IDS)
def test_without_the_row_a_new_id_is_not_an_astra(home, model):
    assert not is_astra_model(model) and not is_no_disable_model(model)


# ── a row never changes an id the built-in tables know ───────────────────


@pytest.mark.parametrize("model,family", [
    ("gpt-6.2-sol", "astra"), ("gpt-6.2-astra", "sol"), ("claude-opus-5-5", "astra"),
    ("gpt-6.2-sol-pro", "astra"), ("gpt-6.2-astra-2026-11-20", "sol"), ("gpt-6-astra", "sol"),
    ("gpt-5.4", "astra"), ("gpt-6-sol", "astra"),
])
def test_contradicting_family_row_changes_nothing(home, model, family):
    before = _decisions(model)  # no view file at all
    _write(home, _rows(**{model: {"family": family}}))
    assert _decisions(model) == before


def test_builtin_prefix_decides_sol_pro_and_dated_astra(home):
    _write(home, _rows(**{"gpt-6.2-sol-pro": {"family": "astra"}, "gpt-6.2-astra-2026-11-20": {"family": "sol"}}))
    assert not is_astra_model("gpt-6.2-sol-pro")
    assert is_no_disable_model("gpt-6.2-astra-2026-11-20")
    assert codex_supported_efforts("gpt-6.2-astra-2026-11-20") == CODEX_ASTRA_EFFORTS


# ── an unreadable facts file changes nothing ─────────────────────────────


@pytest.mark.parametrize("body", ["{not json", "[]", json.dumps({"models": []}),
                                  json.dumps({"models": {ID: "astra"}}), json.dumps({"models": {ID: {"family": 7}}})])
@pytest.mark.parametrize("model", [ID, "gpt-6.2-astra", "gpt-6.2-sol", "gpt-5.5"])
def test_unreadable_facts_file_changes_nothing(home, body, model):
    before = _decisions(model)
    _write(home, body)
    assert _decisions(model) == before


# ── the runtime ignores every other row key ──────────────────────────────


@pytest.mark.parametrize("model", ["gpt-6.3-astra", "gpt-6-astra", "gpt-5.5", "gpt-9.2-sol"])
def test_other_row_keys_are_ignored(home, model):
    before = _decisions(model)
    _write(home, _rows(**{model: {
        "efforts": ["minimal", "low", "persistent"], "default_effort": "low", "speed_tiers": ["priority"],
        "lane_context": {"codex-oauth": {"advertised": 200000, "verified": 300000}},
    }}))
    assert _decisions(model) == before
