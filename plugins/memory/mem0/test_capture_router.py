"""Tests for the Arm-B two-pass capture router (Phase 2.5).

Run: PYTHONPATH=<worktree>/plugins/memory/mem0 pytest plugins/memory/mem0/test_capture_router.py -q

Covers:
  - deterministic class dispatch (preference/ops_state -> mem0 dest; world_entity/event -> staged)
  - the dedup step (world-pass candidate that duplicates a prefs-pass fact is dropped — the leak fix)
  - the primary/fallback provider path (codex primary; gemini fallback on error/timeout)
  - flag-OFF inertness in the drain worker: router=None -> byte-identical behavior, mem0 path untouched

All extraction is injected via a fake HTTP/auth fn — no network, no 1Password.
"""
import json
import os
import re

import pytest

import capture_router as cr
from capture_router import (
    CaptureRouter, BridgeExtractor, dedup_world_against_prefs, parse_candidates,
    build_router_from_config,
)
from capture_queue import CaptureQueue, idem_key
from capture_drain import CaptureDrainWorker
import capture_scrub as scrub

# The bridge endpoints/refs have no default (config_schema.REQUIRED); tests pass loopback values.
BX = dict(primary_url="http://127.0.0.1:18812/v1/chat/completions",
          fallback_url="http://127.0.0.1:18813/v1/chat/completions",
          primary_secret_ref="op://test/codex-bridge/secret",
          fallback_secret_ref="op://test/gemini-bridge/secret")
# the keys an enabled mem0_capture_router block must carry (config_schema.REQUIRED)
RK = dict(BX, brain_inbox_dir="/nonexistent/brain-inbox")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _resp(candidates):
    """Build a fake OpenAI-compatible chat-completions JSON string with a candidates payload."""
    content = json.dumps({"candidates": candidates})
    return json.dumps({
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    })


class FakeHTTP:
    """Deterministic fake for BridgeExtractor's http_fn. Routes by URL to a canned response, and can
    be told to FAIL the primary (codex) URL to exercise the fallback path."""
    def __init__(self, *, prefs_cands=None, world_cands=None, fail_primary=False, fail_all=False):
        self.prefs_cands = prefs_cands or []
        self.world_cands = world_cands or []
        self.fail_primary = fail_primary
        self.fail_all = fail_all
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append(url)
        if self.fail_all:
            raise TimeoutError("simulated bridge timeout")
        is_primary = "18812" in url
        if is_primary and self.fail_primary:
            raise TimeoutError("simulated codex-bridge timeout")
        # decide prefs vs world by the system prompt embedded in the body
        payload = json.loads(body)
        sys_prompt = payload["messages"][0]["content"]
        if "preference/ops" in sys_prompt or "preference|ops_state" in sys_prompt:
            return _resp(self.prefs_cands)
        return _resp(self.world_cands)


def make_router(tmp_path, http, *, staging_mode=True, **kw):
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "fake-secret")
    return CaptureRouter(
        extractor=ext,
        prefs_prompt="preference|ops_state dedicated extraction prompt",
        world_prompt="world_entity|event dedicated extraction prompt",
        staging_dir=str(tmp_path / "staged"),
        brain_inbox_dir=str(tmp_path / "inbox"),
        staging_mode=staging_mode,
        **kw,
    )


# ---------------------------------------------------------------------------
# parse_candidates
# ---------------------------------------------------------------------------

def test_parse_candidates_plain_and_fenced():
    assert parse_candidates('{"candidates": [{"content": "x", "class": "preference"}]}')[0]["content"] == "x"
    fenced = "```json\n{\"candidates\": [{\"content\": \"y\", \"class\": \"event\"}]}\n```"
    assert parse_candidates(fenced)[0]["class"] == "event"
    assert parse_candidates("not json at all") is None
    assert parse_candidates('{"candidates": []}') == []


# ---------------------------------------------------------------------------
# dedup step (the leak fix)
# ---------------------------------------------------------------------------

def test_dedup_drops_world_candidate_matching_a_prefs_fact():
    prefs = [{"content": "User runs QMD on the Mac Studio at 192.168.1.216", "class": "ops_state"}]
    world = [
        {"content": "QMD runs on the Mac Studio at 192.168.1.216", "class": "world_entity"},  # dup of prefs
        {"content": "gbrain uses PGLite by default and supports Postgres pgvector", "class": "world_entity"},
    ]
    kept, dropped = dedup_world_against_prefs(world, prefs)
    assert len(dropped) == 1 and "QMD runs on the Mac Studio" in dropped[0]["content"]
    assert len(kept) == 1 and "gbrain" in kept[0]["content"]


def test_dedup_keeps_all_when_no_prefs_overlap():
    prefs = [{"content": "User prefers concise replies", "class": "preference"}]
    world = [{"content": "Anthropic released a new model", "class": "world_entity"}]
    kept, dropped = dedup_world_against_prefs(world, prefs)
    assert len(kept) == 1 and dropped == []


# ---------------------------------------------------------------------------
# deterministic class dispatch
# ---------------------------------------------------------------------------

