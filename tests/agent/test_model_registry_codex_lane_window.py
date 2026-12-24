"""One-row rollout step 3 (t_39e4ca2e, design t_c8bc2df3 PR3): a registry row's ``lane_context.codex-oauth``
gives a NEW id (its canonical spelling and its existing slots) its Codex window. Built-in ids never read it.

On main a registry-only id on a Codex lane (openai-codex, cpa, codex_responses) resolved to its API row
window (1,050,000, past the backend's ~922K ceiling).

The row makes NO ``-900k`` alias (operator cut on 9a1aa1d4): ``gpt-9.1-astra-900k`` stays a literal, ineligible id,
so every validation and wire path (custom Responses, direct openai-codex, cpa chat, request overrides, auxiliary)
answers exactly as with no row. The routes themselves are main's code; the differential tests below pin that.

Inherited limitation (main, unchanged here): a custom ``codex_responses`` entry on a RECOGNISED host
(chatgpt.com, api.openai.com) is resolved by the public reader through the provider-aware path, so it reads
the row's API window (1,050,000), not the Codex lane window. Only a generic proxy URL takes the Codex lane.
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


@pytest.mark.parametrize("model", [NEW, "astra", f"openai-codex/{NEW}", f"cpa/{NEW}", "cpa/astra"])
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


def test_row_makes_no_900k_alias(home):
    """The row gives the bare id and its slot the large window; the ``-900k`` spelling answers as with no row."""
    before = _windows(NEW)
    assert (before["eligible"], before["large"], before["variant"], before["wire"]) == (False, False, False, NEW)
    _meta(home, {NEW: ROW})
    got = _windows(NEW)
    assert (got["eligible"], got["large"], got["variant"], got["wire"]) == (False, True, False, NEW)
    assert (got["codex-900k"], got["cpa-900k"]) == (before["codex-900k"], before["cpa-900k"])
    assert codex_uses_large_window("astra") and not is_codex_900k_base("astra")
    assert not codex_uses_large_window(f"{NEW}-900k")


@pytest.mark.parametrize("lane", [CODEX, CPA], ids=["openai-codex", "cpa"])
def test_explicit_override_beats_the_row(home, lane):
    _meta(home, {NEW: ROW})
    assert get_model_context_length(NEW, config_context_length=123_456, **lane) == 123_456
    cps = [{"name": "p", "base_url": "http://proxy.invalid/v1", "api_mode": "codex_responses",
            "models": {NEW: {"context_length": 654_321}}}]
    assert get_model_context_length(NEW, base_url="http://proxy.invalid/v1", api_key="k", provider="custom",
                                    custom_providers=cps) == 654_321


def test_advertised_policy_keeps_bare_id_on_the_row_advertised_window(home, monkeypatch):
    _meta(home, {NEW: ROW})
    monkeypatch.setattr(mm, "codex_context_policy", lambda: "advertised")
    assert get_model_context_length(NEW, **CODEX) == 272_000
    assert get_model_context_length(NEW, **CPA) == 272_000
    assert not codex_uses_large_window(NEW) and not codex_uses_large_window(f"{NEW}-900k")


def test_verified_only_row(home, monkeypatch):
    _meta(home, {NEW: {"lane_context": {"codex-oauth": {"verified": 900_000}}}})
    assert get_model_context_length(NEW, **CODEX) == 900_000
    monkeypatch.setattr(mm, "codex_context_policy", lambda: "advertised")
    assert mm._resolve_codex_oauth_context_length_with_source(NEW) == (None, "")  # main's answer: no table hit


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


def test_900k_spellings_of_a_row_id_are_not_variants(home):
    """Slot and canonical ``-900k`` spellings of a row-only id get no large window (the wire strips the suffix); built-in ``gpt-6.2-sol-900k`` is
    still main's variant. The slot's base window is the row's."""
    _meta(home, {NEW: ROW})
    for v in ("astra-900k", "sol-900k", f"{NEW}-900k", f"cpa/{NEW}-900k", f"openai-codex/{NEW}-900k"):
        assert not is_codex_context_variant(v)
        assert strip_codex_context_variant_suffix(v) == v.removesuffix("-900k")
    assert is_codex_context_variant("gpt-6.2-sol-900k") and strip_codex_context_variant_suffix("gpt-6.2-sol-900k") == "gpt-6.2-sol"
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
    assert (before["codex"], before["eligible"], before["wire"]) == (1_050_000, False, NEW)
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
    assert not codex_uses_large_window(NEW)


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
                strip_codex_context_variant_suffix(v), codex_uses_large_window(m))

    without = {m: answers(m) for m in ids}
    shutil.copyfile(FIXTURES / "model-meta.json", root / "config" / "model-meta.json")
    with_view = {m: answers(m) for m in ids}
    assert with_view == without


# ── no new alias rewrite: validation and the final payload are main's on every path ──────────────
#
# Each path is driven through its real entry point twice, with no row and with the row, in the same scratch
# home; the answers must be identical (the route code is main's, so "no row" is main's answer), and the
# ``-900k`` spelling of the row id is pinned to go out literally.

SPELLINGS = [NEW, f"{NEW}-900k", f"cpa/{NEW}-900k", "astra", "astra-900k", "gpt-6.2-sol", "gpt-6.2-sol-900k",
             "sol-900k", "gpt-5.5-900k"]
