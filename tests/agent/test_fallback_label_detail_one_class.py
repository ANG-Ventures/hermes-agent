"""t_b163e2e6: the banner's label and its detail come from ONE classification.

Live row (blackbox/turns.db fallback_events 68431, 2026-12-05 06:58:48 PST, session
20261205_065827_3e09b2): claude-dtlx-7 answered 503
``{'error': 'pinned sub unavailable: quota_seat; a pinned request is never re-routed'}``
with no error-class-v2 headers. The runtime classifier called the 503 ``overloaded`` and
the ledger text table matched nothing, so the banner read
``(provider overloaded): ... — unclassified error (hop unknown, relay sent no seat)``:
a capacity label over an unclassified detail (fallback-banner-truth-audit label_detail).

Two fixes: the relay's pinned refusal names its own class (the relay classes it the same
way under v2, claude-pool t_f03e39fc), and an unclassified detail never gets a capacity
label from the status-derived reason.
"""

from __future__ import annotations

import anthropic  # noqa: F401  (first import outside the home I/O guard, as in the sibling tests)
import pytest

from agent import fallback_events as fbe
from agent import fallback_policy as fp
from tests.agent.test_fallback_events_ledger import _home, _rows  # noqa: F401
from tests.agent.test_fallback_policy import wired  # noqa: F401
from tests.agent.test_fallback_relay_quota_banner import _failover

PIN_QUOTA_SEAT = "pinned sub unavailable: quota_seat; a pinned request is never re-routed"


def _cls(label: str, detail: str):
    # The audit's own rule (hermes-home scripts/fallback-banner-truth-audit.py CLASS_WORDS):
    # the class of the earliest keyword hit wins.
    import re

    words = (
        ("billing", r"credit|billing|payment"),
        ("auth", r"auth|oauth|revoked|\b401\b|\b403\b|permission"),
        ("quota", r"rate limit|usage|limit\b|capped|drained|exhausted|allowance|quota"),
        ("capacity", r"busy|capacity|overloaded|at capacity"),
        ("connection", r"connection|timed out|timeout|dropped|did not answer|stalled"
                       r"|no first byte|unreachable"),
        ("content", r"refusal|safety|content policy"),
        ("format", r"bad request|unclassified|\b400\b|format"),
    )

    def one(t):
        best = None
        for c, p in words:
            m = re.search(p, t, re.I)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), c)
        return best[1] if best else None

    return one(label), one(detail)


def _label_detail(text: str):
    import re

    m = re.search(r"Model fallback \((.*?)\):", text)
    return (m.group(1) if m else ""), (text.split(" — ", 1)[1] if " — " in text else "")


def test_live_065848_pinned_quota_refusal_label_and_detail_agree(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _failover(monkeypatch, _Err({"error": PIN_QUOTA_SEAT}, 503, {}), FailoverReason.overloaded)
    row = _rows(_home)[0]
    text = row["notice_text"]
    assert row["reason"] == "overloaded" and row["trigger_class"] == "quota_seat", row
    label, detail = _label_detail(text)
    assert "provider overloaded" not in text, text
    assert "unclassified" not in text, text
    # Main's pinned-seat head (t_d41de21a) outranks the quota head; the rider says why.
    assert label == "pinned seat unavailable", text
    assert detail.startswith("pinned seat is out of quota"), text
    a, b = _cls(label, detail)
    assert a is None or a == b, (a, b, text)


def test_pinned_refusal_classes_match_the_relay():
    assert fbe.classify_text(PIN_QUOTA_SEAT, http_status=503) == "quota_seat"
    assert fbe.classify_text(
        "pinned sub unavailable: quota_model; a pinned request is never re-routed",
        http_status=503) == "quota_model"
    # Any other pin reason is not a quota claim (the relay classes it by status / text).
    assert fbe.classify_text(
        "pinned sub unavailable: unknown_sub; a pinned request is never re-routed",
        http_status=503) == "unclassified"


def test_unclassified_503_never_gets_a_capacity_label(_home, monkeypatch):
    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_rider_truth import _Err

    _failover(monkeypatch, _Err({"error": "something the table has never seen"}, 503, {}),
              FailoverReason.overloaded)
    row = _rows(_home)[0]
    text = row["notice_text"]
    assert row["trigger_class"] == "unclassified", row
    assert "provider overloaded" not in text, text
    label, detail = _label_detail(text)
    a, b = _cls(label, detail)
    assert a == b == "format", (a, b, text)


@pytest.mark.parametrize("reason", ["overloaded", "server_error", "pool_stalled",
                                    "session_busy", "pool_pressure"])
def test_head_label_for_unclassified_row_is_the_detail_class(reason):
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": reason,
           "http_status": 503, "err_head": "Error code: 503 - {'error': 'zzz'}"}
    assert fp.head_label_override(row) == fp.UNCLASSIFIED_CAUSE