def test_router_dispatch_prefs_to_mem0_world_to_staged(tmp_path):
    http = FakeHTTP(
        prefs_cands=[{"content": "User prefers dark mode", "class": "preference", "confidence": 0.9},
                     {"content": "User's DNS is AdGuard at 192.168.1.208", "class": "ops_state", "confidence": 0.8}],
        world_cands=[{"content": "gbrain uses PGLite by default", "class": "world_entity", "confidence": 0.7},
                     {"content": "Team decided to migrate to Postgres next quarter", "class": "event", "confidence": 0.6}],
    )
    router = make_router(tmp_path, http)
    res = router.route_turn("u", "a", turn_id="t001", session="sess1", ts="2026-07-08T00:00:00Z")

    # prefs/ops_state facts are surfaced as "mem0" destination (written by the unchanged add path — router does not re-write)
    assert len(res["prefs_facts"]) == 2
    assert {c["class"] for c in res["prefs_facts"]} == {"preference", "ops_state"}
    # world/event facts staged to disk
    assert len(res["world_facts"]) == 2
    assert res["destination"] == "staging"
    staged = res["staged_path"]
    assert os.path.exists(staged)
    body = open(staged, encoding="utf-8-sig").read()
    assert body.startswith("---")
    assert "source_turn: t001" in body
    assert "session: sess1" in body
    assert "world_entity" in body and "event" in body
    # NOT written to the brain inbox while staging
    assert not os.path.exists(str(tmp_path / "inbox"))


@pytest.mark.parametrize("staging_mode", [True, False])
def test_router_scrubs_secret_world_facts_before_any_write(tmp_path, staging_mode):
    # C3 #1213: a world/event fact carrying a credential is dropped before the staged file
    # or the brain inbox is written; the clean fact still lands.
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    assert scrub.is_secret(secret)
    http = FakeHTTP(
        prefs_cands=[],
        world_cands=[{"content": f"The deploy bot token is {secret}", "class": "world_entity"},
                     {"content": "gbrain uses PGLite by default", "class": "world_entity"}],
    )
    router = make_router(tmp_path, http, staging_mode=staging_mode)
    res = router.route_turn("u", "a", turn_id="t009", session="s")
    assert res["world_scrubbed"] == 1
    assert [f["content"] for f in res["world_facts"]] == ["gbrain uses PGLite by default"]
    written = "".join(p.read_text(encoding="utf-8-sig") for p in tmp_path.rglob("*.md"))
    assert "PGLite" in written and secret not in written


def test_router_drops_out_of_domain_class_labels(tmp_path):
    # a prefs pass that (wrongly) emits a world_entity, and a world pass that emits a preference:
    # the deterministic class filter drops the cross-domain leakage on each side.
    http = FakeHTTP(
        prefs_cands=[{"content": "User prefers X", "class": "preference"},
                     {"content": "some world entity leaked in prefs pass", "class": "world_entity"}],
        world_cands=[{"content": "a real world entity", "class": "world_entity"},
                     {"content": "a preference leaked into world pass", "class": "preference"}],
    )
    router = make_router(tmp_path, http)
    res = router.route_turn("u", "a", turn_id="t002", session="s")
    assert [c["class"] for c in res["prefs_facts"]] == ["preference"]
    assert [c["class"] for c in res["world_facts"]] == ["world_entity"]


def test_router_staging_mode_off_targets_brain_inbox(tmp_path):
    http = FakeHTTP(
        prefs_cands=[],
        world_cands=[{"content": "gbrain uses PGLite", "class": "world_entity"}],
    )
    router = make_router(tmp_path, http, staging_mode=False)
    res = router.route_turn("u", "a", turn_id="t003", session="s")
    assert res["destination"] == "brain-inbox"
    assert res["staged_path"].startswith(str(tmp_path / "inbox"))
    assert os.path.exists(res["staged_path"])


def test_confidence_floor_filters_low_confidence(tmp_path):
    http = FakeHTTP(
        prefs_cands=[{"content": "high", "class": "preference", "confidence": 0.9},
                     {"content": "low", "class": "preference", "confidence": 0.1}],
        world_cands=[],
    )
    router = make_router(tmp_path, http, confidence_floor=0.5)
    res = router.route_turn("u", "a", turn_id="t004", session="s")
    assert [c["content"] for c in res["prefs_facts"]] == ["high"]


# ---------------------------------------------------------------------------
# primary / fallback provider path
# ---------------------------------------------------------------------------

def test_extractor_uses_codex_primary():
    http = FakeHTTP(prefs_cands=[{"content": "x", "class": "preference"}])
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    out = ext.extract("preference|ops_state prompt", "u", "a")
    assert out["provider"] == "codex-bridge"
    assert "18812" in http.calls[-1]
    assert out["candidates"][0]["content"] == "x"


def test_extractor_falls_back_to_gemini_on_primary_error():
    http = FakeHTTP(prefs_cands=[{"content": "x", "class": "preference"}], fail_primary=True)
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    out = ext.extract("preference|ops_state prompt", "u", "a")
    assert out["provider"] == "gemini-bridge"
    assert out["primary_error"]
    # both URLs were attempted, gemini (18813) last
    assert any("18812" in u for u in http.calls) and "18813" in http.calls[-1]


