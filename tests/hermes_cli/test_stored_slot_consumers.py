"""Consumers of a stored model read a slot as its current id (t_fabc3108, Prism round 1 on #916).

Once a pick of a slot's current id is stored as the slot (``claude-sonnet-4-6`` -> ``sonnet``), every
reader that keyed on the id must still see the id: the data-training consent guard, the context-pin
check, the per-model reasoning override. And a slot name a configured alias shadows is not stored:
a later re-resolve would land on the alias's model, not the slot's.
"""
import json
import os
import types

import pytest

from hermes_cli import model_registry

SONNET = "claude-sonnet-4-6"
SPARK = "muse-spark-1.2-contributor"


@pytest.fixture
def slots(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "config").mkdir(parents=True)
    path = home / "config" / "model-slots.json"
    path.write_text(json.dumps({"slots": {"sonnet": SONNET, "spark": SPARK}}), encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - 5_000_000_000))
    monkeypatch.setenv("HERMES_HOME", str(home))
    model_registry.clear_catalog_memo()
    monkeypatch.setattr(model_registry, "resolve",
                        lambda provider, model, **kw: types.SimpleNamespace(ok=True, reason="ok"))
    yield home
    model_registry.clear_catalog_memo()


def test_consent_guard_sees_the_slot_s_contributor_id(slots):
    from hermes_cli.model_selection_guards import combined_selection_warning

    warning = combined_selection_warning("spark", provider="meta-ai")
    assert warning is not None and "CONTRIBUTOR" in warning.message


def test_context_pin_survives_a_respelling_of_the_same_model_as_its_slot(slots):
    from hermes_cli.route_identity import should_clear_context_pin

    url = "https://api.anthropic.com"
    assert should_clear_context_pin(SONNET, "sonnet", url, url, "anthropic", "anthropic") is False
    assert should_clear_context_pin("sonnet", SONNET, url, url, "anthropic", "anthropic") is False
    # A real model change still drops the pin.
    assert should_clear_context_pin(SONNET, "claude-opus-4-6", url, url, "anthropic", "anthropic") is True


def test_reasoning_override_keyed_by_id_applies_to_the_slot(slots):
    from hermes_constants import resolve_reasoning_config

    cfg = {"agent": {"reasoning_effort": "low", "reasoning_overrides": {SONNET: "high"}}}
    assert resolve_reasoning_config(cfg, "sonnet") == resolve_reasoning_config(cfg, SONNET)
    assert resolve_reasoning_config(cfg, "sonnet") != resolve_reasoning_config(cfg, "claude-opus-4-6")
    # An override keyed by the slot itself still wins.
    cfg["agent"]["reasoning_overrides"]["sonnet"] = "none"
    assert resolve_reasoning_config(cfg, "sonnet") == resolve_reasoning_config(
        {"agent": {"reasoning_effort": "none"}}, "x")


def test_slot_name_shadowed_by_an_alias_for_another_model_is_not_stored(slots, monkeypatch):
    from hermes_cli import model_switch
    from hermes_cli.model_switch import ModelSwitchResult, canonicalise_switch_result

    monkeypatch.setattr(model_switch, "_ensure_direct_aliases", lambda: None)
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, "sonnet", types.SimpleNamespace(
        provider="anthropic", model="claude-opus-4-6"))
    result = ModelSwitchResult(success=True, new_model=SONNET, target_provider="anthropic")
    canonicalise_switch_result(result)
    assert result.new_model == SONNET

    # An alias that names the same model does not block the slot.
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, "sonnet", types.SimpleNamespace(
        provider="anthropic", model=SONNET))
    result = ModelSwitchResult(success=True, new_model=SONNET, target_provider="anthropic")
    canonicalise_switch_result(result)
    assert result.new_model == "sonnet"

    # Nor does an alias that names the slot itself (``model.aliases: sol: cpa/sol``).
    monkeypatch.setitem(model_switch.DIRECT_ALIASES, "sonnet", types.SimpleNamespace(
        provider="anthropic", model="sonnet"))
    result = ModelSwitchResult(success=True, new_model=SONNET, target_provider="anthropic")
    canonicalise_switch_result(result)
    assert result.new_model == "sonnet"