def test_unclassified_row_with_its_own_cause_keeps_it():
    # An unclassified class whose detail names a real cause (credit text) is not relabelled
    # here; its existing path decides.
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "billing",
           "err_head": "insufficient credits"}
    assert fp._cause_phrase(row) != fp.UNCLASSIFIED_CAUSE
    assert fp.head_label_override(row) is None


@pytest.mark.parametrize("provider, message", [
    ("refuseless", "Balance too low for this request. Top up to continue."),
    ("custom", "Account quota exceeded. Please add credits to continue.")])
def test_a_402_says_out_of_credits_in_the_vendors_own_words(request, monkeypatch, provider, message):
    # Live rows 103130 and 103555 (t_8522422a) read "(unclassified error): ... — unclassified error; refuseless 402 said".
    from agent.chat_completion_helpers import try_activate_fallback
    from agent.error_classifier import classify_api_error
    from tests.agent.test_fallback_dead_letter_cause import _alr_agent
    from tests.agent.test_fallback_events_ledger import _patch_resolver
    from tests.agent.test_fallback_rider_truth import _Err

    home = request.getfixturevalue("_home")
    _patch_resolver(monkeypatch)
    err = _Err({"error": {"message": message, "type": "api_error"}}, 402, {})
    a = _alr_agent()
    a.provider, a.base_url = provider, "https://vendor.example/v1"
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-opus-5-5"}]
    fbe.stash_api_error(a, err, 402)
    assert try_activate_fallback(a, reason=classify_api_error(err, provider=provider).reason) is True
    row = _rows(home)[0]
    label, detail = _label_detail(row["notice_text"])
    assert label == "credit or quota exhausted" and detail.startswith(fp.CREDITS_CAUSE), row["notice_text"]
    assert message.split(".")[0] in detail
    assert row["trigger_class"] == "unclassified", "the notice names it; routing is unchanged"


@pytest.mark.parametrize("wrap", [False, True])
def test_a_spent_plan_window_is_a_plan_limit_not_out_of_credits(request, monkeypatch, wrap):
    # Purchased credits can remain when included usage runs out (Prism 1308673e330d).
    from agent.chat_completion_helpers import try_activate_fallback
    from agent.error_classifier import classify_api_error
    from tests.agent.test_fallback_dead_letter_cause import _alr_agent
    from tests.agent.test_fallback_events_ledger import _patch_resolver
    from tests.agent.test_fallback_rider_truth import _Err

    home = request.getfixturevalue("_home")
    _patch_resolver(monkeypatch)
    body = {"code": "usage_window_and_credits_exhausted", "message": "Your included Hermes usage for today is used up."}
    err = _Err({"error": body} if wrap else body, 402, {})
    a = _alr_agent()
    a.provider, a.base_url = "nous", "https://inference-api.nousresearch.com/v1"
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-opus-5-5"}]
    fbe.stash_api_error(a, err, 402)
    assert try_activate_fallback(a, reason=classify_api_error(err, provider="nous").reason) is True
    row = _rows(home)[0]
    label, detail = _label_detail(row["notice_text"])
    assert label == "plan limit" and detail.startswith("plan limit"), row["notice_text"]
    assert "out of credits" not in detail and "included Hermes usage" in detail, row["notice_text"]
    assert row["trigger_class"] == "unclassified"


def test_a_402_the_classifier_reads_as_a_passing_limit_is_not_called_out_of_credits():
    row = {"trigger_class": "unclassified", "reason": "rate_limit", "http_status": 402, "err_head": "zzz"}
    assert fp._cause_phrase(row) == fp.UNCLASSIFIED_CAUSE


def test_no_error_evidence_keeps_the_reason_label():
    # Nothing was stashed (no text, no status): the runtime reason is the only class
    # there is, so the override stays out (test_fallback_reason_threading pins the label).
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "overloaded"}
    assert fp.head_label_override(row) is None


# ── Prism round 1 on #697 ────────────────────────────────────────────────────

PIN_QUOTA_MODEL = "pinned sub unavailable: quota_model; a pinned request is never re-routed"