MSG = [{"role": "user", "content": "hi"}]
PROXY = "http://proxy.invalid/v1"


def _responses_wire(model, provider, base_url, overrides=None):
    from agent.transports.codex import ResponsesApiTransport

    return ResponsesApiTransport().build_kwargs(model, MSG, provider=provider, base_url=base_url,
                                                request_overrides=overrides or {})["model"]


def _chat_wire(model, overrides=None):
    from agent.transports.chat_completions import ChatCompletionsTransport

    return ChatCompletionsTransport().build_kwargs(model, list(MSG), provider_profile=providers.get_provider_profile("cpa"),
                                                   request_overrides=overrides or {})["model"]


def _aux_wire(provider, model):
    from agent.auxiliary_client import _build_call_kwargs

    return _build_call_kwargs(provider, model, list(MSG))["model"]


def _paths(model):
    return {
        "direct-codex": _responses_wire(model, "openai-codex", CODEX["base_url"]),
        "custom-responses": _responses_wire(model, "custom", PROXY),
        "cpa-chat": _chat_wire(model),
        "codex-override": _responses_wire("gpt-6.2-sol", "openai-codex", CODEX["base_url"], {"model": model}),
        "cpa-override": _chat_wire("gpt-6.2-sol", {"model": model}),
        "aux-cpa": _aux_wire("cpa", model),
        "aux-custom": _aux_wire("custom", model),
    }


def test_final_payload_model_is_mains_on_every_path(home):
    without = {m: _paths(m) for m in SPELLINGS}
    _meta(home, {NEW: ROW})
    with_row = {m: _paths(m) for m in SPELLINGS}
    assert with_row == without
    # Direct Codex strips the Hermes-only suffix syntactically (parity slice 3); a row changes nothing about it.
    assert with_row[f"{NEW}-900k"]["direct-codex"] == NEW
    assert with_row["gpt-6.2-sol-900k"]["direct-codex"] == "gpt-6.2-sol"  # built-in variant: main's strip


def _validate(monkeypatch, model, provider, listing, **kw):
    import hermes_cli.models_validate as mv
    from hermes_cli import models as _m

    monkeypatch.setattr(mv, "_profile_catalog", lambda *_a, **_k: ([], False))
    monkeypatch.setattr(_m, "fetch_api_models", lambda *_a, **_k: list(listing))
    monkeypatch.setattr(_m, "provider_model_ids", lambda *_a, **_k: list(listing))
    monkeypatch.setattr(_m, "probe_api_models", lambda *_a, **_k: {"models": list(listing), "probed_url": PROXY})
    got = mv.validate_requested_model(model, provider, **kw)
    return got["accepted"], got.get("persist"), got.get("message")


LISTINGS = [[NEW], [f"{NEW}-900k"], ["gpt-6.2-sol"], ["gpt-6.2-sol-900k"], [NEW, "gpt-6.2-sol", "gpt-5.5"]]
ROUTES = {
    "direct-codex": dict(provider="openai-codex"),
    "cpa": dict(provider="cpa", api_key="k", base_url=CPA["base_url"]),
    "custom-responses": dict(provider="custom", api_key="k", base_url=PROXY, api_mode="codex_responses"),
}


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_model_validation_is_mains(home, monkeypatch, route):
    def table():
        return {(m, i): _validate(monkeypatch, m, listing=l, **ROUTES[route]) for m in SPELLINGS for i, l in enumerate(LISTINGS)}

    without = table()
    _meta(home, {NEW: ROW})
    assert table() == without


@pytest.mark.xfail(strict=True, reason="parity slice 3 OPERATOR-DECISION: upstream strips every -900k suffix, "
                   "also for a custom relay that lists the suffixed id literally")
def test_custom_responses_suffixed_listing_is_consistent(home, monkeypatch):
    """Operator evidence on 9a1aa1d4: a custom Responses listing with only ``gpt-9.1-astra-900k`` validated and was
    then sent as the absent base. Now validation and the wire agree on the literal id."""
    _meta(home, {NEW: ROW})
    accepted, _persist, _msg = _validate(monkeypatch, f"{NEW}-900k", listing=[f"{NEW}-900k"], **ROUTES["custom-responses"])
    assert accepted is True
    assert _responses_wire(f"{NEW}-900k", "custom", PROXY) == f"{NEW}-900k"


# ── public reader control: a custom codex_responses entry on a recognised host ───────────────────


@pytest.mark.parametrize("host, want", [
    ("https://chatgpt.com/backend-api/codex", 1_050_000),  # inherited: recognised host reads the API window
    ("https://api.openai.com/v1", 1_050_000),
    (PROXY, 900_000),                                       # generic proxy: the Codex lane window
])
def test_custom_codex_responses_public_reader(home, host, want):
    _meta(home, {NEW: ROW})
    cps = [{"name": "c", "base_url": host, "api_mode": "codex_responses", "model": NEW}]
    for model in (NEW, "astra"):
        assert get_model_context_length(model, base_url=host, api_key="k", provider="custom", custom_providers=cps) == want
    no_row = get_model_context_length(f"{NEW}-900k", base_url=host, api_key="k", provider="custom", custom_providers=cps)
    assert no_row == mm.DEFAULT_FALLBACK_CONTEXT  # the -900k spelling has no row and no table entry
