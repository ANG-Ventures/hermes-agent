"""One-row rollout step 3 (t_39e4ca2e, design t_c8bc2df3 PR3): a registry row's ``lane_context.codex-oauth``
gives a NEW id its Codex window and ``-900k`` eligibility. Built-in ids never read it.

On main a registry-only id on a Codex lane (openai-codex, cpa, codex_responses) resolved to its API row
window (1,050,000, past the backend's ~922K ceiling), its ``-900k`` alias to the 256K unknown-model fallback,
and the alias went to the wire unstripped.
"""
import collections
import json
import os
import shutil
import socket
from pathlib import Path

import pytest

import agent.model_metadata as mm
import providers
from agent.model_identity import model_identity
from agent.model_metadata import (
    codex_uses_large_window, get_model_context_length, is_codex_900k_base, is_codex_context_variant,
    strip_codex_context_variant_suffix,
)
from providers.base import ProviderProfile

NEW = "gpt-9.1-astra"  # in no built-in table
ROW = {"context": 1_050_000, "family": "astra", "lane_context": {"codex-oauth": {"advertised": 272_000, "verified": 900_000}}}
CODEX = dict(provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex")
CPA = dict(provider="cpa", base_url="http://127.0.0.1:18812/v1")
API = dict(provider="openai", base_url="https://api.openai.com/v1")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "model_identity"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("network disabled in test_model_registry_codex_lane_window")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    _slots(root, {"astra": NEW, "sol": "gpt-6.2-sol"})
    cpa = ProviderProfile(name="cpa", base_url=CPA["base_url"], api_mode="chat_completions", codex_subscription_backend=True)
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: cpa if n == "cpa" else real(n))
    monkeypatch.setattr(mm, "codex_context_policy", lambda: "large")
    return root


def _touch(path):
    st = path.stat()  # same-size rewrites inside one mtime tick must still be seen
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def _meta(root, rows):
    path = root / "config" / "model-meta.json"
    path.write_text(rows if isinstance(rows, str) else json.dumps({"_generated": "test", "models": rows}), encoding="utf-8")
    _touch(path)


def _slots(root, slots):
    path = root / "config" / "model-slots.json"
    path.write_text(json.dumps({"_generated": "test", "slots": slots}), encoding="utf-8")
    _touch(path)


def _windows(model):
    """Every Codex-window answer for ``model``: three lanes, eligibility, wire spelling."""
    return {
        "codex": get_model_context_length(model, **CODEX), "cpa": get_model_context_length(model, **CPA),
        "codex-900k": get_model_context_length(f"{model}-900k", **CODEX),
        "cpa-900k": get_model_context_length(f"{model}-900k", **CPA),
        "eligible": is_codex_900k_base(model), "large": codex_uses_large_window(model),
        "variant": is_codex_context_variant(f"{model}-900k"),
        "wire": strip_codex_context_variant_suffix(f"{model}-900k"),
    }


# ── the forward proof: slot, exact and cpa agree on 900K; the API keeps 1.05M ───────────────────


@pytest.mark.parametrize("model", [NEW, "astra", f"{NEW}-900k", f"openai-codex/{NEW}", f"cpa/{NEW}", "cpa/astra"])
@pytest.mark.parametrize("lane", [CODEX, CPA], ids=["openai-codex", "cpa"])
def test_row_gives_codex_lanes_the_verified_window(home, model, lane):
    _meta(home, {NEW: ROW})
    assert get_model_context_length(model, **lane) == 900_000


@pytest.mark.parametrize("model", [NEW, "astra"])
def test_api_route_keeps_the_row_api_window(home, model):
    _meta(home, {NEW: ROW})
    assert get_model_context_length(model, **API) == 1_050_000
    assert get_model_context_length(model) == 1_050_000


def test_custom_codex_responses_route_reads_the_row(home):
    _meta(home, {NEW: ROW})
    assert mm._resolve_custom_codex_route_context_length(NEW, "http://proxy.invalid/v1", "k", "custom") == 900_000