def _pin_row(cls, body):
    return {"trigger_class": cls, "class_source": "text", "reason": "overloaded",
            "http_status": 503, "err_head": f"Error code: 503 - {{'error': '{body}'}}",
            "from_provider": "claude-dtlx-7", "seat": None, "hop": None}


@pytest.mark.parametrize("cls,body", [("quota_model", PIN_QUOTA_MODEL),
                                      ("quota_seat", PIN_QUOTA_SEAT)])
def test_pin_refusal_never_claims_all_subs(cls, body):
    # 1ba2bb169bd8: the relay did not re-route the pinned request, so its refusal says
    # nothing about the rest of the pool.
    row = _pin_row(cls, body)
    assert fp._seat_token(row, True) == "claude-dtlx-7"
    rider = fp.format_cause_rider(row)
    assert "all subs" not in rider, rider


def test_pooled_seatless_quota_model_is_still_pool_wide():
    row = {**_pin_row("quota_model", "x"), "from_provider": "claude-alr"}
    assert fp._seat_token(row, True) == "all subs"


def _pin_state(cls, now, **kw):
    from agent.fallback_sticky_store import StickyState

    return StickyState(primary_provider="claude-dtlx-7", primary_model="claude-opus-5-5",
                       fallback_provider="claude-dtlr", fallback_model="claude-opus-5-5",
                       cls=cls, active=True, entered_at=now - 600,
                       last_fallback_call_epoch=now - 30, **kw)


@pytest.mark.parametrize("cls", ["quota_seat", "quota_model"])
def test_pin_quota_episode_returns_after_cooldown(cls):
    # 45c2619ec882: no /eligibility and no direct-pin bench exist for a relay pin, so
    # without this an active uncompacted session never retries the recovered pin.
    now = 1_800_000_000.0
    held = fp.restore_allowed(_pin_state(cls, now, until_epoch=now + 60), now, probe=True)
    assert not held.allowed
    d = fp.restore_allowed(_pin_state(cls, now, until_epoch=now - 1), now, probe=True)
    assert d.allowed and d.branch == fp.PIN_COOLDOWN_BRANCH, d
    assert "retrying primary" in fp.format_recovery_rider(
        {"return_branch": fp.PIN_COOLDOWN_BRANCH, "trigger_class": cls})


def test_lane_pin_capacity_episode_returns_after_cooldown(tmp_path):
    """t_50251747: fallback_events 78148 ff. claude-dtlx-0 answered 503 ``pinned sub unavailable:
    capacity`` (pool_pressure, cooldown <= 5 min) and the session stayed on claude-dtlr for
    11394 s, refused at every turn start with ``/eligibility unreachable or stale``."""
    from agent.fallback_sticky_store import StickyKey, StickyStore

    now = 1_800_000_000.0
    store = StickyStore(str(tmp_path / "sticky.db"))
    key = StickyKey("root", "claude-dtlx-0", "claude-opus-5-5")
    armed = fp.arm_sticky(store, key, cls="pool_pressure", now=now,
                          failing=("claude-dtlx-0", "claude-opus-5-5"),
                          fallback=("claude-dtlr", "claude-opus-5-5"))
    fp.note_fallback_success(store, key, now + 30, "s1")

    held = fp.decide_rebuild(store, key, armed.until_epoch - 1, live_session_id="s1")
    assert held.action == "resume", held
    back = fp.decide_rebuild(store, key, armed.until_epoch + 1, live_session_id="s1")
    assert (back.action, back.decision.branch) == ("return", fp.PIN_COOLDOWN_BRANCH), back
    rider = fp.format_recovery_rider({"return_branch": fp.PIN_COOLDOWN_BRANCH,
                                      "trigger_class": "pool_pressure"})
    assert "capacity cooldown passed" in rider and "quota" not in rider