def test_fallback_leg_sends_claim_headers_primary_does_not():
    """gemini-bridge fallback carries x-hermes-aux-task/profile CLAIMS (SPEC I5, t_47ddb785);
    the codex primary leg is unchanged, and auth still comes only from the bearer."""
    seen = []
    base = FakeHTTP(prefs_cands=[{"content": "x", "class": "preference"}], fail_primary=True)

    def http(url, body, headers, timeout):
        seen.append((url, dict(headers)))
        return base(url, body, headers, timeout)

    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    out = ext.extract("preference|ops_state prompt", "u", "a")
    assert out["provider"] == "gemini-bridge"
    primary = [h for u, h in seen if "18812" in u]
    fallback = [h for u, h in seen if "18813" in u]
    assert primary and fallback
    assert not any(k.lower().startswith("x-hermes-") for h in primary for k in h)
    fb = fallback[-1]
    assert fb["x-hermes-aux-task"] == "mem0_capture"
    assert fb["x-hermes-profile"] and len(fb["x-hermes-profile"]) <= 64
    assert re.fullmatch(r"[A-Za-z0-9_.:/-]+", fb["x-hermes-profile"])
    assert fb["Authorization"] == "Bearer s"


def test_primary_leg_sends_fleet_caller_claim_for_the_turn_profile(monkeypatch):
    """t_52ac3307: the codex primary (CLIProxyAPI :18812) carries X-Fleet-Caller with the turn's
    profile (subs.ace claimed_agent); the gemini fallback does not (it has its own claims)."""
    monkeypatch.delenv("HERMES_ATTRIBUTION_HEADER", raising=False)
    seen = []
    base = FakeHTTP(prefs_cands=[{"content": "x", "class": "preference"}], fail_primary=True)

    def http(url, body, headers, timeout):
        seen.append((url, dict(headers)))
        return base(url, body, headers, timeout)

    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    ext.extract("preference|ops_state prompt", "u", "a", profile="coder/x y")
    primary = [h for u, h in seen if "18812" in u]
    fallback = [h for u, h in seen if "18813" in u]
    assert primary[-1]["X-Fleet-Caller"] == "harness=hermes;agent=coder-x-y;kind=aux;task=mem0-capture"
    assert re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", "coder-x-y")
    assert all("X-Fleet-Caller" not in h for h in fallback)
    monkeypatch.setenv("HERMES_ATTRIBUTION_HEADER", "off")
    assert cr.primary_claim_headers("coder") == {}


def test_fallback_claim_headers_sanitize_and_never_raise(monkeypatch):
    import types, sys as _sys
    mod = types.ModuleType("fake_profiles")
    mod.get_active_profile_name = lambda: "evil\r\nx-injected: 1" + "a" * 100
    pkg = "her" + "mes_cli"
    monkeypatch.setitem(_sys.modules, pkg + ".profiles", mod)
    h = cr.fallback_claim_headers()
    assert "\r" not in h["x-hermes-profile"] and "\n" not in h["x-hermes-profile"]
    assert len(h["x-hermes-profile"]) <= 64

    def boom():
        raise RuntimeError("no profile")
    mod.get_active_profile_name = boom
    assert cr.fallback_claim_headers()["x-hermes-profile"] == "default"


def test_fallback_headers_use_turn_profile_not_drain_thread_context(tmp_path, monkeypatch):
    """P1 (#1340 review): the drain thread and the two-pass pool do not inherit the per-request
    home ContextVar. The fallback claim must carry the turn's profile, not the thread's default."""
    import types, sys as _sys
    mod = types.ModuleType("fake_profiles")
    mod.get_active_profile_name = lambda: "default"   # what a context-less thread resolves
    monkeypatch.setitem(_sys.modules, "her" + "mes_cli.profiles", mod)
    seen = []
    base = FakeHTTP(prefs_cands=[{"content": "p", "class": "preference"}],
                    world_cands=[{"content": "w", "class": "world_entity"}], fail_primary=True)

    def http(url, body, headers, timeout):
        seen.append((url, dict(headers)))
        return base(url, body, headers, timeout)

    router = make_router(tmp_path, http)
    router.route_turn("u", "a", turn_id="t006", session="s", profile="coder")
    fb = [h for u, h in seen if "18813" in u]
    assert len(fb) == 2 and all(h["x-hermes-profile"] == "coder" for h in fb)
    # legacy rows (no stamp) keep resolving in the current context
    assert cr.fallback_claim_headers()["x-hermes-profile"] == "default"
    assert cr.fallback_claim_headers("bad\r\nprofile")["x-hermes-profile"] == "bad--profile"


def test_extractor_soft_error_when_both_fail():
    http = FakeHTTP(fail_all=True)
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    out = ext.extract("world prompt", "u", "a")
    assert out["provider"] == "none"
    assert out["candidates"] == [] and out["error"]


