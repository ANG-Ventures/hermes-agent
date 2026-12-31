"""t_64f7789f: the claude-duet provider (claude-pool ``duet_provider.py``, provider
``claude-duet``, :18824) answers ``{"error": {"message", "type", "code"}}`` with its
OWN codes. Both claude-duet fallbacks on record (Studio
state/fallback-unclassified.jsonl, 2026-12-20 04:44:21 and 04:57:36 PST) rendered

    🔄 Model fallback (unclassified error): claude-duet/duet → claude-dtlr/claude-fable-5-2
    · context window 64K→1M — unclassified error (relay sent no headers), 04:44:21

for a 400 whose body named the cause. Every code the provider emits through
``err(...)`` is pinned to one table row (``fallback_events.DUET_ERROR_CODES``),
a code the lane passed through is named from its ``error.type``, and both live
bodies are replayed through the real failover + renderer.
"""

from __future__ import annotations

import datetime as dt
import time
import types

import anthropic  # noqa: F401  (first import outside the home I/O guard, as in the sibling tests)
import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from tests.agent.test_fallback_events_ledger import _home, _rows  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url

UTC = dt.timezone.utc
TS = dt.datetime(2026, 12, 20, 12, 44, 21, tzinfo=UTC).timestamp()   # 04:44:21 PST
DUET = ("claude-duet", "duet")
DTLR = ("claude-dtlr", "claude-fable-5-2")

# claude-pool duet_provider.py at 5b7dec2 (#899): every code the provider writes
# through ``err(code, type, msg)`` and ``BadRequest(code, ...)``, with the
# error.type it writes it under and its status(es). A new provider code is a
# red test here, not an "unclassified" banner. Left out on purpose: the duet
# lane's own refusal / error names the provider passes through as the code
# under duet_refused / duet_error (open-ended: CONNECT_REFUSED, HTTP503,
# UNREACHABLE, TOKEN_FILE, UPSTREAM, ...); those take DUET_TYPE_ROWS.
PROVIDER_DUET_CODES = {
    "KILL_SWITCH": ("duet_refused", (503,)),
    "NO_SLOT": ("duet_refused", (503,)),
    "LEDGER_UNREADABLE": ("duet_refused", (503,)),
    "SEND_UNKNOWN": ("duet_error", (502,)),
    "IN_FLIGHT": ("duet_error", (409,)),
    "FILE_UNAVAILABLE": ("duet_error", (502,)),
    "TIMEOUT": ("duet_timeout", (504,)),
    "stream_unsupported": ("invalid_request_error", (400,)),
    "tools_unsupported": ("invalid_request_error", (400,)),
    "vision_unsupported": ("invalid_request_error", (400,)),
    "model_not_found": ("invalid_request_error", (400, 404)),
    "not_found": ("invalid_request_error", (404,)),
    "invalid_request_error": ("invalid_request_error", (400, 415)),
    "context_length_exceeded": ("invalid_request_error", (400,)),
    "host_not_allowed": ("invalid_request_error", (403,)),
    "unauthorized": ("authentication_error", (401,)),
    "INTERNAL": ("server_error", (500,)),
}
PROVIDER_TYPES = {"duet_refused", "duet_error", "duet_timeout", "invalid_request_error",
                  "authentication_error", "server_error"}

# The two live bodies (Studio state/fallback-unclassified.jsonl, sessions
# 20261220_044416_fb4e03 and 20261220_045733_6cca4f).
STREAM_BODY = {"error": {
    "message": "Streaming is not supported by claude-duet (a Duet task answers in minutes); "
               "send stream=false",
    "type": "invalid_request_error", "code": "stream_unsupported"}}
TOOLS_BODY = {"error": {
    "message": "claude-duet cannot run the caller's tools (Duet runs its own agent loop); "
               "send the request without tools",
    "type": "invalid_request_error", "code": "tools_unsupported"}}
STREAM_EXPECTED = (
    "🔄 Model fallback (Duet cannot stream): claude-duet/duet → claude-dtlr/claude-fable-5-2 — "
    "claude-duet cannot serve this request's stream mode (ours, not Anthropic), 04:44:21")