@pytest.mark.parametrize("own_url,returns", [
    ("http://127.0.0.1:18810/anthropic", True),    # the apr relay, with the pin header
    ("http://10.0.0.9:18801/anthropic", False),    # its own box: a direct pin's warm-seat rule stands
])
def test_box_pin_name_returns_after_capacity_cooldown_only_when_the_relay_serves_it(
        monkeypatch, own_url, returns):
    """``claude-apx-0`` reads as a direct pin by name, but refused by the relay (``fable_reserved``)
    with no earlier primary success and a warm fallback it had no way back."""
    from agent.fork_ext import relay_headers as rh

    urls = {"claude-apr": "http://127.0.0.1:18810/anthropic", "claude-apx-0": own_url}
    monkeypatch.setattr(rh, "_provider_base_url", urls.get)
    rh.reset_affinity_relay_origins()
    now = 1_800_000_000.0
    try:
        held, after = (fp.restore_allowed(
            _pin_state("pool_pressure", now, until_epoch=until), now, probe=True,
            primary_provider="claude-apx-0", direct_pin_benched=lambda: False)
            for until in (now + 60, now - 1))
    finally:
        rh.reset_affinity_relay_origins()
    assert not held.allowed
    assert (after.allowed, after.branch) == ((True, fp.PIN_COOLDOWN_BRANCH) if returns else (False, None)), after


@pytest.mark.usefixtures("no_endpoint_probes")
def test_lane_pin_repeated_capacity_refusal_keeps_the_sticky_cooldown(wired, monkeypatch):
    """The live agent, refused again and again with the identical 503: the same-error backoff
    (20 min, doubling to 4 h) must not outlast the pin's capacity cooldown of at most 5 min."""
    import time

    from agent.error_classifier import FailoverReason
    from tests.agent.test_fallback_policy import _activate, _restore, _wired_agent
    from tests.agent.test_fallback_rider_truth import _Err

    real_time, real_mono, skew = time.time, time.monotonic, [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + skew[0])
    monkeypatch.setattr(time, "monotonic", lambda: real_mono() + skew[0])
    a = _wired_agent(provider="claude-dtlx-0", model="claude-opus-5-5")
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-opus-5-5"}]
    body = {"error": "pinned sub unavailable: capacity; a pinned request is never re-routed"}
    for _ in range(3):
        fbe.stash_api_error(a, _Err(body, 503, {}), 503, {})
        assert _activate(a, reason=FailoverReason.overloaded) is True
        assert a.provider == "claude-dtlr"
        assert _restore(a) is False  # inside the cooldown
        skew[0] += 5 * 60 + 1
        assert _restore(a) is True
        assert a.provider == "claude-dtlx-0"
    failovers = [r for r in _rows(wired[0]) if r["kind"] == "failover"]
    assert [r["trigger_class"] for r in failovers] == ["pool_pressure"] * 3
    assert len({r["err_hash"] for r in failovers}) == 1


RELAY_URL, BOX_URL = "http://127.0.0.1:18811/v1", "http://10.0.0.9:18801/v1"


@pytest.fixture
def box_pin_registry(monkeypatch):
    """Point the registry default of ``claude-bpx-3`` at a URL; the pooled relay stays on 18811."""
    from agent.fork_ext import relay_headers as rh

    urls = {"claude-bpr": RELAY_URL}
    monkeypatch.setattr(rh, "_provider_base_url", urls.get)
    rh.reset_affinity_relay_origins()

    def _set(url):
        urls["claude-bpx-3"] = url
        rh.reset_affinity_relay_origins()

    yield _set
    rh.reset_affinity_relay_origins()


def _box_pin_agent(resolved, api_mode="chat_completions"):
    from tests.agent.test_fallback_policy import _wired_agent

    a = _wired_agent(provider="claude-bpx-3", model="claude-opus-5-5")
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-opus-5-5"}]
    a._primary_runtime.update(base_url=resolved, api_mode=api_mode)
    if api_mode == "anthropic_messages":
        a._primary_runtime.update(base_url="", anthropic_base_url=resolved)
    return a


@pytest.mark.usefixtures("no_endpoint_probes")
@pytest.mark.parametrize("api_mode", ["chat_completions", "anthropic_messages"])
@pytest.mark.parametrize("registry,resolved,returns", [
    (BOX_URL, RELAY_URL, True),    # model.base_url sends the box pin through the relay
    (RELAY_URL, BOX_URL, False),   # the inverse: a real direct box keeps its warm-seat gate
])
def test_pin_return_is_decided_by_the_resolved_endpoint(
        wired, box_pin_registry, registry, resolved, returns, api_mode):
    """c78b24cda815: the live and the rebuild decision both classify the endpoint the primary
    dials (the runtime snapshot), not the registry default of its name."""
    import time

    from agent import fallback_wiring as fw

    box_pin_registry(registry)
    a = _box_pin_agent(resolved, api_mode)
    key, now = fw.key_for(a), time.time()
    armed = fp.arm_sticky(fw.store(), key, cls="pool_pressure", now=now - 1200,
                          failing=("claude-bpx-3", "claude-opus-5-5"),
                          fallback=("claude-dtlr", "claude-opus-5-5"))
    fp.note_fallback_success(fw.store(), key, now - 30, a.session_id)
    assert armed.until_epoch < now

    assert fw.restore_allowed(a, probe=True, now=armed.until_epoch - 1).allowed is False
    live = fw.restore_allowed(a, probe=True, now=now)
    want = (True, fp.PIN_COOLDOWN_BRANCH) if returns else (False, None)
    assert (live.allowed, live.branch) == want, live
    if not returns:
        assert "warm_seat" in live.reason, live
    assert fw.decide_rebuild_for_agent(a) == ("return" if returns else "resume")