def test_router_records_fallback_and_soft_errors(tmp_path):
    http = FakeHTTP(prefs_cands=[{"content": "p", "class": "preference"}],
                    world_cands=[{"content": "w", "class": "world_entity"}], fail_primary=True)
    router = make_router(tmp_path, http)
    res = router.route_turn("u", "a", turn_id="t005", session="s")
    # both passes fell back to gemini
    assert res["providers"] == {"prefs": "gemini-bridge", "world": "gemini-bridge"}
    assert router.stats["fallback_passes"] == 2


# ---------------------------------------------------------------------------
# build_router_from_config: flag gating
# ---------------------------------------------------------------------------

def test_build_router_none_when_flag_absent_or_off():
    assert build_router_from_config({}) is None
    assert build_router_from_config({"mem0_capture_router": {"enabled": False}}) is None


def test_build_router_constructs_when_enabled(tmp_path):
    cfg = {"mem0_capture_router": {"enabled": True, "staging_dir": str(tmp_path / "s"),
                                   "staging_mode": True, **RK}}
    # will try to load prompt assets from the plugin dir; that's fine — assets ship with the plugin.
    r = build_router_from_config(cfg)
    assert isinstance(r, CaptureRouter)
    assert r._staging_mode is True


def test_build_router_fallback_model_never_inherits_primary_id(tmp_path):
    """The fallback bridge (gemini) does not share the primary's (codex) model namespace.
    2026-09-07: passing the primary id through made every fallback 400 ("unknown model
    'gpt-…'"), so the fallback leg was structurally dead. The default must be a gemini-bridge
    id; an explicit config pin still wins."""
    cfg = {"mem0_capture_router": {"enabled": True, "staging_dir": str(tmp_path / "s"),
                                   "staging_mode": True, **RK}}
    ex = build_router_from_config(cfg)._extractor
    assert ex._model != ex._fallback_model
    assert ex._fallback_model.startswith("gemini")
    cfg["mem0_capture_router"]["fallback_model"] = "gemini-3.8-flash-low"
    assert build_router_from_config(cfg)._extractor._fallback_model == "gemini-3.8-flash-low"


def test_build_router_wires_bridge_knobs(tmp_path):
    """primary/fallback URLs + secret refs are config knobs, not hardcoded (Greptile #250 P1)."""
    cfg = {"mem0_capture_router": {
        "enabled": True, "staging_dir": str(tmp_path / "s"),
        "primary_url": "http://10.0.0.9:1111/v1/chat/completions",
        "fallback_url": "http://10.0.0.10:2222/v1/chat/completions",
        "primary_secret_ref": "op://V/p/secret",
        "fallback_secret_ref": "op://V/f/secret",
        "brain_inbox_dir": str(tmp_path / "inbox"),
    }}
    r = build_router_from_config(cfg)
    ex = r._extractor
    assert ex._primary_url == "http://10.0.0.9:1111/v1/chat/completions"
    assert ex._fallback_url == "http://10.0.0.10:2222/v1/chat/completions"
    assert ex._primary_ref == "op://V/p/secret"
    assert ex._fallback_ref == "op://V/f/secret"


@pytest.mark.parametrize("missing", sorted(RK))
def test_enabled_router_missing_a_key_is_off_and_names_it(tmp_path, caplog, missing):
    """No relay/vault/inbox defaults: an enabled block missing one required key builds no router
    (capture stays off, nothing raises) and logs ONE error naming that key."""
    cfg = {"mem0_capture_router": {"enabled": True, "staging_dir": str(tmp_path / "s"), **RK}}
    del cfg["mem0_capture_router"][missing]
    with caplog.at_level("ERROR", logger="capture_router"):
        assert build_router_from_config(cfg) is None
    errs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errs) == 1 and f"mem0_capture_router.{missing} is not set" in errs[0], errs


def test_bridge_extractor_has_no_endpoint_defaults():
    with pytest.raises(TypeError):
        BridgeExtractor()  # type: ignore[call-arg]