TOOLS_EXPECTED = (
    "🔄 Model fallback (Duet refuses tools): claude-duet/duet → claude-dtlr/claude-fable-5-2 — "
    "claude-duet cannot run the caller's tools, Duet runs its own agent loop "
    "(ours, not Anthropic), 04:44:21")


def _pst(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()


def _err(code, typ, status, message=None):
    from tests.agent.test_fallback_rider_truth import _Err

    return _Err({"error": {"message": message or code, "type": typ, "code": code}}, status, {})


def _duet_failover(monkeypatch, err, reason):
    import agent.auxiliary_client as ac
    from agent.chat_completion_helpers import try_activate_fallback
    from tests.agent.test_fallback_events_ledger import _patch_resolver
    from tests.agent.test_route_change_sink_e2e import _fake_agent

    _patch_resolver(monkeypatch)
    monkeypatch.setattr(fbe, "time", types.SimpleNamespace(
        time=lambda: TS, monotonic=time.monotonic, strftime=time.strftime))
    base = "http://127.0.0.1:18824/v1"
    ac.set_runtime_main(DUET[0], DUET[1], base_url=base, api_key="primary-key",
                        api_mode="chat_completions")
    a = _fake_agent(model=DUET[1], provider=DUET[0], base_url=base, api_mode="chat_completions")
    a._fallback_chain = [{"provider": DTLR[0], "model": DTLR[1]}]
    a.fallback_model = list(a._fallback_chain)
    a.session_id = "20261220_044416_fb4e03"
    a._current_turn_id = f"{a.session_id}:{a.session_id}:t1"
    fbe.stash_api_error(a, err, err.status_code)
    assert try_activate_fallback(a, reason=reason) is True
    return a


def _notice(_home, monkeypatch, err, reason=None):
    from agent.error_classifier import FailoverReason

    _pst(monkeypatch)
    try:
        _duet_failover(monkeypatch, err, reason or FailoverReason.format_error)
        row = _rows(_home)[0]
        # Checked by the caller after the notice text, so a red names the text.
        row["_dead_lettered"] = (_home / "state" / "fallback-unclassified.jsonl").exists()
        return row
    finally:
        monkeypatch.undo()
        time.tzset()


# ── the table covers every provider code ───────────────────────────────────

def test_every_provider_code_has_a_row():
    missing = sorted(set(PROVIDER_DUET_CODES) - set(fbe.DUET_ERROR_CODES))
    assert not missing, f"duet provider codes with no table row: {missing}"
    extra = sorted(set(fbe.DUET_ERROR_CODES) - set(PROVIDER_DUET_CODES))
    assert not extra, f"table rows the provider does not emit: {extra}"
    for code, (typ, _st) in PROVIDER_DUET_CODES.items():
        assert fbe.DUET_ERROR_CODES[code].error_type == typ, code
    assert set(fbe.DUET_TYPE_ROWS) == PROVIDER_TYPES


# getattr: the module collects (and the contract test above goes red) on a tree
# without the table, instead of one collection error.
ALL_ROWS = [(f"code:{c}", r) for c, r in getattr(fbe, "DUET_ERROR_CODES", {}).items()] + \
           [(f"type:{t}", r) for t, r in getattr(fbe, "DUET_TYPE_ROWS", {}).items()] or \
           [("table-missing", None)]


@pytest.mark.parametrize("name,row", ALL_ROWS, ids=[n for n, _ in ALL_ROWS])
def test_row_shape(name, row):
    assert row.trigger_class in fbe.TRIGGER_CLASSES and row.trigger_class != "unclassified"
    assert 2 <= len(row.head.split()) <= 3, row.head
    assert fp.normalize_hop(row.hop) in fp.HOPS, row.hop
    assert "unclassified" not in row.cause


@pytest.mark.parametrize("name,row", ALL_ROWS, ids=[n for n, _ in ALL_ROWS])
def test_rider_says_whose_leg_and_whether_sent(name, row):
    if row.error_type == "duet_refused":
        # Our provider (or our lane) wrote the refusal; nothing went to Duet.
        assert "(ours, not Anthropic)" in row.cause and "nothing sent" in row.cause
    elif row.error_type in ("duet_error", "duet_timeout", "server_error"):
        assert "not sent again" in row.cause and "nothing sent" not in row.cause
    else:
        assert "(ours, not Anthropic)" in row.cause


def test_class_per_family():
    """D-4: what each family arms (see fallback_policy STICKY_CLASSES)."""
    by_type = {}
    for row in fbe.DUET_ERROR_CODES.values():
        by_type.setdefault(row.error_type, set()).add(row.trigger_class)
    assert by_type["duet_refused"] == {"pool_pressure"}
    assert by_type["duet_error"] == {"conn"} and by_type["duet_timeout"] == {"conn"}
    assert by_type["authentication_error"] == {"auth"}
    assert fbe.DUET_ERROR_CODES["stream_unsupported"].trigger_class == "lane_incapable"
    assert fbe.DUET_ERROR_CODES["tools_unsupported"].trigger_class == "lane_incapable"
    assert fbe.DUET_ERROR_CODES["context_length_exceeded"].trigger_class == "payload_too_large"
    assert fbe.DUET_TYPE_ROWS["duet_refused"].trigger_class == "pool_pressure"
    assert fbe.DUET_TYPE_ROWS["duet_error"].trigger_class == "conn"


# ── classification ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("code", sorted(PROVIDER_DUET_CODES))
def test_classify_trigger_uses_the_table_class(code):
    typ, statuses = PROVIDER_DUET_CODES[code]
    body = {"error": {"message": code, "type": typ, "code": code}}
    for status in statuses:
        for b in (body, body["error"]):   # the OpenAI SDK hands over the inner object
            got = fbe.classify_trigger(text=f"Error code: {status} - {body}", http_status=status,
                                       headers={}, body=b, provider="claude-duet")
            assert got == (fbe.DUET_ERROR_CODES[code].trigger_class, "relay_code"), (code, status)


def test_duet_types_are_ours_on_any_provider_label():
    body = {"error": {"message": "x", "type": "duet_refused", "code": "NO_SLOT"}}
    assert fbe.duet_error(body) == ("NO_SLOT", "duet_refused")
    assert fbe.classify_trigger(text="x", http_status=503, headers={}, body=body) == (
        "pool_pressure", "relay_code")


def test_generic_types_on_another_lane_are_not_duets():
    # Negative control: another lane's invalid_request_error / model_not_found keeps its path.
    body = {"error": {"message": "nope", "type": "invalid_request_error", "code": "model_not_found"}}
    assert fbe.duet_error(body, "openrouter") is None
    assert fbe.duet_error(body) is None
    assert fbe.classify_trigger(text="HTTP 404: nope", http_status=404, headers={}, body=body,
                                provider="openrouter")[0] != "lane_incapable"
    assert fbe.duet_error({"error": "pool at capacity"}, "claude-duet") is None
    assert fbe.duet_error(None, "claude-duet") is None


def test_context_length_is_not_the_bridges():
    body = {"error": {"message": "too big", "type": "invalid_request_error",
                      "code": "context_length_exceeded"}}
    assert fbe.classify_trigger(text="x", http_status=400, headers={}, body=body,
                                provider="claude-duet") == ("payload_too_large", "relay_code")


@pytest.mark.parametrize("typ,name,cls", [
    ("duet_refused", "CONNECT_REFUSED", "pool_pressure"),
    ("duet_refused", "HTTP503", "pool_pressure"),
    ("duet_error", "UNREACHABLE", "conn"),
    ("duet_error", "TIMEOUT", "conn"),         # a lane name equal to a fixed code of another type
    ("duet_error", "UPSTREAM", "conn"),
])
def test_pass_through_lane_names_class_by_type(typ, name, cls):
    body = {"error": {"message": name, "type": typ, "code": name}}
    assert fbe.duet_code_entry(name, typ) is fbe.DUET_TYPE_ROWS[typ]
    assert fbe.classify_trigger(text="x", http_status=503, headers={}, body=body) == (
        cls, "relay_code")


# ── the live 04:44 / 04:57 rows, end to end ────────────────────────────────

def test_live_0444_stream_body_renders_the_target_banner(_home, monkeypatch):
    from tests.agent.test_fallback_rider_truth import _Err

    row = _notice(_home, monkeypatch, _Err(STREAM_BODY, 400, {}))
    print(row["notice_text"])
    assert row["notice_text"] == STREAM_EXPECTED, row["notice_text"]
    assert not row["_dead_lettered"]
    assert (row["trigger_class"], row["class_source"]) == ("lane_incapable", "relay_code")
    assert row["hop"] == "relay"


def test_live_0457_tools_body_renders_the_target_banner(_home, monkeypatch):
    from tests.agent.test_fallback_rider_truth import _Err

    row = _notice(_home, monkeypatch, _Err(TOOLS_BODY, 400, {}))
    print(row["notice_text"])
    assert row["notice_text"] == TOOLS_EXPECTED, row["notice_text"]
    assert not row["_dead_lettered"]
    assert (row["trigger_class"], row["class_source"]) == ("lane_incapable", "relay_code")


def test_live_body_as_the_openai_sdk_hands_it_over(_home, monkeypatch):
    from tests.agent.test_fallback_rider_truth import _Err

    row = _notice(_home, monkeypatch, _Err(TOOLS_BODY["error"], 400, {}))
    assert row["notice_text"] == TOOLS_EXPECTED, row["notice_text"]
    assert not row["_dead_lettered"]


@pytest.mark.parametrize("code,typ,status,head,rider", [
    ("NO_SLOT", "duet_refused", 503, "Duet slots full",
     "every claude-duet turn slot busy at our provider (ours, not Anthropic), nothing sent"),
    ("KILL_SWITCH", "duet_refused", 503, "Duet switched off",
     "claude-duet switched off at our provider (ours, not Anthropic), nothing sent"),
    ("CONNECT_REFUSED", "duet_refused", 503, "Duet send refused",
     "duet lane refused the send (CONNECT_REFUSED) (ours, not Anthropic), nothing sent"),
    ("SEND_UNKNOWN", "duet_error", 502, "Duet send unknown",
     "an earlier copy of this Duet task hit a lane error, the task may have been sent, "
     "not sent again"),
    ("UNREACHABLE", "duet_error", 502, "Duet send failed",
     "duet lane error UNREACHABLE, the task may have been sent, not sent again"),
    ("TIMEOUT", "duet_timeout", 504, "Duet timed out",
     "Duet did not finish within our provider's wait, the task keeps running, not sent again"),
    ("vision_unsupported", "invalid_request_error", 400, "Duet takes text",
     "claude-duet takes text only, not images (ours, not Anthropic)"),
    ("unauthorized", "authentication_error", 401, "Duet auth failed",
     "our claude-duet provider refused the harness's key (ours, not Anthropic), nothing sent"),
    ("INTERNAL", "server_error", 500, "Duet provider failed",
     "our claude-duet provider failed mid-turn (ours, not Anthropic), the task may have been "
     "sent, not sent again"),
])
def test_each_family_renders_named_head_and_rider(_home, monkeypatch, code, typ, status,
                                                  head, rider):
    from agent.error_classifier import FailoverReason

    row = _notice(_home, monkeypatch, _err(code, typ, status), FailoverReason.server_error)
    text = row["notice_text"]
    print(text)
    assert text == (f"🔄 Model fallback ({head}): claude-duet/duet → "
                    f"claude-dtlr/claude-fable-5-2 — {rider}, 04:44:21"), text
    assert "unclassified" not in text and "hop unknown" not in text
    assert not row["_dead_lettered"]


def test_pass_through_lane_name_is_sanitized_in_the_notice(_home, monkeypatch):
    """Prism d5e2d58e830d: a lane name the provider passed through reaches chat
    as identifier characters only (no line break, mention or markup)."""
    from agent.error_classifier import FailoverReason

    row = _notice(_home, monkeypatch, _err("EVIL\n@everyone **x**", "duet_error", 502),
                  FailoverReason.server_error)
    text = row["notice_text"]
    assert "\n" not in text and "@" not in text and "*" not in text, text
    assert "duet lane error EVILeveryonex, the task may have been sent" in text, text
    assert fp._duet_name("") == "unnamed" and len(fp._duet_name("A" * 200)) == 48


def test_duet_size_rejection_compacts_never_fails_over():
    """Prism b4720a179391: the compact-or-fail-over decision is the error
    classifier's, and it sends the provider's context_length_exceeded 400 to
    compression with no fallback; the table class only names the notice."""
    from agent.error_classifier import FailoverReason, classify_api_error
    from tests.agent.test_fallback_rider_truth import _Err

    body = {"error": {"message": "This model's maximum context length is 62901 bytes per turn "
                                 "(one Duet message); the request is 70000 bytes. Shorten the "
                                 "conversation.",
                      "type": "invalid_request_error", "code": "context_length_exceeded"}}
    for b in (body, body["error"]):
        v = classify_api_error(_Err(b, 400, {}), provider="claude-duet", model="duet")
        assert v.reason == FailoverReason.context_overflow, v
        assert v.should_compress is True and v.should_fallback is False, v


# ── what each family arms (D-4) ────────────────────────────────────────────

from tests.agent.test_fallback_policy import (  # noqa: E402,F401  (wired is a fixture)
    _activate, _restore, _rows as _policy_rows, _state, _wired_agent, wired,
)


def _duet_agent():
    a = _wired_agent(provider=DUET[0], model=DUET[1])
    a._fallback_chain = [{"provider": DTLR[0], "model": DTLR[1]}]
    a.fallback_model = list(a._fallback_chain)
    return a


def _fail_duet(a, code, typ, status):
    from agent.error_classifier import FailoverReason

    fbe.stash_api_error(a, _err(code, typ, status), status)
    return _activate(a, reason=FailoverReason.server_error)


def test_no_slot_arms_a_short_cooldown_then_retries_duet(wired):
    from tests.agent.test_fallback_policy import _age_episode

    home, _ = wired
    a = _duet_agent()
    assert _fail_duet(a, "NO_SLOT", "duet_refused", 503) is True
    assert (a.provider, a.model) == DTLR
    st = _state(a)
    assert st is not None and st.active and st.cls == "pool_pressure"
    assert st.until_epoch - time.time() <= fp.compute_cooldown_s("pool_pressure", 0) * 1.11
    # Prism 448edb70f400: inside the cooldown the session stays on the fallback.
    assert st.until_epoch > time.time()
    assert _restore(a) is False and (a.provider, a.model) == DTLR
    _age_episode(a, until_ago=1.0, fallback_idle=60)     # fallback still warm
    assert _restore(a) is True
    assert (a.provider, a.model) == DUET
    [rec] = _policy_rows(home, "recovery")
    assert rec["return_branch"] == fp.DUET_COOLDOWN_BRANCH
    assert "Duet refusal cooldown passed" in rec["notice_text"]


def test_lane_error_returns_on_the_transient_branch(wired):
    from tests.agent.test_fallback_policy import _age_episode

    a = _duet_agent()
    assert _fail_duet(a, "TIMEOUT", "duet_timeout", 504) is True
    st = _state(a)
    assert st is not None and st.active and st.cls == "conn"
    _age_episode(a, until_ago=1.0, fallback_idle=60)
    assert _restore(a) is True
    assert (a.provider, a.model) == DUET


def test_request_shape_400_arms_nothing(wired):
    a = _duet_agent()
    assert _fail_duet(a, "tools_unsupported", "invalid_request_error", 400) is True
    assert (a.provider, a.model) == DTLR
    st = _state(a)
    assert st is None or not st.active


def test_duet_cooldown_branch_needs_the_duet_primary():
    now = time.time()
    for prov, cls, want in (("claude-duet", "pool_pressure", True),
                            ("claude-duet", "quota_model", False),
                            ("openrouter", "pool_pressure", False)):
        st = fp.StickyState()
        st.active, st.cls, st.primary_provider = True, cls, prov
        st.until_epoch = now - 1
        st.last_fallback_call_epoch = now - 60
        d = fp.restore_allowed(st, now, primary_provider=prov)
        assert (d.branch == fp.DUET_COOLDOWN_BRANCH) is want, (prov, cls, d)
        st.until_epoch = now + 60       # cooldown not yet passed: never returns
        assert fp.restore_allowed(st, now, primary_provider=prov).allowed is False