def test_row_makes_the_900k_alias_eligible_and_strips_it_on_the_wire(home):
    assert _windows(NEW)["wire"] == f"{NEW}-900k"  # no row: an invalid alias, sent as typed
    _meta(home, {NEW: ROW})
    got = _windows(NEW)
    assert (got["eligible"], got["large"], got["variant"], got["wire"]) == (True, True, True, NEW)
    assert is_codex_900k_base("astra") and codex_uses_large_window("astra")


def test_advertised_policy_keeps_bare_id_on_the_row_advertised_window(home, monkeypatch):
    _meta(home, {NEW: ROW})
    monkeypatch.setattr(mm, "codex_context_policy", lambda: "advertised")
    assert get_model_context_length(NEW, **CODEX) == 272_000
    assert get_model_context_length(NEW, **CPA) == 272_000
    assert get_model_context_length(f"{NEW}-900k", **CODEX) == 900_000
    assert not codex_uses_large_window(NEW) and codex_uses_large_window(f"{NEW}-900k")


def test_verified_only_row(home, monkeypatch):
    _meta(home, {NEW: {"lane_context": {"codex-oauth": {"verified": 900_000}}}})
    assert get_model_context_length(NEW, **CODEX) == 900_000
    monkeypatch.setattr(mm, "codex_context_policy", lambda: "advertised")
    assert mm._resolve_codex_oauth_context_length_with_source(NEW) == (None, "")  # main's answer: no table hit
    assert get_model_context_length(f"{NEW}-900k", **CODEX) == 900_000


def test_verified_not_above_advertised_is_no_large_window(home):
    _meta(home, {NEW: {"lane_context": {"codex-oauth": {"advertised": 500_000, "verified": 400_000}}}})
    got = _windows(NEW)
    assert (got["codex"], got["cpa"], got["eligible"], got["variant"]) == (500_000, 500_000, False, False)


# ── live catalogue: a row never lowers a live value and stays under the live max ────────────────


def _live(monkeypatch, slug, ctx, max_ctx=None):
    token = "tok"
    monkeypatch.setattr(mm, "_fetch_codex_oauth_context_lengths_with_source", lambda *_a, **_k: ({slug: ctx}, True))
    monkeypatch.setitem(mm._codex_oauth_max_context_cache, mm._codex_oauth_token_fingerprint(token, ""),
                        {slug: max_ctx} if max_ctx else {})
    return mm._resolve_codex_oauth_context_length_with_source(slug, access_token=token)[0]


@pytest.mark.parametrize("live, live_max, lane, want", [
    (500_000, 400_000, {"advertised": 500_000, "verified": 900_000}, 500_000),  # cap below live: keep live
    (272_000, 872_000, {"advertised": 272_000, "verified": 300_000}, 300_000),
    (272_000, 872_000, {"advertised": 272_000, "verified": 900_000}, 872_000),  # live max caps the raise
    (272_000, None, {"advertised": 272_000, "verified": 900_000}, 900_000),
    (400_000, 872_000, {"advertised": 272_000, "verified": 900_000}, 400_000),  # live moved off the row: live wins
    (200_000, None, {"advertised": 500_000, "verified": 900_000}, 200_000),
])
def test_live_floor_and_max(home, monkeypatch, live, live_max, lane, want):
    _meta(home, {NEW: {"lane_context": {"codex-oauth": lane}}})
    assert _live(monkeypatch, NEW, live, live_max) == want


def test_row_advertised_replaces_the_legacy_stale_constant(home, monkeypatch):
    """Prism 97b359669e2d: with a row advertising 500K, a live 272K is a real live value, not the stale one."""
    _meta(home, {NEW: {"lane_context": {"codex-oauth": {"advertised": 500_000, "verified": 900_000}}}})
    assert _live(monkeypatch, NEW, mm._CODEX_OAUTH_STALE_ADVERTISED_CTX) == mm._CODEX_OAUTH_STALE_ADVERTISED_CTX
    assert _live(monkeypatch, NEW, 500_000) == 900_000
    _meta(home, {NEW: {"lane_context": {"codex-oauth": {"verified": 900_000}}}})  # no advertised: legacy match
    assert _live(monkeypatch, NEW, mm._CODEX_OAUTH_STALE_ADVERTISED_CTX) == 900_000


