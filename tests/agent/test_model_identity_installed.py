"""One-row rollout PR1 (t_856b2f96): the INSTALLED registry view answers exactly as main.

``tests/fixtures/model_identity/model-meta.json`` and ``model-slots.json`` are byte copies of the Studio's
installed ``config/`` files (27 rows, 19 slots, rendered_from sha256:ef51213f...). ``main-facts.json`` is
every (id, fact) for every row id, slot name and slot target, recorded by THIS file run on main
(hermes-agent 53a4d772) with ``MODEL_IDENTITY_WRITE_MAIN=<path>``. The file imports nothing PR1 adds,
so it runs on both trees.

Owner ruling (2026-12-12): a slot name answers exactly like the id it points at on the Astra and
no-disable checks and the Responses reasoning kwargs. ``DEFAULTS_CHANGED`` lists every fact that moves
off main because of it, with main's value and ours.
"""
import json
import os
import shutil
import socket
from pathlib import Path

import pytest

from agent.model_metadata import get_model_context_length
from agent.reasoning_effort import codex_supported_efforts, is_astra_model, is_no_disable_model
from agent.usage_pricing import get_pricing_entry

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "model_identity"
PROVIDERS = (None, "anthropic", "openai", "openai-api", "openrouter", "cpa", "openai-codex", "xai",
             "copilot", "zai", "moonshot", "google")

#: (id, fact) -> (main, PR1). Only the slot-resolves-first ruling moves an installed answer.
DEFAULTS_CHANGED = {
    ("sol", "no_disable"): (False, True),
    ("sol", "effort"): (["none", "low", "medium", "high", "xhigh"], ["low", "medium", "high", "xhigh", "max"]),
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("network disabled in test_model_identity_installed")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    for name in ("model-meta.json", "model-slots.json"):
        shutil.copyfile(FIXTURES / name, root / "config" / name)
    monkeypatch.setenv("HERMES_HOME", str(root))
    meta = json.loads((FIXTURES / "model-meta.json").read_text())["models"]
    slots = json.loads((FIXTURES / "model-slots.json").read_text())["slots"]
    return meta, slots


def _price(model, provider):
    e = get_pricing_entry(model, provider=provider)
    return None if e is None else [str(v) if v is not None else None for v in (
        e.input_cost_per_million, e.output_cost_per_million, e.cache_read_cost_per_million,
        e.cache_write_cost_per_million, e.pricing_version)]


def _facts(model):
    out = {}
    for p in PROVIDERS:
        out[f"context/{p}"] = get_model_context_length(model, provider=p or "")
        out[f"price/{p}"] = _price(model, p)
    out["astra"] = is_astra_model(model)
    out["no_disable"] = is_no_disable_model(model)
    out["effort"] = list(codex_supported_efforts(model))
    return out


def test_installed_view_every_id_and_fact_equals_main(installed):
    meta, slots = installed
    assert (len(meta), len(slots)) == (27, 19)
    ids = sorted(set(meta) | set(slots) | set(slots.values()))
    head = {m: _facts(m) for m in ids}
    out = os.environ.get("MODEL_IDENTITY_WRITE_MAIN")
    if out:  # recording run on main
        Path(out).write_text(json.dumps(head, indent=0, sort_keys=True) + "\n")
        return
    main = json.loads((FIXTURES / "main-facts.json").read_text())
    assert sorted(main) == ids
    changed = {(m, k): (main[m][k], head[m][k]) for m in ids for k in main[m] if main[m][k] != head[m][k]}
    # Upstream corrected the native Grok 4.20 window from 2M to 1M (parity slice 3).
    grok = {k: v for k, v in changed.items() if v == (2_000_000, 1_000_000)}
    assert grok and all(m.rsplit("/", 1)[-1].startswith("grok") and k.startswith("context/") for m, k in grok)
    assert {k: v for k, v in changed.items() if k not in grok} == DEFAULTS_CHANGED


def test_grok_fast_row_keeps_its_1m_window(installed):
    """grok-4.20-0309-non-reasoning is only a pricing SPELLING of grok-4.20, not a built-in model: its
    installed row's 1,000,000 window wins over the generic grok-4.20 2,000,000 on every route."""
    for model in ("grok-4.20-0309-non-reasoning", "grok-fast"):
        assert {get_model_context_length(model, provider=p or "") for p in PROVIDERS} == {1_000_000}


# ---- a slot name answers like its target ------------------------------------------------------------

ROUTES = {
    "codex": dict(base_url="https://chatgpt.com/backend-api/codex", provider="openai-codex", is_codex_backend=True),
    "openai": dict(base_url="https://api.openai.com/v1", provider="openai"),
    "relay": dict(base_url="https://relay.invalid/v1", provider="custom:relay"),
}
EFFORTS = (None, "none", "minimal", "low", "medium", "high", "xhigh", "max")


def _wire(model):
    from agent.transports.codex import ResponsesApiTransport

    out = {}
    for route, params in ROUTES.items():
        for effort in EFFORTS:
            kw = ResponsesApiTransport().build_kwargs(
                model=model, messages=[{"role": "user", "content": "Hi"}], tools=[],
                reasoning_config={"effort": effort} if effort else None, **params)
            out[(route, effort)] = {k: kw[k] for k in ("reasoning", "include") if k in kw}
    return out


@pytest.mark.parametrize("slot, target", [
    ("astra", "gpt-6.3-astra"), ("cpa/astra", "gpt-6.3-astra"), ("sol", "gpt-6.2-sol"),
    ("opus", "claude-opus-5-5"),
])
def test_slot_answers_like_its_target(installed, slot, target):
    assert (is_astra_model(slot), is_no_disable_model(slot)) == (is_astra_model(target), is_no_disable_model(target))
    assert _wire(slot) == _wire(target)


def test_astra_slot_is_astra(installed):
    assert is_astra_model("astra") and is_no_disable_model("astra")
    assert is_astra_model("cpa/astra") and is_no_disable_model("cpa/astra")