def test_secret_cache_ttl_and_single_mint():
    """TTL'd secret cache + per-ref lock: concurrent first calls mint ONCE; expiry re-mints
    (Greptile #250 P2 x2)."""
    import threading as _t
    mints = []

    def fake_auth(ref):
        mints.append(ref)
        return f"tok-{len(mints)}"

    ex = BridgeExtractor(**BX, auth_fn=fake_auth)
    # concurrent first use -> exactly one mint
    out = []
    threads = [_t.Thread(target=lambda: out.append(ex._secret("op://x"))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(mints) == 1 and set(out) == {"tok-1"}
    # expire the entry -> next call re-mints
    tok, _ts = ex._secret_cache["op://x"]
    ex._secret_cache["op://x"] = (tok, _ts - ex._secret_ttl_s - 1)
    assert ex._secret("op://x") == "tok-2"
    assert len(mints) == 2
    # invalidate_secret right after a read is refused: re-reading returns the same value
    assert ex.invalidate_secret("op://x") is False
    assert ex._secret("op://x") == "tok-2" and len(mints) == 2
    # invalidate_secret on a value older than the retry window -> re-mint (rotation heal path)
    tok, _ts = ex._secret_cache["op://x"]
    ex._secret_cache["op://x"] = (tok, _ts - ex._secret_retry_s - 1)
    assert ex.invalidate_secret("op://x") is True
    assert ex._secret("op://x") == "tok-3"


def test_auth_shaped_error_refreshes_secret_and_retries():
    """A 401 from the bridge invalidates the cached secret and retries once with a fresh one."""
    import urllib.error as _ue
    mints = []
    calls = []

    def fake_auth(ref):
        mints.append(ref)
        return f"tok-{len(mints)}"

    def fake_http(url, body, headers, timeout):
        calls.append(headers["Authorization"])
        if headers["Authorization"] == "Bearer tok-1":
            raise _ue.HTTPError(url, 401, "unauthorized", None, None)
        inner = json.dumps({"candidates": []})
        return json.dumps({"choices": [{"message": {"content": inner}}], "usage": {}})

    import time as _time
    ex = BridgeExtractor(**BX, auth_fn=fake_auth, http_fn=fake_http)
    # rotation case: the primary token was read (and cached) longer ago than the retry window
    mints.append(ex._primary_ref)
    ex._secret_cache[ex._primary_ref] = ("tok-1", _time.time() - ex._secret_retry_s - 1)
    res = ex.extract("sys", "u", "a")
    assert res["provider"] == "codex-bridge"      # healed on primary, no fallback needed
    assert res["candidates"] == []
    assert calls == ["Bearer tok-1", "Bearer tok-2"]
    assert len(mints) == 2


@pytest.mark.parametrize("readable", [True, False], ids=["secret_rejected", "op_read_fails"])
def test_n_captures_against_a_rejecting_bridge_read_each_secret_once(readable):
    """t_8ca13fd0: with a bridge answering 401 on every call, the 401 refresh path re-ran `op read`
    on every capture (GIL profile: 24/996 samples were that fork). N captures must cost one read per
    ref plus at most one rotation re-read, and every capture must still FAIL (never skip)."""
    import urllib.error as _ue
    reads = []

    def fake_auth(ref):
        reads.append(ref)
        return "stale-token" if readable else ""

    def always_401(url, body, headers, timeout):
        raise _ue.HTTPError(url, 401, "unauthorized", None, None)

    ex = BridgeExtractor(**BX, auth_fn=fake_auth, http_fn=always_401)
    results = [ex.extract("sys", "u", "a") for _ in range(10)]
    assert all(r["provider"] == "none" and "401" in r["error"] for r in results)
    per_ref = {ref: reads.count(ref) for ref in set(reads)}
    assert set(per_ref) == {ex._primary_ref, ex._fallback_ref}
    assert max(per_ref.values()) <= (2 if readable else 1), per_ref


# ---------------------------------------------------------------------------
# FLAG-OFF INERTNESS in the drain worker (byte-identical behavior)
# ---------------------------------------------------------------------------

class FakeStore:
    def __init__(self):
        self.rows = []
        self._id = 0
        self.add_calls = 0

    def add(self, messages, kwargs):
        self.add_calls += 1
        idem = (kwargs.get("metadata") or {}).get("capture_idem", "")
        self._id += 1
        self.rows.append({"id": f"m{self._id}", "memory": messages[0]["content"], "capture_idem": idem})
        return 1

    def recall_idem(self, key):
        return sum(1 for r in self.rows if r["capture_idem"] == key)

    def get_written(self, key):
        return [r for r in self.rows if r["capture_idem"] == key]

    def forget(self, mid):
        self.rows = [r for r in self.rows if r["id"] != mid]


def _worker(q, store, router=None):
    return CaptureDrainWorker(
        q, add_fn=store.add, recall_idem_fn=store.recall_idem,
        scrub_fn=lambda facts: scrub.filter_facts(facts),
        forget_fn=store.forget, get_written_fn=store.get_written,
        gate="GATE_V3", write_filters={"user_id": "ace"},
        max_attempts=3, backoff_base_s=1.0, router=router)


def test_drain_router_none_is_inert(tmp_path):
    """router=None (flag OFF): the drain worker completes the turn exactly as today — mem0 add ran,
    row marked done, and NOTHING was staged to disk anywhere."""
    q = CaptureQueue(str(tmp_path / "cq.db"))
    store = FakeStore()
    w = _worker(q, store, router=None)
    k = idem_key("s", 1, "User prefers dark mode.", "ok")
    q.enqueue(k, {"user": "User prefers dark mode.", "assistant": "ok", "session_id": "s"})
    assert w.drain_once() is True
    assert q.counts()["done"] == 1
    assert store.add_calls == 1
    # no staging dir created anywhere under tmp
    staged = list(tmp_path.rglob("*.md"))
    assert staged == []


class SpyRouter:
    def __init__(self):
        self.calls = []
    def route_turn(self, user, assistant, *, turn_id, session, ts=None, profile=None):
        self.calls.append((user, assistant, turn_id, session, profile))
        return {"error": None, "world_facts": [], "prefs_facts": []}


def test_drain_invokes_router_when_wired(tmp_path):
    """router injected (flag ON): the mem0 add still runs unchanged AND the router is invoked once
    with the turn, AFTER the add. mem0 path is untouched by the router."""
    q = CaptureQueue(str(tmp_path / "cq.db"))
    store = FakeStore()
    spy = SpyRouter()
    w = _worker(q, store, router=spy)
    k = idem_key("s", 1, "Alex met Maria who runs a FinOps startup.", "cool")
    q.enqueue(k, {"user": "Alex met Maria who runs a FinOps startup.", "assistant": "cool",
                  "session_id": "sess-x"})
    assert w.drain_once() is True
    assert q.counts()["done"] == 1
    assert store.add_calls == 1               # unchanged mem0 write path still ran
    assert len(spy.calls) == 1                # router invoked once
    assert spy.calls[0][3] == "sess-x"        # session threaded through


def test_drain_threads_stamped_profile_to_router(tmp_path):
    """The enqueue-time profile stamp reaches the router; a legacy row without it passes None."""
    q = CaptureQueue(str(tmp_path / "cq.db"))
    spy = SpyRouter()
    w = _worker(q, FakeStore(), router=spy)
    q.enqueue(idem_key("s", 1, "stamped turn", "ok"),
              {"user": "stamped turn", "assistant": "ok", "session_id": "s", "profile": "coder"})
    q.enqueue(idem_key("s", 2, "legacy turn", "ok"),
              {"user": "legacy turn", "assistant": "ok", "session_id": "s"})
    assert w.drain_once() is True and w.drain_once() is True
    assert sorted(c[4] or "" for c in spy.calls) == ["", "coder"]


class BoomRouter:
    def route_turn(self, *a, **k):
        raise RuntimeError("router blew up")


def test_drain_router_failure_never_fails_the_turn(tmp_path):
    """A router exception must NOT requeue or fail the turn — the mem0 write is already durable."""
    q = CaptureQueue(str(tmp_path / "cq.db"))
    store = FakeStore()
    w = _worker(q, store, router=BoomRouter())
    k = idem_key("s", 1, "some turn", "ok")
    q.enqueue(k, {"user": "some turn", "assistant": "ok", "session_id": "s"})
    assert w.drain_once() is True
    assert q.counts()["done"] == 1            # turn completed despite router failure
    assert store.add_calls == 1


# ---------------------------------------------------------------------------
# Primary cooldown gate (t_4971fd06): a 429 from codex-bridge opens a gate that skips the primary
# until the bridge's own reset window lifts, so captures stop burning a wasted call per pass.
# ---------------------------------------------------------------------------

import io as _io
import urllib.error as _uerr


def _cooldown_429(url, reset_seconds=38270, code="model_cooldown", headers=None):
    body = json.dumps({"error": {"code": code, "message": "All credentials for model gpt-6-astra are "
                       "cooling down via provider codex", "reset_seconds": reset_seconds}}).encode()
    return _uerr.HTTPError(url, 429, "Too Many Requests", headers or {}, _io.BytesIO(body))


class _Cooldown429HTTP(FakeHTTP):
    """Primary answers 429 (CLIProxyAPI model_cooldown body) until `primary_ok` is flipped on."""
    def __init__(self, *, body_reset=38270, headers=None, raw_body=None, **kw):
        super().__init__(**kw)
        self.primary_ok = False
        self.body_reset = body_reset
        self.headers = headers
        self.raw_body = raw_body

    def __call__(self, url, body, headers, timeout):
        if "18812" in url and not self.primary_ok:
            self.calls.append(url)
            if self.raw_body is not None:
                raise _uerr.HTTPError(url, 429, "Too Many Requests", self.headers or {},
                                      _io.BytesIO(self.raw_body))
            raise _cooldown_429(url, self.body_reset, headers=self.headers)
        return super().__call__(url, body, headers, timeout)


@pytest.fixture
def _fresh_cooldowns():
    cr.reset_primary_cooldowns()
    yield
    cr.reset_primary_cooldowns()


def _primary_calls(http):
    return sum(1 for u in http.calls if "18812" in u)


def test_primary_429_opens_gate_and_later_passes_skip_primary(_fresh_cooldowns, caplog):
    http = _Cooldown429HTTP(prefs_cands=[{"content": "x", "class": "preference", "confidence": 0.9}])
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    caplog.set_level("DEBUG", logger=cr.logger.name)
    r1 = ext.extract("preference|ops_state p", "u", "a")
    assert r1["provider"] == "gemini-bridge" and _primary_calls(http) == 1
    for _ in range(5):
        r = ext.extract("preference|ops_state p", "u", "a")
        assert r["provider"] == "gemini-bridge"
        assert r["candidates"] and "cooldown" in r["primary_error"]
    assert _primary_calls(http) == 1, "primary must not be called while its cooldown gate is open"
    # the bridge's reset_seconds (38270) is honored, capped so an early recovery is re-probed
    assert 0 < cr.primary_cooldown_remaining(ext._primary_url) <= cr._COOLDOWN_MAX_S
    # no WARNING-level 'pass failed' line for a known cooldown (errors.log is WARNING+)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_gate_is_shared_across_extractor_instances(_fresh_cooldowns):
    http = _Cooldown429HTTP()
    BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s").extract("p", "u", "a")
    BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s").extract("p", "u", "a")
    assert _primary_calls(http) == 1


def test_primary_is_retried_after_cooldown_lifts(_fresh_cooldowns, monkeypatch):
    http = _Cooldown429HTTP(body_reset=30)
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    t = [1_000_000.0]
    monkeypatch.setattr(cr.time, "time", lambda: t[0])
    assert ext.extract("p", "u", "a")["provider"] == "gemini-bridge"
    assert cr.primary_cooldown_remaining(ext._primary_url) == pytest.approx(30.0)
    t[0] += 29
    assert ext.extract("p", "u", "a")["provider"] == "gemini-bridge"
    assert _primary_calls(http) == 1
    t[0] += 2  # window lifted and codex is back
    http.primary_ok = True
    assert ext.extract("p", "u", "a")["provider"] == "codex-bridge"
    assert _primary_calls(http) == 2
    assert cr.primary_cooldown_remaining(ext._primary_url) == 0.0


def test_non_429_primary_errors_do_not_open_the_gate(_fresh_cooldowns):
    http = FakeHTTP(fail_primary=True)
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    ext.extract("p", "u", "a")
    ext.extract("p", "u", "a")
    assert _primary_calls(http) == 2
    assert cr.primary_cooldown_remaining(ext._primary_url) == 0.0


@pytest.mark.parametrize("headers,raw_body,expected", [
    ({"Retry-After": "120"}, b"", 120.0),            # no body -> Retry-After
    ({}, b"not json", cr._COOLDOWN_DEFAULT_S),        # nothing usable -> short default
])
def test_429_without_reset_seconds_uses_retry_after_then_default(_fresh_cooldowns, monkeypatch,
                                                                 headers, raw_body, expected):
    monkeypatch.setattr(cr.time, "time", lambda: 5_000.0)
    http = _Cooldown429HTTP(headers=headers, raw_body=raw_body)
    ext = BridgeExtractor(**BX, http_fn=http, auth_fn=lambda ref: "s")
    ext.extract("p", "u", "a")
    assert cr.primary_cooldown_remaining(ext._primary_url) == pytest.approx(expected)


def test_default_write_same_target_reentrant_writers_do_not_collide(tmp_path, monkeypatch):
    """Two writers staging the SAME path in one process (e.g. a successor drain thread re-leasing a
    turn whose old owner is still routing) must each get their own temp file. With a PID-based temp
    name the inner writer truncates/renames the outer's in-progress file and the outer publish fails."""
    target = str(tmp_path / "2026-09-28" / "turn.md")
    real_fsync = os.fsync
    fired = []

    def fsync_then_race(fd):
        real_fsync(fd)
        if not fired:
            fired.append(True)
            # a second writer runs to completion while the first is between fsync and replace
            CaptureRouter._default_write(target, "B-content")

    monkeypatch.setattr(cr.os, "fsync", fsync_then_race)
    CaptureRouter._default_write(target, "A-content")   # must not raise

    assert fired
    with open(target, encoding="utf-8-sig") as fh:
        assert fh.read() == "A-content"                 # last publish wins, whole (never truncated)
    assert sorted(os.listdir(os.path.dirname(target))) == ["turn.md"]   # no temp left behind


# ---------------------------------------------------------------------------
# 1Password read budget (t_f32095d5)
# ---------------------------------------------------------------------------

def _counting_exe(path, log, stdout):
    """A fake executable that appends its argv to `log` and prints `stdout`."""
    path.write_text("#!/bin/sh\n"
                    f"echo \"$@\" >> {log}\n"
                    f"echo {stdout}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def op_env(tmp_path, monkeypatch):
    """Isolated fleet root + a fake `op` that counts calls; the process secret cache starts empty."""
    root = tmp_path / "root"
    (root / "scripts").mkdir(parents=True)
    log = tmp_path / "op-calls.log"
    log.write_text("", encoding="utf-8")
    _counting_exe(tmp_path / "op", log, "tok")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("OP_BIN", str(tmp_path / "op"))
    monkeypatch.setattr(cr, "_PROCESS_SECRET_CACHE", {}, raising=False)
    monkeypatch.setattr(cr, "_PROCESS_SECRET_LOCKS", {}, raising=False)
    return root, log


def test_twenty_captures_on_fresh_routers_read_each_secret_once(op_env):
    """Every mem0 provider builds its own router, so 20 captures can run on 20 extractors.
    They must cost at most one 1Password read per ref per TTL, not one per extractor."""
    _root, log = op_env
    cfg = {"mem0_capture_router": {**RK, "enabled": True,
                                   "primary_secret_ref": "op://V/p/secret",
                                   "fallback_secret_ref": "op://V/f/secret"}}
    for _ in range(20):
        ex = build_router_from_config(cfg)._extractor
        ex._http = lambda url, body, headers, timeout: _resp([])
        assert ex.extract("sys", "u", "a")["provider"] == "codex-bridge"
        ex._call(ex._fallback_url, ex._fallback_ref, "m", "sys", "u", "a")
    calls = log.read_text(encoding="utf-8-sig").splitlines()
    assert calls.count("read op://V/p/secret") == 1, calls
    assert calls.count("read op://V/f/secret") == 1, calls


def test_default_reader_goes_through_op_cached_read_when_present(op_env, tmp_path):
    """With the fleet's op-cached-read installed, the router never execs raw `op`."""
    root, op_log = op_env
    cached_log = tmp_path / "cached-calls.log"
    # run with the gateway's own interpreter, so the fake is Python, not sh
    (root / "scripts" / "op-cached-read").write_text(
        "import sys\n"
        f"open({str(cached_log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "print('cached-tok')\n", encoding="utf-8")
    assert BridgeExtractor._op_read("op://V/p/secret") == "cached-tok"
    assert cached_log.read_text(encoding="utf-8-sig").split()[-1] == "op://V/p/secret"
    assert op_log.read_text(encoding="utf-8-sig") == ""


# ---------------------------------------------------------------------------
# A missing required key turns the router off for THAT profile, completely (t_14e4c827 send-back)
# ---------------------------------------------------------------------------
def test_profile_missing_router_key_queues_nothing_on_a_shared_drain(tmp_path, caplog):
    """Two profiles share one capture queue. A has the router enabled but no brain_inbox_dir; B is
    complete. A queues zero rows (so B's drain never routes A's turns with B's router and inbox),
    logs one ERROR naming block and key; B's turn routes and stages as on main."""
    import time
    import capture_pipeline as cp
    from plugins.memory.mem0 import Mem0MemoryProvider

    qpath = str(tmp_path / "shared-cq.db")

    def provider(cfg, router):
        p = Mem0MemoryProvider()
        p._config = cfg
        p._live_capture = lambda: "auto"
        p._capture_pipeline = cp.CapturePipeline(
            capture_on_fn=lambda: True, add_fn=lambda m, kw: 0, recall_idem_fn=lambda k: 1,
            scrub_fn=lambda f: (f, []), forget_fn=lambda mid: None, get_written_fn=lambda k: [],
            write_filters={"user_id": "t"}, queue_path=qpath, router=router)
        return p

    a_block = {**RK, "enabled": True}
    del a_block["brain_inbox_dir"]
    a = provider({"mem0_capture_router": a_block}, router=None)
    http = FakeHTTP(world_cands=[{"content": "gbrain uses PGLite by default",
                                  "class": "world_entity", "confidence": 0.7}])
    b = provider({"mem0_capture_router": {**RK, "enabled": True}},
                 router=make_router(tmp_path / "b", http))
    try:
        with caplog.at_level("ERROR"):
            assert a._build_capture_router() is None
            for i in range(3):
                a.sync_turn(f"profile A user turn {i}", "assistant reply", session_id="sa")
        assert sum(a._capture_pipeline._queue.counts().values()) == 0   # zero rows queued by A
        errs = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errs) == 1 and "mem0_capture_router.brain_inbox_dir is not set" in errs[0], errs

        assert b._capture_router_config_error() is None
        b.sync_turn("profile B user turn", "assistant reply", session_id="sb")
        q = b._capture_pipeline._queue
        deadline = time.time() + 10
        while time.time() < deadline and q.counts().get("done", 0) < 1:
            time.sleep(0.05)
        assert {k: v for k, v in q.counts().items() if v} == {"done": 1}
        staged = list((tmp_path / "b" / "staged").rglob("*.md"))
        assert len(staged) == 1 and "gbrain uses PGLite" in staged[0].read_text(encoding="utf-8-sig")
        assert len(http.calls) == 2                                # B's one turn, two passes
    finally:
        a._capture_pipeline.stop()
        b._capture_pipeline.stop()


def test_router_config_error_names_first_missing_key_only_when_enabled():
    assert cr.router_config_error({}) is None
    assert cr.router_config_error({"mem0_capture_router": {"enabled": False}}) is None
    assert cr.router_config_error({"mem0_capture_router": {**RK, "enabled": True}}) is None
    for key in RK:
        block = {**RK, "enabled": True, key: ""}
        assert cr.router_config_error({"mem0_capture_router": block}).key == f"mem0_capture_router.{key}"


def test_build_router_without_a_model_sends_the_astra_slot(tmp_path):
    """The default was an exact id the door stopped serving, so every primary call failed."""
    ex = build_router_from_config({"mem0_capture_router": {
        "enabled": True, "staging_dir": str(tmp_path / "s"), "staging_mode": True, **RK}})._extractor
    ex._auth = lambda ref: "k"
    sent = []

    def http(url, body, headers, timeout):
        sent.append(json.loads(body)["model"])
        return json.dumps({"choices": [{"message": {"content": '{"candidates": []}'}}]})
    ex._http = http
    ex.extract("prompt", "u", "a")
    assert sent == ["astra"]