def test_slot_900k_spelling_is_not_a_variant(home):
    """Prism 304f02989962: ``astra-900k`` would reach the wire as ``astra``; like built-in ``sol-900k`` it is
    not a variant and goes out unchanged. The slot's base window is untouched."""
    _meta(home, {NEW: ROW})
    for slot in ("astra", "sol"):
        assert not is_codex_context_variant(f"{slot}-900k")
        assert strip_codex_context_variant_suffix(f"{slot}-900k") == f"{slot}-900k"
    assert is_codex_context_variant(f"{NEW}-900k") and is_codex_context_variant(f"cpa/{NEW}-900k")
    assert get_model_context_length("astra", **CODEX) == 900_000


# ── built-in ids never read the row ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-5.5", "gpt-5.4-mini",
                                   "claude-opus-5-5", "grok-4.7", "gpt-5.6-sol-2026-07-09"])
@pytest.mark.parametrize("lane", [{"advertised": 200_000, "verified": 300_000}, {"advertised": 272_000, "verified": 990_000}])
def test_builtin_id_ignores_lane_context(home, model, lane):
    assert model_identity(model).builtin
    before = _windows(model)
    _meta(home, {model: {"context": 123_456, "lane_context": {"codex-oauth": lane}}})
    assert _windows(model) == before


def test_builtin_values_pinned(home):
    _meta(home, {m: {"lane_context": {"codex-oauth": {"advertised": 200_000, "verified": 300_000}}}
                 for m in ("gpt-6.2-astra", "claude-opus-5-5", "grok-4.7", "gpt-6.2-sol")})
    assert get_model_context_length("gpt-6.2-astra", **CODEX) == 900_000
    assert get_model_context_length("gpt-6.2-sol", **CPA) == 900_000
    assert get_model_context_length("sol", **CPA) == 900_000
    for m in ("claude-opus-5-5", "grok-4.7"):
        assert not is_codex_900k_base(m) and not is_codex_context_variant(f"{m}-900k")


def test_900k_keyed_row_is_ignored(home):
    before = _windows("gpt-9.2-astra")
    _meta(home, {"gpt-9.2-astra-900k": {"lane_context": {"codex-oauth": {"advertised": 272_000, "verified": 910_000}}}})
    assert _windows("gpt-9.2-astra") == before
    assert not is_codex_context_variant("gpt-9.2-astra-900k")


def test_new_id_without_lane_context_is_main(home):
    """A row without lane_context answers as on main (its API ``context`` on a Codex lane, unchanged here);
    another id's lane_context does not leak into it."""
    plain = {"context": 1_050_000, "family": "astra"}
    _meta(home, {NEW: plain})
    before = _windows(NEW)
    assert (before["codex"], before["eligible"], before["wire"]) == (1_050_000, False, f"{NEW}-900k")
    _meta(home, {NEW: plain, "gpt-9.2-astra": ROW})
    assert _windows(NEW) == before


# ── malformed data: no raise, every answer as with no row ───────────────────────────────────────


@pytest.mark.parametrize("lane_context", [
    [], "codex-oauth", {"codex-oauth": None}, {"codex-oauth": []}, {"codex-oauth": {}}, {"codex-oauth": {"other": 1}},
    {"codex-oauth": {"advertised": 0, "verified": 900_000}}, {"codex-oauth": {"advertised": 272_000, "verified": -1}},
    {"codex-oauth": {"advertised": True, "verified": 900_000}}, {"codex-oauth": {"advertised": 272_000, "verified": "900000"}},
    {"codex-oauth": {"advertised": 272_000, "verified": 900_000.0}}, {"codex-oauth": {"advertised": None, "verified": 900_000}},
    {"codex": {"advertised": 272_000, "verified": 900_000}},  # another lane's key
])
def test_malformed_lane_context_changes_nothing(home, lane_context):
    before = _windows(NEW)
    _meta(home, {NEW: {"lane_context": lane_context}})
    assert _windows(NEW) == before


@pytest.mark.parametrize("body", ["{not json", "[]", json.dumps({"models": []}), json.dumps({"models": {NEW: "x"}}),
                                  json.dumps({"models": {NEW: {"lane_context": 7}}})])