@pytest.mark.parametrize("registry,resolved,benched", [
    (BOX_URL, BOX_URL, True), (RELAY_URL, BOX_URL, True), (BOX_URL, RELAY_URL, False)])
def test_same_error_backoff_spares_only_a_pin_the_relay_serves(
        wired, box_pin_registry, registry, resolved, benched):
    """A pin on its own box keeps the same-error backoff on pool_pressure; the relay's refusal of
    a pinned request is left to the sticky cooldown."""
    from tests.agent.test_fallback_rider_truth import _Err

    from agent import fallback_wiring as fw

    box_pin_registry(registry)
    a = _box_pin_agent(resolved)
    route, now, out = ("claude-bpx-3", "claude-opus-5-5"), 1_800_000_000.0, None
    for ts in (now, now + 60):
        fbe.stash_api_error(a, _Err({"error": "at capacity"}, 503, {}), 503, {})
        out = fw.same_error_on_failover(a, failing=route, cls="pool_pressure", now=ts)
        fw.note_primary_return(a, now=ts + 30)
    assert bool(out.get("same_err_backoff_s")) is benched, out


# ── Prism round 2 on #697 (dfe854f8a1f9) ─────────────────────────────────────

SAFETY_MESSAGE = ("This request was blocked by our safety systems. "
                  "Reason: Potentially unintended activity.")


def _safety_error(status, body):
    import httpx
    import openai

    request = httpx.Request("POST", "https://example.test/responses")
    return openai.APIStatusError(
        SAFETY_MESSAGE, response=httpx.Response(status, request=request), body=body)


@pytest.mark.parametrize("status", [400, 500])
@pytest.mark.parametrize("body", [None, {"error": {"message": SAFETY_MESSAGE}}],
                         ids=["no-body", "json-body"])
def test_codex_safety_label_and_detail_share_the_display_class(_home, monkeypatch, status, body):
    # The real path: classify_api_error -> stash -> try_activate_fallback with the
    # classifier's display_reason, as turn_api_error / turn_recovery call it.
    from agent.chat_completion_helpers import try_activate_fallback
    from agent.error_classifier import classify_api_error
    from tests.agent.test_fallback_dead_letter_cause import _alr_agent
    from tests.agent.test_fallback_events_ledger import _patch_resolver

    _patch_resolver(monkeypatch)
    err = _safety_error(status, body)
    classified = classify_api_error(err, provider="openai-codex")
    a = _alr_agent()
    a._fallback_chain = [{"provider": "claude-dtlr", "model": "claude-opus-5-5"}]
    a.fallback_model = list(a._fallback_chain)
    fbe.stash_api_error(a, err, status)
    assert try_activate_fallback(a, reason=classified.reason,
                                 display_reason=classified.display_reason) is True
    row = _rows(_home)[0]
    text = row["notice_text"]
    label, detail = _label_detail(text)
    assert label == "safety refusal", text
    assert "unclassified" not in text, text
    a_cls, b_cls = _cls(label, detail)
    assert a_cls == b_cls == "content", (a_cls, b_cls, text)
    # Display only: the routing class and reason are the classifier's own.
    assert row["reason"] == classified.reason.value, row
    assert row["trigger_class"] == "unclassified", row


def test_display_class_never_reaches_the_policy_class():
    row = {"trigger_class": "unclassified", "class_source": "text", "reason": "server_error",
           "http_status": 500, "display_reason": "content_policy_blocked"}
    assert fp._cause_phrase(row) == "content policy refusal"
    assert fp.head_label_override(row) is None
    # Without the display class the same row is an unclassified error, label and detail.
    del row["display_reason"]
    assert fp.head_label_override(row) == fp.UNCLASSIFIED_CAUSE
