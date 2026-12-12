"""One-row rollout PR1 (t_856b2f96, design note t_c8bc2df3): one answer to "is this id built-in".

A registry row (``config/model-meta.json``) adds a model; it never changes one the runtime already
knows. Built-in = an EXACT key of the built-in tables after the declared spelling aliases; a prefix or
substring match is not built-in. Cases are the note's acceptance list (A1, A2, and the built-in cases
of A3-A8/A11-A13 that apply to the two facts a row carries today: price and API window).
"""
import json
import os
import socket
from decimal import Decimal

import pytest

import agent.model_identity as mi
from agent.model_identity import builtin_model_ids, model_identity
from agent.model_metadata import get_model_context_length
from agent.usage_pricing import get_pricing_entry

# The installed view as rendered on the Studio 2026-12-12 (rendered_from sha256:299e6072...): 27 rows.
LIVE_META = {
    "claude-fable-5-2": {"context": 1000000, "family": "fable"},
    "claude-haiku-5-5": {"context": 1000000, "family": "haiku"},
    "claude-opus-5-5": {"family": "opus"},
    "claude-sonnet-5-5": {"family": "sonnet"},
    "gemini-4-carbon-high": {"family": "carbon"},
    "gemini-4-carbon-low": {"family": "carbon"},
    "gemini-4-carbon-medium": {"family": "carbon"},
    "gemini-4-hydrogen-high": {"family": "hydrogen"},
    "gemini-4-hydrogen-low": {"family": "hydrogen"},
    "gemini-4-hydrogen-medium": {"family": "hydrogen"},
    "gemini-4-hydrogen-xhigh": {"family": "hydrogen"},
    "gemini-4-neon-high": {"family": "neon"},
    "gemini-4-neon-low": {"family": "neon"},
    "gemini-4-neon-medium": {"family": "neon"},
    "gemini-4-neon-xhigh": {"family": "neon"},
    "glm-5.3-cyber": {"context": 524288, "pricing": {"input": 1.4, "output": 4.4, "cache_read": 0.26}},
    "glm-5.3-nvfp4": {"context": 524288, "pricing": {"input": 1.4, "output": 4.4, "cache_read": 0.26}},
    "gpt-6-luna": {"family": "luna"},
    "gpt-6.1-terra": {"family": "terra"},
    "gpt-6.2-astra": {"family": "astra"},
    "gpt-6.2-sol": {"family": "sol"},
    "gpt-6.3-astra": {"family": "astra"},
    "grok-4.20-0309-non-reasoning": {"family": "grok-fast"},
    "grok-4.20-reasoning": {"family": "grok-search"},
    "grok-4.7": {"family": "grok"},
    "kimi-k3.1-pro": {"family": "kimi"},
    "kimi-k3.1-pro-highspeed": {"family": "kimi-fast"},
}
LIVE_SLOTS = {
    "astra": "gpt-6.3-astra", "carbon": "gemini-4-carbon-high", "fable": "claude-fable-5-2",
    "gemini-flash": "gemini-4-hydrogen-medium", "gemini-pro": "gemini-4-carbon-high", "grok": "grok-4.7",
    "grok-fast": "grok-4.20-0309-non-reasoning", "grok-search": "grok-4.20-reasoning", "haiku": "claude-haiku-5-5",
    "hydrogen": "gemini-4-hydrogen-medium", "kimi": "kimi-k3.1-pro", "kimi-fast": "kimi-k3.1-pro-highspeed",
    "luna": "gpt-6-luna", "neon": "gemini-4-neon-high", "opus": "claude-opus-5-5", "sol": "gpt-6.2-sol",
    "sonnet": "claude-sonnet-5-5", "terra": "gpt-6.1-terra", "writer": "gemini-4-carbon-high",
}

#: Routes each fact is read on. No network: probes fail fast (see ``_no_network``).
PROVIDERS = (None, "anthropic", "openai", "openrouter", "cpa", "openai-codex", "xai", "copilot")

CONTRADICTING_ROW = {"context": 200_000, "pricing": {"input": 1, "output": 1, "cache_read": 0}}


