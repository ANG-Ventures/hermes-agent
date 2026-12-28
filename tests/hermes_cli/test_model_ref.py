"""Cross-repo model reference contract and runtime pass-through behavior."""
import json
from pathlib import Path

import pytest

from hermes_cli import model_registry
from hermes_cli.model_ref import ModelRef, UnknownSlot, parse_ref, same_served, served_id

VECTORS = json.loads((Path(__file__).parents[1] / "fixtures/model_ref_vectors.json").read_text())
CASES = VECTORS["cases"]


@pytest.fixture
def slots(monkeypatch):
    view = {"sol": "gpt-9-sol", "opus": "claude-opus-9", "grok-fast": "grok-9"}
    monkeypatch.setattr(model_registry, "slot_view", lambda: view)
    return view


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['text']}|{c['provider']}")
def test_vector(case, slots):
    text, provider = case["text"], case["provider"]
    if case["expect"] == "error":
        with pytest.raises(ValueError):
            parse_ref(text, provider)
    else:
        assert parse_ref(text, provider)._asdict() == case["expect"]


@pytest.mark.parametrize("case", VECTORS["same_served"], ids=lambda c: f"{c['slots']}|{c['a']}|{c['b']}")
def test_same_served_vector(case, monkeypatch):
    monkeypatch.setattr(model_registry, "slot_view", lambda: case["slots"])
    a, b = (parse_ref(*case[side]) for side in "ab")
    assert same_served(a, b) is case["expect"]
    assert same_served(b, a) is case["expect"]


@pytest.mark.parametrize("case", CASES)
def test_bare_id_preserves_original_spelling(case):
    text, provider = case["text"], case["provider"] or ""
    if not isinstance(text, str) or not isinstance(provider, str):
        return  # outside _bare_id's string contract
    prefix, _, rest = text.partition("/")
    expected = rest if prefix and rest and prefix.lower() == provider.lower() else text
    assert model_registry._bare_id(provider, text) == expected


@pytest.mark.parametrize("contents", [None, "{broken"])
def test_unavailable_view(tmp_path, monkeypatch, contents):
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    if contents is not None:
        (tmp_path / "config").mkdir()
        (tmp_path / "config/model-slots.json").write_text(contents)
    text = "  CPA/Sol-900K "
    assert parse_ref(text) == ModelRef("cpa", "unknown", text, "900k")
    assert parse_ref("cpa/GPT-9") == ModelRef("cpa", "id", "gpt-9", None)


def test_served_ids_follow_slot_moves_not_windows(slots):
    slot = parse_ref("cpa/sol-900k")
    literal = parse_ref("gpt-9-sol", "cpa")
    assert same_served(slot, literal)
    assert not same_served(slot, parse_ref("sol"))
    slots["sol"] = "gpt-10-sol"
    assert served_id(slot) == "gpt-10-sol"
    assert not same_served(slot, literal)
    unknown = parse_ref("no-such-model")
    assert not same_served(unknown, unknown)
    with pytest.raises(UnknownSlot):
        served_id(unknown)