def test_unreadable_view_changes_nothing(home, body):
    before = _windows(NEW)
    _meta(home, body)
    assert _windows(NEW) == before


def test_classification_error_falls_back_together(home, monkeypatch):
    _meta(home, {NEW: ROW})
    import hermes_cli.model_registry as reg

    def boom():
        raise RuntimeError("view read failed")

    monkeypatch.setattr(reg, "model_meta_view", boom)
    assert model_identity(NEW).row is None
    assert not is_codex_900k_base(NEW)


# ── conflicting models.dev: the row decides, independent of provider order ──────────────────────


def _mdev(order):
    prov = {
        "vivgrid": {"models": {NEW: {"limit": {"context": 1_000_000}}, "gpt-6.2-sol": {"limit": {"context": 1_000_000}}}},
        "openai": {"models": {NEW: {"limit": {"context": 1_050_000}}, "gpt-6.2-sol": {"limit": {"context": 1_050_000}}}},
    }
    return collections.OrderedDict((k, prov[k]) for k in order)


def test_conflicting_models_dev_order_does_not_matter(home, monkeypatch):
    import agent.models_dev as models_dev

    _meta(home, {NEW: ROW})
    seen = []
    for order in (("vivgrid", "openai"), ("openai", "vivgrid")):
        monkeypatch.setattr(models_dev, "fetch_models_dev", lambda *_a, _o=order, **_k: _mdev(_o))
        got = {
            (model, lane): get_model_context_length(model, **kw)
            for model in (NEW, f"cpa/{NEW}", "astra", "gpt-6.2-sol", "cpa/gpt-6.2-sol", "sol")
            for lane, kw in (("codex", CODEX), ("cpa", CPA))
        }
        got["api"] = get_model_context_length(NEW, **API)
        seen.append(got)
    assert seen[0] == seen[1]
    assert seen[0]["api"] == 1_050_000
    assert {v for k, v in seen[0].items() if k != "api"} == {900_000}


# ── installed view: the 27 Studio rows carry no lane_context and answer as before ────────────────


def test_installed_view_codex_windows_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    meta = json.loads((FIXTURES / "model-meta.json").read_text())["models"]
    slots = json.loads((FIXTURES / "model-slots.json").read_text())["slots"]
    ids = sorted(set(meta) | set(slots) | set(slots.values()))
    assert not any("lane_context" in r for r in meta.values())
    shutil.copyfile(FIXTURES / "model-slots.json", root / "config" / "model-slots.json")
    def answers(m):  # window, eligibility, and the -900k spelling's validity and wire on both Codex lanes
        v = f"{m}-900k"
        return (mm._resolve_codex_oauth_context_length_with_source(m), is_codex_900k_base(m), is_codex_context_variant(v),
                strip_codex_context_variant_suffix(v), mm.row_codex_backend_wire_model(v))

    without = {m: answers(m) for m in ids}
    shutil.copyfile(FIXTURES / "model-meta.json", root / "config" / "model-meta.json")
    with_view = {m: answers(m) for m in ids}
    assert with_view == without


# ── outbound model and /model gate per spelling (operator HOLD on ecd6f015) ──────────────────────


def _codex_wire(model):
    from agent.transports.codex import ResponsesApiTransport

    return ResponsesApiTransport().build_kwargs(model, [{"role": "user", "content": "hi"}],
                                                provider="openai-codex", base_url=CODEX["base_url"])["model"]


def _cpa_wire(model):
    from agent.transports.chat_completions import ChatCompletionsTransport

    return ChatCompletionsTransport().build_kwargs(model, [], provider_profile=providers.get_provider_profile("cpa"))["model"]


@pytest.mark.parametrize("model, codex, cpa", [
    (f"{NEW}-900k", NEW, NEW),                    # Prism 49347d7728a9: the row id's alias leaves cpa as its base
    (NEW, NEW, NEW),
    ("gpt-6.2-sol-900k", "gpt-6.2-sol", "gpt-6.2-sol-900k"),  # built-in: main's wire on both lanes
    ("gpt-6.2-sol", "gpt-6.2-sol", "gpt-6.2-sol"),
    ("astra-900k", "astra-900k", "astra-900k"),   # Prism 304f02989962: never stripped to the slot name
    ("gpt-5.5-900k", "gpt-5.5-900k", "gpt-5.5-900k"),
])
def test_outbound_model_per_spelling(home, model, codex, cpa):
    _meta(home, {NEW: ROW})
    assert (_codex_wire(model), _cpa_wire(model)) == (codex, cpa)


