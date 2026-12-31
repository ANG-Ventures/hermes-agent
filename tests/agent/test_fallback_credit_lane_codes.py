"""t_4c447d32: the credit-lane relay (claude-pool ``credit_lane_relay.py``, face
claude-elr, :18821) answers in the Anthropic error shape with its OWN
``error.type`` values. On 2026-11-18 21:28 three sessions got

    🔄 Model fallback (provider error): claude-elr/claude-fable-5-2 → claude-dtlr/claude-fable-5-2
    — unclassified error (hop unknown, relay sent no seat), 21:28:36

for a 502 whose body stated the cause and the seat (dead-letter err_hash
0252b0fcf1). Every code the relay emits through ``_err(...)`` is pinned to one
table row (``fallback_events.CREDIT_LANE_ERROR_CODES``), and the live body is
replayed through the real failover + renderer.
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

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

UTC = dt.timezone.utc
TS = dt.datetime(2026, 11, 19, 5, 28, 36, tzinfo=UTC).timestamp()   # 21:28:36 PST

# claude-pool credit_lane_relay.py / credit_lane.body_refusal at 5fed23d0d5:
# every ``error.type`` the relay writes through ``_err(...)`` that is its own
# (not a generic HTTP name). Pinned here so a new relay code is a red test,
# not an "unclassified" banner. credit_upstream_write_failed: claude-pool#470.
RELAY_CREDIT_CODES = {
    "credit_upstream_read_failed": 502, "credit_upstream_write_failed": 502,
    "credit_generation_changed": 502,
    "credit_org_mismatch": 502, "credit_lane_exhausted": 503, "credit_lane_off": 503,
    "credit_lane_cc_body": 400, "credit_lane_fable_off": 400,
}

# claude-pool openai_credit_relay.py / gemini_credit_relay.py (door source
# 102132b3608a): every code the provider credit relays write through
# ``self.error(...)`` and gemini's ``'credit_' + lane.reason()``. They answer
# ``{"error": {"code": c, "type": c, "message": c}}``. credit_org_mismatch and
# credit_lane_off are shared with the list above. Left out on purpose:
# credit_upstream_refused, the vendor's own per-request refusal passed through
# with its status; it is classed from the status, not from a lane state.
PROVIDER_RELAY_CREDIT_CODES = {
    "credit_lane_unavailable": 503, "credit_exhausted": 503,
    "credit_unknown_credit_state": 503, "credit_billing_posture_unsafe": 503,
    "credit_quarantined": 503, "credit_off": 503,
    "credit_credential_unavailable": 503, "credit_config_invalid": 503,
    "credit_rate_limited": 429, "credit_caller_unauthorized": 401,
    "credit_route_invalid": 404, "credit_payload_invalid": 400,
    "credit_model_denied": 400, "credit_stream_invalid": 502,
    "credit_upstream_interrupted": 502,
}
ALL_CREDIT_CODES = {**RELAY_CREDIT_CODES, **PROVIDER_RELAY_CREDIT_CODES}

LIVE_BODY = {"type": "error", "error": {
    "type": "credit_upstream_read_failed",
    "message": "upstream read failed after send on sub-vps-12 (TimeoutError); not retried"}}
EXPECTED = ("🔄 Model fallback (seat timed out): claude-elr/claude-fable-5-2 → "
            "claude-dtlr/claude-fable-5-2 — no answer from Anthropic through "
            "sub-vps-12 (TimeoutError), request was sent, not re-sent, 21:28:36")

# claude-pool#470: the upload from the Studio to the seat's box did not finish.
WRITE_BODY = {"type": "error", "error": {
    "type": "credit_upstream_write_failed",
    "message": ("request upload failed on sub-vps-12 (TimeoutError) after 120 s of a 120 s "
                "limit with 1.7 MB to send; request not fully sent, not retried")}}
WRITE_EXPECTED = ("🔄 Model fallback (upload timed out): claude-elr/claude-fable-5-2 → "
                  "claude-dtlr/claude-fable-5-2 — our upload to sub-vps-12 did not finish "
                  "in 120 s (1.7 MB, Studio to box link; ours, not Anthropic), not re-sent, "
                  "21:28:36")


def _pst(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()


def _elr_failover(monkeypatch, err, reason):
    import agent.auxiliary_client as ac
    from agent.chat_completion_helpers import try_activate_fallback
    from tests.agent.test_fallback_events_ledger import _patch_resolver
    from tests.agent.test_route_change_sink_e2e import _fake_agent

    _patch_resolver(monkeypatch)
    monkeypatch.setattr(fbe, "time", types.SimpleNamespace(
        time=lambda: TS, monotonic=time.monotonic, strftime=time.strftime))
    base = "http://127.0.0.1:18821/elr"
    ac.set_runtime_main("claude-elr", "claude-fable-5-2", base_url=base,
                        api_key="primary-key", api_mode="anthropic_messages")
    a = _fake_agent(model="claude-fable-5-2", provider="claude-elr", base_url=base,
                    api_mode="anthropic_messages")
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-fable-5-2"}]
    a.fallback_model = list(a._fallback_chain)
    a.session_id = "20261111_222101_a4b76071"
    a._current_turn_id = f"{a.session_id}:{a.session_id}:t1"
    fbe.stash_api_error(a, err, err.status_code)
    assert try_activate_fallback(a, reason=reason) is True
    return a


def _credit_err(code, status, message=None, headers=None):
    from tests.agent.test_fallback_rider_truth import _Err

    body = {"type": "error", "error": {"type": code, "message": message or code}}
    return _Err(body, status, headers or {})


# ── the table covers every relay code ──────────────────────────────────────

def test_every_relay_credit_code_has_a_row():
    missing = sorted(set(ALL_CREDIT_CODES) - set(fbe.CREDIT_LANE_ERROR_CODES))
    assert not missing, f"credit-lane relay codes with no table row: {missing}"
    extra = sorted(set(fbe.CREDIT_LANE_ERROR_CODES) - set(ALL_CREDIT_CODES))
    assert not extra, f"table rows the relay does not emit: {extra}"


@pytest.mark.parametrize("code", sorted(ALL_CREDIT_CODES))
def test_row_shape(code):
    row = fbe.CREDIT_LANE_ERROR_CODES[code]
    assert row.trigger_class in fbe.TRIGGER_CLASSES and row.trigger_class != "unclassified"
    assert 2 <= len(row.head.split()) <= 3, row.head
    assert fp.normalize_hop(row.hop) in fp.HOPS, row.hop


@pytest.mark.parametrize("code,status", sorted(ALL_CREDIT_CODES.items()))
def test_classify_trigger_uses_the_table_class(code, status):
    # t_0acbfa66: a dry claude-elr answered 503 credit_lane_exhausted, which
    # classed "unclassified", so the sticky fallback never armed and every turn
    # paid two 503s on the dry lane first. The relay's own code names the class.
    body = {"type": "error", "error": {"type": code, "message": code}}
    got = fbe.classify_trigger(text=f"HTTP {status}: {body}", http_status=status,
                               headers={}, body=body)
    assert got == (fbe.CREDIT_LANE_ERROR_CODES[code].trigger_class, "relay_code")


# The live 503 (Studio agent.log 2026-12-14 18:50:25, session 9ac8ba46).
DRY_BODY = {"type": "error", "error": {
    "type": "credit_lane_exhausted", "message": "no eligible credit key (no_key); tried []"}}


def test_live_dry_lane_503_classes_quota_model():
    got = fbe.classify_trigger(text=f"Error code: 503 - {DRY_BODY}", http_status=503,
                               headers={}, body=DRY_BODY)
    assert got == ("quota_model", "relay_code")
    # The SDK may hand over only the inner error object.
    assert fbe.classify_trigger(text="x", http_status=503, headers={},
                                body=DRY_BODY["error"]) == ("quota_model", "relay_code")


# The live 503 (Studio state/fallback-unclassified.jsonl 2026-12-20 14:27:01,
# session 9ac8ba46, err_hash 27a01a12c5): the OpenAI-shaped body, no top-level type.
OPENAI_DRY_BODY = {"error": {"code": "credit_lane_unavailable",
                             "type": "credit_lane_unavailable",
                             "message": "credit_lane_unavailable"}}


def test_live_openai_elr_dry_503_classes_quota_model():
    got = fbe.classify_trigger(text=f"Error code: 503 - {OPENAI_DRY_BODY}", http_status=503,
                               headers={}, body=OPENAI_DRY_BODY)
    assert got == ("quota_model", "relay_code")
    assert fbe.credit_lane_code(OPENAI_DRY_BODY) == "credit_lane_unavailable"


def test_live_openai_elr_dry_503_renders_no_credit_key(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _pst(monkeypatch)
    try:
        _elr_failover(monkeypatch, _Err(OPENAI_DRY_BODY, 503, {}), FailoverReason.overloaded)
        text = _rows(_home)[0]["notice_text"]
        assert text == ("🔄 Model fallback (no credit key): claude-elr/claude-fable-5-2 → "
                        "claude-dtlr/claude-fable-5-2 — no usable credit key at the relay "
                        "(out of credit, balance unread or reserved), 21:28:36"), text
        assert "unclassified" not in text
        assert not (_home / "state" / "fallback-unclassified.jsonl").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_503_without_a_credit_code_classes_as_before():
    body = {"type": "error", "error": {"type": "api_error",
                                       "message": "no eligible credit key (no_key); tried []"}}
    got = fbe.classify_trigger(text=f"Error code: 503 - {body}", http_status=503,
                               headers={}, body=body)
    assert got == ("unclassified", "text")


def test_unknown_error_type_is_not_a_credit_code():
    body = {"type": "error", "error": {"type": "api_error", "message": "Internal server error"}}
    assert fbe.credit_lane_code(body) is None
    assert fbe.credit_lane_code({"error": "pool at capacity"}) is None
    assert fbe.credit_lane_code(None, "garbage") is None
    # A credit_* string in the text alone is not the relay's answer.
    assert fbe.credit_lane_code(None, '{"type": "credit_lane_off"}') is None


def test_seat_and_exception_read_from_the_message():
    assert fbe.credit_lane_seat(LIVE_BODY) == "sub-vps-12"
    assert fbe.credit_lane_exc(LIVE_BODY) == "TimeoutError"
    org = {"error": {"type": "credit_org_mismatch",
                     "message": "response org did not match the ledger org for local"}}
    assert fbe.credit_lane_seat(org) == "local"
    bare = {"error": {"type": "credit_upstream_read_failed",
                      "message": "credit_upstream_read_failed"}}
    assert fbe.credit_lane_seat(bare) is None and fbe.credit_lane_exc(bare) is None
    assert fbe.credit_lane_upload(WRITE_BODY) == ("120", "1.7")
    assert fbe.credit_lane_upload(bare) == (None, None)


# ── the live 21:28:36 row, end to end ──────────────────────────────────────

def test_live_dead_letter_body_renders_the_target_banner(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _pst(monkeypatch)
    try:
        _elr_failover(monkeypatch, _Err(LIVE_BODY, 502, {}), FailoverReason.server_error)
        row = _rows(_home)[0]
        text = row["notice_text"]
        print(text)
        assert text == EXPECTED, text
        assert "unclassified" not in text and "hop unknown" not in text
        assert (row["trigger_class"], row["class_source"]) == ("conn", "relay_code")
        assert not (_home / "state" / "fallback-unclassified.jsonl").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_upload_failed_body_renders_the_target_banner(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _pst(monkeypatch)
    try:
        _elr_failover(monkeypatch, _Err(WRITE_BODY, 502, {}), FailoverReason.server_error)
        row = _rows(_home)[0]
        text = row["notice_text"]
        print(text)
        assert text == WRITE_EXPECTED, text
        assert "ours, not Anthropic" in text
        assert row["hop"] == "relay→bridge"   # the relay-to-box leg, not proxy→anthropic
        assert not (_home / "state" / "fallback-unclassified.jsonl").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("code,status,message,head,rider", [
    ("credit_upstream_read_failed", 502,
     "upstream read failed after send on sub-vps-3 (ConnectionResetError); not retried",
     "seat read failed",
     "no answer from Anthropic through sub-vps-3 (ConnectionResetError), request was sent, "
     "not re-sent"),
    ("credit_upstream_write_failed", 502,
     "request upload failed on sub-vps-4 (ConnectionResetError) after 3 s of a 120 s limit; "
     "request not fully sent, not retried",
     "upload failed",
     "our upload to sub-vps-4 did not finish, failed after 3 s of 120 s (Studio to box link; "
     "ours, not Anthropic), not re-sent"),
    ("credit_upstream_write_failed", 502,
     "request upload failed on sub-vps-4 (TimeoutError) with 0.5 MB to send; not retried",
     "upload timed out",
     "our upload to sub-vps-4 did not finish (0.5 MB, Studio to box link; ours, not "
     "Anthropic), not re-sent"),
    ("credit_upstream_write_failed", 502, None, "upload failed",
     "our upload to the seat's box did not finish (Studio to box link; ours, not "
     "Anthropic), not re-sent"),
    ("credit_upstream_read_failed", 502, None, "seat read failed",
     "relay could not read Anthropic's answer (relay sent no seat), not re-sent"),
    ("credit_generation_changed", 502, None, "credit key changed",
     "credit key changed mid-request at the relay (ours, not Anthropic), not re-sent"),
    ("credit_org_mismatch", 502, "response org did not match the ledger org for sub-vps-7",
     "credit org mismatch",
     "answer came from the wrong org on sub-vps-7 (ours, not Anthropic), key quarantined"),
    ("credit_lane_exhausted", 503, "no eligible credit key (exhausted); tried ['sub-vps-1:exhausted']",
     "no credit key", "no eligible credit key at the relay (exhausted)"),
    ("credit_lane_off", 503, "credit lane disabled (credit-lane.json enabled:false)",
     "credits switched off", "credit lane disabled at the relay (credit-lane.json)"),
    ("credit_lane_cc_body", 400, None, "credits refused request",
     "credit lane does not serve Claude Code requests (ours, not Anthropic)"),
    ("credit_lane_fable_off", 400, None, "Fable disabled",
     "credit lane has Fable switched off (ours, not Anthropic)"),
])
def test_each_code_renders_named_head_and_rider(_home, monkeypatch, code, status, message,
                                                head, rider):
    from agent.error_classifier import FailoverReason

    _pst(monkeypatch)
    try:
        _elr_failover(monkeypatch, _credit_err(code, status, message),
                      FailoverReason.server_error)
        text = _rows(_home)[0]["notice_text"]
        assert text == (f"🔄 Model fallback ({head}): claude-elr/claude-fable-5-2 → "
                        f"claude-dtlr/claude-fable-5-2 — {rider}, 21:28:36"), text
        assert "unclassified" not in text and "hop unknown" not in text
        assert not (_home / "state" / "fallback-unclassified.jsonl").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_seat_names_off_hides_the_seat():
    row = {"trigger_class": "conn", "class_source": "relay_code", "from_provider": "claude-elr",
           "credit_code": "credit_upstream_read_failed", "seat": "sub-vps-12",
           "credit_exc": "TimeoutError", "hop": "relay", "http_status": 502, "ts": TS}
    text = fp.format_cause_rider(row, seat_names=False, tz=UTC)
    assert text == ("no answer from Anthropic through a sub (TimeoutError), "
                    "request was sent, not re-sent, 05:28:36"), text


def test_pool_relay_string_error_is_untouched():
    # Negative control: the pool relay's {"error": "<string>"} shape keeps its own path.
    body = {"error": "upstream attempt timed out"}
    assert fbe.credit_lane_code(body) is None
    assert fbe.relay_synthetic_error(body) == "upstream attempt timed out"


# ── t_2ff17f3d: Anthropic's credit-balance refusal, passed through in-stream ──
# Dead-letter err_hash 983ab2574f (13 banners 11-19 07:20..11-20 07:20): the
# credit-lane relay had already answered HTTP 200 and relayed Anthropic's own
# error event. The runtime classified it billing ("credit exhausted"), the
# ledger row unclassified, so the banner read "credit exhausted ... unclassified
# error on credit:sub-vps-13 (hop unknown)". One error, one cause.
CREDIT_BALANCE_BODY = {"type": "error", "error": {
    "details": None, "type": "invalid_request_error",
    "message": ("Your credit balance is too low to access the Anthropic API. Please go to "
                "Plans & Billing to upgrade or purchase credits.")},
    "request_id": "req_011ChEuD3eFkSKHmStLpcuDY"}
CREDIT_BALANCE_EXPECTED = (
    "🔄 Model fallback (credit or quota exhausted): claude-elr/claude-fable-5-2 → "
    "claude-dtlr/claude-fable-5-2 — out of credits (Anthropic in-stream error) via "
    "credit:sub-vps-13 proxy, 21:28:36")


def test_in_stream_credit_balance_refusal_label_and_detail_agree(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _pst(monkeypatch)
    try:
        err = _Err(CREDIT_BALANCE_BODY, 200, {"x-pool-served-by": "credit:sub-vps-13"})
        _elr_failover(monkeypatch, err, FailoverReason.billing)
        row = _rows(_home)[0]
        text = row["notice_text"]
        print(text)
        assert text == CREDIT_BALANCE_EXPECTED, text
        assert "unclassified" not in text and "hop unknown" not in text
        assert row["hop"] == "proxy→anthropic"
        # Labels only: the policy class is what it was before (no sticky/quota change).
        assert row["trigger_class"] == "unclassified"
        assert not (_home / "state" / "fallback-unclassified.jsonl").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_http_400_credit_refusal_with_req_id_keeps_hop_empty(_home, monkeypatch):
    # Prism 97aa866b62d0: a req_ id says who answered, not the route. A direct
    # API-key call refused with HTTP 400 must not be attributed to a proxy.
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _pst(monkeypatch)
    try:
        err = _Err(CREDIT_BALANCE_BODY, 400, {})
        _elr_failover(monkeypatch, err, FailoverReason.billing)
        row = _rows(_home)[0]
        assert not row.get("hop"), row.get("hop")
    finally:
        monkeypatch.undo()
        time.tzset()


def test_credit_balance_message_is_one_cause_class():
    # Label (FailoverReason.billing) and detail must name the same cause class for the recorded shape.
    from agent.chat_completion_helpers import _fallback_reason_label
    from agent.error_classifier import FailoverReason

    row = {"trigger_class": "unclassified", "class_source": "text", "from_provider": "claude-elr",
           "seat": "credit:sub-vps-13", "hop": "proxy→anthropic", "http_status": 200, "ts": TS,
           "err_head": CREDIT_BALANCE_BODY["error"]["message"]}
    detail = fp.format_cause_rider(row, tz=UTC)
    assert detail.startswith(fp.CREDITS_CAUSE), detail
    assert "credit" in _fallback_reason_label(FailoverReason.billing)


# ── the dry lane arms the sticky episode (t_0acbfa66) ─────────────────────

from tests.agent.test_fallback_policy import (  # noqa: E402,F401  (wired is a fixture)
    _activate, _restore, _rows as _policy_rows, _state, _wired_agent, wired,
)

ELR = ("claude-elr", "claude-fable-5-2")
DTLR = ("claude-dtlr", "claude-fable-5-2")


def _elr_agent():
    a = _wired_agent(provider=ELR[0], model=ELR[1])
    a._fallback_chain = [{"provider": DTLR[0], "model": DTLR[1]}]
    a.fallback_model = list(a._fallback_chain)
    return a


def _fail_elr(a, body, status=503):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    fbe.stash_api_error(a, _Err(body, status, {}), status)
    return _activate(a, reason=FailoverReason.server_error)


def test_dry_lane_503_arms_sticky_and_next_turn_stays_on_the_fallback(wired):
    home, _ = wired
    a = _elr_agent()
    assert _fail_elr(a, DRY_BODY) is True
    assert (a.provider, a.model) == DTLR
    st = _state(a)
    assert st is not None and st.active and st.cls == "quota_model"
    base = fp.compute_cooldown_s("quota_model", 0)
    assert base <= st.until_epoch - time.time() <= base * 1.11
    [row] = _policy_rows(home, "failover")
    assert (row["trigger_class"], row["class_source"]) == ("quota_model", "relay_code")
    assert row["sticky_until_epoch"] == pytest.approx(st.until_epoch)
    print(row["notice_text"])
    assert "no eligible credit key at the relay (no_key)" in row["notice_text"]
    assert _restore(a) is False          # the next turn does not go back to the dry lane
    assert (a.provider, a.model) == DTLR


def test_503_without_credit_code_on_elr_arms_nothing(wired):
    home, _ = wired
    a = _elr_agent()
    body = {"type": "error", "error": {"type": "api_error", "message": "upstream unavailable"}}
    assert _fail_elr(a, body) is True
    assert (a.provider, a.model) == DTLR
    st = _state(a)
    assert st is None or not st.active


def _dry_lane_retries_once_the_cooldown_passes(home, a, primary):
    from tests.agent.test_fallback_policy import _age_episode

    assert _fail_elr(a, DRY_BODY) is True
    assert _state(a).credit_code == "credit_lane_exhausted"
    _age_episode(a, until_ago=60.0, fallback_idle=12 * 60)   # fallback still warm
    assert _restore(a) is True
    assert (a.provider, a.model) == primary
    [rec] = _policy_rows(home, "recovery")
    assert rec["return_branch"] == fp.CREDIT_COOLDOWN_BRANCH
    assert "credit lane cooldown passed" in rec["notice_text"]
    assert _fail_elr(a, DRY_BODY) is True                    # still dry
    assert (a.provider, a.model) == DTLR
    st = _state(a)
    assert st.active and st.cls == "quota_model" and st.credit_code
    base = fp.compute_cooldown_s("quota_model", 1)
    assert base == 2 * fp.compute_cooldown_s("quota_model", 0)
    assert base <= st.until_epoch - time.time() <= base * 1.11


def test_dry_lane_episode_retries_elr_once_the_cooldown_passes(wired):
    """Prism c86de1ea0efd: the fallback stays warm (turns 11-16 min apart), so
    fallback_cold never opens and claude-elr has no seat signal. Past
    ``until`` the next turn retries the credit lane; a lane still dry refuses
    at once and re-arms with the doubled cooldown."""
    home, _ = wired
    _dry_lane_retries_once_the_cooldown_passes(home, _elr_agent(), ELR)


@pytest.mark.parametrize("prov", ["openai-elr", "custom:credit-relay"])
def test_credit_relay_under_another_provider_name_retries_too(wired, prov):
    """Prism c86de1ea0efd (round 2): the relay code that arms the episode also
    retries it, so a credit relay configured as openai-elr or a custom provider
    is not held on its fallback after ``until``."""
    home, _ = wired
    a = _wired_agent(provider=prov, model=ELR[1])
    a._fallback_chain = [{"provider": DTLR[0], "model": DTLR[1]}]
    a.fallback_model = list(a._fallback_chain)
    _dry_lane_retries_once_the_cooldown_passes(home, a, (prov, ELR[1]))


def test_credit_cooldown_branch_needs_the_credit_code():
    now = time.time()
    for code, cls, want in (("credit_lane_exhausted", "quota_model", True),
                            ("credit_lane_off", "pool_pressure", True),
                            (None, "quota_model", False),
                            ("credit_lane_exhausted", "conn", False)):
        st = fp.StickyState()
        st.active, st.cls, st.primary_provider = True, cls, "custom:credit-relay"
        st.credit_code = code
        st.until_epoch = now - 1
        st.last_fallback_call_epoch = now - 60
        d = fp.restore_allowed(st, now, primary_provider=st.primary_provider)
        assert (d.branch == fp.CREDIT_COOLDOWN_BRANCH) is want, (code, cls, d)
        if want:
            assert d.allowed


def test_a_non_credit_quota_episode_carries_no_credit_code(wired):
    a = _elr_agent()
    assert _fail_elr(a, {"type": "error", "error": {
        "type": "rate_limit_error", "message": "usage limit reached"}}, status=429) is True
    st = _state(a)
    assert st is None or not st.credit_code