def _write(root, name, body):
    path = root / "config" / name
    path.write_text(json.dumps(body), encoding="utf-8")
    st = path.stat()  # same-size rewrites inside one mtime tick must still be seen
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("network disabled in test_model_identity")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    return root


def _meta(root, rows):
    _write(root, "model-meta.json", {"_generated": "test", "rendered_from": "x", "models": rows})


def _facts(model):
    """Every fact a row can carry today, on every route: (provider, window, price tuple)."""
    out = []
    for provider in PROVIDERS:
        window = get_model_context_length(model, provider=provider or "")
        entry = get_pricing_entry(model, provider=provider)
        price = None if entry is None else (
            entry.input_cost_per_million, entry.output_cost_per_million,
            entry.cache_read_cost_per_million, entry.cache_write_cost_per_million, entry.pricing_version,
        )
        out.append((provider, window, price))
    return out


def _main_rule(monkeypatch):
    """Main's behaviour: no id is built-in, so every row is read (the pre-PR1 ``_meta_row``)."""
    monkeypatch.setattr(mi, "builtin_model_ids", lambda: frozenset())


# ---- classification -------------------------------------------------------------------------------

@pytest.mark.parametrize("model, canonical", [
    ("claude-opus-5-5", "claude-opus-5-5"),
    ("grok-4.7", "grok-4.7"),
    ("anthropic/claude-opus-5-5", "claude-opus-5-5"),
    ("claude-opus-5.5", "claude-opus-5-5"),  # declared alias: Claude dotted -> hyphen
    ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),  # declared alias: Anthropic -YYYYMMDD
    ("gpt-5.6-sol-2026-07-09", "gpt-5.6-sol"),  # declared alias: 5.6 dated snapshot
    ("gpt-5.6-sol-2026-07-09-900k", "gpt-5.6-sol"),  # valid -900k of a dated snapshot
    ("openai-codex/gpt-6.3-astra", "gpt-6.3-astra"),
])
def test_exact_builtin_ids_and_declared_aliases(home, model, canonical):
    ident = model_identity(model)
    assert (ident.canonical, ident.builtin, ident.row) == (canonical, True, None)


@pytest.mark.parametrize("model", [
    "gpt-6.2-astra-2027-01-01",  # substring/prefix of gpt-6.2-astra: NOT built-in
    "gpt-6.2-sol-pro",
    "glm-5.3-cyber",  # prefix 'glm-5.3' in DEFAULT_CONTEXT_LENGTHS: NOT built-in
    "gpt-9.9-unknown",
    "gpt-5.5-900k",  # invalid -900k alias: not stripped
])
def test_prefix_or_substring_match_is_not_builtin(home, model):
    assert model_identity(model).builtin is False


def test_builtin_set_is_exact_keys_only():
    ids = builtin_model_ids()
    assert {"claude-opus-5-5", "grok-4.7", "gpt-6.2-astra", "gpt-6.3-astra"} <= ids
    assert "gpt-6.2-astra-2027-01-01" not in ids and "glm-5.3-cyber" not in ids


# ---- A1: no view, or an unknown id with no row: every fact as main --------------------------------

@pytest.mark.parametrize("model", ["gpt-9.9-unknown", "claude-opus-5-5", "grok-4.7", "gpt-6.2-astra-2027-01-01"])
def test_a1_no_view_matches_main(home, monkeypatch, model):
    head = _facts(model)
    _main_rule(monkeypatch)
    assert _facts(model) == head
    assert model_identity("gpt-9.9-unknown").row is None


# ---- A2: the installed 27-row view: zero change for every row id ----------------------------------

def test_a2_installed_view_zero_change_for_every_row(home, monkeypatch):
    assert len(LIVE_META) == 27
    _meta(home, LIVE_META)
    _write(home, "model-slots.json", {"slots": LIVE_SLOTS})
    ids = list(LIVE_META) + list(LIVE_SLOTS)
    head = {m: _facts(m) for m in ids}
    _main_rule(monkeypatch)
    main = {m: _facts(m) for m in ids}
    changed = {m for m in ids if head[m] != main[m]}
    assert changed == set(), {m: (main[m], head[m]) for m in changed}