@pytest.mark.parametrize("model, accepted", [
    (f"{NEW}-900k", True), ("gpt-6.2-sol-900k", True),
    ("astra-900k", False), ("sol-900k", False), ("gpt-5.5-900k", False),
])
def test_codex_model_gate_before_dispatch(home, monkeypatch, model, accepted):
    from hermes_cli import models as _m
    from hermes_cli.models_validate import validate_requested_model

    _meta(home, {NEW: ROW})
    monkeypatch.setattr(_m, "provider_model_ids", lambda *_a, **_k: [NEW, "gpt-6.2-sol", "gpt-5.5"])
    assert validate_requested_model(model, "openai-codex")["accepted"] is accepted


def _cpa_validate(monkeypatch, model, listing):
    import hermes_cli.models_validate as mv
    from hermes_cli import models as _m

    monkeypatch.setattr(mv, "_profile_catalog", lambda *_a, **_k: ([], False))
    monkeypatch.setattr(_m, "fetch_api_models", lambda *_a, **_k: list(listing))
    return mv.validate_requested_model(model, "cpa", api_key="k", base_url=CPA["base_url"])


def test_cpa_validates_the_row_alias_against_its_base(home, monkeypatch):
    """Prism 49347d7728a9: the listing has only the base id; the alias is accepted and sent as the base."""
    _meta(home, {NEW: ROW})
    got = _cpa_validate(monkeypatch, f"{NEW}-900k", [NEW])
    assert (got["accepted"], got["message"]) == (True, None)
    assert (_cpa_wire(f"{NEW}-900k"), _cpa_wire(f"cpa/{NEW}-900k")) == (NEW, f"cpa/{NEW}")


def test_cpa_row_alias_needs_the_base_listed(home, monkeypatch):
    _meta(home, {NEW: ROW})
    assert _cpa_validate(monkeypatch, f"{NEW}-900k", [NEW]) != _cpa_validate(monkeypatch, f"{NEW}-900k", ["gpt-6.2-sol"])


@pytest.mark.parametrize("model, listing", [("gpt-6.2-sol-900k", ["gpt-6.2-sol"]), ("astra-900k", [NEW]),
                                            ("gpt-5.5-900k", ["gpt-5.5"])])
def test_cpa_validation_of_other_spellings_is_mains(home, monkeypatch, model, listing):
    """Built-in, slot and ineligible spellings take main's path: the row never adds a base lookup for them."""
    import hermes_cli.models_validate as mv

    _meta(home, {NEW: ROW})
    got = _cpa_validate(monkeypatch, model, listing)
    monkeypatch.setattr(mv, "_codex_backend_row_variant_base", lambda _req: None)
    assert got == _cpa_validate(monkeypatch, model, listing)


def test_cpa_row_alias_is_rejected_when_only_the_alias_is_listed(home, monkeypatch):
    """Prism e45eba0f19f1: dispatch sends the base id, so a listing of only the suffixed id must not pass."""
    _meta(home, {NEW: ROW})
    assert _cpa_validate(monkeypatch, f"{NEW}-900k", [f"{NEW}-900k"])["accepted"] is False


@pytest.mark.parametrize("provider, model, wire", [
    ("cpa", f"{NEW}-900k", NEW),                      # Prism 292f2b6c5ad3: auxiliary (compression) payload
    ("cpa", "gpt-6.2-sol-900k", "gpt-6.2-sol-900k"),  # built-in: main's payload
    ("cpa", "astra-900k", "astra-900k"),
    ("openrouter", f"{NEW}-900k", f"{NEW}-900k"),     # not a Codex-subscription proxy
])
def test_auxiliary_chat_payload_model(home, provider, model, wire):
    from agent.auxiliary_client import _build_call_kwargs

    _meta(home, {NEW: ROW})
    assert _build_call_kwargs(provider, model, [{"role": "user", "content": "x"}])["model"] == wire
