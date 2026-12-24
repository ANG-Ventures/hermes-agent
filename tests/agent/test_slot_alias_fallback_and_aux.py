"""Slot aliases everywhere (t_70c4376b): a fallback rung and an auxiliary default model named by
slot (``astra``) reach the client and the wire as the slot's current id.

Owner ruling 2026-12-11: every use names the slot alias. An exact id or an unknown name passes
through unchanged, and so does every name while the slot view cannot be read.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

ASTRA_ID = "gpt-6.3-astra"
EXACT_ID = "gpt-5.5"


def _write_view(root, slots):
    path = root / "config" / "model-slots.json"
    path.write_text(json.dumps({"rendered_from": "abc123", "slots": dict(slots)}), encoding="utf-8")
    st = path.stat()
    bump = getattr(_write_view, "_bump", 0) + 1
    _write_view._bump = bump
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *args, **kwargs: {})
    _write_view(root, {"astra": ASTRA_ID})
    return root


def _unreadable(root):
    (root / "config" / "model-slots.json").write_text("{not json", encoding="utf-8")


# ── fallback rung (try_activate_fallback) ─────────────────────────────────────

def _fb_agent(chain):
    from run_agent import AIAgent

    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(model="claude-opus-5-5", api_key="test-key", base_url="https://openrouter.ai/api/v1",
                        quiet_mode=True, skip_context_files=True, skip_memory=True,
                        fallback_model=chain)
        agent.client = MagicMock()
    return agent


def _fail_over(agent):
    client = MagicMock()
    client.base_url = "https://chatgpt.com/backend-api/codex"
    client.api_key = "fb-key"
    wire = []

    def resolve(provider, model=None, **kw):
        wire.append(model)
        return client, model

    with (
        patch("agent.chat_completion_helpers._fallback_entry_unavailable_without_network", return_value=None),
        patch("agent.auxiliary_client.resolve_provider_client", side_effect=resolve),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
    ):
        assert agent._try_activate_fallback() is True
    return wire


@pytest.mark.parametrize("rung_model, want", [("astra", ASTRA_ID), (EXACT_ID, EXACT_ID)])
def test_fallback_rung_runs_on_the_slots_current_id(home, rung_model, want):
    agent = _fb_agent([{"provider": "openai-codex", "model": rung_model}])
    wire = _fail_over(agent)
    assert wire == [want]
    assert (agent.model, agent.provider) == (want, "openai-codex")


def test_fallback_rung_unreadable_view_leaves_the_name(home):
    from hermes_cli import model_registry

    model_registry._view_memo.clear()
    _unreadable(home)
    agent = _fb_agent([{"provider": "openai-codex", "model": "astra"}])
    assert _fail_over(agent) == ["astra"]
    assert agent.model == "astra"


# ── auxiliary default model ──────────────────────────────────────────────────

def _profile(aux):
    return SimpleNamespace(default_aux_model=aux, resolve_aux_model=lambda: "")


@pytest.mark.parametrize("aux, want", [("astra", ASTRA_ID), (EXACT_ID, EXACT_ID), ("no-such-slot", "no-such-slot")])
def test_default_aux_model_resolves_a_slot(home, aux, want):
    from agent import auxiliary_client as ac

    with patch("providers.get_provider_profile", return_value=_profile(aux)):
        assert ac._get_aux_model_for_provider("openai-codex") == want


def test_default_aux_model_unreadable_view_leaves_the_name(home):
    from agent import auxiliary_client as ac
    from hermes_cli import model_registry

    model_registry._view_memo.clear()
    _unreadable(home)
    with patch("providers.get_provider_profile", return_value=_profile("astra")):
        assert ac._get_aux_model_for_provider("openai-codex") == "astra"


@pytest.mark.parametrize("main, want", [("astra", ASTRA_ID), ("cpa/astra", f"cpa/{ASTRA_ID}"), (EXACT_ID, EXACT_ID)])
def test_branch_default_model_resolves_a_slot(home, main, want):
    # Branch defaults (custom_providers[].model, the main model read for aux, a provider's aux
    # default) are filled in after resolve_provider_client resolved the caller's model; every one
    # goes through _normalize_resolved_model on its way to the client.
    from agent import auxiliary_client as ac

    with patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m):
        assert ac._normalize_resolved_model(main, "custom") == want


def test_branch_default_model_unreadable_view_leaves_the_name(home):
    from agent import auxiliary_client as ac
    from hermes_cli import model_registry

    model_registry._view_memo.clear()
    _unreadable(home)
    with patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m):
        assert ac._normalize_resolved_model("astra", "custom") == "astra"