def test_a2_glm_rows_still_decide_their_window_and_price(home):
    """glm-5.3-* match the built-in 'glm-5.3' prefix (1,310,720) but are not built-in: the row's
    524,288 still wins, so the window never grows past the serving cap."""
    _meta(home, LIVE_META)
    assert get_model_context_length("glm-5.3-cyber", provider="cpa") == 524_288
    entry = get_pricing_entry("glm-5.3-cyber", provider="zai")
    assert (entry.input_cost_per_million, entry.pricing_version) == (Decimal("1.4"), "model-registry")


# ---- A4 / A15 (built-in half): a contradicting row changes nothing on any route --------------------

@pytest.mark.parametrize("model", ["claude-opus-5-5", "grok-4.7", "gpt-6.2-astra", "claude-sonnet-5-5"])
def test_builtin_id_ignores_contradicting_row_on_every_route(home, model):
    want = _facts(model)
    _meta(home, {model: CONTRADICTING_ROW})
    assert model_identity(model).row is None
    assert _facts(model) == want


def test_builtin_id_ignores_row_main_would_read(home, monkeypatch):
    """The test that is red on main: there the row replaced claude-opus-5-5's price and window."""
    _meta(home, {"claude-opus-5-5": CONTRADICTING_ROW, "grok-4.7": CONTRADICTING_ROW})
    head = (_facts("claude-opus-5-5"), _facts("grok-4.7"))
    _main_rule(monkeypatch)
    main = (_facts("claude-opus-5-5"), _facts("grok-4.7"))
    assert head != main
    assert get_model_context_length("claude-opus-5-5", provider="anthropic") == 200_000  # main's answer
    assert get_pricing_entry("claude-opus-5-5", provider="anthropic").pricing_version == "model-registry"


# ---- A6 (read half): a row keyed on a valid -900k spelling of a built-in is ignored -----------------

def test_a6_row_on_builtin_900k_alias_is_ignored(home):
    want = _facts("gpt-6.2-astra-900k")
    _meta(home, {"gpt-6.2-astra-900k": CONTRADICTING_ROW})
    assert model_identity("gpt-6.2-astra-900k").row is None
    assert _facts("gpt-6.2-astra-900k") == want


# ---- A7: a prefix-matched id: the row decides when present, main when absent -----------------------

@pytest.mark.parametrize("model", ["gpt-6.2-astra-2027-01-01", "gpt-6.2-sol-pro"])
def test_a7_prefix_matched_id_row_decides(home, model):
    no_row = _facts(model)
    _meta(home, {model: {"context": 333_333, "pricing": {"input": 7, "output": 21}}})
    assert model_identity(model).row is not None
    assert get_model_context_length(model, provider="cpa") == 333_333
    entry = get_pricing_entry(model, provider="openai")  # a direct route: no relay tariff ahead of the row
    assert (entry.input_cost_per_million, entry.output_cost_per_million) == (Decimal("7"), Decimal("21"))
    _meta(home, {})
    assert _facts(model) == no_row


# ---- A11 / A12: any error classifies built-in; a bad view never raises -----------------------------

def test_a11_error_in_classification_is_builtin_and_falls_back_together(home, monkeypatch):
    fresh = "gpt-9.9-unknown"
    want = _facts(fresh)
    _meta(home, {fresh: CONTRADICTING_ROW})

    def boom():
        raise RuntimeError("table import failed")

    monkeypatch.setattr(mi, "builtin_model_ids", boom)
    ident = model_identity(fresh)
    assert (ident.builtin, ident.row) == (True, None)
    assert _facts(fresh) == want


def test_a11_view_read_raising_is_builtin(home, monkeypatch):
    import hermes_cli.model_registry as mr

    def boom():
        raise ValueError("view torn")

    monkeypatch.setattr(mr, "model_meta_view", boom)
    assert model_identity("gpt-9.9-unknown") == mi.ModelIdentity("gpt-9.9-unknown", True, None)


@pytest.mark.parametrize("body", ["not json", "[]", '{"models": []}', '{"models": {"gpt-9.9-unknown": 5}}'])
def test_a12_malformed_view_never_raises(home, body):
    path = home / "config" / "model-meta.json"
    path.write_text(body, encoding="utf-8")
    assert model_identity("gpt-9.9-unknown").row is None
    _facts("gpt-9.9-unknown")


# ---- A13: a slot resolves before the check ----------------------------------------------------------

@pytest.mark.parametrize("slot", ["astra", "openai-codex/astra"])
def test_a13_slot_answers_as_its_id(home, slot):
    _write(home, "model-slots.json", {"slots": {"astra": "gpt-6.3-astra"}})
    want = _facts("gpt-6.3-astra")
    _meta(home, {"gpt-6.3-astra": CONTRADICTING_ROW})
    ident = model_identity(slot)
    assert (ident.canonical, ident.builtin, ident.row) == ("gpt-6.3-astra", True, None)
    assert _facts("gpt-6.3-astra") == want


# ---- P5a: the endpoint-scoped exact context table is part of the union ------------------------------

KIMI_CODING = "https://api.kimi.com/coding/v1"


@pytest.mark.parametrize("model", ["k3", "k3-256k", "kimi-k3", "kimi-k3-cot"])
def test_endpoint_scoped_ids_are_builtin_and_ignore_contradicting_row(home, model):
    assert model in builtin_model_ids()
    want = (_facts(model), get_model_context_length(model, base_url=KIMI_CODING, provider="kimi-coding"))
    _meta(home, {model: CONTRADICTING_ROW})
    assert model_identity(model).row is None
    assert (_facts(model), get_model_context_length(model, base_url=KIMI_CODING, provider="kimi-coding")) == want


# ---- P5b: the union follows the Anthropic context overlay across a refresh ---------------------------

def test_union_follows_anthropic_overlay_refresh_without_restart(home):
    import agent.anthropic_limits as al
    from agent.model_metadata import _sync_anthropic_context_rows

    fresh = "claude-zephyr-9"  # made up: in no built-in table until the overlay adds it
    _meta(home, {fresh: CONTRADICTING_ROW})
    assert fresh not in builtin_model_ids()  # the union is built (and cached) before the refresh
    assert model_identity(fresh).row is not None
    assert get_model_context_length(fresh, provider="anthropic") == 200_000  # the row decides

    catalog = {"models": []}  # a new catalog object = a refreshed overlay
    try:
        # A scoped patcher: undoing it leaves the fixtures' HERMES_HOME and socket guards in place.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(al, "load_catalog", lambda: catalog)
            mp.setattr(al, "context_rows", lambda cat=None: {fresh: 640_000})
            assert fresh in builtin_model_ids()
            assert model_identity(fresh) == mi.ModelIdentity(fresh, True, None)
            assert get_model_context_length(fresh, provider="anthropic") == 640_000  # the overlay, not the row
    finally:
        _sync_anthropic_context_rows()  # restore the literal Anthropic rows for later tests
    assert fresh not in builtin_model_ids()


# ---- #917 fold: the family check asks model_identity; one answer --------------------------------------

def test_family_builtin_check_is_model_identity():
    import agent.usage_pricing as up
    from agent.reasoning_effort import GPT6_TIER_PREFIXES, NO_DISABLE_TIER_PREFIXES, _builtin_knows_family

    assert not hasattr(up, "builtin_prices_model")
    for model in [*LIVE_META, "k3", "kimi-k3-cot", "gpt-9.1-astra", "glm-5.3-cyber", "gemini-4-neon-high"]:
        if model.startswith(NO_DISABLE_TIER_PREFIXES + GPT6_TIER_PREFIXES) or "gpt-5.6" in model:
            continue  # the family rule's own tier prefixes, kept as #917 has them
        assert _builtin_knows_family(model) is model_identity(model).builtin, model


def test_a2_installed_view_family_decisions_match_builtin(home):
    """The installed rows decide no family for a built-in id: Astra is exactly the built-in Astras."""
    from agent.reasoning_effort import is_astra_model

    _meta(home, LIVE_META)
    _write(home, "model-slots.json", {"slots": LIVE_SLOTS})
    assert {m for m in LIVE_META if is_astra_model(m)} == {"gpt-6.2-astra", "gpt-6.3-astra"}
